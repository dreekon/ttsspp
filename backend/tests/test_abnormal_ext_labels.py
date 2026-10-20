"""异动监控行的同花顺行业/概念归属 (扩展数据富化) 与当日量价字段。

/api/abnormal/intraday 与 /api/abnormal/overview 都按 symbol 附带 ext_hy_ths 的
「所属同花顺行业」与 ext_gn_ths 的「所属概念」。覆盖两条路径:
- 有扩展数据 → 行上出现 industry / concepts;
- 无扩展数据 / 无该股归属 → 字段为 null, 且异动本身照常返回
  (归属只是展示与筛选增强, 不能 fail-closed)。

overview 另需带当日振幅/换手 (与 close/rt_pct 同取快照日的量价列, 供偏移表展示),
旧快照缺列时回落 null 而不是报错。

不依赖真实网络 / 真实 enriched 数据 (假 repo + 临时扩展数据目录)。
"""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import polars as pl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.abnormal import router
from app.services.abnormal_moves import _hist_cache, _hist_cache_lock


def _write_ext(data_dir, config_id: str, label: str, field: str, rows: list[tuple[str, str]]) -> None:
    """按扩展数据快照布局写 config.json + part.parquet。"""
    cfg_dir = data_dir / "ext_data" / config_id
    cfg_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "id": config_id,
        "label": label,
        "mode": "snapshot",
        "fields": [
            {"name": "symbol", "dtype": "string", "label": "标的代码"},
            {"name": "股票代码", "dtype": "string", "label": "股票代码"},
            {"name": field, "dtype": "string", "label": field},
        ],
        "description": "",
        "symbol_map": {},
        "code_map": {},
    }
    (cfg_dir / "config.json").write_text(
        json.dumps(config, ensure_ascii=False), encoding="utf-8",
    )
    pl.DataFrame({
        "symbol": [r[0] for r in rows],
        "股票代码": [r[0] for r in rows],
        field: [r[1] for r in rows],
    }).write_parquet(cfg_dir / "part.parquet")


def _write_both_ext(data_dir) -> None:
    _write_ext(data_dir, "ext_hy_ths", "扩展行业", "所属同花顺行业",
               [("600633.SH", "传媒-出版-出版")])
    _write_ext(data_dir, "ext_gn_ths", "扩展概念", "所属概念",
               [("600633.SH", "IP经济(谷子经济);知识产权保护;文化传媒概念")])


class _FakeRepo:
    def __init__(self, data_dir, df: pl.DataFrame):
        self._df = df
        self.store = SimpleNamespace(data_dir=data_dir, db=None)

    def get_enriched_latest(self):
        return self._df, date(2026, 9, 10)


def _intraday_df() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600633.SH", "300788.SZ"],
        "name": ["浙数文化", "中信出版"],
        "close": [10.0, 20.0],
        "change_pct": [0.1, 0.2],
        "amplitude": [0.05, 0.06],
        "vol_ratio_5d": [3.0, 4.0],
        "turnover_rate": [5.0, 6.0],
        "consecutive_limit_ups": [1, 2],
        "signal_limit_up": [True, True],
    })


def _overview_df() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600633.SH", "300788.SZ"],
        "name": ["浙数文化", "中信出版"],
        "close": [10.0, 20.0],
        "change_pct": [0.0, 0.0],
        "amplitude": [0.05, 0.06],
        "turnover_rate": [4.5, 7.25],
        # 主板 3日阈值 0.20 / 创业板 0.30: 两行接近度均 ≥ 0.5, 都会出现在结果里
        "deviate_3d": [0.22, 0.20],
        "deviate_10d": [None, None],
        "deviate_30d": [None, None],
    })


def _client(tmp_path, df: pl.DataFrame) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.state.repo = _FakeRepo(tmp_path, df)
    return TestClient(app)


def _clear_hist_cache() -> None:
    with _hist_cache_lock:
        _hist_cache.clear()


def test_intraday_rows_carry_industry_and_concepts(tmp_path):
    _write_both_ext(tmp_path)
    body = _client(tmp_path, _intraday_df()).get("/api/abnormal/intraday").json()

    rows = {r["symbol"]: r for r in body["rows"]}
    assert rows["600633.SH"]["industry"] == "传媒-出版-出版"
    assert rows["600633.SH"]["concepts"] == "IP经济(谷子经济);知识产权保护;文化传媒概念"
    # 扩展数据里没有该股 → 归属为 null, 行本身仍在
    assert rows["300788.SZ"]["industry"] is None
    assert rows["300788.SZ"]["concepts"] is None


def test_intraday_without_ext_data_still_serves_rows(tmp_path):
    body = _client(tmp_path, _intraday_df()).get("/api/abnormal/intraday").json()

    assert len(body["rows"]) == 2
    assert body["rows"][0]["industry"] is None
    assert body["rows"][0]["concepts"] is None
    # 异动本体字段不受影响
    assert body["counts"]["limit_up"] == 2


def test_overview_rows_carry_labels(tmp_path):
    _write_both_ext(tmp_path)
    _clear_hist_cache()
    body = _client(tmp_path, _overview_df()).get(
        "/api/abnormal/overview", params={"min_closeness": 0.5},
    ).json()

    rows = {r["symbol"]: r for r in body["rows"]}
    assert "600633.SH" in rows  # 3日偏离 0.22 / 主板阈值 0.20 → 接近度 1.1 已触发
    assert rows["600633.SH"]["industry"] == "传媒-出版-出版"
    assert rows["600633.SH"]["concepts"] == "IP经济(谷子经济);知识产权保护;文化传媒概念"
    assert rows["600633.SH"]["status"] == "triggered"
    assert rows["300788.SZ"]["industry"] is None


def test_overview_rows_carry_daily_stats(tmp_path):
    """偏移行带当日振幅/换手 (与 close/rt_pct 同取快照日)。"""
    _clear_hist_cache()
    body = _client(tmp_path, _overview_df()).get(
        "/api/abnormal/overview", params={"min_closeness": 0.5},
    ).json()

    rows = {r["symbol"]: r for r in body["rows"]}
    assert rows["600633.SH"]["amplitude"] == 0.05
    assert rows["600633.SH"]["turnover_rate"] == 4.5
    assert rows["300788.SZ"]["amplitude"] == 0.06
    assert rows["300788.SZ"]["turnover_rate"] == 7.25


def test_overview_tolerates_snapshot_without_daily_stats(tmp_path):
    """旧快照缺振幅/换手列时字段回落 null, 不影响异动本体。"""
    _clear_hist_cache()
    legacy = _overview_df().drop(["amplitude", "turnover_rate"])
    body = _client(tmp_path, legacy).get(
        "/api/abnormal/overview", params={"min_closeness": 0.5},
    ).json()

    rows = {r["symbol"]: r for r in body["rows"]}
    assert rows["600633.SH"]["amplitude"] is None
    assert rows["600633.SH"]["turnover_rate"] is None
    assert rows["600633.SH"]["status"] == "triggered"  # 偏离/接近度照常计算
