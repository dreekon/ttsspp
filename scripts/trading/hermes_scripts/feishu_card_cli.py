#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
feishu_card_cli.py — shell 脚本调用的卡片发送 CLI

用法：
    echo "内容" | python3 feishu_card_cli.py --title "标题"
    echo "内容" | python3 feishu_card_cli.py --title "标题" --chat oc_xxx
    echo "内容" | python3 feishu_card_cli.py --title "标题" --user ou_xxx
"""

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
import sys, os, argparse

sys.path.insert(0, TSP_HOME + "/scripts/trading/scripts")
from feishu_card_sender import send_card

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--title", default=None, help="卡片标题")
    parser.add_argument("--template", default="blue", help="颜色模板")
    parser.add_argument("--chat", default=None, help="群聊 chat_id（覆写默认目标）")
    parser.add_argument("--user", default=None, help="用户 open_id（覆写默认目标）")
    args = parser.parse_args()

    text = sys.stdin.read().strip()
    if not text:
        sys.exit(0)

    ok, resp = send_card(
        text,
        title=args.title,
        template=args.template,
        chat_id=args.chat,
        user_id=args.user,
    )
    if ok:
        sys.exit(0)
    else:
        print(f"发送失败: {resp}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
