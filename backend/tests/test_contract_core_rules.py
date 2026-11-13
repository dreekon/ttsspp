"""`app/core_rules/` 与上游副本的契约测试。

## 这个文件在守护什么

`core_rules` 是列清单、单位口径、除权参考价、涨跌停规则的**唯一权威**。
但「唯一」在物理上做不到：同一份口径在上游文件里还有若干副本
（`app/price_limits.py`、`app/data_providers/minute_normalizer.py`、
`app/services/kline_sync.py`、`app/data_providers/normalizer.py`）。
删掉那些副本要改上游文件，会在升级时产生冲突（§6 硬约束：不动上游）。

所以本阶段的目标状态是「**一个权威 + 若干被测试钉住的副本**」。
本文件就是那把钉子：副本与权威一旦漂移，这里先红，而不是等到落盘宽度
不一致、`source` 恒为 null、或者涨跌停价差一分钱的时候才发现。

## 为什么不用「删副本」而用「钉副本」

副本的漂移是**静默**的 —— 两份列清单差一列，落盘照写、读侧照读，多出来那列
恒为 null 也不报错（2026-11-09 全分区 `source` 为空就是这么来的）。测试是
唯一能在合并前发现它的机制，而且它不占升级面。
"""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from app.core_rules import price_limits as core_pl
from app.core_rules import ref_price as core_rp
from app.core_rules import schema as core_schema
from app.core_rules import units as core_units


# ================================================================
# 1. 列清单：权威 → 上游副本
# ================================================================
def test_contract_daily_cols():
    """日K 落盘清单在四处一致（权威 + 3 个上游副本）。"""
    from app.data_providers import normalizer
    from app.services import kline_sync

    assert tuple(normalizer.DAILY_COLS) == core_schema.DAILY_COLS
    # kline_sync 的 CANONICAL_DAILY_COLS 是 provider 边界口径（不含 quote_ts）
    assert tuple(kline_sync.CANONICAL_DAILY_COLS) == core_schema.DAILY_PROVIDER_COLS
    assert core_schema.DAILY_COLS[: len(core_schema.DAILY_PROVIDER_COLS)] == (
        core_schema.DAILY_PROVIDER_COLS
    )


def test_contract_minute_cols():
    """分钟K 清单必须含 `source`，且上游三处副本逐字一致。

    这是 2026-11-09 事故的回归钉：任何一处少列 `source`，归一函数的
    `df.select(keep)` 都会把它裁掉，下游再补 null，全分区 `source` 为空。
    """
    from app.data_providers import minute_normalizer
    from app.services import kline_sync

    assert "source" in core_schema.MINUTE_COLS
    assert core_schema.MINUTE_COLS[-1] == "source"
    assert tuple(minute_normalizer.CANONICAL_MINUTE_COLS) == core_schema.MINUTE_COLS
    assert tuple(kline_sync._MINUTE_CANONICAL_COLUMNS) == core_schema.MINUTE_COLS
    # provider 边界只是去掉 source，列序不变
    assert core_schema.MINUTE_PROVIDER_COLS == tuple(
        c for c in core_schema.MINUTE_COLS if c != "source"
    )


def test_contract_axdata_out_cols():
    """AxData 插件出参列 = 权威清单（该插件自己知道 source，用含 source 的版本）。"""
    from app.plugins.axdata import mapping

    assert tuple(mapping.DAILY_OUT_COLS) == core_schema.DAILY_PROVIDER_COLS
    assert tuple(mapping.MINUTE_OUT_COLS) == core_schema.MINUTE_COLS
    assert len(mapping.MINUTE_OUT_COLS) == 9


def test_contract_stocksdk_minute_cols():
    """stock-sdk 的出参列同样必须来自权威清单。

    这是第 5 份副本：它此前自己抄了一份 8 列（无 `source`），是 2026-11-09
    全分区 `source` 为空的同类成因。该插件是本地新增模块（`new_modules`），
    改它不增加升级冲突面。
    """
    from app.plugins.stocksdk import provider as stocksdk

    assert tuple(stocksdk._MINUTE_CANONICAL) == core_schema.MINUTE_COLS


def test_contract_custom_provider_minute_cols():
    """自定义 HTTP provider 的手抄列序必须等于权威清单（含顺序）。

    provider 模块里已有导入期断言；这里再钉一次，是为了让漂移在测试阶段
    就带出可读的列名差异，而不是等进程启动时抛 RuntimeError。
    """
    from app.data_providers.custom import provider as custom_provider

    assert custom_provider._MINUTE_COLUMN_ORDER == core_schema.MINUTE_COLS


def test_contract_schema_dtypes():
    """空帧 schema 的列集与 dtype 必须与清单同源（否则空窗口会 dtype 漂移）。"""
    assert tuple(core_schema.daily_schema()) == core_schema.DAILY_COLS
    assert tuple(core_schema.daily_provider_schema()) == core_schema.DAILY_PROVIDER_COLS
    assert tuple(core_schema.minute_schema()) == core_schema.MINUTE_COLS
    assert tuple(core_schema.minute_provider_schema()) == core_schema.MINUTE_PROVIDER_COLS
    # 按 schema 造的空帧能直接 concat 到真实帧上
    empty = pl.DataFrame(schema=core_schema.minute_schema())
    assert empty.height == 0 and empty.columns == list(core_schema.MINUTE_COLS)


def test_contract_adj_factor_and_instrument_cols():
    from app.data_providers import normalizer

    assert tuple(normalizer.ADJ_FACTOR_COLS) == core_schema.ADJ_FACTOR_KEY_COLS
    assert tuple(normalizer.INSTRUMENT_COLS) == core_schema.INSTRUMENT_COLS
    # 事件列是键列的超集，且以键列开头
    assert core_schema.ADJ_FACTOR_EVENT_COLS[: len(core_schema.ADJ_FACTOR_KEY_COLS)] == (
        core_schema.ADJ_FACTOR_KEY_COLS
    )


# ================================================================
# 2. 涨跌停规则：权威 vs 上游 app/price_limits.py
# ================================================================
@pytest.mark.parametrize(
    "symbol",
    [
        "600519.SH",   # 主板
        "000001.SZ",   # 主板
        "300750.SZ",   # 创业板
        "301001.SZ",   # 创业板（301 段）
        "302132.SZ",   # 创业板（302 段，新段位）
        "688981.SH",   # 科创板
        "689009.SH",   # 科创板（689 段）
        "830799.BJ",   # 北交所（8 段）
        "920001.BJ",   # 北交所（920 段）
        "430047.BJ",   # 北交所（4 段）
    ],
)
def test_contract_board_limit_pct_matches_upstream(symbol):
    from app import price_limits as upstream

    assert core_pl.board_limit_pct(symbol) == upstream.board_limit_pct(symbol)


def test_contract_board_limit_uses_bj_suffix():
    """北交所判据必须是 `.BJ` 后缀，不是裸码前缀。

    源端会把 `920xxx` 错标成 `.SH`；靠裸码判断会把北交所股票当主板
    （±30% 记成 ±10%）。两种写法今天等价，但等价是巧合不是契约。
    """
    assert core_pl.is_beijing("920001.BJ")
    assert not core_pl.is_beijing("920001.SH")
    assert core_pl.board_limit_pct("920001.SH") == core_pl.MAIN_BOARD_LIMIT


@pytest.mark.parametrize(
    "trade_date",
    [
        date(2019, 1, 2),    # 创业板注册制前
        date(2020, 8, 21),   # 改革前最后一个交易日
        date(2020, 8, 24),   # 改革首日
        date(2026, 7, 3),    # 主板 ST ±5% 生效前
        date(2026, 7, 6),    # 主板 ST ±10% 生效首日
    ],
)
@pytest.mark.parametrize("is_st", [False, True])
def test_contract_price_limit_pct_matches_upstream(trade_date, is_st):
    from app import price_limits as upstream

    for symbol in ("600519.SH", "300750.SZ", "688981.SH", "830799.BJ"):
        assert core_pl.price_limit_pct(
            symbol, trade_date, is_risk_warning=is_st
        ) == upstream.price_limit_pct(symbol, trade_date, is_risk_warning=is_st)


def test_contract_price_limit_pct_vectorized_matches_scalar():
    """向量化版本必须与标量版逐行一致（含 ST × 日期 × 板块的笛卡尔积）。"""
    from app import price_limits as upstream

    symbols = ["600519.SH", "300750.SZ", "302132.SZ", "688981.SH", "830799.BJ"]
    dates = [date(2020, 8, 21), date(2020, 8, 24), date(2026, 7, 3), date(2026, 7, 6)]
    frame = pl.DataFrame(
        {
            "symbol": [s for s in symbols for _ in dates for _ in (False, True)],
            "trade_date": [d for _ in symbols for d in dates for _ in (False, True)],
            "st": [st for _ in symbols for _ in dates for st in (False, True)],
        }
    )
    got = frame.with_columns(
        core_pl.polars_price_limit_pct(
            pl.col("symbol"), pl.col("trade_date"), pl.col("st")
        ).alias("core"),
        upstream.polars_price_limit_pct(
            pl.col("symbol"), pl.col("trade_date"), pl.col("st")
        ).alias("up"),
    )
    assert got["core"].to_list() == got["up"].to_list()


@pytest.mark.parametrize(
    "symbol,listing_date",
    [
        ("600519.SH", None),
        ("600519.SH", date(2023, 2, 16)),
        ("600519.SH", date(2023, 2, 17)),
        ("300750.SZ", date(2020, 8, 24)),
        ("688981.SH", date(2019, 7, 22)),
        ("830799.BJ", date(2021, 11, 15)),
        ("830799.BJ", date(2021, 11, 14)),
    ],
)
def test_contract_no_limit_window_matches_upstream(symbol, listing_date):
    from app import price_limits as upstream

    assert core_pl.no_limit_window_days(
        symbol, listing_date
    ) == upstream.no_limit_window_days(symbol, listing_date)
    assert core_pl.no_limit_window_margin_days(
        symbol
    ) == upstream.no_limit_window_margin_days(symbol)


def test_contract_limit_price_is_half_up_to_cent():
    """涨跌停价先转整数分再 half-up —— 不能直接 previous*(1±pct)。

    差一分钱就足以让「是否触及涨停」翻转，所以这里逐值钉住。
    """
    # 10.00 × 1.10 = 11.00 整
    assert core_pl.limit_price(10.00, 0.10, up=True) == 11.00
    assert core_pl.limit_price(10.00, 0.10, up=False) == 9.00
    # 3.33 × 1.10 = 3.663 → 3.66（half-up 到分）
    assert core_pl.limit_price(3.33, 0.10, up=True) == 3.66
    # 1.15 × 1.10 = 1.265：先转整数分 115，再 115×110 = 12650 → half-up 得 1.27。
    # 若写成 round(1.15*1.1, 2)，浮点会给出 1.26 —— 差一分，涨停判定翻转。
    assert core_pl.limit_price(1.15, 0.10, up=True) == 1.27
    assert round(1.15 * 1.1, 2) == 1.26  # 记录朴素写法的错值，防止有人「简化」回去
    # 与向量化版本逐值一致
    prices = (10.0, 3.33, 1.15, 7.77, 2.675)
    got = pl.DataFrame({"p": list(prices)}).with_columns(
        core_pl.polars_limit_price(pl.col("p"), pl.lit(0.10), up=True).alias("v")
    )
    assert got["v"].to_list() == [core_pl.limit_price(p, 0.10, up=True) for p in prices]


def test_contract_is_risk_warning_name():
    from app import price_limits as upstream

    for name in ("*ST康得", "ST中安", "st lowercase", "贵州茅台", "", None, "S*ST前锋"):
        assert core_pl.is_risk_warning_name(name) == upstream.is_risk_warning_name(name)


# ================================================================
# 3. 除权参考价
# ================================================================
def test_contract_ref_price_matches_upstream():
    from app import price_limits as upstream

    samples = [
        (113.00, -1.69),   # 688610.SH 2026-10-19：参考价 80.57，与原始昨收差 28pp
        (10.0, 0.0),
        (10.0, -100.0),    # 分母为 0 → None
        (10.0, -150.0),    # 分母为负 → None
        (0.0, 1.0),        # close<=0 → None
        (None, 1.0),
        (10.0, None),
        (float("nan"), 1.0),
    ]
    for close, pct in samples:
        assert core_rp.exchange_ref_close(close, pct) == upstream.exchange_ref_close(close, pct)


def test_contract_ref_close_priority():
    """`add_ref_close` 的四级优先级：已有 → close+pct_chg → pre_close → null。"""
    existing = pl.DataFrame({"ref_close": [1.0], "close": [2.0], "pct_chg": [0.0]})
    assert core_rp.add_ref_close(existing)["ref_close"].to_list() == [1.0]

    derived = pl.DataFrame({"close": [10.0], "pct_chg": [10.0], "pre_close": [8.0]})
    out = core_rp.add_ref_close(derived)
    assert out["ref_close"].to_list() == [10.0 / 1.10]  # 优先 pct_chg 分母，不用 pre_close

    fallback = pl.DataFrame({"pre_close": [0.94]})
    assert core_rp.add_ref_close(fallback)["ref_close"].to_list() == [0.94]

    nothing = pl.DataFrame({"close": [1.0]})
    assert core_rp.add_ref_close(nothing)["ref_close"].to_list() == [None]


def test_contract_etf_ref_close_equals_pre_close():
    """ETF 的 `pre_close` 本身就是交易所参考价，不能被 pct_chg 反推覆盖。

    1 元面值 ETF 的 `pct_chg` 只有 2 位小数，反推出来的 0.1%~0.5% 全是
    价格取整噪声。所以 ETF 路径必须走 `pre_close` 兜底而不是 close/pct_chg。

    **注意 `add_ref_close` 的优先级陷阱**：只要帧里**存在** `pct_chg` 列
    （哪怕整列 null），就会走反推分支并得到 null，`pre_close` 兜底根本不触发。
    ETF 侧要么不 select 该列，要么显式 `ref_close = pre_close` —— 这正是
    `scripts/ops/backfill_ext_ref_close.py` 的 ETF 分支必须单独写的原因。
    """
    etf = pl.DataFrame({"pre_close": [0.94, 1.137], "close": [0.933, 1.14]})
    out = core_rp.add_ref_close(etf)
    assert out["ref_close"].to_list() == [0.94, 1.137]

    # 带 null pct_chg 列时反推分支胜出 → null。这是已知行为，钉住以免被误当回归。
    with_null_pct = etf.with_columns(pl.lit(None, dtype=pl.Float64).alias("pct_chg"))
    assert core_rp.add_ref_close(with_null_pct)["ref_close"].to_list() == [None, None]


def test_contract_ex_rights_ref_price_half_up():
    """除权参考价 half-up 保留 2 位；先舍入再算因子，顺序不可反。"""
    # (10 - 0.5) / 1 = 9.50
    assert core_rp.ex_rights_ref_price(10.0, 0.5, 0.0, 0.0, 0.0) == 9.50
    # (10 - 0.333) / 1 = 9.667 → 9.67
    assert core_rp.ex_rights_ref_price(10.0, 0.333, 0.0, 0.0, 0.0) == 9.67
    # 送股 1:1 → (10 - 0) / 2 = 5.00
    assert core_rp.ex_rights_ref_price(10.0, 0.0, 1.0, 0.0, 0.0) == 5.00
    # 配股 0.3 股 @ 5 元 → (10 + 1.5) / 1.3 = 8.846… → 8.85
    assert core_rp.ex_rights_ref_price(10.0, 0.0, 0.0, 0.3, 5.0) == 8.85
    # 分母 <= 0 → None
    assert core_rp.ex_rights_ref_price(10.0, 0.0, -1.0, 0.0, 0.0) is None


# ================================================================
# 4. 单位
# ================================================================
def test_contract_units_lot_only():
    assert core_units.norm_vol(1234, "lot") == 1234.0
    # 未声明单位 → None（不猜）
    assert core_units.norm_vol(1234, None) is None
    assert core_units.norm_vol(1234, "  ") is None
    # 任何非 lot 声明 → 抛错（含大小写/空白变体：不宽容）
    for bad in ("share", "LOT", "LOT ", "手", "thousand"):
        with pytest.raises(core_units.UnitError):
            core_units.norm_vol(1234, bad)


def test_contract_units_check_vol_unit_is_shared_predicate():
    """`check_vol_unit` 是标量与批量路径共用的唯一判定。

    批量路径（分钟行向量化）先对 `vol_unit` 去重值逐个调用它；两处若各写
    一份，向量化版本就会悄悄放宽标量版本。
    """
    assert core_units.check_vol_unit("lot") is True
    assert core_units.check_vol_unit(None) is False
    assert core_units.check_vol_unit("") is False
    with pytest.raises(core_units.UnitError):
        core_units.check_vol_unit("share")


def test_contract_units_amount_is_identity():
    """`amount` 恒为元。源端文档写 "thousand CNY" 是错的元数据，绝不 ×1000。"""
    assert core_units.norm_amount(1020.0) == 1020.0
    assert core_units.norm_amount(None) is None


def test_contract_units_norm_pct_requires_explicit_source_unit():
    assert core_units.norm_pct(1.46) == pytest.approx(0.0146)
    assert core_units.norm_pct(0.0146, source_unit="decimal") == pytest.approx(0.0146)
    with pytest.raises(core_units.UnitError):
        core_units.norm_pct(1.46, source_unit="permille")


def test_contract_units_error_type_is_injectable():
    """插件可以注入自己的异常子类，判定逻辑仍然只有这一份。"""

    class MyError(Exception):
        pass

    with pytest.raises(MyError):
        core_units.norm_vol(1, "share", unit_error=MyError)
    # 默认仍是 UnitError，且 UnitError 是 ValueError 的子类（既有 except 能接住）
    assert issubclass(core_units.UnitError, ValueError)


def test_contract_units_to_float_never_guesses_zero():
    assert core_units.to_float("1.5") == 1.5
    assert core_units.to_float(None) is None
    assert core_units.to_float("abc") is None
    assert core_units.to_float("") is None


def test_contract_shares_to_lots_floor():
    assert core_units.shares_to_lots(1234) == 12.0
    assert core_units.shares_to_lots(99) == 0.0
    assert core_units.shares_to_lots(None) is None


# ================================================================
# 5. 结构：core_rules 不能反向依赖 app.*
# ================================================================
def test_contract_core_rules_has_no_app_dependency():
    """`core_rules` 必须能被插件（乃至外部脚本）独立 import —— 不许依赖 `app.*`。

    这条一旦破了，插件就会被迫 import 指标管道，`core_rules` 也就失去了
    「权威但轻量」的定位。
    """
    import pathlib
    import re

    root = pathlib.Path(core_schema.__file__).parent
    offenders: list[str] = []
    for path in sorted(root.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r"^\s*(?:from|import)\s+(app\.\S+)", text, re.MULTILINE):
            offenders.append(f"{path.name}: {match.group(1)}")
    assert not offenders, "core_rules 依赖了 app.*：" + ", ".join(offenders)


def test_contract_core_rules_init_is_lazy():
    """`__init__` 不 eager import 子模块：只要 schema 的调用方不该被拖进 numpy。

    用 AST 而不是字符串匹配 —— docstring 里就会出现 "import ..." 字样。
    """
    import ast
    import pathlib

    init_path = pathlib.Path(core_schema.__file__).parent / "__init__.py"
    tree = ast.parse(init_path.read_text(encoding="utf-8"))
    eager = [
        node
        for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
        and getattr(node, "module", None) != "__future__"
    ]
    assert not eager, (
        "core_rules/__init__.py 出现 eager import: "
        + ", ".join(ast.dump(n) for n in eager)
    )
