# -*- coding: utf-8 -*-
"""
stockdb sync orchestrator (v6)

LESSONS LEARNED (all verified on 10.10.10.15, 2026-10-20):

1. 数据更新.exe is a GUI program. It only syncs when there is an interactive
   desktop session (autologon is enabled; disconnecting RDP is fine, signing
   out is not).

2. "-run HH:MM:SS" waits until that moment, performs the sync, and then
   STAYS RESIDENT waiting for the next scheduled run. It never exits on its
   own. Therefore we must NOT block on the process (v3 bug) - we poll and
   kill it once the sync is done.

3. Completion signal (the reliable one):
      data*/disable            <- written when a directory finishes syncing
      data*/.sync_manifest.json <- updated at the same moment
   Observed 14:01:35 (manifest) / 14:01:38 (disable) for a completed sync.
   `disable` content is literally "Initial synchronization completed.
   Delete this file to allow this directory to sync again." - so it is BOTH
   the completion marker AND the reason a directory stops syncing. We must
   delete it BEFORE each run, otherwise that directory is skipped forever.

4. Total size alone is NOT a good signal. Two reasons, both measured on
   2026-10-21 (v6 rewrite):
     a) after the data is complete the updater keeps doing LevelDB
        compaction, so the total wobbles by tens of MB;
     b) WORSE: the 0.3%-of-total tolerance is mathematically useless on a
        slow uplink. Total is ~27.6 GB => tolerance ~= 84 MB, but at the
        measured 0.8 MB/s the updater only moves ~24 MB per 30s poll, so
        even a FULL-SPEED download looks "stable". And because data (21.5
        GB, a static shard that never changes) is included in the total,
        the real syncing shard's change is diluted 12x.
        Measured result: the v5 size rule declared DONE after 722s while
        data1 still had 67 half-downloaded .part files. It killed the sync
        mid-flight, twice (10-20 and 10-21).
   => v6 uses CONNECTION/ACTIVITY signals only. Size is logged for humans,
      never used to decide completion.

4b. Reliable idle signal (observed 2026-10-21, a complete data1 sync):
      downloading : 7-14 ESTABLISHED connections, .part files present
      finished    : 0 connections, 0 .part files, updater idle (0% CPU,
                    Wait/UserRequest threads) - it stays resident forever
      A real end-to-end sync of data1 took 39 minutes (21:41 -> 22:20).
      data2 finished 2 min later. Plan for MAX_RUNTIME >= 3h.

5. The number of data* dirs is NOT fixed (data, data1, data2, data3 ...).
   Always match ^data\\d*$ and EXCLUDE olddata.

Flow (v7):
    stop stockdb                                     <- downtime clock starts
    -> delete data*/disable (so every dir is eligible)
    -> launch updater detached with -run now+5s
    -> poll every 30s, measuring BYTES inside *.part (not file counts):
         progress = part_bytes_now > part_bytes_prev
         if no progress for IDLE_POLLS (5 min):
             retry: kill + relaunch updater, wait RETRY_GAP (60s)
             up to STALL_RETRIES (3) times
         -> still no progress after 3 retries: settle, then restore service
    -> stop conditions, whichever comes first:
         (a) settled (progress stopped after retries)
         (b) updater exited and retries exhausted
         (c) stockdb downtime > MAX_DOWNTIME (60 min)  <- SERVICE PRIORITY
         (d) MAX_RUNTIME (90 min)
    -> ALWAYS, in a finally block:
         kill the resident updater
         log per-dir verify + leftover .part warning
         restart stockdb (so a crash can never leave 7899 down)

Why bytes rather than file counts: a stalled download keeps its .part
files on disk, so counting files reports "still working" forever. Measured
on 2026-10-21: conns=0 while parts=59/67 at 21:49 and 21:57. Only the byte
delta distinguishes "downloading slowly" from "wedged".

ASCII-only logic.
"""
import os
import re
import glob
import time
import datetime
import subprocess
import sys

WORKDIR = r"D:\stockdb"
LOG = os.path.join(WORKDIR, "stockdb_sync.log")
STOCKDB_TASK = "stockdb-service"

POLL_INTERVAL = 30          # seconds between samples
# v7: completion is decided by "bytes are still moving", never by raw size of
# the whole (mostly static) data tree.
IDLE_POLLS = 10             # 10 x 30s = 5 min of NO byte growth => stalled
MIN_RUNTIME = 300           # never finish before 5 minutes
STALL_RETRIES = 3           # restart the updater at most 3 times when stalled
RETRY_GAP = 60              # wait 60s before relaunching the updater
# Service priority: never keep stockdb down longer than this, even if the
# sync is still going. 7899 being down breaks minute-kline consumers.
MAX_DOWNTIME = 60 * 60      # 60 min hard cap on stockdb downtime
MAX_RUNTIME = 90 * 60       # 90 min absolute cap on the whole run
STARTUP_GRACE = 20          # let the updater get going before sampling

DATA_DIR_RE = re.compile(r"^data\d*$", re.IGNORECASE)


def log(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def data_dirs():
    try:
        return [n for n in os.listdir(WORKDIR)
                if DATA_DIR_RE.match(n) and os.path.isdir(os.path.join(WORKDIR, n))]
    except OSError:
        return []


def find_updater():
    for p in glob.glob(os.path.join(WORKDIR, "*.exe")):
        if os.path.basename(p).lower() != "stockdb.exe":
            return p
    return None


def data_stats():
    total = 0
    count = 0
    for name in data_dirs():
        for root, _dirs, files in os.walk(os.path.join(WORKDIR, name)):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                    count += 1
                except OSError:
                    pass
    return total, count


def gb(n):
    return n / 1024.0 ** 3


def mb(n):
    return n / 1024.0 / 1024.0


def is_running(name):
    try:
        out = subprocess.run(
            ["tasklist", "/fi", "IMAGENAME eq %s" % name],
            capture_output=True, text=True, encoding="gbk", errors="ignore"
        ).stdout
        return name.lower() in out.lower()
    except Exception:
        return False




def count_established(pid):
    """Number of ESTABLISHED sockets owned by pid (0 if it is not transferring)."""
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             encoding="gbk", errors="ignore", timeout=60).stdout
    except Exception:
        return -1
    suffix = " " + str(pid)
    n = 0
    for line in out.splitlines():
        if "ESTABLISHED" in line and line.endswith(suffix):
            n += 1
    return n


def count_part_files():
    """Total number of partially downloaded *.part files across all data dirs."""
    n = 0
    for name in data_dirs():
        base = os.path.join(WORKDIR, name)
        try:
            for fn in os.listdir(base):
                if fn.endswith(".part"):
                    n += 1
        except OSError:
            pass
    return n


def part_bytes():
    """Total BYTES currently sitting in *.part files.

    This is the real progress signal: a stalled transfer keeps its .part
    files on disk (so counting files says "still working") while no bytes
    are being added. We compare this number between polls instead.
    """
    total = 0
    for name in data_dirs():
        base = os.path.join(WORKDIR, name)
        try:
            for fn in os.listdir(base):
                if not fn.endswith(".part"):
                    continue
                try:
                    total += os.path.getsize(os.path.join(base, fn))
                except OSError:
                    pass
        except OSError:
            pass
    return total


def disabled_dirs(start_ts):
    """Data dirs whose disable marker was written after start_ts (= completed)."""
    done = []
    for name in data_dirs():
        p = os.path.join(WORKDIR, name, "disable")
        try:
            if os.path.getmtime(p) >= start_ts:
                done.append(name)
        except OSError:
            pass
    return done


def clear_disable_markers():
    """Delete data*/disable so every directory is eligible for syncing."""
    removed = []
    for name in data_dirs():
        p = os.path.join(WORKDIR, name, "disable")
        if os.path.exists(p):
            try:
                os.remove(p)
                removed.append(name)
            except Exception as e:
                log("  cannot remove %s/disable: %s" % (name, e))
    if removed:
        log("cleared disable marker in: %s" % ", ".join(removed))
    else:
        log("no disable marker to clear")




def schtasks_ctrl(verb, task):
    try:
        r = subprocess.run(["schtasks", verb, "/tn", task],
                           capture_output=True, text=True, encoding="gbk", errors="ignore")
        return r.returncode
    except Exception as e:
        log("  schtasks %s %s error: %s" % (verb, task, e))
        return -1


def stop_stockdb():
    if not is_running("stockdb.exe"):
        log("stockdb.exe not running, skip stop")
        return
    log("stopping stockdb.exe (schtasks /end %s) ..." % STOCKDB_TASK)
    schtasks_ctrl("/end", STOCKDB_TASK)
    time.sleep(3)
    if is_running("stockdb.exe"):
        log("  still running, force taskkill")
        try:
            subprocess.run(["taskkill", "/f", "/im", "stockdb.exe"],
                           capture_output=True, text=True, encoding="gbk", errors="ignore")
            time.sleep(2)
        except Exception as e:
            log("  taskkill error: %s" % e)


def start_stockdb():
    log("starting stockdb.exe (schtasks /run %s) ..." % STOCKDB_TASK)
    schtasks_ctrl("/run", STOCKDB_TASK)
    time.sleep(6)
    if is_running("stockdb.exe"):
        log("stockdb.exe started OK")
    else:
        log("WARNING: stockdb.exe may not have started")


def kill_updaters():
    ps = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.ExecutablePath -like 'D:\\\\stockdb\\\\*' -and "
        "$_.Name -ne 'stockdb.exe' } | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
        "-ErrorAction SilentlyContinue }"
    )
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                       capture_output=True, text=True, encoding="gbk",
                       errors="ignore", timeout=60)
    except Exception as e:
        log("  kill_updaters error: %s" % e)


def _spawn_updater(updater):
    """Launch the GUI updater detached. Returns the Popen handle."""
    run_time = (datetime.datetime.now() + datetime.timedelta(seconds=5)).strftime("%H:%M:%S")
    log("launching updater detached with -run %s ..." % run_time)
    flags = 0
    if hasattr(subprocess, "DETACHED_PROCESS"):
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        [updater, "-run", run_time],
        cwd=WORKDIR,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    log("updater launched, pid=%d" % proc.pid)
    return proc


def _stop_updater(proc):
    """Terminate the given updater handle (it never exits on its own)."""
    if proc is not None and proc.poll() is None:
        log("terminating resident updater pid=%d" % proc.pid)
        try:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        except Exception as e:
            log("  terminate error: %s" % e)
    kill_updaters()
    time.sleep(2)


def main():
    log("=" * 60)
    log("stockdb sync orchestrator (v7) start")
    log("policy: idle %dx%ds => retry (max %d, gap %ds); "
        "hard downtime cap %d min" % (
            IDLE_POLLS, POLL_INTERVAL, STALL_RETRIES, RETRY_GAP,
            MAX_DOWNTIME // 60))
    os.chdir(WORKDIR)

    updater = find_updater()
    if not updater:
        log("FATAL: updater exe not found in %s" % WORKDIR)
        return 2
    log("updater: %s" % os.path.basename(updater))

    proc = None
    stockdb_stopped = False
    down_since = time.time()   # must exist before try: the finally block uses it
    rc = 0
    try:
        # 1. stop stockdb (release the LevelDB lock)
        stop_stockdb()
        stockdb_stopped = True
        down_since = time.time()

        # 2. clear disable markers so every data dir is eligible
        clear_disable_markers()

        size0, files0 = data_stats()
        log("data before: %.2f GB, files=%d, dirs=%s" % (
            gb(size0), files0, ",".join(sorted(data_dirs()))))

        start_ts = time.time() - 2   # small back-off for second-resolution mtime
        proc = _spawn_updater(updater)
        time.sleep(STARTUP_GRACE)

        retries = 0
        reason = None
        t0 = time.time()
        idle_polls = 0
        seen_activity = False
        last_bytes = part_bytes()
        last_size, _ = data_stats()

        while True:
            elapsed = time.time() - t0
            downtime = time.time() - down_since

            # service-priority caps come first
            if downtime > MAX_DOWNTIME:
                reason = ("stockdb downtime exceeded %d min - giving up and "
                          "restoring service" % (MAX_DOWNTIME // 60))
                rc = 4
                break
            if elapsed > MAX_RUNTIME:
                reason = "max runtime %ds reached" % MAX_RUNTIME
                rc = 5
                break

            time.sleep(POLL_INTERVAL)

            size, files = data_stats()
            delta = size - last_size
            last_size = size
            alive = proc.poll() is None
            conns = count_established(proc.pid) if alive else 0
            pbytes = part_bytes()
            parts = count_part_files()
            grown = pbytes - last_bytes
            done_dirs = disabled_dirs(start_ts)
            pending = [d for d in data_dirs() if d not in done_dirs]

            # PROGRESS = bytes actually written into .part this poll.
            # A stalled transfer keeps its .part files (so file COUNT lies),
            # but the byte count stops moving. That is what we measure.
            if grown > 0:
                seen_activity = True
                idle_polls = 0
            else:
                idle_polls += 1

            log("t+%ds down=%dmin size=%.2fGB delta=%+.1fMB updater=%s conns=%d "
                "parts=%d partMB=%.1f grown=%+.1fMB done=[%s] pending=[%s] "
                "idle=%d/%d retries=%d/%d" % (
                    int(elapsed), int(downtime // 60), gb(size), mb(delta),
                    "alive" if alive else "exited", conns, parts,
                    mb(pbytes), mb(grown),
                    ",".join(done_dirs) or "-", ",".join(pending) or "-",
                    idle_polls, IDLE_POLLS, retries, STALL_RETRIES))

            last_bytes = pbytes

            # updater died by itself (crash or normal exit from its own timer)
            if not alive:
                if retries < STALL_RETRIES:
                    retries += 1
                    log("updater exited unexpectedly -> retry %d/%d in %ds"
                        % (retries, STALL_RETRIES, RETRY_GAP))
                    time.sleep(RETRY_GAP)
                    proc = _spawn_updater(updater)
                    time.sleep(STARTUP_GRACE)
                    last_bytes = part_bytes()
                    idle_polls = 0
                    continue
                reason = "updater exited and retries (%d) exhausted" % STALL_RETRIES
                rc = 3
                break

            if idle_polls < IDLE_POLLS or (time.time() - t0) < MIN_RUNTIME:
                continue

            # Idle long enough. Distinguish three situations:
            #   1. THIS attempt moved bytes and stopped, AND every data dir
            #      finished (no pending) => the transfer completed normally.
            #      Do NOT retry; that would keep stockdb down pointlessly.
            #   2. THIS attempt moved bytes and stopped, but dirs are still
            #      pending => upstream stalled mid-transfer (observed
            #      2026-10-23: data1 done, data/data2 unfinished, then
            #      conns dropped to 0 and .part vanished). A retry IS
            #      meaningful here -- the old condition treated this as
            #      "completed" and gave up, which forced two manual reruns.
            #   3. Nothing ever moved during this attempt
            #      => genuinely stalled (or upstream has nothing).
            #      Only here was a retry previously meaningful.
            if seen_activity and retries == 0 and not pending:
                if done_dirs:
                    reason = ("transfer finished: bytes stopped growing; "
                              "completed=[%s], no new data for=[%s]" % (
                                  ",".join(done_dirs), ",".join(pending) or "-"))
                else:
                    reason = ("transfer finished: bytes stopped growing "
                              "(no disable marker written; upstream had no "
                              "new files for [%s])" % (",".join(pending) or "-"))
                break

            # stalled -> retry, or give up
            if retries < STALL_RETRIES:
                retries += 1
                seen_activity = False   # judge each retry on its own merit
                log("STALLED: no byte growth for %dx%ds (conns=%d parts=%d) "
                    "-> restart updater, retry %d/%d after %ds" % (
                        idle_polls, POLL_INTERVAL, conns, parts,
                        retries, STALL_RETRIES, RETRY_GAP))
                _stop_updater(proc)
                time.sleep(RETRY_GAP)
                proc = _spawn_updater(updater)
                time.sleep(STARTUP_GRACE)
                last_bytes = part_bytes()
                idle_polls = 0
                continue

            # retries exhausted: accept current state
            if done_dirs:
                reason = ("sync settled after %d retries: no byte growth; "
                          "completed=[%s], no_new_data=[%s]" % (
                              retries, ",".join(done_dirs),
                              ",".join(pending) or "-"))
            else:
                reason = ("stalled after %d retries with NO dir completed "
                          "(upstream has nothing new or is unreachable)" % retries)
                rc = 6
            break

        log("sync finished: %s" % reason)
        if not seen_activity:
            log("NOTE: no byte growth was ever observed this run")
    except Exception as e:
        log("FATAL: orchestrator crashed: %r" % (e,))
        rc = 9
        raise
    finally:
        # Always leave the box in a usable state, no matter how we got here.
        # ORDER MATTERS: stop the updater, then bring stockdb back IMMEDIATELY.
        # Verification is only logging and must never delay the service.
        try:
            _stop_updater(proc)
        except Exception as e:
            log("  cleanup: cannot stop updater: %r" % (e,))

        if stockdb_stopped:
            log("restoring stockdb service (downtime was %.1f min)"
                % ((time.time() - down_since) / 60.0))
            try:
                start_stockdb()
            except Exception as e:
                log("  cleanup: FAILED to start stockdb: %r" % (e,))

        # Post-restart reporting only: failures here must not affect the service.
        try:
            size1, files1 = data_stats()
            log("data after: %.2f GB, files=%d" % (gb(size1), files1))
            leftover = count_part_files()
            for name in data_dirs():
                p = os.path.join(WORKDIR, name, "disable")
                state = "COMPLETE" if os.path.exists(p) else "not-complete"
                log("  verify %-6s -> %s" % (name, state))
            if leftover:
                log("WARNING: %d leftover .part file(s) - next run discards them"
                    % leftover)
        except Exception as e:
            log("  cleanup: verification failed: %r" % (e,))

    log("orchestrator done rc=%d" % rc)
    return rc


if __name__ == "__main__":
    sys.exit(main())
