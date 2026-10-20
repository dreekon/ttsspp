"""
Tests for M3 momentum strategy functions in trading_common.py.

Tests cover:
  - calc_momentum_from_prices  (pure function)
  - compute_m3_momentum        (DB + network, mocked)
  - calc_m3_signal             (full pool signal decision, mocked)
"""
import sys
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from unittest.mock import MagicMock, patch, PropertyMock
import math
import pytest

from trading_common import (
    M3Signal,
    calc_momentum_from_prices,
    compute_m3_momentum,
    calc_m3_signal,
)


# ═══════════════════════════════════════════════════════════════
# calc_momentum_from_prices — pure function tests
# ═══════════════════════════════════════════════════════════════

class TestCalcMomentumFromPrices:
    """Tests for calc_momentum_from_prices — R²×slope momentum."""

    def test_ascending_prices_returns_positive_momentum(
        self, sample_prices_ascending
    ) -> None:
        """Steadily rising prices should yield positive momentum."""
        mom = calc_momentum_from_prices(sample_prices_ascending)
        assert mom > 0, f"Expected positive momentum, got {mom}"

    def test_descending_prices_returns_negative_momentum(
        self, sample_prices_descending
    ) -> None:
        """Steadily falling prices should yield negative momentum."""
        mom = calc_momentum_from_prices(sample_prices_descending)
        assert mom < 0, f"Expected negative momentum, got {mom}"

    def test_flat_prices_returns_near_zero_momentum(
        self, sample_prices_flat
    ) -> None:
        """Flat prices should yield near-zero momentum."""
        mom = calc_momentum_from_prices(sample_prices_flat)
        assert abs(mom) < 0.01, f"Expected near-zero momentum, got {mom}"

    def test_insufficient_data_returns_zero(
        self, sample_prices_short
    ) -> None:
        """Fewer prices than window should return 0.0."""
        mom = calc_momentum_from_prices(sample_prices_short, window=20)
        assert mom == 0.0

    def test_non_default_window(self) -> None:
        """Window=10 should work correctly with 10 prices."""
        prices = [100.0 + i * 0.5 for i in range(10)]
        mom = calc_momentum_from_prices(prices, window=10)
        assert mom > 0, f"Expected positive momentum with window=10, got {mom}"

    def test_none_values_filtered_out(self) -> None:
        """None values in prices should be filtered; valid data should still produce momentum."""
        # 24 prices, 4 are None → after closes[-20:] + filter, 17 valid → < 20
        # Use 25 prices with 3 None in the first 5 (outside the window slice)
        prices = [None, None, None, 100.0, 100.5] + [101.0 + i * 0.5 for i in range(20)]
        mom = calc_momentum_from_prices(prices, window=20)
        # closes[-20:] gives the last 20 (all valid, ascending) → positive momentum
        assert mom > 0, f"Expected positive momentum after filtering None, got {mom}"

    def test_n_less_than_3_after_filtering_returns_zero(self) -> None:
        """If fewer than 3 valid prices remain after filtering, return 0.0."""
        prices = [100.0, None, None, 101.0]
        mom = calc_momentum_from_prices(prices, window=20)
        assert mom == 0.0

    def test_all_none_returns_zero(self) -> None:
        """All None prices should return 0.0."""
        prices = [None, None, None]
        mom = calc_momentum_from_prices(prices, window=3)
        assert mom == 0.0

    def test_zero_or_negative_prices_filtered(self) -> None:
        """Prices <= 0 should be filtered out."""
        prices = [100.0, 101.0, 0.0, -1.0, 102.0, 103.0, 104.0,
                  105.0, 106.0, 107.0, 108.0, 109.0, 110.0, 111.0,
                  112.0, 113.0, 114.0, 115.0, 116.0, 117.0]
        mom = calc_momentum_from_prices(prices, window=20)
        # 2 prices filtered, 18 remain < window=20 → 0.0
        assert mom == 0.0


# ═══════════════════════════════════════════════════════════════
# compute_m3_momentum — mocked DB + network tests
# ═══════════════════════════════════════════════════════════════

class TestComputeM3Momentum:
    """Tests for compute_m3_momentum with mocked DB and network."""

    @patch("trading_common.fetch_index_daily")
    def test_has_industry_index_data_available(
        self, mock_fetch: MagicMock, mock_conn: MagicMock
    ) -> None:
        """Industry index exists and has enough klines → returns (mom, True)."""
        mock_conn.execute.return_value.fetchone.return_value = ("sina.zz500", 1)
        # 30 klines with upward trend
        mock_fetch.return_value = [
            (f"2025-01-{d:02d}", 5000.0 + i * 10.0) for i, d in enumerate(range(1, 31))
        ]
        mom, ok = compute_m3_momentum(mock_conn, "159338")
        assert ok is True
        assert mom > 0

    @patch("trading_common.fetch_index_daily")
    def test_has_industry_index_insufficient_klines(
        self, mock_fetch: MagicMock, mock_conn: MagicMock
    ) -> None:
        """Industry index exists but fewer klines than window → returns (0.0, False)."""
        mock_conn.execute.return_value.fetchone.return_value = ("sina.zz500", 1)
        mock_fetch.return_value = [
            (f"2025-01-{d:02d}", 5000.0) for d in range(1, 11)
        ]
        mom, ok = compute_m3_momentum(mock_conn, "159338")
        assert ok is False
        assert mom == 0.0

    @patch("trading_common.fetch_index_daily")
    def test_no_industry_index_falls_back_to_etf_klines(
        self, mock_fetch: MagicMock, mock_conn: MagicMock
    ) -> None:
        """No industry index row → falls back to ETF klines from DB."""
        # First execute() call (etf_index_map) → fetchone returns (None, None)
        # Second execute() call (etf_klines) → fetchall returns klines
        mock_conn.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value=(None, None))),
            MagicMock(fetchall=MagicMock(return_value=[
                ("2025-01-01", 1.0),
                ("2025-01-02", 1.02),
                ("2025-01-03", 1.04),
                ("2025-01-04", 1.06),
                ("2025-01-05", 1.08),
                ("2025-01-06", 1.10),
                ("2025-01-07", 1.12),
                ("2025-01-08", 1.14),
                ("2025-01-09", 1.16),
                ("2025-01-10", 1.18),
                ("2025-01-11", 1.20),
                ("2025-01-12", 1.22),
                ("2025-01-13", 1.24),
                ("2025-01-14", 1.26),
                ("2025-01-15", 1.28),
                ("2025-01-16", 1.30),
                ("2025-01-17", 1.32),
                ("2025-01-18", 1.34),
                ("2025-01-19", 1.36),
                ("2025-01-20", 1.38),
                ("2025-01-21", 1.40),
                ("2025-01-22", 1.42),
            ])),
        ]
        mom, ok = compute_m3_momentum(mock_conn, "159338")
        assert ok is True
        assert mom > 0
        # Should have queried etf_klines
        call_sql = mock_conn.execute.call_args_list[1][0][0]
        assert "etf_klines" in call_sql.lower()

    @patch("trading_common.fetch_index_daily")
    def test_no_industry_index_with_on_date(
        self, mock_fetch: MagicMock, mock_conn: MagicMock
    ) -> None:
        """No industry index, on_date provided → queries etf_klines with date filter."""
        # Use side_effect to differentiate etf_index_map vs etf_klines queries
        # SQL: ... date<=? ORDER BY date DESC LIMIT ?
        # Mock must return rows in DESC order so that rows.reverse() yields ASC
        base = 1.0
        growth = 1.008
        # Only dates up to on_date=2025-06-22, in DESC order
        klines = [(f"2025-06-{d:02d}", round(base * (growth ** d), 4)) for d in range(22, 0, -1)]

        mock_conn.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value=(None, None))),
            MagicMock(fetchall=MagicMock(return_value=klines)),
        ]

        mom, ok = compute_m3_momentum(
            mock_conn, "159338", on_date="2025-06-22"
        )
        assert ok is True
        assert mom > 0

    @patch("trading_common.fetch_index_daily")
    def test_live_prices_replace_last_close(
        self, mock_fetch: MagicMock, mock_conn: MagicMock
    ) -> None:
        """live_prices provided → last close is replaced with live price."""
        mock_conn.execute.return_value.fetchone.return_value = ("sina.zz500", 1)
        # 20 klines with slight upward trend
        mock_fetch.return_value = [
            (f"2025-01-{d:02d}", 5000.0 + i * 5.0) for i, d in enumerate(range(1, 21))
        ]
        # live price much higher than the last close (5095 vs 5200)
        mom, ok = compute_m3_momentum(
            mock_conn, "159338", live_prices={"159338": 5200.0}
        )
        assert ok is True
        # With live price 5200 replacing last 5095, momentum should be positive
        assert mom > 0

    @patch("trading_common.fetch_index_daily")
    def test_insufficient_etf_klines_fallback(
        self, mock_fetch: MagicMock, mock_conn: MagicMock
    ) -> None:
        """No industry index and too few ETF klines → returns (0.0, False)."""
        mock_conn.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value=(None, None))),
            MagicMock(fetchall=MagicMock(return_value=[
                ("2025-01-01", 1.0),
                ("2025-01-02", 1.02),
                ("2025-01-03", 1.04),
            ])),
        ]
        mom, ok = compute_m3_momentum(mock_conn, "159338")
        assert ok is False
        assert mom == 0.0

    @patch("trading_common.fetch_index_daily")
    def test_data_available_flag_zero(
        self, mock_fetch: MagicMock, mock_conn: MagicMock
    ) -> None:
        """data_available=0 → falls back to ETF klines."""
        mock_conn.execute.side_effect = [
            MagicMock(fetchone=MagicMock(return_value=("sina.zz500", 0))),
            MagicMock(fetchall=MagicMock(return_value=[
                ("2025-01-01", 1.0),
                ("2025-01-02", 1.02),
                ("2025-01-03", 1.04),
                ("2025-01-04", 1.06),
                ("2025-01-05", 1.08),
                ("2025-01-06", 1.10),
                ("2025-01-07", 1.12),
                ("2025-01-08", 1.14),
                ("2025-01-09", 1.16),
                ("2025-01-10", 1.18),
                ("2025-01-11", 1.20),
                ("2025-01-12", 1.22),
                ("2025-01-13", 1.24),
                ("2025-01-14", 1.26),
                ("2025-01-15", 1.28),
                ("2025-01-16", 1.30),
                ("2025-01-17", 1.32),
                ("2025-01-18", 1.34),
                ("2025-01-19", 1.36),
                ("2025-01-20", 1.38),
                ("2025-01-21", 1.40),
                ("2025-01-22", 1.42),
            ])),
        ]
        mom, ok = compute_m3_momentum(mock_conn, "159338")
        assert ok is True
        assert mom > 0


# ═══════════════════════════════════════════════════════════════
# calc_m3_signal — full pool signal decision tests
# ═══════════════════════════════════════════════════════════════

class TestCalcM3Signal:
    """Tests for calc_m3_signal — all decision branches."""

    # ── Branch (a): top1_momentum <= 0 → HOLD_EMPTY ──

    @patch("trading_common.compute_m3_momentum")
    def test_top1_momentum_zero_or_negative_hold_empty(
        self, mock_compute: MagicMock, mock_conn: MagicMock,
        etf_codes_sample, etf_names_sample
    ) -> None:
        """top1_momentum <= 0 → HOLD_EMPTY (全场空)."""
        mock_compute.side_effect = lambda conn, code, w, lp, od: (
            (-0.1, True) if code == "159338" else
            ((-0.05, True) if code == "510500" else
             (-0.02, True))
        )
        result = calc_m3_signal(
            mock_conn, "2025-06-22",
            etf_codes=etf_codes_sample,
            etf_names=etf_names_sample,
        )
        assert isinstance(result, M3Signal)
        assert result.action == "HOLD_EMPTY"
        assert "动量≤0" in result.reason

    # ── Branch (b): weak market + no holdings → HOLD_EMPTY ──

    @patch("trading_common.compute_m3_momentum")
    def test_weak_market_no_holdings_hold_empty(
        self, mock_compute: MagicMock, mock_conn: MagicMock,
        etf_codes_sample, etf_names_sample
    ) -> None:
        """neg_ratio > 0.7 (weak) and no holdings → HOLD_EMPTY."""
        # All 3 negative → neg_ratio = 1.0 → weak market
        mock_compute.side_effect = lambda conn, code, w, lp, od: (
            (-0.01, True) if code == "159338" else
            ((-0.1, True) if code == "510500" else
             (-0.2, True))
        )
        result = calc_m3_signal(
            mock_conn, "2025-06-22",
            etf_codes=etf_codes_sample,
            etf_names=etf_names_sample,
            holdings=[],
        )
        assert isinstance(result, M3Signal)
        assert result.action == "HOLD_EMPTY"
        assert "弱市" in result.reason or "动量≤0" in result.reason

    # ── Branch (c): holding exists and its code == top1_code → HOLD ──

    @patch("trading_common.compute_m3_momentum")
    def test_holding_is_top1_hold(
        self, mock_compute: MagicMock, mock_conn: MagicMock,
        etf_codes_sample, etf_names_sample
    ) -> None:
        """Holding exists and matches top1 → HOLD."""
        mock_compute.side_effect = lambda conn, code, w, lp, od: (
            (0.5, True) if code == "159338" else
            ((0.3, True) if code == "510500" else
             (0.1, True))
        )
        holdings = [{"code": "159338", "name": "中证500", "qty": 1000, "cost": 1.0}]
        result = calc_m3_signal(
            mock_conn, "2025-06-22",
            etf_codes=etf_codes_sample,
            etf_names=etf_names_sample,
            holdings=holdings,
        )
        assert isinstance(result, M3Signal)
        assert result.action == "HOLD"
        assert "排名第1" in result.reason

    # ── Branch (d): holding exists, code != top1, gap >= 0.15 → SWITCH ──

    @patch("trading_common.compute_m3_momentum")
    def test_holding_not_top1_gap_large_switch(
        self, mock_compute: MagicMock, mock_conn: MagicMock,
        etf_codes_sample, etf_names_sample
    ) -> None:
        """Holding exists, not top1, gap >= 0.15 → SWITCH."""
        # top1=159338 (mom=0.5), holding=510500 (mom=0.2)
        # gap = (0.5 - 0.2) / max(|0.2|, 0.0001) = 0.3/0.2 = 1.5 >= 0.15
        mock_compute.side_effect = lambda conn, code, w, lp, od: (
            (0.5, True) if code == "159338" else
            ((0.2, True) if code == "510500" else
             (0.1, True))
        )
        holdings = [{"code": "510500", "name": "500ETF", "qty": 1000, "cost": 1.0}]
        result = calc_m3_signal(
            mock_conn, "2025-06-22",
            etf_codes=etf_codes_sample,
            etf_names=etf_names_sample,
            holdings=holdings,
        )
        assert isinstance(result, M3Signal)
        assert result.action == "SWITCH"
        assert "→" in result.reason

    # ── Branch (e): holding exists, code != top1, gap < 0.15, old_rank <= 3 → HOLD ──

    @patch("trading_common.compute_m3_momentum")
    def test_holding_not_top1_gap_small_hold(
        self, mock_compute: MagicMock, mock_conn: MagicMock,
        etf_codes_sample, etf_names_sample
    ) -> None:
        """Holding exists, not top1, gap < 0.15, old_rank <= 3 → HOLD."""
        # top1=159338 (mom=0.21), holding=510500 (mom=0.20)
        # gap = (0.21 - 0.20) / max(|0.20|, 0.0001) = 0.01/0.20 = 0.05 < 0.15
        mock_compute.side_effect = lambda conn, code, w, lp, od: (
            (0.21, True) if code == "159338" else
            ((0.20, True) if code == "510500" else
             (0.10, True))
        )
        holdings = [{"code": "510500", "name": "500ETF", "qty": 1000, "cost": 1.0}]
        result = calc_m3_signal(
            mock_conn, "2025-06-22",
            etf_codes=etf_codes_sample,
            etf_names=etf_names_sample,
            holdings=holdings,
        )
        assert isinstance(result, M3Signal)
        assert result.action == "HOLD"
        assert "差距" in result.reason

    # ── Branch (f): no holdings, top1_mom > 0, gap >= 0.15 → BUY ──

    @patch("trading_common.compute_m3_momentum")
    def test_no_holdings_gap_large_buy(
        self, mock_compute: MagicMock, mock_conn: MagicMock,
        etf_codes_sample, etf_names_sample
    ) -> None:
        """No holdings, top1_mom > 0, gap >= 0.15 → BUY."""
        # top1=159338 (mom=0.5), 2nd=510500 (mom=0.2)
        # gap = (0.5 - 0.2) / max(|0.2|, 0.0001) = 1.5 >= 0.15
        mock_compute.side_effect = lambda conn, code, w, lp, od: (
            (0.5, True) if code == "159338" else
            ((0.2, True) if code == "510500" else
             (0.1, True))
        )
        result = calc_m3_signal(
            mock_conn, "2025-06-22",
            etf_codes=etf_codes_sample,
            etf_names=etf_names_sample,
            holdings=[],
        )
        assert isinstance(result, M3Signal)
        assert result.action == "BUY"
        assert "买入" in result.reason

    # ── Branch (g): no holdings, top1_mom > 0, gap < 0.15 → HOLD ──

    @patch("trading_common.compute_m3_momentum")
    def test_no_holdings_gap_small_hold(
        self, mock_compute: MagicMock, mock_conn: MagicMock,
        etf_codes_sample, etf_names_sample
    ) -> None:
        """No holdings, top1_mom > 0, gap < 0.15 → HOLD."""
        # top1=159338 (mom=0.21), 2nd=510500 (mom=0.20)
        # gap = (0.21 - 0.20) / max(|0.20|, 0.0001) = 0.05 < 0.15
        mock_compute.side_effect = lambda conn, code, w, lp, od: (
            (0.21, True) if code == "159338" else
            ((0.20, True) if code == "510500" else
             (0.10, True))
        )
        result = calc_m3_signal(
            mock_conn, "2025-06-22",
            etf_codes=etf_codes_sample,
            etf_names=etf_names_sample,
            holdings=[],
        )
        assert isinstance(result, M3Signal)
        assert result.action == "HOLD"
        assert "差距" in result.reason

    # ── Edge: empty momentum_results → error dict ──

    @patch("trading_common.compute_m3_momentum")
    def test_empty_momentum_results_returns_error(
        self, mock_compute: MagicMock, mock_conn: MagicMock,
        etf_codes_sample, etf_names_sample
    ) -> None:
        """All compute_m3_momentum return (0.0, False) → error dict."""
        mock_compute.return_value = (0.0, False)
        result = calc_m3_signal(
            mock_conn, "2025-06-22",
            etf_codes=etf_codes_sample,
            etf_names=etf_names_sample,
        )
        assert isinstance(result, dict)
        assert result.get("error") == "no_data"

    # ── Edge: holdings with cost=0, all momentum negative ──

    @patch("trading_common.compute_m3_momentum")
    def test_holdings_cost_zero_all_momentum_negative(
        self, mock_compute: MagicMock, mock_conn: MagicMock,
        etf_codes_sample, etf_names_sample
    ) -> None:
        """Holdings with cost=0, all momentum negative → HOLD_EMPTY."""
        mock_compute.side_effect = lambda conn, code, w, lp, od: (
            (-0.1, True) if code == "159338" else
            ((-0.2, True) if code == "510500" else
             (-0.3, True))
        )
        holdings = [{"code": "510500", "name": "500ETF", "qty": 1000, "cost": 0}]
        result = calc_m3_signal(
            mock_conn, "2025-06-22",
            etf_codes=etf_codes_sample,
            etf_names=etf_names_sample,
            holdings=holdings,
        )
        assert isinstance(result, M3Signal)
        assert result.action == "HOLD_EMPTY"
        assert "动量≤0" in result.reason

    # ── Edge: single ETF in pool ──

    @patch("trading_common.compute_m3_momentum")
    def test_single_etf_pool(
        self, mock_compute: MagicMock, mock_conn: MagicMock
    ) -> None:
        """Only one ETF in pool → top1 is that ETF."""
        mock_compute.return_value = (0.5, True)
        result = calc_m3_signal(
            mock_conn, "2025-06-22",
            etf_codes=["159338"],
            etf_names={"159338": "中证500"},
        )
        assert isinstance(result, M3Signal)
        assert result.top1_code == "159338"
        # With single ETF, gap defaults to 999 (no 2nd item)
        # No holdings, top1 > 0, gap >= 0.15 → BUY
        assert result.action == "BUY"
