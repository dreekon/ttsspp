"""读模型路由（D14/D15）。

边界
----
- **行情**（日K、分钟K、复权因子）可以切到 NAS 发布的水位快照读模型；
- **旁路表**（净值、板块、情绪、龙虎榜、两融、资金流）仍走各自数据源直连，
  不假装物理单源。

切换是显式三态，默认 `off`，不允许“悄悄切”：
- `off`：完全沿用现有 URL；
- `shadow`：仍返回现有 URL，但允许对账任务比较两边水位；
- `on`：命中 `MARKET_DATASETS` 且配置了 `TSP_READ_MODEL_URL` 时替换 URL。

回滚：把 `TSP_READ_MODEL_MODE` 改回 `off`（或删掉 `TSP_READ_MODEL_URL`）并重启；
进程内不缓存模式，重启即生效。快照本身另有 `snapshot/current.json` 的
`--rollback` 路径。
"""
from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

MODES = ("off", "shadow", "on")

# 只允许行情类数据集进入读模型。新增数据集必须先在这里登记，
# 否则默认按旁路处理（fail-closed）。
MARKET_DATASETS = frozenset({"daily", "minute", "full_minute", "adj_factor", "realtime"})

# 明确不允许走读模型的旁路表；保留清单是为了让边界可被测试和 API 展示。
BYPASS_DATASETS = frozenset(
    {"fund_nav", "sector", "sentiment", "lhb", "margin", "moneyflow", "depth5", "financial"}
)


def mode() -> str:
    value = (os.environ.get("TSP_READ_MODEL_MODE") or "off").strip().lower()
    return value if value in MODES else "off"


def read_model_url() -> str | None:
    value = (os.environ.get("TSP_READ_MODEL_URL") or "").strip()
    return value.rstrip("/") or None


def snapshot_dir() -> Path:
    raw = os.environ.get("TSP_READ_MODEL_SNAPSHOT_DIR")
    if raw:
        return Path(raw)
    return Path("/vol1/1000/appdata/stockdb/snapshot")


def route_for(dataset: str) -> str:
    """数据集应走哪条读路径：read_model / direct（源直连）。"""
    if dataset in BYPASS_DATASETS:
        return "direct"
    if dataset not in MARKET_DATASETS:
        return "direct"
    if mode() != "on" or not read_model_url():
        return "direct"
    return "read_model"


def route_url(dataset: str, original_url: str) -> str:
    """按边界与模式替换数据集 URL；不满足条件时原样返回。"""
    if route_for(dataset) != "read_model":
        return original_url
    target = read_model_url()
    return target or original_url


def apply_to_config(config):
    """给 CustomSourceConfig 的 datasets 套用路由（frozen dataclass 用 replace）。"""
    gate_ok, _reason = snapshot_gate()
    datasets = {}
    changed = False
    for name, dataset in config.datasets.items():
        if name in MARKET_DATASETS and not gate_ok:
            # require_snapshot 开启且快照不新鲜：行情数据集直接不可用（fail-closed），
            # 旁路表继续走各自源直连，避免“整源一起消失”。
            changed = True
            continue
        url = route_url(name, dataset.url)
        if url != dataset.url:
            dataset = replace(dataset, url=url)
            changed = True
        datasets[name] = dataset
    return replace(config, datasets=datasets) if changed else config


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 状态接口不能因坏文件 500
        return {}


def snapshot_status(base: Path | None = None, *, now: datetime | None = None) -> dict:
    """读 NAS 发布的 current/stale，返回可判读的新鲜度状态。"""
    base = base or snapshot_dir()
    current = _read_json(base / "current.json")
    stale = _read_json(base / "stale.json")
    if not current:
        return {
            "state": "missing",
            "snapshot_id": None,
            "published_at": None,
            "age_hours": None,
            "stale": bool(stale),
            "error": stale.get("reason") or "current.json 不存在",
        }
    published_at = current.get("generated_at")
    age_hours = None
    if published_at:
        try:
            ts = datetime.fromisoformat(published_at)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            ref = now or datetime.now(timezone.utc)
            age_hours = round((ref - ts).total_seconds() / 3600, 2)
        except ValueError:
            pass
    is_stale = bool(stale)
    if is_stale:
        state = "stale"
    elif age_hours is not None and age_hours > 36:
        state = "late"
    else:
        state = "fresh"
    return {
        "state": state,
        "snapshot_id": current.get("snapshot_id"),
        "source_manifest_sha256": current.get("source_manifest_sha256"),
        "published_at": published_at,
        "age_hours": age_hours,
        "stale": is_stale,
        "error": stale.get("reason") if is_stale else None,
    }


def require_snapshot() -> bool:
    return (os.environ.get("TSP_READ_MODEL_REQUIRE_SNAPSHOT") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def snapshot_gate(base: Path | None = None) -> tuple[bool, str | None]:
    """行情读模型准入：require_snapshot 开启时，快照必须 fresh。

    旁路表（净值/板块/情绪/龙虎榜/两融）不受此门禁影响。
    """
    if not require_snapshot():
        return True, None
    status = snapshot_status(base)
    if status["state"] == "fresh":
        return True, None
    return False, f"snapshot {status['state']}: {status.get('error') or 'not fresh'}"


def status(base: Path | None = None) -> dict:
    """供 `/api/data/read-model` 使用的完整视图。"""
    base = base or snapshot_dir()
    return {
        "mode": mode(),
        "read_model_url": read_model_url(),
        "snapshot_dir": str(base),
        "market_datasets": sorted(MARKET_DATASETS),
        "bypass_datasets": sorted(BYPASS_DATASETS),
        "routes": {
            name: route_for(name)
            for name in sorted(MARKET_DATASETS | BYPASS_DATASETS)
        },
        "snapshot": snapshot_status(base),
        "require_snapshot": require_snapshot(),
        "snapshot_gate": snapshot_gate(base)[0],
        "last_comparison": _read_json(base / "compare" / "latest.json"),
    }
