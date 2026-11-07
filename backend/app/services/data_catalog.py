"""逻辑数据集目录 —— 业务代码只认数据集，不直接认物理表名。

本模块不复制任何 schema：列定义、owner、PIT 语义全部来自
`app.services.schema_registry`。这里只回答三件事：

1. 某个逻辑数据集对应哪些物理表（canonical / live）；
2. 默认读哪一层，canonical 与 live 的优先级是什么；
3. 物理表是否允许被某个 writer 写入（单写者约束）。

读取优先级：canonical 一旦有该日分区即视为已发布，live 对同一日失效；
live 只在 canonical 尚未覆盖该日时参与读取。研究/回测必须显式用 canonical。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.schema_registry import (
    TABLES,
    TableSchema,
    canonical_for,
    get_schema,
    is_canonical,
    owner_of,
)

PHASES = ("auto", "canonical", "live")

# phase_policy:
#   merge_live_gap —— auto 读 canonical，并用 live 补齐 canonical 尚未发布的日期
#   canonical_only —— 只有 canonical，不存在 live 层
#   snapshot       —— 版本化快照（ext），读最新 as_of，不回退旧版本
#   memory         —— 实时行情只在内存，不落 canonical
@dataclass(frozen=True)
class DatasetSpec:
    key: str
    canonical: str | None
    live: str | None
    owner: str | None
    phase_policy: str
    description: str

    @property
    def tables(self) -> tuple[str, ...]:
        return tuple(t for t in (self.canonical, self.live) if t)

    def tables_for(self, phase: str = "auto") -> tuple[str, ...]:
        phase = normalize_phase(phase)
        if phase == "canonical":
            return (self.canonical,) if self.canonical else ()
        if phase == "live":
            return (self.live,) if self.live else ()
        return self.tables


def normalize_phase(phase: str | None) -> str:
    value = (phase or "auto").strip().lower()
    if value not in PHASES:
        raise ValueError(f"未知数据阶段: {phase!r}，可选 {', '.join(PHASES)}")
    return value


_SPECS: tuple[DatasetSpec, ...] = (
    DatasetSpec("stock.daily", "kline_daily", "kline_daily_live", "daily_pipeline",
                "merge_live_gap", "股票原始日K"),
    DatasetSpec("stock.daily_ext", "kline_daily_ext", None, "lgdb_ext_backfill",
                "canonical_only", "股票估值/换手/ST/前收等扩展字段"),
    DatasetSpec("stock.daily_enriched", "kline_daily_enriched", "kline_daily_enriched_live",
                "daily_pipeline", "merge_live_gap", "股票指标/连板/回测输入"),
    DatasetSpec("etf.daily", "kline_etf_daily", "kline_etf_daily_live", "etf_daily_pipeline",
                "merge_live_gap", "ETF/LOF 原始日K"),
    DatasetSpec("etf.daily_ext", "kline_etf_daily_ext", None, "lgdb_ext_backfill",
                "canonical_only", "ETF/LOF 估值/换手/ST/前收等扩展字段"),
    DatasetSpec("etf.daily_enriched", "kline_etf_enriched", "kline_etf_enriched_live",
                "etf_daily_pipeline", "merge_live_gap", "ETF 指标"),
    DatasetSpec("stock.minute", "kline_minute", "kline_minute_live", "minute_pipeline",
                "merge_live_gap", "股票分钟K"),
    DatasetSpec("etf.minute", "kline_etf_minute", "kline_etf_minute_live", "minute_pipeline",
                "merge_live_gap", "ETF/LOF 分钟K"),
    DatasetSpec("index.daily", "kline_index_daily", "kline_index_daily_live", "index_pipeline",
                "merge_live_gap", "指数日K"),
    DatasetSpec("index.daily_enriched", "kline_index_enriched", "kline_index_enriched_live",
                "index_pipeline", "merge_live_gap", "指数指标"),
    DatasetSpec("adj_factor", "adj_factor", None, "adj_factor_sync",
                "canonical_only", "股票复权因子"),
    DatasetSpec("adj_factor_etf", "adj_factor_etf", None, "etf_adj_factor_derive",
                "canonical_only", "ETF 复权因子（历史缺口保留 known-gap）"),
    DatasetSpec("fund.nav", "fund_nav", None, "nav_collector",
                "canonical_only", "观察池基金净值"),
)

_BY_KEY: dict[str, DatasetSpec] = {spec.key: spec for spec in _SPECS}
_BY_TABLE: dict[str, DatasetSpec] = {
    table: spec for spec in _SPECS for table in spec.tables
}


def list_datasets() -> tuple[DatasetSpec, ...]:
    return _SPECS


def get_dataset(key: str) -> DatasetSpec:
    try:
        return _BY_KEY[key]
    except KeyError as exc:
        raise KeyError(f"未登记的数据集: {key!r}") from exc


def dataset_for_table(table: str) -> DatasetSpec | None:
    """物理表 → 数据集；未登记的表返回 None（不抛错，供兼容读路径使用）。"""
    return _BY_TABLE.get(table)


def canonical_table_for(key: str) -> str | None:
    return get_dataset(key).canonical


def live_table_for(key: str) -> str | None:
    return get_dataset(key).live


def read_tables(key: str, phase: str = "auto") -> tuple[str, ...]:
    """返回读取顺序（canonical 在前、live 在后，后者只补前者缺失的日期）。"""
    return get_dataset(key).tables_for(phase)


def writer_allowed(table: str, writer: str) -> bool:
    """canonical 表只允许登记的 owner 写；live 表不设单写者限制。"""
    schema = TABLES.get(table)
    if schema is None:
        return False
    if schema.layer != "canonical":
        return True
    if not schema.owner:
        return True
    return schema.owner == writer


def validate_catalog() -> list[str]:
    """启动/测试用一致性校验；返回问题列表，空表示通过。"""
    problems: list[str] = []
    seen_tables: dict[str, str] = {}
    for spec in _SPECS:
        if spec.canonical:
            if spec.canonical not in TABLES:
                problems.append(f"{spec.key}: canonical 表未登记 {spec.canonical}")
            for table in (spec.canonical, spec.live):
                if not table:
                    continue
                other = seen_tables.get(table)
                if other and other != spec.key:
                    problems.append(f"{table} 同时属于 {other} 和 {spec.key}")
                seen_tables[table] = spec.key
        if spec.live:
            if spec.live not in TABLES:
                problems.append(f"{spec.key}: live 表未登记 {spec.live}")
            elif canonical_for(spec.live) != spec.canonical:
                problems.append(f"{spec.live}: canonical_table 不是 {spec.canonical}")
            elif owner_of(spec.live) != owner_of(spec.canonical) and spec.phase_policy != "merge_live_gap":
                problems.append(f"{spec.live}: live/canonical owner 不一致")
        if spec.owner and spec.canonical and owner_of(spec.canonical) != spec.owner:
            problems.append(
                f"{spec.key}: catalog owner={spec.owner} 与 registry owner={owner_of(spec.canonical)} 不一致"
            )
    for name, schema in TABLES.items():
        if schema.layer == "live" and name not in _BY_TABLE:
            problems.append(f"{name}: live 表未进入 DataCatalog")
    return problems


def describe() -> list[dict]:
    """供 `/api/data/status` 或调试使用的只读快照。"""
    return [
        {
            "key": spec.key,
            "canonical": spec.canonical,
            "live": spec.live,
            "owner": spec.owner,
            "phase_policy": spec.phase_policy,
            "description": spec.description,
            "point_in_time": (
                TABLES[spec.canonical].point_in_time if spec.canonical in TABLES else None
            ),
        }
        for spec in _SPECS
    ]


def schema_for(key: str, phase: str = "canonical") -> TableSchema | None:
    tables = read_tables(key, phase)
    if not tables:
        return None
    return get_schema(tables[0])


__all__ = [
    "PHASES",
    "DatasetSpec",
    "canonical_table_for",
    "dataset_for_table",
    "describe",
    "get_dataset",
    "is_canonical",
    "list_datasets",
    "live_table_for",
    "normalize_phase",
    "read_tables",
    "schema_for",
    "validate_catalog",
    "writer_allowed",
]
