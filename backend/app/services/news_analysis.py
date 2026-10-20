"""新闻素材 → LLM 分析 (WorkBuddy/hermes 新闻分析 automation 搬迁)。

原实现: hermes cron 14:15/18:45 拉起 agent 会话, 读 analysis_input.json 写 midday/evening md。
现实现: TSP scheduler 直接调 ai_provider (deepseek-v4.1-flash), prompt 照搬原 hermes 定义。

素材: <repo>/scripts/trading/news/raw/analysis_input.json
      {categorized: {cn_finance/en_finance/tech_business: [{title,feed_title,summary,published_at,url}]}}
产出: <repo>/scripts/trading/news/YYYY-MM-DD_midday.md / _evening.md
      并经 TSP /api/wb/tasks 推送摘要到任务报告看板
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


def _default_trading_base() -> str:
    """脚本族并入 TSP 仓库后, 新闻素材根目录为 <repo>/scripts/trading。"""
    here = os.path.dirname(os.path.abspath(__file__))              # .../backend/app/services
    repo = os.path.dirname(os.path.dirname(os.path.dirname(here)))  # .../<repo>
    return os.path.join(repo, "scripts", "trading")


_TRADING_BASE = os.environ.get("TRADING_BASE") or _default_trading_base()
_NEWS_ROOT = os.path.join(_TRADING_BASE, "news")

NEWS_RAW = Path(_NEWS_ROOT) / "raw" / "analysis_input.json"
BRIEFING_RAW = Path(_NEWS_ROOT) / "raw" / "briefing_materials.md"
NEWS_OUT_DIR = Path(_NEWS_ROOT)
WB_TASKS_URL = "http://127.0.0.1:8888/api/wb/tasks"
# 数据根目录以 config.settings.data_dir 为准 (其本身已支持 DATA_DIR 环境变量与桌面版策略)
try:
    from app.config import settings as _settings
    _DATA_DIR = _settings.data_dir
except Exception:  # noqa: BLE001
    _DATA_DIR = Path(_TRADING_BASE).parent.parent / "data"
WB_TOKEN_FILE = Path(_DATA_DIR) / "user_data" / ".wb_push_token"

# 每次喂给 LLM 的条目上限 (控制 token; 素材单日约 2000 条)
_CN_LIMIT = 220
_EN_LIMIT = 40
_TECH_LIMIT = 60

_PROMPT_TEMPLATE = """你是财经新闻分析专家。基于以下已去重的新闻素材写一份 A 股盘中新闻分析报告。

## 素材 (窗口: {window_start} → {window_end}, 共 {total} 条去重后新闻)

### 中文财经 (前 {cn_n} 条)
{cn_items}

### 英文财经 (前 {en_n} 条)
{en_items}

### 科技商业 (前 {tech_n} 条)
{tech_items}

## 写作要求
1. 输出 Markdown, 结构:
   - **今日核心主题** (一句话)
   - **宏观经济与政策**
   - **A 股市场**
   - **行业动态** (同一行业 ≥3 条相关新闻才单独小节, 其余合并为"其他行业动态一览")
   - **海外市场** (英文要闻分散进对应板块)
   - **机会发现** / **风险提示** (比罗列新闻更重要, 要给出可操作判断)
2. 全文 ≤2000 字, 观点明确, 不要空话。
3. 只基于给定素材, 不编造未出现的事实; 素材不足的板块写"素材不足"。
4. 直接输出报告正文 (Markdown), 不要加任何前置解释。
"""


def _fmt_items(items: list, limit: int) -> tuple[str, int]:
    lines = []
    for it in items[:limit]:
        t = (it.get("title") or "").strip()
        if not t:
            continue
        feed = it.get("feed_title") or ""
        pub = (it.get("published_at") or "")[:16]
        lines.append(f"- [{pub}] ({feed}) {t}")
    return "\n".join(lines) if lines else "(无)", min(len(items), limit)


def _load_material() -> dict | None:
    try:
        if not NEWS_RAW.exists():
            return None
        return json.loads(NEWS_RAW.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        logger.warning("读新闻素材失败: %s", e)
        return None


def _push_wb(task: str, content: str) -> None:
    """推送摘要到 TSP 任务报告看板 (失败静默)。"""
    try:
        if not WB_TOKEN_FILE.exists():
            return
        import httpx
        token = WB_TOKEN_FILE.read_text(encoding="utf-8").strip()
        httpx.post(
            WB_TASKS_URL,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            json={"task": task, "status": "ok", "content": content, "author": "tsp"},
            timeout=30.0,
        )
    except Exception as e:  # noqa: BLE001
        logger.debug("wb push failed: %s", e)


async def _stream_report(messages: list, *, temperature: float, timeout: float) -> str:
    """用流式接口聚合完整报告文本 (xdpool 等网关对非流式请求也返回 SSE,
    走 stream_ai_text 逐 chunk 拼接, 规避非流式解析报 str 无 choices)。

    注意: httpcore2 在流式 async generator 正常结束后关闭连接时可能抛
    RuntimeError("generator didn't stop after athrow()"), 但此时正文 chunk
    已全部 yield 完、内容完整。该异常属连接回收噪音, 只要已收到内容即容忍,
    不把有效结果当失败丢弃。
    """
    from app.services.ai_provider import stream_ai_text
    parts: list[str] = []
    try:
        async for chunk in stream_ai_text(
            messages, temperature=temperature, max_tokens=None, timeout=timeout
        ):
            if chunk:
                parts.append(chunk)
    except RuntimeError as e:
        if not parts or "generator didn't stop" not in str(e):
            raise
        # 内容已收齐, 连接回收异常可忽略
    return "".join(parts)


async def analyze_news(slot: str = "midday") -> dict:
    """读素材 → LLM 分析 → 落 md + 推 wb_tasks。

    slot: "midday"(盘中) / "evening"(晚报), 决定输出文件名。
    """
    material = _load_material()
    if not material:
        return {"ok": False, "reason": "no_material"}

    cat = material.get("categorized") or {}
    cn = cat.get("cn_finance") or []
    en = cat.get("en_finance") or []
    tech = cat.get("tech_business") or []
    if not (cn or en or tech):
        return {"ok": False, "reason": "material_empty"}

    cn_text, cn_n = _fmt_items(cn, _CN_LIMIT)
    en_text, en_n = _fmt_items(en, _EN_LIMIT)
    tech_text, tech_n = _fmt_items(tech, _TECH_LIMIT)

    prompt = _PROMPT_TEMPLATE.format(
        window_start=material.get("window_start", "?"),
        window_end=material.get("window_end", "?"),
        total=len(cn) + len(en) + len(tech),
        cn_n=cn_n, en_n=en_n, tech_n=tech_n,
        cn_items=cn_text, en_items=en_text, tech_items=tech_text,
    )

    try:
        report = await _stream_report(
            [{"role": "user", "content": prompt}],
            temperature=0.3,
            timeout=300.0,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("新闻 LLM 分析失败: %s", e)
        return {"ok": False, "reason": f"llm_error: {e}"}

    report = (report or "").strip()
    if not report:
        return {"ok": False, "reason": "empty_report"}

    # 落盘
    today = date.today().isoformat()
    out = NEWS_OUT_DIR / f"{today}_{slot}.md"
    try:
        NEWS_OUT_DIR.mkdir(parents=True, exist_ok=True)
        header = f"# A股新闻分析 ({slot}) — {today} {datetime.now():%H:%M}\n\n"
        out.write_text(header + report, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        logger.warning("写新闻报告失败: %s", e)

    # 推送摘要 (取前 600 字, 完整版在面板/文件)
    _push_wb(f"新闻分析 {slot} {today}", report[:600])

    logger.info("新闻分析完成: slot=%s len=%d -> %s", slot, len(report), out)
    return {"ok": True, "slot": slot, "chars": len(report), "path": str(out)}


def run_news_midday() -> None:
    """scheduler 入口 (同步包装)。"""
    import asyncio
    try:
        r = asyncio.run(analyze_news("midday"))
        logger.info("news midday: %s", r)
    except Exception as e:  # noqa: BLE001
        logger.warning("news midday failed: %s", e)


def run_news_evening() -> None:
    """scheduler 入口 (同步包装)。"""
    import asyncio
    try:
        r = asyncio.run(analyze_news("evening"))
        logger.info("news evening: %s", r)
    except Exception as e:  # noqa: BLE001
        logger.warning("news evening failed: %s", e)


# ── 早报 (08:30, 原 hermes「每日财经+机会分析」) ──────────────
_BRIEFING_PROMPT = """你是每日财经+机会分析助手，现在是工作日早盘前。基于以下预生成素材写今日早报。

## 素材
{briefing}

## 写作要求
输出 Markdown，约 2000 字，结构：
- **今日核心主题**（一句话）
- **宏观经济与政策**
- **A 股市场**（结合昨日复盘的情绪/两融/S10 排名）
- **产业与大宗商品**
- **海外市场**
- **机会发现** / **风险提示**（最重要，要具体到方向/板块，不要空话）
规则：
1. 昨日分析已覆盖的内容不重复展开，聚焦新增变化。
2. 只基于素材，不编造；素材不足写"素材不足"。
3. 直接输出 Markdown 正文。
"""


async def analyze_briefing() -> dict:
    """08:30 早报: 读 briefing_materials.md → LLM → 落 md + 推 wb_tasks。"""
    try:
        if not BRIEFING_RAW.exists():
            return {"ok": False, "reason": "no_briefing_material"}
        materials = BRIEFING_RAW.read_text(encoding="utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "reason": f"read_error: {e}"}
    if not materials.strip():
        return {"ok": False, "reason": "empty_material"}

    # 素材可能很长 (31KB+), 截到 24000 字符控制 token
    materials = materials[:24000]
    prompt = _BRIEFING_PROMPT.format(briefing=materials)

    try:
        report = await _stream_report(
            [{"role": "user", "content": prompt}],
            temperature=0.3, timeout=300.0,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("早报 LLM 失败: %s", e)
        return {"ok": False, "reason": f"llm_error: {e}"}

    report = (report or "").strip()
    if not report:
        return {"ok": False, "reason": "empty_report"}

    today = date.today().isoformat()
    out = NEWS_OUT_DIR / f"{today}_briefing.md"
    try:
        NEWS_OUT_DIR.mkdir(parents=True, exist_ok=True)
        out.write_text(f"# 每日财经早报 — {today} {datetime.now():%H:%M}\n\n" + report, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        logger.warning("写早报失败: %s", e)

    _push_wb(f"财经早报 {today}", report[:600])
    logger.info("早报完成: len=%d -> %s", len(report), out)
    return {"ok": True, "slot": "briefing", "chars": len(report), "path": str(out)}


def run_news_briefing() -> None:
    """scheduler 入口: 早报。"""
    import asyncio
    try:
        logger.info("briefing: %s", asyncio.run(analyze_briefing()))
    except Exception as e:  # noqa: BLE001
        logger.warning("briefing failed: %s", e)
