"""周末交易复盘 → LLM 行为分析 (WorkBuddy「A股周末交易复盘」automation 搬迁)。

原实现: WorkBuddy 自动化 FREQ=WEEKLY;BYDAY=SA;BYHOUR=10。
        依赖桌面 App 在线 + 用户登录态, 实测 jitter 20~30s; 投递只能走 wechatmp
        (云端 wechatmpProxy, 落在小程序而非微信聊天), 2026-10-20 弃用。
现实现: TSP scheduler 周六 10:00 直接调 ai_provider, 落 md + 归档进复盘历史(kind=week)。
(2026-11-23 起不再推 wb_tasks 看板 —— 周复盘与日复盘统一在复盘页看。)

素材: <repo>/scripts/trading/news/{YYYY-MM-DD}.md 及同日后缀变体
      (_evening / _board_review / _midday / _briefing / _morning)
产出: <repo>/scripts/trading/news/{周五}_week_review.md
      并经 TSP /api/wb/tasks 推送摘要到任务报告看板

手工回补: python -m app.services.week_review 2026-10-16
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path

from app.services.news_analysis import NEWS_OUT_DIR, _stream_report

logger = logging.getLogger(__name__)

# 每日文件按"信息量优先"排序: 纯日期版 > 晚报 > 板块复盘 > 盘中 > 早报 > 晨报
_VARIANT_ORDER = ("", "_evening", "_board_review", "_midday", "_briefing", "_morning")
# 按天限长: 保证 5 天都能进 prompt (整周整体截断会把后两天直接切掉)
_DAY_MAX_CHARS = 6000
_MAX_CHARS = 32000

_PROMPT = """你是交易纪律教练，做本周交易行为复盘，帮用户改进交易习惯。

## 素材（周期 {monday}（周一）至 {friday}（周五），共 {n_days} 个交易日有素材，{missing}）

{materials}

## 写作要求
1. 输出 Markdown，结构：
   - **一周轨迹**（表格：日期 / 沪指 / 创业板指 / 成交额 / 涨停家数或封板率，能取到几天就列几天）
   - **行为模式识别**（追高与择时、止损纪律、仓位节奏、盈亏比）
   - **做对了什么** / **反复踩的坑**
   - **下周改进清单**（3~5 条，必须可执行、可检验）
2. 全文 ≤800 字，观点明确，不要空话。
3. 只基于给定素材，不编造未出现的数字；素材不足的项直接写"素材不足"。
4. 某天素材缺失时，在"一周轨迹"里如实标注缺失，不要用推测补齐。
5. 直接输出报告正文（Markdown），不要复述指令、不要罗列文件清单。
"""


def _last_complete_week(today: date | None = None) -> tuple[date, date]:
    """返回交易周的 (周一, 周五)。

    today 显式传入（手工回补）→ 视为"目标日期", 取该日所在周;
    today 为 None（定时执行）→ 周六/周日取本周, 周一~周五回溯到上一个完整周。
    """
    if today is not None:
        monday = today - timedelta(days=today.weekday())
        return monday, monday + timedelta(days=4)
    d = date.today()
    monday = d - timedelta(days=d.weekday())
    if d.weekday() < 5:
        monday -= timedelta(days=7)
    return monday, monday + timedelta(days=4)


def _day_files(d: date) -> list[Path]:
    """某日的全部可用素材文件（按信息量排序）。"""
    stamp = d.isoformat()
    out: list[Path] = []
    for suf in _VARIANT_ORDER:
        p = NEWS_OUT_DIR / f"{stamp}{suf}.md"
        try:
            if p.exists() and p.stat().st_size > 0:
                out.append(p)
        except OSError:
            continue
    return out


def _collect(monday: date, friday: date) -> tuple[str, list[str], list[str]]:
    """拼装一周素材; 返回 (正文, 有素材的日期, 缺失的日期)。"""
    blocks: list[str] = []
    have: list[str] = []
    missing: list[str] = []
    for i in range(5):
        d = monday + timedelta(days=i)
        files = _day_files(d)
        if not files:
            missing.append(d.isoformat())
            continue
        parts: list[str] = []
        for p in files:
            try:
                txt = p.read_text(encoding="utf-8", errors="replace").strip()
            except Exception as e:  # noqa: BLE001
                logger.debug("读 %s 失败: %s", p, e)
                continue
            if txt:
                parts.append(f"#### {p.name}\n{txt}")
        if parts:
            have.append(d.isoformat())
            day_text = "\n\n".join(parts)
            if len(day_text) > _DAY_MAX_CHARS:
                day_text = day_text[:_DAY_MAX_CHARS] + "\n\n（当日素材过长，已截断）"
            weekday = "一二三四五"[i]
            blocks.append(f"### {d.isoformat()}（周{weekday}）\n\n" + day_text)
        else:
            missing.append(d.isoformat())

    body = "\n\n".join(blocks)
    if len(body) > _MAX_CHARS:
        body = body[:_MAX_CHARS] + "\n\n（素材过长，已截断）"
    return body, have, missing


async def analyze_week_review(target: date | None = None) -> dict:
    """读一周素材 → LLM 复盘 → 落 md + 推 wb_tasks。"""
    monday, friday = _last_complete_week(target)
    body, have, missing = _collect(monday, friday)
    if not have:
        logger.warning("周末复盘跳过: %s~%s 无任何素材", monday, friday)
        return {"ok": False, "reason": "no_material",
                "range": [monday.isoformat(), friday.isoformat()]}

    missing_txt = ("缺失 " + "、".join(missing)) if missing else "素材齐全"
    prompt = _PROMPT.format(
        monday=monday.isoformat(), friday=friday.isoformat(),
        n_days=len(have), missing=missing_txt, materials=body,
    )

    try:
        report = await _stream_report(
            [{"role": "user", "content": prompt}],
            temperature=0.3, timeout=300.0,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("周末复盘 LLM 失败: %s", e)
        return {"ok": False, "reason": f"llm_error: {e}"}

    report = (report or "").strip()
    if not report:
        return {"ok": False, "reason": "empty_report"}

    out = NEWS_OUT_DIR / f"{friday.isoformat()}_week_review.md"
    try:
        NEWS_OUT_DIR.mkdir(parents=True, exist_ok=True)
        header = (
            f"# A股周末交易复盘 — {monday.isoformat()} ~ {friday.isoformat()}\n\n"
            f"> 生成 {datetime.now():%Y-%m-%d %H:%M}｜素材 {len(have)}/5 天"
        )
        if missing:
            header += f"（缺 {'、'.join(missing)}）"
        out.write_text(header + "\n\n" + report + "\n", encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        logger.warning("写周末复盘失败: %s", e)

    # 2026-11-23: 不再推 wb_tasks 看板 —— 周复盘与日复盘统一进复盘页的历史列表
    # (kind="week")。看板上的"任务报告"混杂了各类运维报告, 复盘混在里面既找不到
    # 也读不舒服; 复盘页才是它们的唯一归集处。
    try:
        from app.services import market_recap_reports

        market_recap_reports.save_report({
            "kind": "week",
            "as_of": friday.isoformat(),
            "baseline_as_of": friday.isoformat(),
            "range": [monday.isoformat(), friday.isoformat()],
            "focus": "",
            "content": report,
            "summary": (f"周复盘 {monday.isoformat()}~{friday.isoformat()}"
                        f"（素材 {len(have)}/5 天" + (f", 缺 {'、'.join(missing)}" if missing else "") + "）"),
            "emotion_score": None,
            "emotion_label": None,
        })
    except Exception as e:  # noqa: BLE001
        logger.warning("周末复盘归档失败: %s", e)

    logger.info("周末复盘完成: chars=%d days=%d -> %s", len(report), len(have), out)
    return {"ok": True, "chars": len(report), "path": str(out),
            "days": len(have), "missing": missing}


def run_week_review() -> None:
    """scheduler 入口（同步包装）。"""
    import asyncio
    try:
        logger.info("week review: %s", asyncio.run(analyze_week_review()))
    except Exception as e:  # noqa: BLE001
        logger.warning("week review failed: %s", e)


if __name__ == "__main__":
    import asyncio
    import sys
    tgt = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else None
    print(asyncio.run(analyze_week_review(tgt)))
