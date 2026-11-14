#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""裸 6 位代码 ↔ TSP symbol 的唯一入口。

为什么要有这个模块
------------------
成交/持仓（`data/user_trades/part.parquet`）、外部回报、自选导入拿到的都是
**裸 6 位代码**（`600519`），而 `kline_daily` / `kline_etf_daily` / `instruments*`
里存的是 **带交易所后缀的 symbol**（`600519.SH`）。这条转换规则过去只散落在
skill 与 docs 里、由每个调用方各自重写一遍，于是出现过分叉（每处分叉都是真实事故）：

    lgdb_backfill_lof_etf.bare_code_to_symbol   北交所最前 + 569→SH   ✅ 与维表一致（2026-11-14 随 LGDB 工具删除）
    lgdb_minute_backfill.bare_to_symbol         同上 + 9→SH            ✅（9 段只剩沪 B 900xxx；已删除）
    s10_momentum._symbol_of                     569→SH 在北交所之前    ⚠️ 顺序反了，只是运气好
    dragon_tiger._normalize_ticker              920xxx 返回 None       ❌ 北交所券源被静默丢弃
    ext_data.normalize_symbol 维表查不到时回退   6→SH 其余→SZ           ❌ ETF 全进股票分支

2026-10-29 的 `kline_etf_daily` 污染（308 只北交所 `920xxx` 被写成 `.SH`）就是
「后缀判定顺序写反」这一个分叉造成的，损失是 4 个分区的全市场帧。

判据
----
**维表优先，规则兜底。** 裸码先在 `instruments`（股票）与 `instruments_etf`
（ETF/LOF）两张维表里查 `code → symbol`：实测两张表 code 唯一且互不重叠
（5890 + 2269 只），所以维表命中即确定，不存在歧义。维表缺失（新上市、维表未同步）
才回退纯规则，规则口径与历史上那批回补脚本（2026-11-13/14 已删除）逐字一致 ——
**北交所判断必须排最前**。

不要在本模块之外再写 `.SH/.SZ/.BJ` 的拼接；也不要拿 `resolve_asset_type`
代替本模块：它吃的是**带后缀**的 symbol，裸码一律落到 "stock" 分支。
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Literal

import polars as pl

AssetType = Literal["stock", "etf", "index"]

# `unittest.mock.MagicMock` 会实现 `__fspath__`、`__str__`，既能骗过
# `isinstance(d, os.PathLike)` 又会把 `.` 替换成 `/`。
_MOCK_MODULES = frozenset({"unittest", "mock"})

# (维表目录, 资产类型) —— 顺序即查表顺序；实测两张表 code 无交集，顺序不影响结果
_DIM_TABLES: tuple[tuple[str, AssetType], ...] = (
    ("instruments", "stock"),
    ("instruments_etf", "etf"),
)

# 北交所码段。**必须最先判**：920xxx 首位是 "9"，而 "9" 也在沪市码段里，
# 先判沪市就会把北交所写成 .SH（2026-10-29 事故）。
_BJ_PREFIXES = ("920", "43", "83", "87", "88")
_SH_FIRST = "569"
_SH_PREFIXES = ("6", "5", "9")


def _clean(code: str | None) -> str:
    return str(code).strip().upper() if code is not None else ""


def bare_code(code: str | None) -> str:
    """`600519.SH` / `sh600519` / `600519` → `600519`。已经是裸码则原样。"""
    c = _clean(code)
    if "." in c:
        return c.split(".", 1)[0]
    if len(c) > 6 and c[:2] in ("SH", "SZ", "BJ"):
        return c[2:]
    return c


def symbol_from_bare(code: str | None) -> str | None:
    """纯规则：裸 6 位代码 → symbol（不查维表）。无法判定返回 None。

    判据与已删除的历史回补脚本（`lgdb_backfill_lof_etf.bare_code_to_symbol` 等）
    逐字一致：**北交所必须最先判**。新的 AxData 回补路径不再拼后缀（源端直接给
    `ts_code`），本函数只服务裸码入口（成交/持仓/自选导入）。
    """
    c = bare_code(code)
    if len(c) != 6 or not c.isdigit():
        return None
    if c.startswith(_BJ_PREFIXES):
        return f"{c}.BJ"
    if c[0] in _SH_FIRST:
        return f"{c}.SH"
    return f"{c}.SZ"


def exchange_of(symbol: str | None) -> str | None:
    """`600519.SH` → `SH`；裸码返回 None。"""
    c = _clean(symbol)
    if "." not in c:
        return None
    ex = c.rsplit(".", 1)[1]
    return ex if ex in ("SH", "SZ", "BJ") else None


def _read_dim(path: Path) -> list[tuple[str, str]]:
    if not path.exists():
        return []
    try:
        df = pl.read_parquet(path, columns=["code", "symbol"])
    except Exception:  # noqa: BLE001 —— 维表读不动就退回规则，不阻断调用方
        return []
    pairs = (
        df.select(
            pl.col("code").cast(pl.Utf8).str.strip_chars(),
            pl.col("symbol").cast(pl.Utf8).str.strip_chars(),
        )
        .filter(pl.col("code").is_not_null() & pl.col("symbol").is_not_null())
        .unique(subset="code", keep="first")
    )
    return list(zip(pairs["code"].to_list(), pairs["symbol"].to_list()))


@lru_cache(maxsize=8)
def _index_for(data_dir: str) -> tuple[dict[str, str], dict[str, AssetType]]:
    by_code: dict[str, str] = {}
    asset: dict[str, AssetType] = {}
    root = Path(data_dir)
    for sub, atype in _DIM_TABLES:
        for code, sym in _read_dim(root / sub / f"{sub}.parquet"):
            if code in by_code:
                continue
            by_code[code] = sym
            asset[sym] = atype
    return by_code, asset


def clear_cache() -> None:
    """维表刷新后调用（维表每日同步，长时间运行的进程需主动失效）。"""
    _index_for.cache_clear()


class SymbolCodec:
    """维表优先、规则兜底的裸码解析器。

    在 `app.state` 上挂一个实例即可跨请求复用；直接构造也可以（内部按 data_dir 缓存）。
    """

    def __init__(self, data_dir: str | Path):
        self._data_dir = str(Path(data_dir))

    @property
    def _index(self) -> tuple[dict[str, str], dict[str, AssetType]]:
        return _index_for(self._data_dir)

    def resolve(self, code: str | None) -> str | None:
        """裸码 → symbol。维表命中即用；否则按规则兜底；都判不了返回 None。

        已经是带后缀的 symbol 原样返回（调用方混传时不用先自己判一遍）。
        """
        c = _clean(code)
        if not c:
            return None
        if exchange_of(c):
            return c
        hit = self._index[0].get(c)
        if hit:
            return hit
        return symbol_from_bare(c)

    def require(self, code: str | None) -> str:
        """同 `resolve`，但无法判定时抛 `ValueError` —— 用于「绝不能猜」的写入路径。"""
        sym = self.resolve(code)
        if sym is None:
            raise ValueError(f"无法把 {code!r} 解析成 symbol（既不在维表，也不匹配码段规则）")
        return sym

    def asset_type(self, symbol_or_code: str | None) -> AssetType | None:
        """symbol 或裸码 → 资产类型。与 `resolve_asset_type` 的区别是**接受裸码**。

        只认维表：查不到返回 None（调用方据此给「未收录」而不是瞎猜 stock）。
        """
        c = _clean(symbol_or_code)
        if not c:
            return None
        sym = self.resolve(c)
        if sym is None:
            return None
        return self._index[1].get(sym)

    def in_dim(self, code: str | None) -> bool:
        """裸码是否在任一维表里（用于「按裸码补数前」的快速白名单校验）。"""
        return (_clean(code)) in self._index[0]

    def resolve_many(self, codes: Iterable[str | None]) -> dict[str, str]:
        """批量解析；无法判定的据 **不猜** —— 不出现在返回值里。"""
        out: dict[str, str] = {}
        for c in codes:
            sym = self.resolve(c)
            if sym is not None:
                out[bare_code(c)] = sym
        return out


def data_dir_from_repo(repo: object | None) -> Path | None:
    """从 DataRepository / DataStore 上取 data_dir；取不到返回 None。

    只接受 str / os.PathLike。测试里常把 repo 换成 `MagicMock()`，它的
    `store.data_dir` 是另一个 MagicMock —— `Path()` 会把它字符串化成
    `mock.app.state.repo.store.data_dir` 并当成相对路径，于是在 CWD 下真的建目录
    （曾长出 `backend/MagicMock/mock.app.state.repo.store.data_dir/` 垃圾树）。
    """
    if repo is None:
        return None
    for d in (getattr(getattr(repo, "store", None), "data_dir", None), getattr(repo, "data_dir", None)):
        if not isinstance(d, (str, os.PathLike)) or not str(d):
            continue
        if type(d).__module__.split(".")[0] in _MOCK_MODULES:
            continue  # MagicMock 自称 PathLike，字符串化后是一条假相对路径
        return Path(d)
    return None


def codec_for(repo: object | None) -> SymbolCodec | None:
    d = data_dir_from_repo(repo)
    return SymbolCodec(d) if d is not None else None


def external_vendor_code(code: str | None) -> str | None:
    """裸码 → gtimg / 通达信 的「市场前缀 + 裸码」（`sh600519` / `sz159915` / `bj920178`）。

    与 `lgdb-tsp-bridge` 的 `_bare_to_gtimg` 同判据（北交所 920× 必须排在「5,6→sh」前：
    920 首位是 9，不会误命中 sh；但 43/83/87/88 若先判数字段就会错）。
    这是**取行情接口**用的格式，不是存储 symbol —— 不要拿它去查 parquet。
    """
    c = bare_code(code)
    if len(c) != 6 or not c.isdigit():
        return None
    if c.startswith(_BJ_PREFIXES):
        return f"bj{c}"
    if c.startswith("900") or c[0] in _SH_FIRST:
        return f"sh{c}"
    return f"sz{c}"


def build_code_lookup(data_dir: str | Path) -> dict[str, str]:
    """code → symbol（股票 + ETF/LOF 两张维表合并）。维表不可读时返回空 dict。"""
    try:
        return dict(_index_for(str(Path(data_dir)))[0])
    except Exception:  # noqa: BLE001
        return {}
