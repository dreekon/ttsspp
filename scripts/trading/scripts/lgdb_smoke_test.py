#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LGDB 自定义表读写 smoke test。

真实执行：
  1. 对 11 张物理 LGDB 表各 set 一条测试记录
  2. HTTP get/vals 读回，校验 dict 等值
  3. delete 清理，并确认记录已删除
  4. 再用 pipe.mset 批量写到两个表，读回后清理

运行方式（本机内网必须用已授权 venv）：
  scripts/.venv/bin/python scripts/lgdb_smoke_test.py
"""
import sys
from typing import Any, Dict, List, Tuple

from lgdb_client import LgdbClient, LgdbError
from lgdb_schema import CUSTOM_TABLES, LgdbTable


DASH_DATE = "2099-01-02"
INT_DATE = "20990102"
SMOKE = "CODESMOKE"


def nested_marker() -> Dict[str, Any]:
    return {
        "nested_test": {
            "inner": {"ok": True},
            "list": [1, 2, 3],
            "none": None,
        }
    }


def smoke_case(spec: LgdbTable) -> Tuple[Tuple[str, ...], Dict[str, Any]]:
    name = spec.lgdb_name
    if name == "每日板块":
        keys = (DASH_DATE, SMOKE)
        value = {
            "date": DASH_DATE,
            "sector_code": SMOKE,
            "sector_name": "smoke板块",
            "change_pct": 1.23,
            "amount": 88.88,
            "source": "smoke",
        }
    elif name == "每日概念":
        keys = (DASH_DATE, SMOKE)
        value = {
            "date": DASH_DATE,
            "concept_code": SMOKE,
            "concept_name": "smoke概念",
            "change_pct": -0.5,
            "amount": 12.34,
            "source": "smoke",
        }
    elif name == "每日大盘":
        keys = (DASH_DATE, SMOKE)
        value = {
            "date": DASH_DATE,
            "index_code": SMOKE,
            "close": 4000.12,
            "change_pct": 0.77,
            "volume": 123456789,
            "amount": 1234567890.5,
            "source": "smoke",
        }
    elif name == "每日情绪":
        keys = (INT_DATE,)
        value = {
            "date": INT_DATE,
            "limit_up_count": 11,
            "limit_down_count": 2,
            "broken_up_count": 3,
            "strong_count": 4,
            "up_ratio": "smoke",
            "activity_score": "[{\"item\": \"smoke\"}]",
        }
    elif name == "每日龙虎榜":
        reason = "smoke reason"
        key2 = SMOKE + ":" + reason
        keys = (INT_DATE, key2)
        value = {
            "date": INT_DATE,
            "code": SMOKE,
            "name": "smoke股票",
            "reason": reason,
            "close": 9.99,
            "chg_pct": 10.0,
            "net_buy": 12345.67,
        }
    elif name == "每日两融":
        keys = (DASH_DATE,)
        value = {
            "date": DASH_DATE,
            "sh_balance": 111.1,
            "sz_balance": 222.2,
            "total_balance": 333.3,
        }
    elif name == "基金净值":
        keys = (SMOKE, DASH_DATE)
        value = {
            "code": SMOKE,
            "date": DASH_DATE,
            "nav": 1.2345,
            "acc_nav": 2.3456,
            "source": "smoke",
            "created_at": "2099-01-02 15:00:00",
        }
    elif name == "资金流水":
        keys = (INT_DATE, "1")
        value = {
            "date": INT_DATE,
            "trade_date": 20990102,
            "code": SMOKE,
            "name": "smoke证券",
            "action": "买入",
            "qty": 100,
            "price": 8.88,
            "amount": 888.0,
            "fee": 0.5,
            "cash_balance": 10000.0,
            "position_balance": 100,
            "market": "SH",
            "source": "smoke",
            "updated_at": "2099-01-02 15:00:00",
            "seq": 1,
        }
    elif name == "同花顺竞价异动":
        key2 = "USHA:" + INT_DATE + ":" + SMOKE
        keys = (INT_DATE, key2)
        value = {
            "date": 20990102,
            "market": "USHA",
            "ts": 1786670100,
            "price": 5.5,
            "amount": 100000.0,
            "code": SMOKE,
            "name": "smoke异动",
            "anomaly_type": "涨停试盘",
            "updated_at": "2099-01-02 15:00:00",
        }
    elif name == "同花顺大单":
        key2 = "1786670100:123.45:2"
        keys = (SMOKE, key2)
        value = {
            "code": SMOKE,
            "ts": 1786670100,
            "direction": 2,
            "volume": 10000,
            "amount": 123.45,
            "bid_price": 10.1,
            "ask_price": 10.2,
            "updated_at": "2099-01-02 15:00:00",
        }
    elif name == "同花顺自选":
        keys = ("2099", SMOKE)
        value = {
            "group_id": 2099,
            "group_name": "smoke自选",
            "code": SMOKE,
            "updated_at": "2099-01-02 15:00:00",
        }
    else:
        raise AssertionError("unknown table: {0}".format(name))
    value.update(nested_marker())
    return keys, value


def is_missing(data: Any) -> bool:
    return data == [] or data is None


def roundtrip(client: LgdbClient, spec: LgdbTable) -> None:
    keys, expected = smoke_case(spec)
    # 防上一次中断残留；delete 不存在时 SDK 返回 0，不会抛错。
    client.delete(spec.lgdb_name, *keys)
    client.set(spec.lgdb_name, *keys, expected)

    got = client.get(spec.lgdb_name, *keys)
    if got != expected:
        raise AssertionError(
            "get mismatch table={0}: {1!r} != {2!r}".format(
                spec.lgdb_name, got, expected
            )
        )

    vals = client.vals(spec.lgdb_name, *keys)
    if vals != [expected]:
        raise AssertionError(
            "vals mismatch table={0}: {1!r} != {2!r}".format(
                spec.lgdb_name, vals, [expected]
            )
        )

    deleted = client.delete(spec.lgdb_name, *keys)
    if deleted not in (0, 1):
        raise AssertionError(
            "unexpected delete count table={0}: {1!r}".format(
                spec.lgdb_name, deleted
            )
        )
    after = client.get(spec.lgdb_name, *keys)
    if not is_missing(after):
        raise AssertionError(
            "delete failed table={0}: still {1!r}".format(spec.lgdb_name, after)
        )


def smoke_mset_pipeline(client: LgdbClient) -> None:
    entries: List[Dict[str, Any]] = []
    checks: List[Dict[str, Any]] = []

    sector_spec = next(s for s in CUSTOM_TABLES if s.lgdb_name == "每日板块")
    margin_spec = next(s for s in CUSTOM_TABLES if s.lgdb_name == "每日两融")

    sector_keys1 = ("2099-01-03", "MSET1")
    sector_keys2 = ("2099-01-03", "MSET2")
    margin_keys = ("2099-01-03",)

    sector_v1 = {
        "date": "2099-01-03",
        "sector_code": "MSET1",
        "sector_name": "mset1",
        "change_pct": 1.0,
        "amount": 10.0,
        "source": "smoke",
    }
    sector_v2 = {
        "date": "2099-01-03",
        "sector_code": "MSET2",
        "sector_name": "mset2",
        "change_pct": 2.0,
        "amount": 20.0,
        "source": "smoke",
    }
    margin_v = {
        "date": "2099-01-03",
        "sh_balance": 400.0,
        "sz_balance": 500.0,
        "total_balance": 900.0,
    }
    for v in (sector_v1, sector_v2, margin_v):
        v.update(nested_marker())

    entries.append(
        {"table": sector_spec.lgdb_name, "keys": list(sector_keys1), "value": sector_v1}
    )
    entries.append(
        {"table": sector_spec.lgdb_name, "keys": list(sector_keys2), "value": sector_v2}
    )
    entries.append(
        {"table": margin_spec.lgdb_name, "keys": list(margin_keys), "value": margin_v}
    )
    checks.extend(
        [
            {
                "table": sector_spec.lgdb_name,
                "keys": sector_keys1,
                "value": sector_v1,
            },
            {
                "table": sector_spec.lgdb_name,
                "keys": sector_keys2,
                "value": sector_v2,
            },
            {
                "table": margin_spec.lgdb_name,
                "keys": margin_keys,
                "value": margin_v,
            },
        ]
    )

    try:
        result = client.mset(entries)
        if not isinstance(result, list) or len(result) != len(entries):
            raise AssertionError(
                "mset result unexpected: {0!r}".format(result)
            )
        for check in checks:
            got = client.get(check["table"], *check["keys"])
            if got != check["value"]:
                raise AssertionError(
                    "mset get mismatch table={0}: {1!r} != {2!r}".format(
                        check["table"], got, check["value"]
                    )
                )
    finally:
        for check in checks:
            client.delete(check["table"], *check["keys"])


def main() -> int:
    failures: List[str] = []
    with LgdbClient() as client:
        for spec in CUSTOM_TABLES:
            try:
                roundtrip(client, spec)
                print("PASS {0} ({1})".format(spec.lgdb_name, spec.group))
            except Exception as e:
                failures.append("{0}: {1}".format(spec.lgdb_name, e))
                print("FAIL {0}: {1}".format(spec.lgdb_name, e))

        try:
            smoke_mset_pipeline(client)
            print("PASS pipe.mset pipeline (3 entries)")
        except Exception as e:
            failures.append("pipe.mset pipeline: {0}".format(e))
            print("FAIL pipe.mset pipeline: {0}".format(e))

    if failures:
        print("SMOKE RESULT: FAIL ({0})".format(len(failures)))
        return 1
    print("SMOKE RESULT: PASS ({0} physical tables + mset pipeline)".format(
        len(CUSTOM_TABLES)
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
