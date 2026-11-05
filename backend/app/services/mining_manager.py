"""Threaded orchestration for persistent mining jobs."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.backtest.worker import make_worker_task, run_worker_task
from app.services.heavy_job_limiter import (
    HeavyJobCancelledError,
    shared_heavy_job_limiter,
)
from app.services.mining_jobs import (
    ACTIVE_RUN_STATUSES,
    SUCCESS_RUN_STATUSES,
    TERMINAL_RUN_STATUSES,
    MiningRunStore,
    MiningRunValidationError,
    compute_run_signature,
)

WorkerRunner = Callable[
    [dict[str, Any], Callable[[dict[str, Any]], None], threading.Event],
    dict[str, Any],
]
TaskFactory = Callable[[str, Path, dict[str, Any]], dict[str, Any]]

_SUCCESS_STATUSES = {"succeeded", "succeeded_with_budget_exhausted"}
_SHUTDOWN_JOIN_SECONDS = 1.0

# 自动挖掘的 L1 预筛选: (request, store, emit, cancel_event) -> 更新后的 request。
# screening 在 run 线程内执行 (可被取消), 结果写回 manifest.request 供结果页展示。
AutoScreeningRunner = Callable[
    [dict[str, Any], MiningRunStore, Callable[[dict[str, Any]], None], threading.Event],
    dict[str, Any],
]


class AutoScreeningNoFactorsError(RuntimeError):
    """没有达标因子: run 以 failed 结束, 自身文案即用户可见原因。"""


def _is_auto_screening_pending(request: Any) -> bool:
    if not isinstance(request, dict) or not request.get("auto"):
        return False
    return not isinstance(request.get("auto_screening"), dict)


class MiningJobManager:
    """Coordinate mining persistence, capacity, cancellation, and worker threads."""

    def __init__(
        self,
        data_dir: Path | str,
        worker_runner: WorkerRunner = run_worker_task,
        task_factory: TaskFactory = make_worker_task,
        *,
        kind: str = "mining",
        store: MiningRunStore | None = None,
        auto_screening_runner: AutoScreeningRunner | None = None,
    ) -> None:
        self._data_dir = Path(data_dir).resolve()
        self._kind = kind
        self._store = store if store is not None else MiningRunStore(self._data_dir)
        self._worker_runner = worker_runner
        self._task_factory = task_factory
        self._auto_screening_runner = auto_screening_runner
        self._lock = threading.RLock()
        self._threads: dict[str, threading.Thread] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._shutdown = False

    @property
    def store(self) -> MiningRunStore:
        return self._store

    def start(
        self,
        request: dict[str, Any],
        data_fingerprint: Any,
        force: bool = False,
        source: str = "manual",
        run_id: str | None = None,
    ) -> dict[str, Any]:
        """创建并启动 run。request 带 ``auto`` 且没有 ``auto_screening`` 时, 视为自动挖掘
        的筛选待做: 建 run 立即返回, L1 筛选在工作线程里执行并回调进度。"""
        signature = compute_run_signature(request, data_fingerprint)
        with self._lock:
            if self._shutdown:
                raise RuntimeError("mining job manager is shut down")
            if not force:
                active = self._store.find_by_signature(
                    signature,
                    statuses=ACTIVE_RUN_STATUSES,
                )
                if active is not None:
                    return active
                succeeded = self._store.find_by_signature(
                    signature,
                    statuses=SUCCESS_RUN_STATUSES,
                )
                if succeeded is not None:
                    return succeeded

            try:
                manifest = self._store.create(
                    request,
                    data_fingerprint,
                    run_id=run_id,
                )
            except MiningRunValidationError:
                if run_id is None:
                    raise
                existing = self._store.get(run_id)
                if existing is None:
                    raise
                return existing
            run_id = manifest["run_id"]
            self._store.append_event(
                run_id,
                "queued",
                {"status": "queued", "source": source},
            )
            self._start_thread_locked(run_id, source)
            return manifest

    def cancel(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            manifest = self._store.get(run_id)
            if manifest is None:
                raise KeyError(run_id)
            if manifest["status"] in TERMINAL_RUN_STATUSES:
                return manifest

            cancel_event = self._cancel_events.get(run_id)
            if cancel_event is None:
                cancelled = self._store.transition_status(run_id, "cancelled")
                self._store.append_event(run_id, "cancelled", {"status": "cancelled"})
                return cancelled

            cancel_event.set()
            if manifest["status"] != "cancelling":
                manifest = self._store.transition_status(run_id, "cancelling")
                self._store.append_event(run_id, "cancelling", {"status": "cancelling"})
            return manifest

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
            run_ids = list(self._threads)
        for run_id in run_ids:
            self.cancel(run_id)

        deadline = time.monotonic() + _SHUTDOWN_JOIN_SECONDS
        current = threading.current_thread()
        for run_id in run_ids:
            with self._lock:
                thread = self._threads.get(run_id)
            if thread is None or thread is current:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)

    def recover_interrupted(self) -> int:
        return self._store.recover_interrupted()

    def _start_thread_locked(self, run_id: str, source: str) -> None:
        if run_id in self._threads:
            return
        cancel_event = threading.Event()
        thread = threading.Thread(
            target=self._run_job,
            args=(run_id, source, cancel_event),
            name=f"{self._kind}-{run_id}",
            daemon=True,
        )
        self._cancel_events[run_id] = cancel_event
        self._threads[run_id] = thread
        thread.start()

    def _run_job(
        self,
        run_id: str,
        source: str,
        cancel_event: threading.Event,
    ) -> None:
        try:
            # 守护复验与挖掘共用 "mining" heavy 槽: 两者都是全市场级内存任务,
            # 串行化避免双份大矩阵并发 (设计见 docs/auto-strategy-lab-plan.md §3.4)。
            with shared_heavy_job_limiter.slot("mining", cancel_event=cancel_event):
                if not self._mark_running(run_id, cancel_event):
                    return
                manifest = self._store.get(run_id)
                if manifest is None:
                    raise KeyError(run_id)
                request_doc = manifest["request"]
                if _is_auto_screening_pending(request_doc):
                    request_doc = self._run_auto_screening(run_id, request_doc, cancel_event)
                    if request_doc is None:
                        return
                payload = {
                    "run_id": run_id,
                    "request": request_doc,
                    "data_fingerprint": manifest["data_fingerprint"],
                    "source": source,
                }
                task = self._task_factory(self._kind, self._data_dir, payload)
                result = self._worker_runner(
                    task,
                    lambda progress: self._record_progress(run_id, progress, cancel_event),
                    cancel_event,
                )
                if not isinstance(result, dict):
                    raise TypeError("mining worker result must be a compact dict")
                self._finish_success(run_id, result, cancel_event)
        except HeavyJobCancelledError:
            self._finish_cancelled(run_id)
        except Exception as exc:
            if cancel_event.is_set():
                self._finish_cancelled(run_id)
            else:
                self._finish_failed(run_id, exc)
        finally:
            with self._lock:
                self._threads.pop(run_id, None)
                self._cancel_events.pop(run_id, None)

    def _run_auto_screening(
        self,
        run_id: str,
        request: dict[str, Any],
        cancel_event: threading.Event,
    ) -> dict[str, Any] | None:
        """在工作线程内跑 L1 筛选, 结果写回 run 的 request (供结果页展示)。

        返回更新后的 request; 取消时返回 None (终态已置 cancelled)。
        筛选失败 / 无达标因子抛异常, 由 _run_job 统一落 failed + error。
        """
        def emit(progress: dict[str, Any]) -> None:
            self._record_progress(run_id, progress, cancel_event)

        runner = self._auto_screening_runner
        if runner is None:
            raise RuntimeError("auto mining screening runner is not configured")
        try:
            updated = runner(request, self._store, emit, cancel_event)
        except HeavyJobCancelledError:
            return None
        if not isinstance(updated, dict):
            raise TypeError("auto screening runner must return the updated request")
        with self._lock:
            if cancel_event.is_set():
                return None
            self._store.update_request(run_id, updated)
        return updated

    def _mark_running(self, run_id: str, cancel_event: threading.Event) -> bool:
        with self._lock:
            if cancel_event.is_set():
                self._finish_cancelled_locked(run_id)
                return False
            self._store.transition_status(run_id, "running")
            self._store.append_event(run_id, "running", {"status": "running"})
            return True

    def _record_progress(
        self,
        run_id: str,
        progress: dict[str, Any],
        cancel_event: threading.Event,
    ) -> None:
        if not isinstance(progress, dict):
            raise TypeError("mining progress must be a compact dict")
        # 逐因子进度常只给 done/total (如全量筛选 47/94), 百分比在这里补,
        # 轮询路径 (run.progress) 也能直接显示进度。
        normalized = dict(progress)
        total = normalized.get("total")
        if (
            normalized.get("percent") is None
            and isinstance(total, int | float)
            and not isinstance(total, bool)
            and total > 0
        ):
            normalized["percent"] = min(100, round(float(normalized.get("done") or 0) / float(total) * 100))
        with self._lock:
            if cancel_event.is_set():
                return
            self._store.append_event(run_id, "progress", normalized)
            self._store.write_summary(run_id, {"progress": normalized})

    def _finish_success(
        self,
        run_id: str,
        result: dict[str, Any],
        cancel_event: threading.Event,
    ) -> None:
        status = result.get("status", "succeeded")
        if status not in _SUCCESS_STATUSES:
            raise ValueError(f"unsupported mining worker status: {status!r}")
        with self._lock:
            if cancel_event.is_set():
                self._finish_cancelled_locked(run_id)
                return
            self._store.write_summary(run_id, result)
            self._store.transition_status(run_id, status)
            self._store.append_event(run_id, status, {"status": status})

    def _finish_cancelled(self, run_id: str) -> None:
        with self._lock:
            self._finish_cancelled_locked(run_id)

    def _finish_cancelled_locked(self, run_id: str) -> None:
        manifest = self._store.get(run_id)
        if manifest is None or manifest["status"] in TERMINAL_RUN_STATUSES:
            return
        self._store.transition_status(run_id, "cancelled")
        self._store.append_event(run_id, "cancelled", {"status": "cancelled"})

    def _finish_failed(self, run_id: str, exc: Exception) -> None:
        message = str(exc)[:2000]
        with self._lock:
            manifest = self._store.get(run_id)
            if manifest is None or manifest["status"] in TERMINAL_RUN_STATUSES:
                return
            self._store.transition_status(run_id, "failed", error=message)
            self._store.append_event(
                run_id,
                "error",
                {"status": "failed", "message": message},
            )
