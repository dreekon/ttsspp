"""复盘素材层 review_materials 的测试。

为什么单独立测试: 这一层的每个字段都直接决定复盘报告里"这是哪一天的数据"。
2026-11-23 重做时的两个真 bug 都出在这里且都被 tmp 造数据掩盖过 ——
  * 曾经向 kline_daily_enriched 索要它不存在的 change_pct 列, 异常被吞,
    真实数据下所有持仓显示"收盘 —";
  * 曾经只读 kline_daily_enriched, 而 ETF 在 kline_etf_enriched,
    所有 ETF 持仓显示"收盘 —"。
所以这里刻意覆盖: 分表读取、涨跌幅用前收盘现算、缺收盘时绝不冒充、新闻断更标注。
"""

from __future__ import annotations

import datetime as dt
from datetime import date
from pathlib import Path

import polars as pl
import pytest

from app.services import review_materials as rm

AS_OF = date(2026, 11, 20)
PREV = date(2026, 11, 19)


def _write_kline(data_dir: Path, table: str, day: date, rows: list[dict]) -> None:
    p = data_dir / table / f"date={day.isoformat()}"
    p.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(p / "part.parquet")


def _write_news(data_dir: Path, day: date, items: list[dict]) -> None:
    p = data_dir / "ext_data" / "news_feed" / "timeseries" / f"date={day.isoformat()}"
    p.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(items).write_parquet(p / "part.parquet")


class _Repo:
    """只实现 get_daily_closes 的最小 repo: 返回 (date, close) 表。"""

    def __init__(self, closes: dict[str, dict[date, float]]):
        self._closes = closes

    def get_daily_closes(self, asset_type, symbol, start, end):
        rows = [{"date": d, "close": c}
                for d, c in sorted(self._closes.get(symbol, {}).items())
                if start <= d <= end]
        return pl.DataFrame(rows, schema={"date": pl.Date, "close": pl.Float64})


# ---------------------------------------------------------------- 收盘价
def test_stock_close_read_from_kline_daily_enriched(tmp_path: Path):
    _write_kline(tmp_path, "kline_daily_enriched", AS_OF,
                 [{"symbol": "600000.SH", "close": 10.0}])
    closes = rm._close_map(None, tmp_path, AS_OF)
    assert closes["600000.SH"]["close"] == 10.0


def test_etf_close_read_from_kline_etf_enriched(tmp_path: Path):
    """ETF 在独立表里; 只读股票表会让 ETF 持仓永远"收盘 —"。"""
    _write_kline(tmp_path, "kline_etf_enriched", AS_OF,
                 [{"symbol": "159558.SZ", "close": 0.805}])
    closes = rm._close_map(None, tmp_path, AS_OF)
    assert closes["159558.SZ"]["close"] == pytest.approx(0.805)


def test_change_pct_uses_previous_trading_day_close(tmp_path: Path):
    _write_kline(tmp_path, "kline_daily_enriched", AS_OF,
                 [{"symbol": "600000.SH", "close": 9.0}])
    repo = _Repo({"600000.SH": {PREV: 10.0}})
    closes = rm._close_map(repo, tmp_path, AS_OF)
    assert closes["600000.SH"]["change_pct"] == pytest.approx(-0.1)


def test_change_pct_none_without_repo_never_fakes_other_date(tmp_path: Path):
    _write_kline(tmp_path, "kline_daily_enriched", AS_OF,
                 [{"symbol": "600000.SH", "close": 9.0}])
    closes = rm._close_map(None, tmp_path, AS_OF)
    assert closes["600000.SH"]["close"] == 9.0
    assert closes["600000.SH"]["change_pct"] is None


# ---------------------------------------------------------------- 新闻分层
def _news(title: str, summary: str = "") -> dict:
    return {"title": title, "summary": summary, "published_at": "2026-11-20 10:00",
            "feed_title": "", "category": "cn_finance"}


def test_news_layers_split_by_sector_and_dedupe(tmp_path: Path):
    _write_news(tmp_path, AS_OF, [
        _news("光伏板块午后拉升"),
        _news("军工订单落地"),
        _news("光伏板块午后拉升"),          # 同标题重复
        _news("美股三大指数收涨"),
    ])
    out = rm.load_news_by_layer(tmp_path, AS_OF, ["光伏设备"], ["军工电子"])
    assert out["latest"] == AS_OF.isoformat()
    assert out["stale"] is False
    assert [r["title"] for r in out["layers"]["holdings"]] == ["军工订单落地"]
    assert [r["title"] for r in out["layers"]["watch"]] == ["光伏板块午后拉升"]
    # 同一条新闻不会同时出现在自选和板块两层
    titles = [r["title"] for layer in out["layers"].values() for r in layer]
    assert len(titles) == len(set(titles))


def test_news_falls_back_to_latest_partition_and_marks_stale(tmp_path: Path):
    _write_news(tmp_path, dt.date(2026, 11, 18), [_news("大盘要闻一条")])
    out = rm.load_news_by_layer(tmp_path, AS_OF, [], [])
    assert out["latest"] == "2026-11-18"
    assert out["stale"] is True
    text = rm.format_news_layers(out)
    assert "2026-11-18" in text and "断更" in text


def test_news_missing_partitions_reports_empty(tmp_path: Path):
    out = rm.load_news_by_layer(tmp_path, AS_OF, [], [])
    assert out["latest"] is None
    assert "缺失" in rm.format_news_layers(out)


def test_sector_keywords_skip_generic_level_one_names():
    """一级行业名(元件/电力设备)太泛, 不能进关键词; 二级名要保留。"""
    assert rm._sector_keywords("元件") == ["元件"]
    kw = rm._sector_keywords("电子化学品", short_ok=True)
    assert "电子化学品" in kw
    assert "电子" not in kw     # 否则会命中"摩根大通电子欺诈"这类无关新闻


# ---------------------------------------------------------------- 持仓段
def _write_watchlist(data_dir: Path, symbols: list[str]) -> None:
    p = data_dir / "user_data"
    p.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"symbol": symbols}).write_parquet(p / "watchlist.parquet")


def test_holdings_block_marks_price_rule_hit(tmp_path: Path):
    _write_kline(tmp_path, "kline_daily_enriched", AS_OF,
                 [{"symbol": "600000.SH", "close": 9.0}])
    _write_watchlist(tmp_path, ["600000.SH"])
    text, qdate, stale = rm.build_holdings_block(tmp_path, AS_OF, _Repo({}))
    assert qdate == AS_OF.isoformat() and stale is False
    assert "600000.SH" in text and "收盘 9.000" in text
    assert "涨跌 —" in text          # 无前收盘 → 涨跌幅未知, 不当 0 处理


def test_holdings_block_without_close_says_unknown_not_untouched(tmp_path: Path):
    _write_watchlist(tmp_path, ["600000.SH"])
    text, qdate, stale = rm.build_holdings_block(tmp_path, AS_OF, None)
    assert stale is True
    assert qdate is None
    assert "无法给出" in text
    assert "未触及" not in text


# ---------------------------------------------------------------- 策略扩展槽
def test_strategy_block_is_empty_until_strategies_exist(tmp_path: Path):
    assert rm.build_strategy_block(tmp_path, AS_OF, None) == []


def test_build_recap_materials_degrades_per_item(tmp_path: Path):
    """任一子项失败都不能让整个素材装配抛错。"""
    mats = rm.build_recap_materials(tmp_path, None, AS_OF)
    assert mats["as_of"] == AS_OF.isoformat()
    assert mats["strategy"] == []
    # 无数据目录时新闻为 None 或空层结构, 但整体结构必须存在
    assert "news" in mats and "s10" in mats
