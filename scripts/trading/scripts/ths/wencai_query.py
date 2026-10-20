#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""问财自然语言选股 CLI（thsdk 游客通道，无需登录账号）。

用法:
    python3 wencai_query.py "5日涨幅大于10%的ETF" [--limit 20]
    python3 wencai_query.py "光模块概念主力净流入前10" [--json]

能力: 自然语言转数据库查询, 支持行情/财务/资金/形态/事件/复合条件。
注意: 游客账号通道可能随时失效; 复杂查询偶发解析成资讯类, 换措辞重试。
"""
import sys, argparse, json, os

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + "/..")


def main():
    ap = argparse.ArgumentParser(description="问财自然语言选股")
    ap.add_argument("query", help="自然语言查询, 如: 5日涨幅大于10%的ETF")
    ap.add_argument("--limit", type=int, default=20, help="最多显示行数")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args()

    from thsdk import THS
    with THS() as ths:
        r = ths.wencai_nlp(args.query)
        if not r.success:
            print(f"[失败] {getattr(r, 'msg', r)}", file=sys.stderr)
            sys.exit(1)
        df = r.df
        if df is None or len(df) == 0:
            print("[无结果] 换个措辞再试（复杂查询可能解析失败）", file=sys.stderr)
            sys.exit(0)
        if args.json:
            print(df.head(args.limit).to_json(orient="records", force_ascii=False))
        else:
            cols = [c for c in df.columns if c not in (
                "MOBILE文章类别", "MOBILE溯源地址", "PC文章类别", "PC溯源地址",
                "文章ID", "文章发布时间", "文章序列号", "溯源分析", "溯源句子ID")]
            show = df[cols].head(args.limit) if cols else df.head(args.limit)
            print(show.to_string(index=False))


if __name__ == "__main__":
    main()
