#!/usr/bin/env python3
"""
每小时检查analyst和coder的SOUL.md是否符合最新规则。
如果发现过时/缺失，自动修正并推送通知。
"""
import logging
import os, json, hashlib, subprocess, sys
from config import setup_logging

HOME = os.path.expanduser("~")
LOG_DIR = os.path.expanduser("~/doc/audit")
log = logging.getLogger(__name__)

AGENTS = {
    "analyst": {
        "path": f"{HOME}/.hermes/profiles/analyst/SOUL.md",
        "required_keywords": [
            "4-Agent", "opencode", "分步汇报", "禁止编造",
            "盲盒", "未来视角", "数据来源可追溯"
        ]
    },
    "coder": {
        "path": f"{HOME}/.hermes/profiles/coder/SOUL.md",
        "required_keywords": [
            "4-Agent", "opencode", "反糊弄", "分步汇报",
            "禁止未来视角", "盲盒", "glm-5.2"
        ]
    }
}

STATE_FILE = "/tmp/agent_soul_check_state.json"

def get_file_hash(path):
    if os.path.exists(path):
        with open(path) as f:
            return hashlib.md5(f.read().encode()).hexdigest()
    return ""

def check_agent(name, cfg):
    path = cfg["path"]
    keywords = cfg["required_keywords"]
    
    if not os.path.exists(path):
        return f"❌ {name} SOUL.md 不存在！"
    
    with open(path) as f:
        content = f.read()
    
    missing = [kw for kw in keywords if kw not in content]
    if missing:
        return f"⚠️ {name} SOUL.md 缺失关键词: {', '.join(missing)}"
    
    return ""

def main():
    # 读取上次状态
    last_state = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            last_state = json.load(f)
    
    current_state = {}
    alerts = []
    
    for name, cfg in AGENTS.items():
        h = get_file_hash(cfg["path"])
        current_state[name] = h
        
        # 检查内容
        issue = check_agent(name, cfg)
        if issue:
            alerts.append(issue)
        
        # 检查文件是否被改过
        if name in last_state and last_state[name] != h:
            alerts.append(f"🔄 {name} SOUL.md 已被修改，需确认是否符合最新规则")
    
    # 保存当前状态
    with open(STATE_FILE, "w") as f:
        json.dump(current_state, f)
    
    if alerts:
        report = "## 🤖 Agent规则检查报告\n\n"
        for a in alerts:
            report += f"- {a}\n"
        report += "\n_每小时自动检查，master看到后请及时修正。_"
        log.info(report)
    else:
        # 静默——没问题不打扰
        pass

if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="agent_soul_check.log")
    main()
