#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""盘前扫描: 集合竞价异动 + 股票大单流（thsdk 游客通道）。

用法:
    python3 opening_scan.py            # 沪深竞价异动 + S10 ETF 大单
    python3 opening_scan.py --codes USZA300033,USHA600519   # 指定代码
    python3 opening_scan.py --codes USZA000063 --json

注意:
    1. 大单流(big_order_flow)仅覆盖 A 股股票, ETF/LOF 无数据(接口限制, 非bug)
    2. 竞价异动 9:15-9:30 跑效果最好, 盘中也有当日累计异动
    3. 游客通道可能随时失效, 失效则大单/异动为空
建议: 9:15-9:30 竞价阶段跑效果最好。游客通道可能失效, 失效则退出码 2。
"""
import sys, os, argparse, time, json

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + "/..")

S10 = ["USHA511880", "USHA518880", "USHA513100", "USHA513310", "USHA588000",
       "USZA159915", "USZA159985", "USZA160723", "USZA513290", "USZA501225"]


def main():
    ap = argparse.ArgumentParser(description="盘前竞价异动+大单扫描")
    ap.add_argument("--codes", default="", help="逗号分隔 THS 代码, 默认 S10")
    ap.add_argument("--top", type=int, default=15, help="异动最多显示条数")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    from thsdk import THS
    codes = [c.strip() for c in args.codes.split(",") if c.strip()] or S10

    out = {"auction": [], "big_order": {}}
    with THS() as ths:
        # 1. 竞价异动: 沪深两市
        for mkt, label in (("USHA", "沪市"), ("USZA", "深市")):
            r = ths.call_auction_anomaly(mkt)
            data = r.data if r.success else None
            if isinstance(data, list) and data:
                for e in data[:args.top]:
                    if isinstance(e, dict):
                        out["auction"].append(
                            {"市场": label, "代码": e.get("代码", ""),
                             "名称": e.get("名称", ""),
                             "异动类型": e.get("异动类型1", "")})
            else:
                out.setdefault("errors", []).append(f"{label}竞价异动失败")
        # 2. 大单流: 逐代码
        for c in codes:
            time.sleep(0.3)  # 避免触发限流
            r = ths.big_order_flow(c)
            data = r.data if r.success else None
            if isinstance(data, list) and data:
                out["big_order"][c] = data[:5]
            else:
                out["big_order"][c] = []

    if args.json:
        print(json.dumps(out, ensure_ascii=False, default=str, indent=1))
        return

    print("=== 集合竞价异动 ===")
    for e in out["auction"]:
        print(f"  {e['市场']} {e['代码'][4:]} {e['名称']}: {e['异动类型']}")
    if not out["auction"]:
        print("  (无)")
    print("\n=== 大单流(前5笔) ===")
    for c, rows in out["big_order"].items():
        if rows:
            r0 = rows[0]
            print(f"  {c}: {len(rows)}笔 最新方向={r0.get('成交方向')} "
                  f"金额={r0.get('总金额')}")
        else:
            print(f"  {c}: 无数据")


if __name__ == "__main__":
    main()
