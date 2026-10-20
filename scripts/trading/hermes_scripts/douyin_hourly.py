#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抖音财经up主视频 → 豆包批量分析（每小时 cron，no_agent）
- 读 douyin-analyses/latest-discovery.json 的未解析视频
- 逐条拿分享短链 → 投喂豆包(第一段) → 落盘 md → mark-seen → build_index
- stdout 输出分析摘要（有产出才发群）；无新视频时静默（空输出）
- 豆包登录态失效：输出错误提示（需人工 node scripts/doubao_bridge.mjs login 扫码）
"""
import json, os, subprocess, sys, time, datetime, glob, shutil, re

PROJ = os.path.expanduser('~/projects/douyin-doubao-analyzer')
ANALYSES = os.path.join(PROJ, 'douyin-analyses')
DISCOVERY = os.path.join(ANALYSES, 'latest-discovery.json')
STATE = os.path.join(ANALYSES, '.discovery-state.json')
# 分析报告同步副本目录（Obsidian vault stock 子目录）
OBSIDIAN_STOCK_DIR = os.path.expanduser('~/Drive/documents/obsidian/home/stock/analyzer')
# 运行日志（每次执行追加，供 cron 后排查"上次做了什么/错在哪"）
LOG_DIR = os.path.join(os.path.expanduser('~/.hermes/scripts/logs'))
LOG_FILE = os.path.join(LOG_DIR, 'douyin_hourly.log')

def log(msg):
    print(msg, flush=True)

# 内容过滤：只存交易/行情/教程类；闲谈/打卡/个人生活类跳过（用户要求 2026-08-16）
SKIP_KEYWORDS = ['戒烟', '闲聊', '打卡', 'vlog', 'Vlog', '日常', '吃饭', '遛狗', '带娃', '二胎', '搬家', '体检', '生活']

def is_skippable(title, summary_text):
    """判断是否闲谈类：标题或内容命中跳过词 → True（不落盘）"""
    t = (title or '') + ' ' + (summary_text or '')[:200]
    for kw in SKIP_KEYWORDS:
        if kw in t:
            return True
    return False

def flog(msg):
    """写入运行日志文件（每次执行一条，带时间戳），同时 stdout"""
    ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f'[{ts}] {msg}'
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass
    log(line)

def cleanup_chrome_profiles():
    """启动自检：清理可能残留的 Chrome/Chrome for Testing 进程和 Singleton 锁文件。
    豆包/抖音 Playwright 持久化 context 若上次异常退出，会留下 SingletonLock 死锁，
    导致后续所有 launchPersistentContext 报 'Target page, context or browser has been closed' /
    '正在现有的浏览器会话中打开'。必须每次运行前清掉。"""
    flog('启动自检：清理残留 Chrome 进程与锁…')
    for profile in ['.doubao-profile', '.douyin-profile']:
        prof_dir = os.path.join(PROJ, profile)
        # 1) 杀占用该 profile 的 Chrome for Testing 进程
        try:
            r = subprocess.run(['pgrep', '-f', profile], capture_output=True, text=True, timeout=15)
            pids = [p for p in r.stdout.split() if p.isdigit()]
            for pid in pids:
                try:
                    os.kill(int(pid), 15)  # SIGTERM
                    flog(f'  已终止残留进程 {pid}（{profile}）')
                except (ProcessLookupError, PermissionError):
                    pass
        except Exception:
            pass
        # 2) 删 Singleton 锁文件（死锁时指向不存在的 pid）
        for lock in ['SingletonLock', 'SingletonCookie', 'SingletonSocket']:
            p = os.path.join(prof_dir, lock)
            if os.path.islink(p) or os.path.exists(p):
                try:
                    os.remove(p)
                    flog(f'  已清理锁 {profile}/{lock}')
                except Exception:
                    pass
    time.sleep(1)

def tail_log(n=15):
    """返回最近 n 行运行日志（供异常时诊断上下文）"""
    try:
        if not os.path.exists(LOG_FILE):
            return '（无历史日志）'
        lines = open(LOG_FILE, encoding='utf-8').read().strip().split('\n')
        return '\n'.join(lines[-n:])
    except Exception:
        return '（日志读取失败）'

def get_unparsed():
    """读 discovery 缓存，返回未解析视频列表 [(vid, title, url)]
    过滤规则：只看最近24小时内发布的（时间窗口），老旧历史内容不管；已落盘分析的不管；已 mark-seen 的不管"""
    if not os.path.exists(DISCOVERY):
        return None, 'discovery缓存不存在，先手动跑一次 discover'
    d = json.load(open(DISCOVERY))
    videos = d.get('unparsed_videos', []) or d.get('new_videos', [])
    # 去重1：已 mark-seen 的不算（闲谈类不落盘 md，必须靠 seen 挡，否则每小时重复投喂豆包）
    seen_ids = set()
    if os.path.exists(STATE):
        try:
            s = json.load(open(STATE))
            seen_ids = set((s.get('seen') or {}).keys())
        except Exception:
            pass
    # 去重2：已落盘的不算
    parsed_ids = set()
    for f in glob.glob(os.path.join(ANALYSES, '*.md')):
        if 'INDEX' in f or f.startswith('_raw'):
            continue
        try:
            content = open(f, encoding='utf-8').read()
            for line in content.split('\n'):
                if line.startswith('video_id:'):
                    parsed_ids.add(line.split(':', 1)[1].strip())
                    break
        except Exception:
            pass
    # 时间窗口：只看最近 24 小时内发布的（published_ts 毫秒时间戳）
    now_ms = time.time() * 1000
    window_ms = 24 * 3600 * 1000
    todo = []
    for v in videos:
        vid = str(v.get('video_id'))
        if vid in parsed_ids or vid in seen_ids:
            continue
        ts = v.get('published_ts')
        if ts is None:
            continue  # 无发布时间，跳过（避免分析无法确认时效的旧视频）
        try:
            ts = float(ts)
        except (TypeError, ValueError):
            continue
        if now_ms - ts > window_ms:
            continue  # 超过24h的旧视频，不管
        todo.append(v)
    return todo, None

def get_share_links(vids):
    """用 Playwright 批量拿 iesdouyin 分享短链（抖音登录态）"""
    if not vids:
        return {}
    # playwright-core 绝对 require 路径（临时 JS 落在 scripts/ 且该目录 package.json 是 "type":"module"，
    # 必须用 .cjs 后缀 + 绝对路径，否则 node 报 require is not defined / MODULE_NOT_FOUND）
    _pw = os.path.join(PROJ, 'scripts', 'node_modules', 'playwright-core', 'index.js')
    js = f'''
const {{ chromium }} = require({json.dumps(_pw)});
const fs = require('fs');
(async () => {{
  const ctx = await chromium.launchPersistentContext('../.douyin-profile', {{ headless: true }});
  const page = ctx.pages()[0] ?? await ctx.newPage();
  await page.goto('https://www.douyin.com/', {{ waitUntil: 'domcontentloaded', timeout: 30000 }});
  await page.waitForTimeout(2500);
  const ids = {json.dumps(vids)};
  const out = {{}};
  for (const vid of ids) {{
    try {{
      const detail = await page.evaluate(async (vid) => {{
        const url = 'https://www.douyin.com/aweme/v1/web/aweme/detail/?device_platform=webapp&aid=6383&channel=channel_pc_web&aweme_id=' + vid + '&pc_client_type=1&version_code=170400&version_name=170400&cookie_enabled=true&platform=PC';
        const r = await fetch(url, {{ headers: {{ 'Referer': 'https://www.douyin.com/', 'Accept': 'application/json' }} }});
        const j = await r.json();
        const a = j.aweme_detail || {{}};
        return {{ share_url: (a.share_info?.share_url||'').split('?')[0], author: a.author?.nickname || '', desc: (a.desc||'').slice(0,80) }};
      }}, vid);
      out[vid] = detail;
    }} catch(e) {{ out[vid] = {{ error: e.message }}; }}
    await page.waitForTimeout(500);
  }}
  fs.writeFileSync('/tmp/douyin_share_links.json', JSON.stringify(out));
  await ctx.close();
}})().catch(e => {{ console.error('FATAL', e.message); process.exit(1); }});
'''
    node_script = os.path.join(PROJ, 'scripts', f'douyin_links_{int(time.time())}.cjs')
    with open(node_script, 'w') as f:
        f.write(js)
    try:
        r = subprocess.run(['node', node_script], cwd=os.path.join(PROJ, 'scripts'),
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            log(f'[ERROR] 分享短链获取失败: {r.stderr[-200:]}')
            flog(f'  [ERROR] 分享短链获取失败: {r.stderr[-200:]}')
            return {}
        return json.load(open('/tmp/douyin_share_links.json'))
    except Exception as e:
        log(f'[ERROR] 分享短链异常: {e}')
        return {}
    finally:
        os.remove(node_script)

def send_step1(share_url):
    """投喂第一段，返回回复文本；失败返回 None"""
    step1 = os.path.join(PROJ, 'step1.md')
    out1 = os.path.join(PROJ, 'step1-answer.md')
    if os.path.exists(out1):
        os.remove(out1)
    with open(step1, 'w') as f:
        f.write(f'请详细记录这条抖音视频的内容（不要只给简短总结）：尽量保留视频原话、关键数字、步骤、案例和结论，按视频顺序列出要点，800 字左右。\n\n{share_url}\n')
    try:
        r = subprocess.run(['node', 'scripts/doubao_bridge.mjs', 'send', '--file', 'step1.md', '--out', 'step1-answer.md'],
                           cwd=PROJ, capture_output=True, text=True, timeout=280)
        if '未登录' in r.stdout or '登录态已失效' in r.stdout:
            return 'LOGIN_FAIL'
        # 豆包风控：人机验证弹窗（无"验证"字样也可能，如"在卧室能看到的家具或生活用品"）
        if '人机验证' in r.stdout or '验证弹窗' in r.stdout or '安全验证' in r.stdout or '请手动完成' in r.stdout:
            return 'CAPTCHA'
        if not os.path.exists(out1):
            # 诊断：把 doubao_bridge 的输出存日志，区分"页面结构变化"vs"超时"
            diag = (r.stdout or '')[-300:].replace('\n', ' | ')
            flog(f'  豆包未产出回复 → 失败诊断: {diag}')
            return None
        return open(out1, encoding='utf-8').read().strip()
    except subprocess.TimeoutExpired:
        flog('  豆包投喂超时(280s)')
        return None

def save_report(vid, author, title, raw_content):
    """整理落盘 md（front-matter 英文键）"""
    # 提取核心要点：截取 raw 的前 3-5 个要点
    points = []
    for line in raw_content.split('\n'):
        line = line.strip()
        if not line:
            continue
        # 抓带数字/结论的句子
        if any(k in line for k in ['原话', '结论', '要点', '第一', '核心', '风险', '仓位', '建议', '逻辑']):
            points.append(line[:100])
        if len(points) >= 6:
            break
    if not points:
        points = [raw_content[:200]]
    summary = raw_content[:150].replace('\n', ' ')
    now = datetime.datetime.now().strftime('%Y-%m-%d')
    slug = (title or '未命名').split('：')[0][:20].replace(' ', '').replace('/', '-') or 'untitled'
    fname = f"{now.replace('-','')}-{vid}-{slug}.md"
    content = f"""---
source: https://www.douyin.com/video/{vid}
video_id: {vid}
title: {title}
author: {author}
analyzed_at: {now}
scenes: 视频总结
tool: 豆包网页版（免费，抖音账号登录）
status: 豆包深度解析成功
---

# {title}（{author}）

> 由豆包基于抖音视频内容生成，关键事实建议与视频原文复核。

## 一句话概括

{summary}

## 核心要点

"""
    for p in points:
        content += f"- {p}\n"
    content += """
## 对 S10 体系的参考

- 内容为外部博主观点，**未经回测验证**，仅作信息参考
- 涉及具体标的/板块的观点，若需纳入策略须先数据验证（StockDB + 回测）

> 风险提示：以上为视频观点整理，不构成投资建议。股市有风险，投资需谨慎。
"""
    with open(os.path.join(ANALYSES, fname), 'w', encoding='utf-8') as f:
        f.write(content)
    return fname

def main():
    # 启动自检：清理残留 Chrome 进程与锁（上次异常退出会留 Singleton 死锁 → 本次全部失败）
    flog('===== douyin-analyzer 开始 =====')
    cleanup_chrome_profiles()
    # 刷新 discover 缓存：每 6 小时一次（防抖音风控），分析每小时跑
    STATE_TS = os.path.join('/tmp', 'douyin_discover_last.txt')
    last = 0
    if os.path.exists(STATE_TS):
        try:
            last = float(open(STATE_TS).read().strip())
        except Exception:
            pass
    if time.time() - last > 6 * 3600:
        try:
            # discover 输出写入 latest-discovery.json（否则 get_unparsed 永远读旧缓存，抓不到新视频）
            env = {**os.environ, 'DOUYIN_DISCOVER_OUT': DISCOVERY}
            r = subprocess.run(['node', 'scripts/douyin_discover.mjs', 'discover', '--interval', '0'],
                               cwd=PROJ, env=env, capture_output=True, text=True, timeout=180)
            open(STATE_TS, 'w').write(str(time.time()))
            # discover 输出 JSON（含 skipped 时也读缓存）
        except subprocess.TimeoutExpired:
            log('[douyin-analyzer] discover 超时，用旧缓存')

    todo, err = get_unparsed()
    if err:
        log(f'[douyin-analyzer] {err}')
        return
    if not todo:
        # 无 24h 窗口内新视频，静默（空输出）
        return
    # 限制单次条数
    cfg = json.load(open(os.path.join(PROJ, 'config/creators.json')))
    max_run = cfg.get('max_per_run', 10)
    todo = todo[:max_run]

    vids = [str(v['video_id']) for v in todo]
    log(f'[douyin-analyzer] 发现 {len(todo)} 条未解析视频，开始批量分析...')
    flog(f'发现 {len(todo)} 条未解析视频，开始批量分析')
    links = get_share_links(vids)

    analyzed = []
    failed = []
    for v in todo:
        vid = str(v['video_id'])
        title = v.get('title') or '未命名'
        share = links.get(vid, {})
        share_url = share.get('share_url', '')
        author = share.get('author', '未知')
        if not share_url:
            failed.append(vid)
            continue
        resp = send_step1(share_url)
        if resp == 'LOGIN_FAIL':
            log('[douyin-analyzer] ⚠️ 豆包登录态失效！请手动执行: node scripts/doubao_bridge.mjs login 扫码登录')
            flog('  豆包登录态失效，中止本轮')
            break
        if resp == 'CAPTCHA':
            # 豆包风控弹验证：暂停本轮，避免反复重试加剧风控
            log('[douyin-analyzer] ⚠️ 豆包弹出人机验证（风控）！请打开豆包网页手动完成验证，或降低触发频率。本轮暂停，剩余视频下次再试。')
            flog('  豆包人机验证弹窗（风控），中止本轮避免加剧风控')
            break
        if not resp or len(resp) < 150:
            failed.append(vid)
            flog(f'  失败: {author} | {title[:30]}（豆包回复缺失/过短）')
            continue
        # 内容过滤：闲谈/生活类不落盘（用户要求；已分析过的不重复分析，但要记录避免浪费额度）
        if is_skippable(title, resp):
            log(f'  ⏭️ 跳过闲谈类: {author} | {title[:30]}')
            analyzed.append((vid, author, title, len(resp)))
            continue
        fname = save_report(vid, author, title, resp)
        analyzed.append((vid, author, title, len(resp)))
        log(f'  ✅ {author} | {title[:30]} ({len(resp)}字) → {fname}')
        # 同步副本到 Obsidian stock 目录
        try:
            os.makedirs(OBSIDIAN_STOCK_DIR, exist_ok=True)
            src = os.path.join(ANALYSES, fname)
            dst = os.path.join(OBSIDIAN_STOCK_DIR, fname)
            shutil.copy2(src, dst)
        except Exception as e:
            log(f'  ⚠️ Obsidian同步失败: {e}')
        time.sleep(35)  # 控制节奏防限流

    # mark-seen 已成功的
    if analyzed:
        ids = ','.join(v[0] for v in analyzed)
        subprocess.run(['node', 'scripts/douyin_discover.mjs', 'mark-seen', '--ids', ids],
                       cwd=PROJ, capture_output=True, timeout=60)
    # build_index
    subprocess.run(['node', 'scripts/build_index.mjs'], cwd=PROJ, capture_output=True, timeout=60)

    # 输出摘要（发群）
    if analyzed:
        log('')
        log('📊 豆包分析完成 ' + datetime.datetime.now().strftime('%m-%d %H:%M'))
        for vid, author, title, n in analyzed:
            log(f'- **{author}**｜{title[:40]}（{n}字）')
        if failed:
            log(f'⚠️ 失败 {len(failed)} 条: {",".join(failed[:5])}')
        flog(f'完成: 成功 {len(analyzed)} 条，失败 {len(failed)} 条')
    elif failed:
        flog(f'本轮全部失败 {len(failed)} 条（未落盘，下次重试）')
    else:
        flog('无待分析视频（静默）')

if __name__ == '__main__':
    main()
