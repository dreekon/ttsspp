#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集同花顺行业资金流并写入 LGDB。"""

# --- TSP_HOME: 仓库根路径，替代迁机前的 NAS 卷硬编码（2026-10-21）---
def _tsp_home() -> str:
    import os as _os

    _p = _os.path.dirname(_os.path.abspath(__file__))
    while True:
        if _os.path.isdir(_os.path.join(_p, "backend")) and _os.path.isdir(_os.path.join(_p, "scripts")):
            return _p
        _parent = _os.path.dirname(_p)
        if _parent == _p:
            return _os.environ.get("TSP_HOME") or _os.path.expanduser("~/projects/tsp")
        _p = _parent


TSP_HOME = _tsp_home()

import argparse
import contextlib
import io
import logging
import os
import re
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests
from bs4 import BeautifulSoup

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import setup_logging
from lgdb_client import LgdbClient
from lgdb_writer import latest_first_key, spec_for, write_rows


BASE_URL = "http://data.10jqka.com.cn/funds/hyzjl/"
PAGE_URL = BASE_URL + "field/zdf/order/desc/page/{page}/ajax.html/free/1"
LGDB_TABLE = "同花顺行业资金流"
LOG_DIR = os.path.expanduser(TSP_HOME + "/scripts/trading/logs")
HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": BASE_URL,
}


def _number(text: str, field_name: str) -> float:
    value = text.strip().replace("%", "").replace(",", "")
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} 不是有效数字: {text!r}") from exc


def _fetch_page(session: requests.Session, page: int) -> str:
    url = PAGE_URL.format(page=page)
    response = session.get(url, headers=HEADERS, timeout=(5, 20))
    response.raise_for_status()
    response.encoding = "gbk"
    if "行业资金流向排行" not in response.text:
        raise ValueError(f"页面内容异常: {url}")
    return response.text


def parse_rows(html: str) -> List[Dict[str, Any]]:
    soup = BeautifulSoup(html, "lxml")
    parsed: List[Dict[str, Any]] = []
    for row in soup.select("table tr"):
        cells = [cell.get_text(" ", strip=True) for cell in row.find_all("td")]
        if not cells:
            continue
        if len(cells) != 11:
            raise ValueError(f"表格行列为 {len(cells)}，预期 11: {cells}")
        sector_code_match = re.search(r"/thshy/detail/code/(\d+)", str(row))
        if not sector_code_match:
            raise ValueError(f"行业代码缺失: {cells}")
        parsed.append(
            {
                "sector_code": sector_code_match.group(1),
                "sector_name": cells[1],
                "index_value": _number(cells[2], "行业指数"),
                "change_pct": _number(cells[3], "涨跌幅"),
                "inflow": _number(cells[4], "流入资金"),
                "outflow": _number(cells[5], "流出资金"),
                "net_inflow": _number(cells[6], "净额"),
                "company_count": int(_number(cells[7], "公司家数")),
                "lead_stock": cells[8],
                "lead_change_pct": _number(cells[9], "领涨股涨跌幅"),
                "lead_price": _number(cells[10], "领涨股当前价"),
            }
        )
    return parsed


def fetch_rows() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    seen: Dict[str, str] = {}
    with requests.Session() as session:
        for page in range(1, 4):
            page_rows = parse_rows(_fetch_page(session, page))
            for row in page_rows:
                code = row["sector_code"]
                if code in seen:
                    raise ValueError(f"行业代码重复: {code}, {seen[code]} / {row['sector_name']}")
                seen[code] = row["sector_name"]
                rows.append(row)
    if not 80 <= len(rows) <= 120:
        raise ValueError(f"行业数量异常: {len(rows)}，预期约 90")
    return rows


def _trade_date() -> str:
    now = datetime.now()
    if now.weekday() < 5:
        return now.strftime("%Y-%m-%d")
    client = LgdbClient()
    try:
        latest = latest_first_key(client, "每日大盘")
    finally:
        client.close()
    if not latest:
        raise ValueError("无法从 LGDB 每日大盘确定最近交易日")
    return latest


def collect_to_lgdb(quiet: bool = False) -> Dict[str, Any]:
    rows = fetch_rows()
    trade_date = _trade_date()
    as_of_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    records: List[Dict[str, Any]] = []
    for row in rows:
        records.append(
            {
                **row,
                "trade_date": trade_date,
                "as_of_time": as_of_time,
                "source": BASE_URL,
            }
        )

    spec = spec_for("ths_hy_moneyflow")
    client = LgdbClient()
    try:
        if quiet:
            with contextlib.redirect_stdout(io.StringIO()):
                written = write_rows(client, spec, records)
        else:
            written = write_rows(client, spec, records)
        stored = client.vals_prefix(LGDB_TABLE, trade_date)
        if not isinstance(stored, list) or len(stored) != written:
            raise ValueError(f"LGDB 回读数量异常: {len(stored) if isinstance(stored, list) else type(stored)} != {written}")
        sample_codes = [records[0]["sector_code"], records[len(records) // 2]["sector_code"], records[-1]["sector_code"]]
        samples = []
        for code in sample_codes:
            value = client.get(LGDB_TABLE, trade_date, code)
            if not isinstance(value, dict) or value.get("sector_code") != code:
                raise ValueError(f"LGDB 精确回读失败: {trade_date}/{code}")
            samples.append(value)
        total_len = client.len_table(LGDB_TABLE)
    finally:
        client.close()

    logging.info("采集写入: trade_date=%s rows=%d lgdb_len=%d as_of=%s", trade_date, written, total_len, as_of_time)
    return {
        "trade_date": trade_date,
        "as_of_time": as_of_time,
        "rows": records,
        "lgdb_len": total_len,
        "samples": samples,
    }


def format_report(result: Dict[str, Any]) -> str:
    rows = result["rows"]
    inflow = sorted(rows, key=lambda row: row["net_inflow"], reverse=True)[:10]
    outflow = sorted(rows, key=lambda row: row["net_inflow"])[:10]

    def table(title: str, items: List[Dict[str, Any]]) -> List[str]:
        lines = [title, "", "| 行业 | 净额(亿) | 涨跌幅 | 领涨股 |", "|---|---:|---:|---|"]
        for row in items:
            lines.append(
                f"| {row['sector_name']} | {row['net_inflow']:.2f} | {row['change_pct']:.2f}% | {row['lead_stock']} |"
            )
        return lines

    return "\n".join(
        [
            f"数据日：{result['trade_date']}",
            f"采集时间：{result['as_of_time']}",
            f"行业数：{len(rows)}",
            "",
            *table("Top10 净流入", inflow),
            "",
            *table("Top10 净流出", outflow),
            "",
            f"来源: {BASE_URL}",
        ]
    )


def main() -> int:
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="ths_hy_moneyflow.log")
    parser = argparse.ArgumentParser(description="同花顺行业资金流采集")
    parser.add_argument("--print-report", action="store_true", help="采集后输出 14:50 报告区块")
    args = parser.parse_args()
    result = collect_to_lgdb(quiet=args.print_report)
    if args.print_report:
        print(format_report(result))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        logging.exception("同花顺行业资金流采集失败")
        sys.exit(1)
