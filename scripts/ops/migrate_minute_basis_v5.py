#!/usr/bin/env python3
"""分时口径迁移器 v5：整表 copy-on-write + 目录级 swap（plan §6）。

## 解决什么

`migrate_minute_to_raw` 是「逐分区 读→写 tmp→rename→删旧分片」：中途失败会留下
「新 part.parquet + 旧 part-stream-*.parquet 并存」或「半张表已改、半张表没改」，
而 `.raw_basis` 又只在全部成功后才落，盘上状态与读取语义因此可以长期不一致。

本脚本按 `docs/plan-2026-11-13-minute-basis-fix-v5.md` §6 改成**整表 staging +
目录级 swap**：克隆 → 只改 staging 的候选分区 → 自检 → 两次 rename 换目录 →
落标记 → 验证 → journal 提交。任何一步失败都按 journal 回滚到旧表。

## 输入

`--plan <plan.json>`：T1 检测器输出，schema 见
`docs/contract-2026-11-13-minute-basis-v5-plan-schema.md`。只消费 `changes[]`，
`residual[]` 一律跳过（T1 已判定不可修）。

修复动作严格照 plan §4：

- A 类：该 symbol·日**整段** OHLC × `p_after`；
- B 类：从 `boundary_idx` 到末尾，**仅标签为 A 的行** × `p_after`（U/N 不碰，记 residual）；
- C 类：仅 `auction_times`（09:30/13:00）对应的行 × `p_after`；
- `volume` / `amount` 一律不动。

B/C 的逐行标签在迁移时按 plan §3.3 重算（日K `[low, high]` + `eps =
max(0.5% × close, 0.011)`），用来核对 plan 的 `n_changed`，并保证「只乘确定的
前复权根」。plan 与盘上不一致时**整次中止**，不做猜测性修复。

## 用法

    # 只读预检 + 打印将要做什么（不建 staging、不写 journal、不改任何文件）
    ./backend/.venv/bin/python scripts/ops/migrate_minute_basis_v5.py \
        --data-dir data --table kline_minute --plan /tmp/minute_basis_v5_plan.json

    # 正式迁移（必须已停服务）
    ./backend/.venv/bin/python scripts/ops/migrate_minute_basis_v5.py \
        --data-dir data --table kline_minute \
        --plan /tmp/minute_basis_v5_plan.json --apply

## 安全边界

- 只处理 `kline_minute`。`kline_etf_minute`（独立因子表）与 `kline_minute_live`
  （盘中增量层）显式拒绝，避免共用 `.raw_basis` 把 ETF 再除一次。
- `--apply` 前做停写检查：`data/.locks/*.lock` 的 flock 可获取且没有同仓库的
  `uvicorn app.main:app` 进程，否则拒绝执行。
- 迁移前用因子表独立复算 `p_after` 并核对 plan（容差 0.5%），方向写反/漏事件直接中止。
- journal 非 `committed` / `rolled_back` 时，下一次 `--apply` 先回滚再退出，
  不让半迁移表继续被使用。
- 幂等：同一 plan 二次运行检测到 `committed` + 标记存在，直接跳过（退出码 0）。

## 退出码

    0  成功 / 已迁移过（幂等跳过）
    1  迁移失败（已按 journal 回滚）
    2  参数 / plan / 环境错误
    3  拒绝执行（服务在写、标记冲突、未完成 journal 已回滚需重跑）

`--simulate-fail-after` 仅供自测注入故障，不要在正式迁移使用。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "backend"))

import polars as pl  # noqa: E402

from app.services.table_reader import partition_parquets, read_table  # noqa: E402

TABLE = "kline_minute"
ALLOWED_TABLES = frozenset({TABLE})
PRICE_COLS = ("open", "high", "low", "close")
PK = ["symbol", "datetime"]

JOURNAL_DIRNAME = ".minute_basis_v5"
JOURNAL_NAME = "journal.json"
MARKER_NAME = ".raw_basis"

STAGING_INFIX = ".v5-staging-"
OLD_INFIX = ".v5-old-"
FAILED_INFIX = ".v5-failed-"

# 迁移器自身的独占锁。只用于 `--apply`：两个迁移进程同时走 clone→swap 会互相
# 覆盖 table_dir（后者的 stale 回滚把前者刚换上的新表挪走），必须互斥。
MIGRATION_LOCK_NAME = "minute_basis_v5.migrate.lock"

# plan §3.2：包络容差 = max(0.5% × 当日 close, 0.011)
EPS_REL = 0.005
EPS_ABS = 0.011
# plan §5.4：因子表独立复算与 plan 的偏差上限
FACTOR_CROSS_TOL = 0.005
# plan §6.4：逐行数值断言容差
VALUE_TOL = 1e-9

TERMINAL_STATES = frozenset({"committed", "rolled_back"})
STATES = (
    "prepared", "staging_built", "swapping", "swapped", "verified", "committed",
    "failed", "rolling_back", "rolled_back",
)


class MigrationError(RuntimeError):
    """迁移前置/自检失败；调用方按「中止 + 回滚」处理。"""


# ======================================================================
# 小工具：原子写 / fsync / 目录
# ======================================================================

def _fsync_file(path: Path) -> None:
    with open(path, "rb") as f:
        os.fsync(f.fileno())


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_text(path: Path, text: str) -> None:
    """tmp + fsync + rename：journal / 标记都不能出现半截内容。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _atomic_write_parquet(df: pl.DataFrame, out: Path) -> None:
    tmp = out.with_name(f"{out.name}.{uuid.uuid4().hex[:8]}.tmp")
    df.write_parquet(tmp)
    _fsync_file(tmp)
    os.replace(tmp, out)
    _fsync_dir(out.parent)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ======================================================================
# journal（plan §6.3 状态机）
# ======================================================================

class Journal:
    """`data/.minute_basis_v5/journal.json` 的读写封装。

    `enabled=False`（dry-run）时所有写操作是 no-op，保证预检不动盘上任何文件。
    """

    def __init__(self, data_dir: Path, data: dict, *, enabled: bool) -> None:
        self.dir = data_dir / JOURNAL_DIRNAME
        self.path = self.dir / JOURNAL_NAME
        self.data = data
        self.enabled = enabled

    @classmethod
    def load(cls, data_dir: Path) -> Journal | None:
        path = data_dir / JOURNAL_DIRNAME / JOURNAL_NAME
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MigrationError(f"journal 损坏，拒绝继续: {path}: {exc}") from exc
        if not isinstance(data, dict) or data.get("state") not in STATES:
            raise MigrationError(f"journal 状态非法，拒绝继续: {path}: {data.get('state')!r}")
        return cls(data_dir, data, enabled=False)

    def enable_writes(self) -> None:
        """回滚已加载的 journal 时必须显式打开写入（load 默认只读）。"""
        self.enabled = True

    @classmethod
    def create(cls, data_dir: Path, payload: dict) -> Journal:
        data = dict(payload)
        data.update({"version": 1, "state": "prepared", "created_at": _now(), "history": []})
        journal = cls(data_dir, data, enabled=True)
        journal._write()
        return journal

    def set_state(self, state: str, **extra: Any) -> None:
        if state not in STATES:
            raise MigrationError(f"未知 journal 状态: {state}")
        self.data["state"] = state
        self.data["updated_at"] = _now()
        self.data.setdefault("history", []).append({"state": state, "at": self.data["updated_at"]})
        self.data.update(extra)
        self._write()

    def _write(self) -> None:
        if not self.enabled:
            return
        _atomic_write_text(
            self.path, json.dumps(self.data, ensure_ascii=False, indent=2, sort_keys=True)
        )


# ======================================================================
# plan 读取与校验
# ======================================================================

def _load_plan(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrationError(f"读 plan 失败: {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise MigrationError("plan 顶层必须是对象")
    changes = raw.get("changes")
    if not isinstance(changes, list):
        raise MigrationError("plan.changes 必须是数组")

    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for i, item in enumerate(changes):
        if not isinstance(item, dict):
            raise MigrationError(f"changes[{i}] 不是对象")
        symbol = item.get("symbol")
        day_s = item.get("date")
        cls = item.get("class")
        if not isinstance(symbol, str) or not symbol:
            raise MigrationError(f"changes[{i}].symbol 非法")
        try:
            day = date.fromisoformat(str(day_s))
        except ValueError as exc:
            raise MigrationError(f"changes[{i}].date 非法: {day_s!r}") from exc
        if cls not in ("A", "B", "C"):
            raise MigrationError(f"changes[{i}].class 非法: {cls!r}")
        try:
            p_after = float(item["p_after"])
            n_rows = int(item["n_rows"])
            n_changed = int(item["n_changed"])
        except (KeyError, TypeError, ValueError) as exc:
            raise MigrationError(f"changes[{i}] 缺少数值字段: {exc}") from exc
        if not (p_after > 0.0) or p_after != p_after or p_after == float("inf"):
            raise MigrationError(f"changes[{i}].p_after 非法: {p_after}")
        if n_rows < 0 or n_changed < 0 or n_changed > n_rows:
            raise MigrationError(f"changes[{i}] 行数非法: n_rows={n_rows} n_changed={n_changed}")
        key = (symbol, day.isoformat())
        if key in seen:
            raise MigrationError(f"plan 出现重复 (symbol, date): {key}")
        seen.add(key)

        norm = {
            "symbol": symbol,
            "date": day.isoformat(),
            "class": cls,
            "p_after": p_after,
            "n_rows": n_rows,
            "n_changed": n_changed,
            "boundary_idx": item.get("boundary_idx"),
            "auction_times": list(item.get("auction_times") or []),
        }
        if cls == "A":
            if n_changed != n_rows:
                raise MigrationError(f"{symbol} {day}: A 类 n_changed 必须等于 n_rows")
        elif cls == "B":
            try:
                norm["boundary_idx"] = int(item["boundary_idx"])
            except (KeyError, TypeError, ValueError) as exc:
                raise MigrationError(f"{symbol} {day}: B 类缺少 boundary_idx") from exc
            if norm["boundary_idx"] < 0:
                raise MigrationError(f"{symbol} {day}: boundary_idx 不能为负")
        else:
            times = norm["auction_times"]
            if not times or any(t not in ("09:30", "13:00") for t in times):
                raise MigrationError(f"{symbol} {day}: C 类 auction_times 非法: {times}")
        out.append(norm)

    out.sort(key=lambda x: (x["date"], x["symbol"]))
    return {"meta": raw.get("meta") or {}, "changes": out, "residual": raw.get("residual") or []}


def _plan_hash(table: str, changes: list[dict]) -> str:
    """按「表 + 规范化 changes」算指纹；meta.generated_at 变化不影响幂等判断。"""
    payload = json.dumps({"table": table, "changes": changes}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ======================================================================
# 停写检查
# ======================================================================

def _held_locks(data_dir: Path) -> list[str]:
    """`data/.locks/*.lock` 中被其他进程持有的 flock（非阻塞探测）。"""
    locks_dir = data_dir / ".locks"
    if not locks_dir.is_dir():
        return []
    try:
        import fcntl
    except ImportError:  # 非 POSIX：退化为只看进程
        return []
    held: list[str] = []
    for path in sorted(locks_dir.glob("*.lock")):
        if path.name == MIGRATION_LOCK_NAME:
            # 迁移器自己的独占锁，不是「服务在写」的证据。
            continue
        try:
            with open(path, "a+") as handle:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    held.append(path.name)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            continue
    return held


def _service_processes(data_dir: Path) -> list[str]:
    """同一数据根下的 `uvicorn app.main:app` 进程（服务在跑就不能 swap）。"""
    try:
        import psutil
    except ImportError:
        return []
    root = data_dir.resolve().parent
    found: list[str] = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = proc.info.get("cmdline") or []
            cmd = " ".join(cmdline)
            if "app.main:app" not in cmd or "uvicorn" not in cmd:
                continue
            cwd = Path(proc.cwd()).resolve()
        except (psutil.Error, OSError, ValueError):
            continue
        # 只认「工作目录与本仓库同级」的进程，避免误伤其他项目的 uvicorn。
        if cwd == root / "backend" or cwd.parent == root:
            found.append(f"pid={proc.pid} cwd={cwd}")
    return found


def _check_writers(data_dir: Path) -> tuple[list[str], list[str]]:
    return _held_locks(data_dir), _service_processes(data_dir)


def _acquire_migration_lock(data_dir: Path) -> tuple[int, Path]:
    """迁移器独占锁（`--apply` 专用）。返回 (fd, lock_path)，拿不到抛 MigrationError。

    只锁 `data/.locks/minute_basis_v5.migrate.lock` 这一个文件，不锁服务自己的
    `*.lock`；flock 随 fd 关闭由内核释放，因此不 unlink 锁文件（否则会与
    「已打开同一 inode 的进程」形成两个互不相干的锁）。
    """
    try:
        import fcntl
    except ImportError as exc:  # 非 POSIX：无法互斥，宁可拒绝
        raise MigrationError(f"当前平台不支持 flock，拒绝在无互斥保护下 --apply: {exc}") from exc
    locks_dir = data_dir / ".locks"
    locks_dir.mkdir(parents=True, exist_ok=True)
    lock_path = locks_dir / MIGRATION_LOCK_NAME
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise MigrationError(f"另一个迁移进程正在运行（{lock_path}），拒绝并发执行") from None
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()} {datetime.now().isoformat()}\n".encode())
    except OSError:
        os.close(fd)
        raise
    return fd, lock_path


# ======================================================================
# 因子交叉校验（plan §5.4）
# ======================================================================

def _factor_cross_check(changes: list[dict], data_dir: Path) -> list[str]:
    """用 adj_factor 独立复算 P_after，核对 plan 的 p_after。

    因子表不存在（测试/空库）时跳过；存在但某个 symbol·日算不出或偏差 > 0.5%
    一律返回问题，由调用方中止 —— 这能直接拦住「方向写反 / 漏事件 / 重复事件」。
    """
    factor_dir = data_dir / "adj_factor"
    if not factor_dir.is_dir() or not any(factor_dir.glob("*.parquet")):
        # 静默跳过会让「方向写反 / 漏事件」这道独立防线消失，必须可见。
        # 默认只警告不阻断，避免空库/测试环境不可用。
        print("警告: adj_factor 表缺失，因子交叉校验已跳过（防线降级）", file=sys.stderr)
        return []
    from app.services import minute_adjust

    frame = pl.DataFrame(
        {
            "symbol": [c["symbol"] for c in changes],
            "datetime": [
                datetime.combine(date.fromisoformat(c["date"]), datetime.min.time())
                for c in changes
            ],
        },
        schema={"symbol": pl.String, "datetime": pl.Datetime("us")},
    )
    try:
        ratios = minute_adjust.compute_ratio_pairs(frame, data_dir, "stock")
    except Exception as exc:  # noqa: BLE001
        return [f"因子表读取失败，无法交叉校验: {exc}"]

    got = {
        (r["symbol"], r["_d"].isoformat()): (1.0 / r["_ratio"] if r["_ratio"] else float("inf"))
        for r in ratios.iter_rows(named=True)
    }
    problems: list[str] = []
    for c in changes:
        p_check = got.get((c["symbol"], c["date"]))
        if p_check is None or p_check <= 0 or p_check != p_check:
            problems.append(f"{c['symbol']} {c['date']}: 因子表算不出 P_after")
            continue
        if abs(p_check / c["p_after"] - 1.0) > FACTOR_CROSS_TOL:
            problems.append(
                f"{c['symbol']} {c['date']}: plan p_after={c['p_after']:.6f} "
                f"因子表复算={p_check:.6f}（偏差 > {FACTOR_CROSS_TOL:.1%}）"
            )
    return problems


# ======================================================================
# 分区修复
# ======================================================================

def _daily_ohlc(data_dir: Path, day: date) -> pl.DataFrame:
    try:
        df = read_table(
            "kline_daily", day, day, phase="canonical",
            columns=["symbol", "open", "high", "low", "close"], data_dir=data_dir,
        )
    except Exception as exc:
        raise MigrationError(f"读日K失败 {day}: {exc}") from exc
    if df.is_empty():
        raise MigrationError(f"日K缺失 {day}，无法核对 plan")
    return (
        df.select(
            pl.col("symbol"),
            pl.col("open").cast(pl.Float64).alias("_do"),
            pl.col("high").cast(pl.Float64).alias("_dh"),
            pl.col("low").cast(pl.Float64).alias("_dl"),
            pl.col("close").cast(pl.Float64).alias("_dc"),
        )
        .unique(subset=["symbol"], keep="last")
    )


def _read_partition(part_dir: Path) -> tuple[pl.DataFrame, list[Path]]:
    """按 plan §6.4 合并分区内**全部** part*.parquet：concat → unique(keep="last") → sort。

    `keep="last"` 的「last」必须指**文件顺序上的 last**，不能指排序后的 last：
    `partition_parquets` 按文件名升序返回，`part-stream-*.parquet` 排在
    `part.parquet` 之前（'-' < '.'），所以合并回 `part.parquet` 的那一份才是后写、
    应当胜出的。若先去重前 `sort(PK)`，sort 不是稳定排序，胜出者就变成取决于
    排序实现的任意一行 —— 同一分区里会随机保留旧口径或新口径。
    因此这里只在 `unique(maintain_order=True)` **之后**排序，供下游按行内序号定位边界。
    """
    files = partition_parquets(part_dir)
    if not files:
        raise MigrationError(f"分区无数据文件: {part_dir}")
    frames = [pl.read_parquet(f) for f in files]
    df = pl.concat(frames, how="diagonal_relaxed")
    missing = [c for c in ("symbol", "datetime", *PRICE_COLS, "volume", "amount") if c not in df.columns]
    if missing:
        raise MigrationError(f"分区缺列 {missing}: {part_dir}")
    df = df.unique(subset=PK, keep="last", maintain_order=True)
    return df.sort(PK), files


def _label_rows(
    frame: pl.DataFrame, items: list[dict], daily: pl.DataFrame
) -> pl.DataFrame:
    """给候选 symbol 的每行打 R/A/U/N 标签（plan §3.3），并算行内序号与 HH:MM。"""
    work = frame.with_columns(
        pl.col("datetime").cast(pl.Datetime("us")).dt.strftime("%H:%M").alias("_tod")
    ).with_columns(pl.int_range(pl.len()).over("symbol").alias("_idx"))

    meta = pl.DataFrame(
        {
            "symbol": [it["symbol"] for it in items],
            "_p": [it["p_after"] for it in items],
        },
        schema={"symbol": pl.String, "_p": pl.Float64},
    )
    syms = meta["symbol"].to_list()
    cand = (
        work.filter(pl.col("symbol").is_in(syms))
        .join(meta, on="symbol", how="left")
        .join(daily, on="symbol", how="left")
    )
    if cand.filter(
        pl.col("_p").is_null() | pl.col("_dc").is_null()
        | (pl.col("_dc") <= 0) | (pl.col("_dh") <= 0) | (pl.col("_dl") <= 0)
    ).height:
        bad = (
            cand.filter(pl.col("_p").is_null() | pl.col("_dc").is_null())
            .select("symbol").unique().to_series().to_list()
        )
        raise MigrationError(f"候选 symbol 缺日K或因子: {bad}")

    eps = pl.max_horizontal(pl.col("_dc") * EPS_REL, pl.lit(EPS_ABS))
    raw_ok = (pl.col("close") >= pl.col("_dl") - eps) & (pl.col("close") <= pl.col("_dh") + eps)
    adj_ok = (
        (pl.col("close") * pl.col("_p") >= pl.col("_dl") - eps)
        & (pl.col("close") * pl.col("_p") <= pl.col("_dh") + eps)
    )
    labels = cand.with_columns(
        pl.when(raw_ok & ~adj_ok).then(pl.lit("R"))
        .when(adj_ok & ~raw_ok).then(pl.lit("A"))
        .when(raw_ok & adj_ok).then(pl.lit("U"))
        .otherwise(pl.lit("N"))
        .alias("_label")
    ).select(*PK, "_label")

    return work.join(labels, on=PK, how="left")


def _build_mask(item: dict, rows: pl.DataFrame) -> tuple[pl.Expr, list[tuple[str, str]]]:
    """按类构造「要乘 p」的行掩码；同时核对 plan 的 n_rows / n_changed。

    返回 (掩码表达式, B 类后缀里不碰的 (HH:MM, 标签) 列表)。
    """
    symbol = item["symbol"]
    cls = item["class"]
    residual: list[tuple[str, str]] = []

    if rows.height != item["n_rows"]:
        raise MigrationError(
            f"{symbol} {item['date']}: 盘上 {rows.height} 根，plan 记录 {item['n_rows']} 根"
            "（plan 生成后数据被改过，拒绝按旧计划迁移）"
        )

    if cls == "A":
        # plan §4.1：A 类整段乘的前提是「逐根反证没有确定的原始价根」。这里按盘上
        # 数据重算一遍标签；只要出现 R，说明 plan 与当前数据不一致，整次中止。
        labels = rows["_label"].to_list()
        if any(lab is None for lab in labels):
            raise MigrationError(f"{symbol} {item['date']}: 存在无法定性的行（标签为空）")
        n_r = labels.count("R")
        if n_r:
            raise MigrationError(
                f"{symbol} {item['date']}: A 类出现 {n_r} 根确定为原始价(R)的行，"
                "整段乘会把原始价改坏，拒绝迁移"
            )
        return pl.col("symbol") == symbol, residual

    labels = rows["_label"].to_list()
    if any(lab is None for lab in labels):
        raise MigrationError(f"{symbol} {item['date']}: 存在无法定性的行（标签为空）")

    if cls == "B":
        boundary = int(item["boundary_idx"])
        if boundary >= rows.height:
            raise MigrationError(f"{symbol} {item['date']}: boundary_idx 越界")
        if labels[boundary] != "A":
            raise MigrationError(
                f"{symbol} {item['date']}: boundary_idx={boundary} 处标签为 {labels[boundary]}，不是 A"
            )
        if "R" in labels[boundary:]:
            raise MigrationError(f"{symbol} {item['date']}: 后缀含确定为原始价(R)的行，拒绝整段乘")
        n_a = labels[boundary:].count("A")
        if n_a != item["n_changed"]:
            raise MigrationError(
                f"{symbol} {item['date']}: 后缀 A 根数 {n_a} != plan n_changed {item['n_changed']}"
            )
        times = rows["_tod"].to_list()
        residual = [(times[i], labels[i]) for i in range(boundary, rows.height) if labels[i] in ("U", "N")]
        mask = (
            (pl.col("symbol") == symbol)
            & (pl.col("_idx") >= boundary)
            & (pl.col("_label") == "A")
        )
        return mask, residual

    # C：只认 09:30 / 13:00
    times_wanted = item["auction_times"]
    sub = rows.filter(pl.col("_tod").is_in(times_wanted))
    if sub.height != item["n_changed"]:
        raise MigrationError(
            f"{symbol} {item['date']}: 竞价根 {sub.height} 根 != plan n_changed {item['n_changed']}"
        )
    bad = sub.filter(pl.col("_label") != "A")
    if bad.height:
        raise MigrationError(
            f"{symbol} {item['date']}: 竞价根标签非 A: "
            f"{bad.select('_tod', '_label').to_dicts()}"
        )
    return (pl.col("symbol") == symbol) & pl.col("_tod").is_in(times_wanted), residual


def _assert_untouched(
    orig: pl.DataFrame, new: pl.DataFrame, hit: list[str], frame_cols: list[str]
) -> None:
    """未命中 symbol 的每一列逐行等于原值（plan §6.2 第 3 步断言 1）。"""
    o = orig.filter(~pl.col("symbol").is_in(hit)).sort(PK)
    n = new.filter(~pl.col("symbol").is_in(hit)).sort(PK)
    if o.height != n.height or not o.select(frame_cols).equals(n.select(frame_cols)):
        raise MigrationError("未命中 symbol 的行发生变化，拒绝写盘")


def _assert_volume_amount(orig: pl.DataFrame, new: pl.DataFrame) -> None:
    cols = [*PK, "volume", "amount"]
    if not orig.select(cols).sort(PK).equals(new.select(cols).sort(PK)):
        raise MigrationError("volume/amount 发生变化，拒绝写盘（本次迁移只改 OHLC）")


def _assert_changed_values(orig: pl.DataFrame, new: pl.DataFrame) -> int:
    """逐行数值断言：new == old × _mult（容差 1e-9），且 mult==1 的行逐位不变。"""
    if new.height != orig.height:
        raise MigrationError(f"行数变化: {orig.height} → {new.height}")
    if new.height != new.select(PK).n_unique():
        raise MigrationError("修复后出现重复主键 (symbol, datetime)")

    joined = new.join(
        orig.select([*PK, *[pl.col(c).alias(f"_old_{c}") for c in PRICE_COLS]]),
        on=PK,
        how="left",
    )
    unchanged = joined.filter(pl.col("_mult") == 1.0)
    for c in PRICE_COLS:
        bad = unchanged.filter(pl.col(c) != pl.col(f"_old_{c}"))
        if bad.height:
            raise MigrationError(f"mult==1 的行 {c} 被改动（{bad.height} 行）")

    changed = joined.filter(pl.col("_mult") != 1.0)
    for c in PRICE_COLS:
        expected = pl.col(f"_old_{c}") * pl.col("_mult")
        tol = pl.max_horizontal(pl.lit(1.0), expected.abs()) * VALUE_TOL
        null_mismatch = changed.filter(
            pl.col(c).is_null() != pl.col(f"_old_{c}").is_null()
        )
        if null_mismatch.height:
            raise MigrationError(f"changed 行 {c} 的空值模式发生变化")
        bad = changed.filter(
            pl.col(c).is_not_null() & ((pl.col(c) - expected).abs() > tol)
        )
        if bad.height:
            raise MigrationError(
                f"changed 行 {c} 不满足 new == old × p_after（{bad.height} 行）"
            )
    return changed.height


def process_partition(
    part_dir: Path, items: list[dict], daily: pl.DataFrame, *, write: bool
) -> dict:
    """修复一个分区。write=False 时只做校验与统计（dry-run 用）。"""
    orig, files = _read_partition(part_dir)
    work = _label_rows(orig, items, daily)

    masks: list[tuple[pl.Expr, float]] = []
    residuals: list[dict] = []
    expected_changed = 0
    for item in items:
        rows = work.filter(pl.col("symbol") == item["symbol"]).sort("datetime")
        mask, residual = _build_mask(item, rows)
        masks.append((mask, item["p_after"]))
        expected_changed += item["n_changed"]
        for tod, label in residual:
            residuals.append(
                {"symbol": item["symbol"], "date": item["date"], "time": tod, "label": label}
            )

    mult = pl.lit(1.0)
    for mask, p_after in masks:
        mult = pl.when(mask).then(pl.lit(p_after)).otherwise(mult)
    new = work.with_columns(mult.alias("_mult"))
    new = new.with_columns([(pl.col(c) * pl.col("_mult")).alias(c) for c in PRICE_COLS])

    hit = [it["symbol"] for it in items]
    frame_cols = [c for c in new.columns if c not in ("_idx", "_label", "_tod", "_mult")]
    _assert_untouched(orig, new, hit, frame_cols)
    _assert_volume_amount(orig, new)
    n_changed = _assert_changed_values(orig, new)
    if n_changed != expected_changed:
        raise MigrationError(
            f"{part_dir.name}: 实际改动 {n_changed} 行 != plan 预期 {expected_changed} 行"
        )

    out = new.drop(["_idx", "_label", "_tod", "_mult"]).sort(PK)
    if write:
        part = part_dir / "part.parquet"
        _atomic_write_parquet(out, part)
        for f in files:
            if f.name != part.name:
                f.unlink(missing_ok=True)
        _fsync_dir(part_dir)

    return {
        "date": part_dir.name.split("=", 1)[1],
        "rows": out.height,
        "changed": n_changed,
        "files_in": len(files),
        "residual": residuals,
    }


# ======================================================================
# 克隆 / swap / 回滚
# ======================================================================

def _is_apfs(path: Path) -> bool:
    try:
        return getattr(os.statvfs(path), "f_fstypename", "") == "apfs"
    except OSError:
        return False


def _check_disk_space(src: Path, data_dir: Path) -> None:
    """克隆前检查可用空间 >= 源表大小（rsync 回退路径最坏情况是全量复制）。

    APFS clonefile 下增量≈0，这个检查确实偏保守；但 swap 期间新旧目录必然并存，
    而回退到 rsync 时是否全量复制取决于目标文件系统/权限，宁可保守也不要中途 ENOSPC。
    因此按 100% 源表大小要求，不做 0.1 倍放宽。
    """
    need = sum(f.stat().st_size for f in src.rglob("*") if f.is_file())
    st = os.statvfs(data_dir)
    avail = st.f_bavail * st.f_frsize
    if avail < need:
        raise MigrationError(
            f"磁盘空间不足：需要 {need / 1e9:.1f}GB，可用 {avail / 1e9:.1f}GB"
        )


def _clone_table(src: Path, dst: Path) -> str:
    """APFS 用 clonefile（几乎不占空间），否则 rsync 硬链接。"""
    if _is_apfs(src):
        proc = subprocess.run(
            ["cp", "-c", "-R", str(src), str(dst)], capture_output=True, text=True
        )
        if proc.returncode == 0:
            return "cp -c (APFS clonefile)"
    dst.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["rsync", "-a", f"--link-dest={src.resolve()}", f"{src}/", f"{dst}/"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise MigrationError(f"克隆失败: rsync rc={proc.returncode}: {proc.stderr.strip()}")
    return "rsync --link-dest"


def _write_marker(table_dir: Path, payload: dict) -> None:
    _atomic_write_text(
        table_dir / MARKER_NAME, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    )


def _rollback(data_dir: Path, table: str, journal: Journal) -> list[str]:
    """按 journal 回滚到旧表（plan §6.3）。幂等，可重复调用。"""
    data = journal.data
    table_dir = data_dir / table
    staging = data_dir / data["staging"] if data.get("staging") else None
    old = data_dir / data["old"] if data.get("old") else None
    failed = data_dir / data["failed"] if data.get("failed") else None

    journal.set_state("rolling_back")
    actions: list[str] = []

    if old is not None and old.is_dir():
        if table_dir.is_dir():
            target = failed
            if target is not None and target.exists():
                target = data_dir / f"{table}{FAILED_INFIX}{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:4]}"
            if target is not None:
                os.rename(table_dir, target)
                actions.append(f"rename {table_dir.name} -> {target.name}")
        os.rename(old, table_dir)
        actions.append(f"rename {old.name} -> {table_dir.name}")

    if staging is not None and staging.is_dir():
        shutil.rmtree(staging)
        actions.append(f"rmtree {staging.name}")

    marker = table_dir / MARKER_NAME
    if marker.exists() and _marker_belongs_to(marker, data.get("plan_sha256")):
        # swap 后标记是随目录一起被改名的，正常路径下这里已经不存在；能走到这里
        # 说明 journal 与盘上标记不同步，按 plan §6.3 显式删除。
        marker.unlink()
        actions.append(f"unlink {marker.relative_to(data_dir)}")

    journal.set_state("rolled_back", rollback_actions=actions)
    return actions


def _marker_belongs_to(marker: Path, plan_sha: str | None) -> bool:
    """只删本次迁移写的标记；旧迁移路径（内容为空）不碰。"""
    if not plan_sha:
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("plan_sha256") == plan_sha


def _verify_swapped(data_dir: Path, table: str, expected_rows: dict[str, int]) -> None:
    """swap 后复核：标记存在、候选分区只有单个 part.parquet、行数与 staging 一致。"""
    table_dir = data_dir / table
    if not (table_dir / MARKER_NAME).is_file():
        raise MigrationError("swap 后 .raw_basis 标记缺失")
    for day, rows in expected_rows.items():
        part_dir = table_dir / f"date={day}"
        files = partition_parquets(part_dir)
        if len(files) != 1 or files[0].name != "part.parquet":
            raise MigrationError(f"{day}: swap 后分区文件不是单个 part.parquet: {[f.name for f in files]}")
        actual = pl.read_parquet(files[0]).height
        if actual != rows:
            raise MigrationError(f"{day}: swap 后行数 {actual} != staging {rows}")


# ======================================================================
# 主流程
# ======================================================================

def _group_by_day(changes: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for item in changes:
        out.setdefault(item["date"], []).append(item)
    return dict(sorted(out.items()))


def _already_done(
    data_dir: Path, table: str, plan_sha: str, journal: Journal | None
) -> str | None:
    """返回 None / "same_plan" / "different_plan" / "marker_without_journal"。

    journal 处于非终态（半迁移）时一律返回 None：调用方会先回滚，再判断能否继续。
    """
    table_dir = data_dir / table
    marker = (table_dir / MARKER_NAME).is_file()
    if journal is not None and journal.data.get("state") not in TERMINAL_STATES:
        return None
    if journal is not None and journal.data.get("state") == "committed":
        if journal.data.get("plan_sha256") != plan_sha or journal.data.get("table") != table:
            return "different_plan"
        if not marker:
            raise MigrationError("journal 已 committed 但 .raw_basis 缺失，状态不一致，拒绝继续")
        return "same_plan"
    if marker:
        return "marker_without_journal"
    return None


def _print_summary(changes: list[dict], by_day: dict[str, list[dict]], data_dir: Path,
                   stats: list[dict]) -> None:
    per_class = {"A": [0, 0], "B": [0, 0], "C": [0, 0]}
    for c in changes:
        per_class[c["class"]][0] += 1
        per_class[c["class"]][1] += c["n_changed"]
    print(f"数据目录 : {data_dir}")
    print(f"候选分区 : {len(by_day)}")
    print("可修项   : " + "  ".join(
        f"{k}={v[0]} 项/{v[1]} 根" for k, v in per_class.items()
    ))
    print(f"合计     : {len(changes)} 项 / {sum(c['n_changed'] for c in changes)} 根")
    print(f"分区行数 : {sum(s['rows'] for s in stats)} 行（修复后行数应与原表相等）")
    for s in stats:
        print(
            f"  {s['date']}  rows={s['rows']} changed={s['changed']} "
            f"files_in={s['files_in']}"
        )
    residual = [r for s in stats for r in s["residual"]]
    if residual:
        # B 类后缀里的 U（两种解释都成立）/ N（都不成立）按 plan §4.2 不碰，
        # 如实列出交给 residual 文档核对，不静默吞掉。
        print(f"B 类后缀未修改的 U/N 根: {len(residual)} 根")
        for r in residual:
            print(f"  residual {r['symbol']} {r['date']} {r['time']} label={r['label']}")


def _process_all(by_day: dict[str, list[dict]], root: Path, data_dir: Path,
                 *, write: bool) -> list[dict]:
    """逐候选分区修复。root 是待改的表根（dry-run 传现网表，apply 传 staging）。"""
    stats: list[dict] = []
    for day, items in by_day.items():
        daily = _daily_ohlc(data_dir, date.fromisoformat(day))
        stats.append(process_partition(root / f"date={day}", items, daily, write=write))
    return stats


def run(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir).resolve()
    table = args.table
    if table not in ALLOWED_TABLES:
        print(
            f"拒绝: 本迁移只处理 {sorted(ALLOWED_TABLES)}；"
            f"{table!r} 不在范围（ETF 独立因子表，live 层属盘中增量，均另案）",
            file=sys.stderr,
        )
        return 2
    table_dir = data_dir / table
    if not table_dir.is_dir():
        print(f"拒绝: 表目录不存在: {table_dir}", file=sys.stderr)
        return 2

    plan = _load_plan(Path(args.plan))
    changes = plan["changes"]
    if not changes:
        print("plan.changes 为空，无事可做")
        return 0
    meta_table = (plan["meta"] or {}).get("table")
    if meta_table and meta_table != table:
        print(f"拒绝: plan.meta.table={meta_table!r} 与 --table={table!r} 不一致", file=sys.stderr)
        return 2

    plan_sha = _plan_hash(table, changes)
    by_day = _group_by_day(changes)

    # ---- 幂等 / journal 状态 ----
    try:
        journal = Journal.load(data_dir)
    except MigrationError as exc:
        print(f"拒绝: {exc}", file=sys.stderr)
        return 2

    try:
        done = _already_done(data_dir, table, plan_sha, journal)
    except MigrationError as exc:
        print(f"拒绝: {exc}", file=sys.stderr)
        return 3
    if done == "same_plan":
        print(f"已迁移过（journal committed，plan 指纹 {plan_sha[:12]}），跳过。")
        return 0
    if done == "different_plan":
        print("拒绝: 已提交过另一份 plan，不能在同一数据目录重复迁移。", file=sys.stderr)
        return 3
    if done == "marker_without_journal":
        print(
            "拒绝: 已存在 .raw_basis 标记但无本脚本的 committed journal。\n"
            "      表可能已由旧迁移路径改过基准；继续执行会二次投影。",
            file=sys.stderr,
        )
        return 3

    stale = journal is not None and journal.data.get("state") not in TERMINAL_STATES
    if stale and not args.apply:
        print(
            f"警告: 检测到未完成 journal（state={journal.data['state']}）；"
            "--apply 会先回滚上一次迁移再退出。"
        )

    if not args.apply:
        return _run_readonly(args, data_dir, table_dir, changes, by_day)

    # ---- apply：先取独占锁，再碰任何写操作（含停写检查 / journal / clone） ----
    try:
        lock_fd, _lock_path = _acquire_migration_lock(data_dir)
    except MigrationError as exc:
        print(f"拒绝: {exc}", file=sys.stderr)
        return 3
    except OSError as exc:
        print(f"拒绝: 无法创建迁移锁: {exc}", file=sys.stderr)
        return 3
    try:
        return _run_apply(
            args, data_dir, table, table_dir, changes, by_day, plan_sha, stale, journal
        )
    finally:
        os.close(lock_fd)


def _precheck(
    data_dir: Path,
    table_dir: Path,
    changes: list[dict],
    by_day: dict[str, list[dict]],
    *,
    apply: bool,
) -> int | None:
    """停写 / 因子交叉 / 候选分区存在性。返回 None 表示通过，否则是退出码。

    dry-run 命中写入者只警告（可并发只读），apply 命中直接拒绝。
    """
    locks, procs = _check_writers(data_dir)
    if locks or procs:
        detail = []
        if locks:
            detail.append(f"被持有的锁: {locks}")
        if procs:
            detail.append(f"运行中的服务进程: {procs}")
        message = "检测到写入者: " + "; ".join(detail)
        if apply:
            print(
                f"拒绝: {message}\n"
                "      先停服务: launchctl bootout gui/$(id -u)/com.tickflow.tsp",
                file=sys.stderr,
            )
            return 3
        print(f"警告（dry-run 继续）: {message}")

    problems = _factor_cross_check(changes, data_dir)
    if problems:
        print("拒绝: plan 的 p_after 与因子表复算不一致：", file=sys.stderr)
        for p in problems[:20]:
            print(f"  - {p}", file=sys.stderr)
        if len(problems) > 20:
            print(f"  ... 共 {len(problems)} 项", file=sys.stderr)
        return 2

    missing_days = [d for d in by_day if not partition_parquets(table_dir / f"date={d}")]
    if missing_days:
        print(f"拒绝: 候选分区缺失或为空: {missing_days[:10]}", file=sys.stderr)
        return 2
    return None


def _run_readonly(
    args: argparse.Namespace,
    data_dir: Path,
    table_dir: Path,
    changes: list[dict],
    by_day: dict[str, list[dict]],
) -> int:
    """dry-run：完整跑一遍分区修复校验，但不加锁、不落盘。"""
    rc = _precheck(data_dir, table_dir, changes, by_day, apply=False)
    if rc is not None:
        return rc

    try:
        stats = _process_all(by_day, table_dir, data_dir, write=False)
    except MigrationError as exc:
        print(f"拒绝: {exc}", file=sys.stderr)
        return 2
    _print_summary(changes, by_day, data_dir, stats)
    print("dry-run：未创建 staging / journal / 标记，未修改任何文件。")
    return 0


def _run_apply(
    args: argparse.Namespace,
    data_dir: Path,
    table: str,
    table_dir: Path,
    changes: list[dict],
    by_day: dict[str, list[dict]],
    plan_sha: str,
    stale: bool,
    journal: Journal | None,
) -> int:
    """apply 主体（调用方已持有迁移独占锁）。"""

    rc = _precheck(data_dir, table_dir, changes, by_day, apply=True)
    if rc is not None:
        return rc

    # ---- apply ----
    if stale:
        assert journal is not None  # stale 定义即 journal 非空且非终态
        try:
            journal.enable_writes()
            actions = _rollback(data_dir, table, journal)
        except (OSError, MigrationError) as exc:
            print(f"回滚上一次迁移失败: {exc}", file=sys.stderr)
            return 1
        print("已回滚上一次未完成迁移：" + "; ".join(actions or ["无操作"]))
        print("请重新执行 --apply。")
        return 3

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    staging = data_dir / f"{table}{STAGING_INFIX}{stamp}"
    old = data_dir / f"{table}{OLD_INFIX}{stamp}"
    failed = data_dir / f"{table}{FAILED_INFIX}{stamp}"
    for path in (staging, old):
        if path.exists():
            print(f"拒绝: 目标路径已存在: {path}", file=sys.stderr)
            return 3

    journal = Journal.create(
        data_dir,
        {
            "table": table,
            "plan_path": str(Path(args.plan).resolve()),
            "plan_sha256": plan_sha,
            "n_changes": len(changes),
            "staging": staging.name,
            "old": old.name,
            "failed": failed.name,
            "marker_created": False,
        },
    )
    expected_rows: dict[str, int] = {}

    def _simulate(stage: str) -> None:
        if args.simulate_fail_after == stage:
            raise MigrationError(f"--simulate-fail-after {stage}: 注入故障")

    try:
        # 克隆前空间预检：swap 期间新旧目录并存，rsync 回退路径可能全量复制。
        _check_disk_space(table_dir, data_dir)
        mode = _clone_table(table_dir, staging)
        print(f"克隆完成: {staging.name}（{mode}）")

        stats = _process_all(by_day, staging, data_dir, write=True)
        expected_rows = {s["date"]: s["rows"] for s in stats}
        for s in stats:
            print(
                f"  {s['date']}: rows={s['rows']} changed={s['changed']} "
                f"files_in={s['files_in']} → part.parquet"
            )
        _print_summary(changes, by_day, data_dir, stats)
        journal.set_state("staging_built", partitions=len(expected_rows))
        _simulate("staging_built")

        journal.set_state("swapping")
        _simulate("swapping")
        # swap 前复查停写：clone + 改价可能耗时数分钟，期间服务可能被重新拉起。
        # 命中则抛 MigrationError，走正常回滚（staging 被 rmtree，现网未动）。
        swap_locks, swap_procs = _check_writers(data_dir)
        if swap_locks or swap_procs:
            raise MigrationError(
                "swap 前复查发现写入者（clone 期间服务被重新拉起？）: "
                + "; ".join(
                    filter(None, [
                        f"被持有的锁: {swap_locks}" if swap_locks else "",
                        f"运行中的服务进程: {swap_procs}" if swap_procs else "",
                    ])
                )
            )
        os.rename(table_dir, old)
        os.rename(staging, table_dir)
        journal.set_state("swapped")

        _write_marker(
            table_dir,
            {
                "basis": "raw",
                "migrator": "migrate_minute_basis_v5",
                "created_at": _now(),
                "plan_sha256": plan_sha,
                "n_changes": len(changes),
            },
        )
        journal.set_state("swapped", marker_created=True)
        _simulate("swapped")

        _verify_swapped(data_dir, table, expected_rows)
        journal.set_state("verified")
        _simulate("verified")

        journal.set_state("committed")
    except BaseException as exc:  # noqa: BLE001 — 含 KeyboardInterrupt，都要回滚
        message = f"{type(exc).__name__}: {exc}"
        print(f"迁移失败，开始回滚: {message}", file=sys.stderr)
        try:
            journal.set_state("failed", error=message)
            actions = _rollback(data_dir, table, journal)
            print("回滚完成：" + "; ".join(actions or ["无操作"]), file=sys.stderr)
        except BaseException as rb_exc:  # noqa: BLE001
            print(
                f"回滚也失败，需要人工介入: {rb_exc}\n"
                f"  旧表: {old}\n  journal: {journal.path}",
                file=sys.stderr,
            )
        return 1

    print(
        "迁移完成。\n"
        f"  journal : {journal.path} (committed)\n"
        f"  标记    : {table_dir / MARKER_NAME}\n"
        f"  旧表    : {old}（至少保留 7 天，验收通过后再删）\n"
        "  下一步  : parity_rows.py snapshot/diff 双向对拍 + classify_minute_basis_v5.py --assert-clean"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="分时口径迁移 v5：整表 copy-on-write + 目录级 swap（默认 dry-run）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "不带 --apply 时只做只读预检：完整跑一遍分区修复校验，但不创建\n"
            "staging / journal / 标记，也不修改任何文件。"
        ),
    )
    ap.add_argument("--data-dir", default="data", help="数据根目录（默认 data）")
    ap.add_argument("--table", default=TABLE, help=f"目标表（只允许 {TABLE}）")
    ap.add_argument("--plan", required=True, help="plan.json（T1 检测器输出）")
    ap.add_argument("--apply", action="store_true", help="真正执行迁移（默认 dry-run）")
    ap.add_argument(
        "--simulate-fail-after",
        choices=["staging_built", "swapping", "swapped", "verified"],
        default=None,
        help="仅供自测：到达该阶段后注入故障，验证回滚",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except MigrationError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
