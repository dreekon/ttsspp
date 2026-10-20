#!/usr/bin/env python3
"""
每日财经早报 — 通过 opencli 抓取 tophub 财经热榜 + 整合本地市场数据
用法: python3 daily_finance_briefing.py
输出: 结构化财经早报文本
"""
import subprocess, json, sys, os, time, tempfile, base64, re
from datetime import datetime
import logging
from config import setup_logging
from retry_utils import requests_post as _retry_post

log = logging.getLogger(__name__)
LOG_DIR = os.path.expanduser("~/doc/audit")

OPENCLI_SESSION = "yp9jcaan"
TOPHUB_FINANCE = "https://tophub.today/c/finance"

def run_opencli(cmd, timeout=30):
    """执行 opencli 命令并返回 JSON"""
    try:
        result = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=timeout
        )
        if result.returncode != 0:
            return {"error": result.stderr.strip()}
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError:
            return {"text": result.stdout.strip()}
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    except Exception as e:
        return {"error": str(e)}

def solve_captcha():
    """解决 tophub 验证码"""
    # 1. 截图
    cap_file = tempfile.mktemp(suffix=".png")
    subprocess.run(
        f'opencli browser {OPENCLI_SESSION} screenshot {cap_file}',
        shell=True, capture_output=True, timeout=15
    )
    
    # 2. 用 kimi 视觉模型识别
    try:
        api_key = os.environ.get("ARK_API_KEY", "")
        if not api_key:
            # 尝试从 .env 读取
            env_path = os.path.expanduser("~/.hermes/.env")
            if os.path.exists(env_path):
                for line in open(env_path):
                    if line.startswith("ARK_API_KEY="):
                        api_key = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
        
        if not api_key:
            return None
        
        # 读取截图并转 base64
        with open(cap_file, "rb") as f:
            img_b64 = base64.b64encode(f.read()).decode()
        
        req_body = json.dumps({
            "model": "kimi-k2.6",
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
                    {"type": "text", "text": "What are the exact captcha characters in this image? The captcha is in the center of a dark card. Reply with ONLY the characters, nothing else. No spaces."}
                ]
            }],
            "max_tokens": 20,
            "temperature": 0
        })
        
        text = _retry_post(
            "https://ark.cn-beijing.volces.com/api/coding/v3/chat/completions",
            data=req_body.encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}"
            },
            timeout=15,
            retries=2,
        )
        if text is None:
            return None
        result = json.loads(text)
        captcha = result["choices"][0]["message"]["content"].strip()
        return captcha
    except Exception as e:
        log.warning(f"  [captcha solve error: {e}]")
        return None
    finally:
        if os.path.exists(cap_file):
            os.unlink(cap_file)

def fetch_finance_news():
    """获取财经热榜"""
    # 1. 打开页面
    log.info("[1/4] 打开 tophub 财经...")
    result = run_opencli(f'opencli browser {OPENCLI_SESSION} open "{TOPHUB_FINANCE}"')
    if "error" in result:
        log.error(f"  open error: {result}")
        return None
    
    time.sleep(3)
    
    # 2. 检查是否需要验证码
    state = run_opencli(f"opencli browser {OPENCLI_SESSION} state")
    state_text = str(state)
    
    if "安全验证" in state_text and "captchaImg" in state_text:
        log.info("  [检测到验证码，尝试识别...]")
        
        for attempt in range(3):
            captcha = solve_captcha()
            if not captcha or len(captcha) < 3:
                log.warning(f"  第{attempt+1}次识别失败，刷新...")
                run_opencli(f'opencli browser {OPENCLI_SESSION} click "#refreshBtn"')
                time.sleep(1)
                continue
            
            log.info(f"  识别结果: {captcha}")
            run_opencli(f'opencli browser {OPENCLI_SESSION} type "#captchaCode" "{captcha}"')
            run_opencli(f'opencli browser {OPENCLI_SESSION} click "#submitBtn"')
            time.sleep(3)
            
            state2 = run_opencli(f"opencli browser {OPENCLI_SESSION} state")
            if "安全验证" not in str(state2) or "验证码错误" not in str(state2):
                log.info("  ✓ 验证通过")
                break
            else:
                log.warning(f"  验证码错误，重试...")
                run_opencli(f'opencli browser {OPENCLI_SESSION} click "#refreshBtn"')
                time.sleep(1)
        else:
            log.warning("  ✗ 验证码解决失败，跳过")
    
    # 3. 滚动加载内容
    log.info("[2/4] 滚动加载...")
    for _ in range(5):
        run_opencli(f"opencli browser {OPENCLI_SESSION} scroll down")
        time.sleep(0.5)
    
    # 4. 获取页面状态
    log.info("[3/4] 提取内容...")
    state = run_opencli(f"opencli browser {OPENCLI_SESSION} state")
    
    # 5. 解析标题
    log.info("[4/4] 解析热榜...")
    state_str = str(state)
    
    # 提取标题：匹配 <span>数字</span> 后面的 <span>标题文本</span> 模式
    # 或者直接匹配链接文本
    news_items = []
    
    # 方法1: 找链接文本中的标题
    link_pattern = re.findall(r'<a[^>]*href="[^"]*"[^>]*>\s*<div[^>]*>.*?<span>(.*?)</span>', state_str, re.DOTALL)
    
    # 方法2: 直接从 state 文本中提取有意义的中文标题
    lines = state_str.split('\n')
    for line in lines:
        stripped = line.strip()
        # 过滤掉短标签和纯数字
        if len(stripped) > 15 and len(stripped) < 120:
            # 包含中文且不是 HTML 标签
            if re.search(r'[\u4e00-\u9fff]', stripped) and not stripped.startswith('<'):
                # 排除页面框架文本
                if not any(kw in stripped for kw in ['验证码', '安全验证', '确认', '请输入', '今日热榜', 'src=', 'href=', 'url:', 'title:', 'viewport:', 'scroll:', 'interactive:', '更多作品']):
                    news_items.append(stripped)
    
    # 去重
    seen = set()
    unique_items = []
    for item in news_items:
        if item not in seen:
            seen.add(item)
            unique_items.append(item)
    
    return unique_items[:30]

def generate_briefing(news_items):
    """生成早报"""
    now = datetime.now()
    lines = []
    lines.append("━" * 50)
    lines.append(f"  📰 每日财经早报 · {now.strftime('%Y-%m-%d %A')}")
    lines.append("━" * 50)
    
    if not news_items:
        lines.append("\n⚠️ 未能获取今日财经热榜数据")
        return "\n".join(lines)
    
    lines.append(f"\n📊 今日财经热榜 TOP {len(news_items)}:\n")
    
    for i, item in enumerate(news_items, 1):
        # 清理文本
        clean = item.strip()
        if clean:
            lines.append(f"  {i:2d}. {clean}")
    
    lines.append("\n" + "━" * 50)
    lines.append(f"  数据源: tophub.today/c/finance")
    lines.append(f"  生成时间: {now.strftime('%Y-%m-%d %H:%M')}")
    lines.append("━" * 50)
    
    return "\n".join(lines)

if __name__ == "__main__":
    setup_logging(level=logging.INFO, log_dir=LOG_DIR, log_name="daily-finance-briefing.log")
    news = fetch_finance_news()
    print(generate_briefing(news))