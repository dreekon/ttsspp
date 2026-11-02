#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同花顺本地自选股 -> LGDB 同花顺自选 表 同步。

数据源: ths/ths_watchlist_export.py 解析同花顺 mac 客户端本地 cloud_store 缓存
(~/Library/Containers/cn.com.10jqka.macstockPro/Data/Documents/cloud_store/
 blockstock_*/public/*.dat, 二进制 plist, 客户端运行期间分钟级刷新)。

写入: LGDB (10.10.10.10:7899) 表 `同花顺自选`,
key = group_id:code, value = {group_id, group_name, code, updated_at}。
全量替换语义: 写入最新导出(同 key 覆盖), 再删除已从客户端消失的旧 key
(防止移出的股票残留)。--keep-stale 可跳过删除。

用法:
    scripts/.venv/bin/python scripts/sync_watchlist_lgdb.py            # 同步
    scripts/.venv/bin/python scripts/sync_watchlist_lgdb.py --dry-run  # 只对比不写
"""
import argparse
import datetime
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lgdb_client import make_client  # noqa: E402
from lgdb_schema import CUSTOM_TABLES  # noqa: E402

SPEC = next(t for t in CUSTOM_TABLES if t.duckdb_table == "ths_watchlist")
TABLE = SPEC.lgdb_name  # 同花顺自选

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EXPORT_SCRIPT = os.path.join(BASE_DIR, "ths", "ths_watchlist_export.py")
VENV_PY = os.path.join(BASE_DIR, ".venv", "bin", "python")

FUND_PREFIXES = ("51", "58", "50", "15", "16", "56")


def load_export():
    """跑导出脚本拿当前自选股 JSON(子进程隔离, stdout=JSON, stderr=统计)。"""
    r = subprocess.run([VENV_PY, EXPORT_SCRIPT],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("导出失败: " + (r.stderr or "")[-500:])
    return json.loads(r.stdout)


def clean_code(c):
    """清洗客户端缓存里的脏代码: 剥市场前缀, 只留 6 位数字。"""
    c = str(c).strip()
    low = c.lower()
    for p in ("sh", "sz", "bj", "of"):
        if low.startswith(p) and len(c) > 2:
            c = c[2:]
            break
    digits = "".join(ch for ch in c if ch.isdigit())
    return digits if len(digits) == 6 else None


def now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true",
                    help="只对比, 不写不删")
    ap.add_argument("--keep-stale", action="store_true",
                    help="不删除 LGDB 中已从客户端消失的旧 key")
    args = ap.parse_args()

    data = load_export()
    groups = data["groups"]
    ts = now_str()

    # 组装新行: (key2, value) ; key1=group_id, key2=code
    new_entries = {}
    skipped = []
    for g in groups:
        gid = str(g["id"])
        for raw in g["codes"]:
            code = clean_code(raw)
            if code is None:
                skipped.append((gid, raw))
                continue
            if code.startswith(FUND_PREFIXES):
                pass  # 基金/ETF 也保留, 自选分组本身含 ETF 组
            value = {
                "group_id": g["id"],
                "group_name": g["name"],
                "code": code,
                "updated_at": ts,
            }
            new_entries[gid + ":" + code] = value

    client = make_client()
    old_paths = set(client.keys(TABLE, "*"))
    new_paths = {TABLE + ":" + k for k in new_entries}
    added = new_paths - old_paths
    removed = old_paths - new_paths
    same = len(new_paths & old_paths)

    print("导出时间: {0}".format(data.get("exported_at")))
    print("分组: {0} 组, 清洗后 {1} 行(脏码剔除 {2} 行)".format(
        len(groups), len(new_entries), len(skipped)))
    if skipped:
        print("  脏码样例: {0}".format(skipped[:5]))
    print("LGDB 对比: 已存在 {0} | 新增 {1} | 消失待删 {2}".format(
        same, len(added), len(removed)))
    if added:
        print("  新增样例: {0}".format(sorted(added)[:8]))
    if removed:
        print("  消失样例: {0}".format(sorted(removed)[:8]))

    if args.dry_run:
        print("[DRY-RUN] 未写入。")
        return

    # 1) 写入(同 key 覆盖)
    entries = []
    for k, value in new_entries.items():
        parts = k.split(":", 1)
        entries.append({"table": TABLE, "keys": parts, "value": value})
    for start in range(0, len(entries), 200):
        client.mset(entries[start:start + 200])
    print("写入完成: {0} 行".format(len(entries)))

    # 2) 删除客户端已消失的旧 key
    if removed and not args.keep_stale:
        stale = [p[len(TABLE) + 1:] for p in removed]
        for start in range(0, len(stale), 200):
            client.delete(TABLE, *stale[start:start + 200])
        print("删除旧 key: {0} 个".format(len(stale)))
    elif removed:
        print("[--keep-stale] 保留旧 key {0} 个未删".format(len(removed)))

    # 3) 回读核对
    final_len = client.len_table(TABLE)
    expect = len(new_paths | (old_paths - new_paths) if args.keep_stale
                 else new_paths)
    print("回读: LGDB {0} len={1} (期望 {2})".format(
        TABLE, final_len, expect))
    if final_len != expect:
        print("[FAIL] 回读数不符")
        sys.exit(1)
    print("[OK] 同花顺自选 同步完成")


if __name__ == "__main__":
    main()
