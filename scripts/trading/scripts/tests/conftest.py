"""
Shared fixtures for M3 momentum tests.
"""
import sys
import os
from pathlib import Path

# Ensure scripts/ is on sys.path so we can import trading_common
sys.path.insert(0, str(Path(__file__).resolve().resolve().parent.parent))

import pytest
from unittest.mock import MagicMock, patch


@pytest.fixture
def mock_conn():
    """Return a MagicMock for a DB connection."""
    return MagicMock()


@pytest.fixture
def sample_prices_ascending():
    """20 steadily increasing prices."""
    return [100.0 + i * 0.5 for i in range(20)]


@pytest.fixture
def sample_prices_descending():
    """20 steadily decreasing prices."""
    return [110.0 - i * 0.5 for i in range(20)]


@pytest.fixture
def sample_prices_flat():
    """20 flat prices with tiny noise."""
    return [100.0 + (i % 5) * 0.01 for i in range(20)]


@pytest.fixture
def sample_prices_short():
    """Only 5 prices — insufficient for default window=20."""
    return [100.0, 101.0, 102.0, 103.0, 104.0]


@pytest.fixture
def etf_codes_sample():
    return ["159338", "510500", "159845"]


@pytest.fixture
def etf_names_sample():
    return {"159338": "中证500", "510500": "500ETF", "159845": "中证1000"}
