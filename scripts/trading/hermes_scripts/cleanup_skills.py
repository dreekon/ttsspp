#!/usr/bin/env python3
"""
SKILL.md 自动瘦身脚本 · 每周一凌晨运行
=========================================
逻辑：
1. 扫描 ~/.hermes/skills/ 下所有 SKILL.md
2. 跳过 bundled 和 hub-installed 的官方 skill
3. 对每个文件做合并去重、删除过期内容
4. 清理 .skills_prompt_snapshot.json（移除已禁用 skill）
5. 输出瘦身报告 → 飞书群

Token估算：字符数 ÷ 4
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

import os
import json
import re
import shutil
from datetime import date
from pathlib import Path

# ── 配置 ──
SKILLS_DIR = os.path.expanduser("~/.hermes/skills")
BACKUP_BASE = os.path.expanduser("~/.hermes/skills_backup")
CONFIG_PATH = os.path.expanduser("~/.hermes/config.yaml")
TODAY = date.today().isoformat()

# 官方 bundled skill 目录（不处理）
OFFICIAL_CATEGORIES = {
    "apple", "creative", "data-science", "delegation", "devops", "email",
    "evaluation", "github", "inference", "media", "mlops", "models",
    "note-taking", "productivity", "research", "smart-home", "social-media",
    "tool-usage", "autonomous-ai-agents",
}

# frontmatter 豁免（这些分类/名称的 skill 用内部格式约定，无标准 frontmatter 是正常的）
FM_EXEMPT_NAMES = {"notes", "knowledge-base", "ima-content", "ima-upload",
                   # Hermes 插件自带 skill（无 YAML frontmatter，正常）
                   "humanizer", "apikey-image-gen", "hyperframes", "remotion",
                   "computer-use", "grok-image-to-video", "browser-automation-opencli",
                   "multi-model-vision", "volcengine-mcp-integration"}

# ── 解析 disabled 列表 ──
def parse_disabled():
    disabled = set()
    if not os.path.exists(CONFIG_PATH):
        return disabled
    with open(CONFIG_PATH) as f:
        lines = f.readlines()
    in_disabled = False
    for line in lines:
        if line.strip() == "disabled:":
            in_disabled = True
            continue
        if in_disabled:
            if line.strip().startswith("- "):
                disabled.add(line.strip()[2:].strip())
            else:
                in_disabled = False
    return disabled

# ── 读取 SKILL.md ──
def read_skill(path):
    with open(path, encoding="utf-8") as f:
        return f.read()

def write_skill(path, content):
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)

# ── 清理规则 ──
def clean_skill_content(content, name):
    """对 SKILL.md 内容执行瘦身"""
    if not content.strip():
        return content, 0, 0
    
    original = content
    removed_count = 0
    merged_count = 0
    
    lines = content.split('\n')
    new_lines = []
    i = 0
    
    # 标记是否在 YAML frontmatter 中
    in_frontmatter = False
    frontmatter_done = False
    
    # 标记是否在需删除的段落中
    skip_section = False
    skip_depth = 0  # 标题级别
    
    # 删除模式：section 标题
    delete_section_headers = [
        r'^#{1,4}\s*(历史事件记录|变更记录|Changelog|History|Patch\s*Log|Debug\s*Log|Session\s*Notes|经验教训|修复记录)',
        r'^#{1,4}\s*.*(已废弃|Deprecated|Superseded|不再需要)',
    ]
    
    # 删除模式：条目开头
    delete_entry_prefixes = [
        r'^[-*\s]*已修复[：:]\s*',
        r'^[-*\s]*Fixed[：:]\s*',
        r'^[-*\s]*Resolved[：:]\s*',
        r'^[-*\s]*之前失败[：:]\s*',
        r'^[-*\s]*教训[：:]\s*',
        r'^\d{4}-\d{2}-\d{2}\s+(新增|修复|修改|更新|优化|Fixed|Resolved|Patched)',
        r'^[-*\s]*\d{4}-\d{2}-\d{2}\s+(用户|用户反馈|用户纠正|用户确认|用户原话)',
        r'^[-*\s]*\d{4}-\d{2}-\d{2}\s+(核心教训|问题|后果|修复|验证)',
        r'^[-*\s]*skill_manage\(action=.patch.\)',
    ]
    
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        
        # ── YAML frontmatter ──
        if i == 0 and stripped == '---':
            in_frontmatter = True
            new_lines.append(line)
            i += 1
            continue
        if in_frontmatter:
            new_lines.append(line)
            if stripped == '---':
                in_frontmatter = False
                frontmatter_done = True
            i += 1
            continue
        
        # ── 跳过特定标题段落 ──
        matched_header = False
        for pattern in delete_section_headers:
            if re.match(pattern, stripped, re.IGNORECASE):
                # 跳过整个段落直到下一个同级或更高级标题
                skip_section = True
                # 确定标题级别
                level = len(re.match(r'^#+', stripped).group())
                skip_depth = level
                removed_count += 1
                matched_header = True
                i += 1
                break
        
        if matched_header:
            continue
        
        if skip_section:
            # 检查是否遇到新的标题（同级或更高级）
            if stripped.startswith('#'):
                new_level = len(re.match(r'^#+', stripped).group())
                if new_level <= skip_depth:
                    skip_section = False
                    # 不跳过这个标题，重新处理
                    continue
            i += 1
            continue
        
        # ── 删除特定前缀的条目 ──
        skip_entry = False
        for pattern in delete_entry_prefixes:
            if re.match(pattern, stripped, re.IGNORECASE):
                skip_entry = True
                removed_count += 1
                break
        
        if skip_entry:
            i += 1
            continue
        
        new_lines.append(line)
        i += 1
    
    # ── 第二步：合并重复的 Pitfalls ──
    # 识别简单重复（连续相同的条目）
    deduped = []
    seen_rules = set()
    for line in new_lines:
        stripped = line.strip()
        # 对规则类条目去重
        if stripped.startswith('- ') or stripped.startswith('* '):
            key = stripped.lower().strip('-* ')
            if len(key) >= 3 and key in seen_rules:
                merged_count += 1
                continue
            if len(key) >= 3:
                seen_rules.add(key)
        deduped.append(line)
    
    # ── 第三步：压缩多余空行 ──
    compressed = []
    prev_empty = False
    for line in deduped:
        if line.strip() == '':
            if prev_empty:
                continue
            prev_empty = True
        else:
            prev_empty = False
        compressed.append(line)
    
    result = '\n'.join(compressed)
    
    # 确保末尾有换行
    if result and not result.endswith('\n'):
        result += '\n'
    
    return result, removed_count, merged_count


def clean_snapshot(profile_dir, disabled):
    """清理 profile 的 snapshot.json"""
    path = os.path.join(profile_dir, '.skills_prompt_snapshot.json')
    if not os.path.exists(path):
        return 0
    
    try:
        with open(path) as f:
            snap = json.load(f)
    except (json.JSONDecodeError, FileNotFoundError):
        return 0
    
    manifest = snap.get('manifest', {})
    before = len(manifest)
    
    new_manifest = {}
    for key, val in manifest.items():
        parts = key.split('/')
        sk_name = parts[-2] if len(parts) >= 2 else parts[0]
        cat = parts[0]
        if sk_name not in disabled and cat not in disabled:
            new_manifest[key] = val
    
    snap['manifest'] = new_manifest
    
    with open(path, 'w') as f:
        json.dump(snap, f, indent=2)
    
    return before - len(new_manifest)


def detect_descriptive_content(content, name):
    """检测仍需规则化的描述性内容（事件记录/情绪/纠错式，而非规则式）

    返回 [(行号, 类别, 片段), ...]
    类别: 'event'事件记录 | 'quote'用户原话 | 'emotion'情绪描述 | 'fixlog'修复记录
    """
    hits = []
    lines = content.split('\n')
    in_frontmatter = True
    for i, line in enumerate(lines):
        stripped = line.strip()
        if i == 0 and stripped == '---':
            continue
        if in_frontmatter:
            if stripped == '---':
                in_frontmatter = False
            continue
        if not stripped or stripped.startswith('#'):
            continue
        # 修复记录式: 以日期+动词开头
        if re.match(r'^[-* ]*\d{4}-\d{2}-\d{2}\s+(新增|修复|修改|更新|优化|建立|发现)', stripped):
            hits.append((i + 1, 'event', stripped[:60]))
        # 用户原话/情绪
        elif re.search(r'用户(原话|说|反馈|纠正|确认|质疑|指出|要求)', stripped) or re.search(r'用户(暴怒|反感|生气|不满)', stripped):
            hits.append((i + 1, 'quote', stripped[:60]))
        elif re.match(r'^[-* ]*(症状|根因|教训|本次会话|会话暴露|实测|踩过|真踩过|坑[：:])', stripped):
            hits.append((i + 1, 'fixlog', stripped[:60]))
        elif '⚠️' in stripped or '⚡' in stripped:
            # 只有同时含描述性词才报（纯规则提示如"不要X"不报）
            if re.search(r'(症状|根因|教训|用户|本次|实测|踩过|坑|会话|暴露|失败|错误)', stripped):
                hits.append((i + 1, 'rule_hint', stripped[:60]))
    return hits


def detect_stale_skill(content, name):
    """检测本 skill 是否已过期/被替代（供归档决策）

    判定: 描述(description)或正文声明自己"已失效/已被X替代/不再使用/流程已冻结"
    排除: "替代已冻结的X"这种"我是替代者"的表述
    """
    head = content[:2000]  # frontmatter + 开头
    # 先剔除"替代已冻结的X/替代已失效的X"（我是替代者，不是被替代者）
    cleaned = re.sub(r'替代已(冻结|失效)的?[^。；;\n]{0,20}', '', head)
    patterns = [
        r'(本工具已失效|本skill已失效|此流程已失效|此工具已废弃|该功能已失效)',
        r'(已由.{1,20}替代|已被.{1,20}替代|已冻结不再使用|不再维护|停止维护)',
        r'(请改用|请使用|迁移到).{0,15}(替代|新版本)',
    ]
    for p in patterns:
        m = re.search(p, cleaned)
        if m:
            return m.group(0)
    return None


def detect_large_skill(content, name):
    """检测超大 SKILL.md（建议拆分）。

    阈值: 8000 字符/4 = 2000 tok 为"建议关注", 12000 字符 = 3000 tok 为"必须拆分"。
    Hermes 全量加载时超大 skill 每轮吃数千 token。
    """
    n = len(content)
    if n >= 12000:
        return 'CRITICAL', n // 4
    if n >= 8000:
        return 'WARN', n // 4
    return None, n // 4


def detect_frontmatter_missing(content, name):
    """检测 SKILL.md 是否缺 frontmatter（name/description 缺失 = 无法被加载/索引）。

    2026-08-06 实测教训: 拆分时 frontmatter 被切掉, skill 直接无法使用。
    2026-09-01 修正: head 窗口 400→2000, 修复长 frontmatter(>400字符)
    skill 被误报'未闭合'（software-development/github 的 frontmatter 17行超窗口）。
    """
    head = content[:2000]
    if not head.startswith('---'):
        return '缺 --- 起始标记'
    m = re.search(r'^---\s*\n(.*?)^---', head, re.M | re.S)
    if not m:
        return 'frontmatter 未闭合'
    fm = m.group(1)
    if 'name:' not in fm:
        return '缺 name'
    if 'description:' not in fm:
        return '缺 description'
    return None


def detect_cross_dup(contents):
    """跨 references 重复长句检测。

    contents: {文件名: 文本}
    返回: [(重复句子, 出现文件列表), ...]
    """
    from collections import Counter
    sent_map = Counter()
    file_map = {}
    for fname, text in contents.items():
        for s in re.findall(r'[^。\n]{30,80}。', text):
            sent_map[s] += 1
            file_map.setdefault(s, set()).add(fname)
    return [(s, sorted(file_map[s])) for s, c in sent_map.items() if c > 1]


def detect_num_conflict(contents, name):
    """检测关键基线数字口径冲突（同一 skill 内出现多个 S10 基线值且无演进说明）。

    已知合法口径演进（勿报）:
    S10 基线: 46.64 / 46.68 / 47.46 (数据源更新/复权口径差异, 同快照内对比有效)
    38.18: 废弃值(缺premium_pct陈旧中间态), 应标注"勿采信"
    普通回测数字(10.71/12.75等)是单次回测结果, 不算冲突, 不检测。
    """
    text = contents.get(name, '')
    # 只统计 S10 基线口径的出现
    base_hits = {}
    for v in ['46.64', '46.68', '47.46', '38.18']:
        c = text.count(v + '%') + text.count(v)
        if c > 0:
            base_hits[v] = c
    if len(base_hits) <= 1:
        return None
    # 38.18 + 任一当前基线同现 = 废弃值对比说明, 合法（不算冲突）
    if '38.18' in base_hits and len(base_hits) == 2:
        return None
    # 多口径同时出现 → 检查是否有演进说明
    has_note = ('口径' in text and ('演进' in text or '差异' in text or '快照' in text)) \
               or '双管线' in text or '废弃' in text or '勿采信' in text
    if has_note:
        return None  # 已注明演进/废弃, 不算冲突
    return sorted(base_hits)


def main():
    disabled = parse_disabled()
    
    # ── 备份 ──
    backup_dir = os.path.join(BACKUP_BASE, TODAY)
    os.makedirs(backup_dir, exist_ok=True)
    
    report_lines = []
    to_rule_lines = []  # 待规则化清单
    stale_lines = []    # 过期/被替代 skill 清单
    large_lines = []    # 超大 skill（建议拆分）
    fm_lines = []       # frontmatter 缺失
    all_skill_texts = {} # 所有 skill 内容（供跨文件检测）
    total_before_lines = 0
    total_after_lines = 0
    total_before_chars = 0
    total_after_chars = 0
    total_removed = 0
    total_merged = 0
    processed = 0
    skipped = 0
    
    # ── 遍历所有 SKILL.md ──
    for root, dirs, files in os.walk(SKILLS_DIR):
        dirs[:] = [d for d in dirs if not d.startswith('.')]  # 跳过 .archive/.hub/.curator_backups 等隐藏目录（归档/运行时，非活跃 skill）
        for fn in files:
            if fn != 'SKILL.md':
                continue
            
            path = os.path.join(root, fn)
            rel = os.path.relpath(path, SKILLS_DIR)
            
            # 跳过官方 skill（bundled 和 hub-installed）
            parts = rel.split(os.sep)
            cat = parts[0] if parts else ''
            if cat in OFFICIAL_CATEGORIES:
                skipped += 1
                continue
            
            # 跳过已禁用的
            skill_name = parts[-2] if len(parts) >= 2 else parts[0]
            if skill_name in disabled:
                skipped += 1
                continue
            
            content = read_skill(path)
            before_lines = len(content.split('\n'))
            before_chars = len(content)
            
            if before_lines <= 5:  # 只有 frontmatter
                skipped += 1
                continue
            
            # ── 备份 ──
            backup_path = os.path.join(backup_dir, rel)
            os.makedirs(os.path.dirname(backup_path), exist_ok=True)
            shutil.copy2(path, backup_path)
            
            # ── 清理 ──
            cleaned, removed, merged = clean_skill_content(content, skill_name)
            
            # ── 检测待规则化内容（描述性→规则性） ──
            desc_hits = detect_descriptive_content(content, skill_name)
            if desc_hits:
                top = desc_hits[:3]  # 每个 skill 只报前3条
                to_rule_lines.append(
                    f"  {skill_name:<30} {len(desc_hits):>2}处: "
                    + " | ".join(f"[{cat}]{snippet}" for _, cat, snippet in top)
                )
            
            # ── 检测过期/被替代 skill ──
            stale = detect_stale_skill(content, skill_name)
            if stale:
                stale_lines.append(f"  {skill_name:<30} {stale}")
            
            # ── 检测超大 skill（建议拆分） ──
            lv, tok = detect_large_skill(content, skill_name)
            if lv:
                large_lines.append(f"  {skill_name:<30} {lv:<8} {tok/1000:.1f}K tok (阈值: 2K关注/3K必拆)")
            
            # ── 检测 frontmatter 缺失（豁免官方+内部格式） ──
            if skill_name not in FM_EXEMPT_NAMES and cat not in OFFICIAL_CATEGORIES:
                fm_issue = detect_frontmatter_missing(content, skill_name)
                if fm_issue:
                    fm_lines.append(f"  {skill_name:<30} {fm_issue}")
            
            # ── 收集内容供跨文件检测 ──
            all_skill_texts[skill_name] = content
            
            after_lines = len(cleaned.split('\n'))
            after_chars = len(cleaned)
            
            if before_lines != after_lines or before_chars != after_chars:
                write_skill(path, cleaned)
                processed += 1
                total_before_lines += before_lines
                total_after_lines += after_lines
                total_before_chars += before_chars
                total_after_chars += after_chars
                total_removed += removed
                total_merged += merged
                
                report_lines.append(
                    f"  {skill_name:<35} {before_lines:>5}行→{after_lines:>5}行 "
                    f"({before_chars//4:>5}→{after_chars//4:>5} tok) "
                    f"删{removed}条 合{merged}条"
                )
    
    # ── 清理 snapshot.json ──
    snap_removed_total = 0
    for profile_name in ['coder', 'audit']:
        profile_dir = os.path.expanduser(f"~/.hermes/profiles/{profile_name}")
        r = clean_snapshot(profile_dir, disabled)
        if r > 0:
            snap_removed_total += r
    
    # ── 输出报告 ──
    print(f"📋 SKILL.md 瘦身报告 · {TODAY}")
    print(f"{'='*65}")
    
    if processed == 0 and snap_removed_total == 0 and not to_rule_lines:
        print("无需处理，所有 skill 已是最优状态 ✅")
        return
    
    for line in report_lines:
        print(line)
    
    # ── 待规则化清单（描述性→规则性，独立于瘦身，永远输出） ──
    if to_rule_lines:
        print(f"\n{'='*65}")
        print("🔧 待规则化清单（描述性→规则性，需 LLM 处理）:")
        print("   类别: event=事件记录 quote=用户原话 fixlog=修复记录 rule_hint=规则提示")
        for line in to_rule_lines:
            print(line)
        print("   → 处理方式: 把事件/原话/修复记录转成 '触发条件→动作' 规则, 描述性段落可精简")
    else:
        print("\n🔧 待规则化清单: 无，全部已是规则性内容 ✅")
    
    # ── 过期/被替代 skill 清单 ──
    if stale_lines:
        print(f"\n{'='*65}")
        print("🗑️ 待归档/删除的过期 skill（声明已失效或被替代）:")
        for line in stale_lines:
            print(line)
        print("   → 处理: 确认无引用后 skill_manage(action='delete', absorbed_into=<替代skill>)")
    
    # ── 超大 skill 清单（建议拆分） ──
    if large_lines:
        print(f"\n{'='*65}")
        print("📦 超大 skill（建议拆分，2026-08-06 治理标准）:")
        for line in large_lines:
            print(line)
        print("   → 处理: 主文档留核心规则+导航索引, 历史细节外移 references/（参考已拆分的两个 trading skill）")
    
    # ── frontmatter 缺失清单 ──
    if fm_lines:
        print(f"\n{'='*65}")
        print("🚨 frontmatter 缺失（无法被加载/索引，必须修复）:")
        for line in fm_lines:
            print(line)
        print("   → 处理: 补 --- name: xxx / description: xxx ---")
    
    # ── 跨文件重复检测 ──
    dup_lines = detect_cross_dup(all_skill_texts)
    real_dups = [(s, files) for s, files in dup_lines if '外移' not in s]
    if real_dups:
        print(f"\n{'='*65}")
        print(f"🔁 跨文件重复长句（{len(real_dups)} 句）:")
        for s, files in real_dups[:10]:
            print(f"  ⚠️ [{','.join(files)}] {s[:55]}")
        print("   → 处理: 合并到单一权威位置, 其余改引用")
    
    # ── 数字口径冲突检测 ──
    conflict_lines = []
    for name in all_skill_texts:
        nums = detect_num_conflict(all_skill_texts, name)
        if nums:
            conflict_lines.append(f"  {name:<30} 异常数字: {nums}")
    if conflict_lines:
        print(f"\n{'='*65}")
        print("🔢 数字口径检查（非已知基线的数字出现）:")
        for line in conflict_lines:
            print(line)
        print("   → 处理: 人工确认是否同含义多口径, 若是需注明'已知演进'")
    
    saved_tokens = 0
    if total_before_chars > 0:
        saved_chars = total_before_chars - total_after_chars
        saved_tokens = saved_chars // 4
        print(f"\n{'='*65}")
        print(f"处理文件: {processed} 个")
        print(f"总计行数: {total_before_lines} → {total_after_lines} (省 {total_before_lines - total_after_lines} 行)")
        print(f"总计字符: {total_before_chars} → {total_after_chars}")
        print(f"估算 token: {total_before_chars//4} → {total_after_chars//4} (省 {saved_tokens} tok/次)")
        print(f"删除条目: {total_removed} 条")
        print(f"合并重复: {total_merged} 条")
    
    if snap_removed_total > 0:
        print(f"snapshot.json: 移除 {snap_removed_total} 个已禁用条目")
    
    # ── 每小时 token 节省估算 ──
    if saved_tokens > 0:
        # 假设每天 50 次 API 调用
        daily_save = saved_tokens * 50
        monthly_save = daily_save * 22
        print(f"\n💡 估算节省: ~{daily_save//1000}K tok/天, ~{monthly_save//1000}K tok/月")

    # ── 调用 feishu_card_sender 发报告 ──
    try:
        sys.path.insert(0, TSP_HOME + "/scripts/trading/scripts")
        from feishu_card_sender import send_card
        
        report_md = f"# 📋 SKILL.md 瘦身报告 · {TODAY}\\n\\n"
        if processed == 0 and snap_removed_total == 0:
            report_md += "✅ 无需处理，所有 skill 已是最优状态"
        else:
            report_md += f"**处理文件：** {processed} 个\\n"
            report_md += f"**总计行数：** {total_before_lines} → {total_after_lines}\\n"
            report_md += f"**省 token：** {saved_tokens}/次\\n"
            report_md += f"**删除条目：** {total_removed}，**合并重复：** {total_merged}\\n"
            if snap_removed_total > 0:
                report_md += f"**snapshot.json：** 移除 {snap_removed_total} 个条目\\n"
            report_md += f"\\n| Skill | 变化 |\\n|---|---|\\n"
            for line in report_lines[:20]:
                report_md += f"| {line.strip()} |\\n"
            if len(report_lines) > 20:
                report_md += f"| ... 还有 {len(report_lines)-20} 个 |\\n"
        if to_rule_lines:
            report_md += f"\\n**🔧 待规则化（{len(to_rule_lines)} 个 skill 含描述性内容）：**\\n"
            for line in to_rule_lines[:10]:
                report_md += f"- {line.strip()}\\n"
            if len(to_rule_lines) > 10:
                report_md += f"- ... 还有 {len(to_rule_lines)-10} 个\\n"
        if stale_lines:
            report_md += f"\\n**🗑️ 待归档过期 skill（{len(stale_lines)} 个）：**\\n"
            for line in stale_lines[:10]:
                report_md += f"- {line.strip()}\\n"
        
        send_card(report_md, title="SKILL 瘦身报告", template="blue")
    except Exception as e:
        print(f"卡片发送失败: {e}")
    
    # ── 版本管理: 机械瘦身后自动 git 提交（可回滚） ──
    commit_info = git_commit_skills(processed, total_removed, total_merged)
    print(f"\n{commit_info}")


# ── 清理 snapshot.json ──
def clean_snapshot(profile_dir, disabled):
    path = os.path.join(profile_dir, '.skills_prompt_snapshot.json')
    if not os.path.exists(path):
        return 0
    try:
        with open(path) as f:
            snap = json.load(f)
    except:
        return 0
    
    manifest = snap.get('manifest', {})
    before = len(manifest)
    new_manifest = {}
    for key, val in manifest.items():
        parts = key.split('/')
        sk_name = parts[-2] if len(parts) >= 2 else parts[0]
        cat = parts[0]
        if sk_name not in disabled and cat not in disabled:
            new_manifest[key] = val
    
    snap['manifest'] = new_manifest
    with open(path, 'w') as f:
        json.dump(snap, f, indent=2)
    
    return before - len(new_manifest)


def git_commit_skills(processed_count, removed_count, merged_count):
    """版本管理: 机械瘦身后自动提交 skills/ 变更（可回滚）。

    ~/.hermes 是 git 仓库, skills/ 被跟踪。提交 skills/ 下所有变更,
    但排除 .skills_prompt_snapshot.json（自动生成的运行时文件, 不属于 skill 内容）。
    无实际变更时不生成空 commit。
    """
    import subprocess
    repo = os.path.expanduser('~/.hermes')
    try:
        # add 全部 skills/ 变更（subprocess 不展开 glob, 用 -A 目录形式）
        subprocess.run(['git', 'add', '-A', 'skills/'], capture_output=True, text=True, cwd=repo)
        # 排除自动生成的 snapshot（不是 skill 内容）
        subprocess.run(['git', 'restore', '--staged', 'skills/.skills_prompt_snapshot.json'],
                       capture_output=True, text=True, cwd=repo)
        # 检查是否有暂存变更
        r2 = subprocess.run(['git', 'diff', '--cached', '--quiet'], capture_output=True, cwd=repo)
        if r2.returncode != 0:  # 有变更
            msg = f"chore: 每日SKILL机械瘦身——删{removed_count}条 合{merged_count}条 处理{processed_count}个skill"
            r3 = subprocess.run(['git', 'commit', '-m', msg], capture_output=True, text=True, cwd=repo)
            if r3.returncode == 0:
                return f"✅ git提交: {msg}"
            return f"⚠️ git提交失败: {r3.stderr[-200:]}"
        return "✅ 无变更，无需提交"
    except Exception as e:
        return f"⚠️ git提交异常: {e}"


if __name__ == '__main__':
    import sys
    main()
