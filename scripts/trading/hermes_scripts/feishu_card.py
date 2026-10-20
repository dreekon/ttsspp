# -*- coding: utf-8 -*-
"""
feishu_card.py — Markdown 自动转飞书消息卡片（v2，原生表格）
================================================================
功能：把 Markdown 文本转换成飞书卡片 JSON 2.0 消息体。
表格使用卡片原生 table 组件（schema 2.0），客户端原生渲染，
不受 markdown/lark_md 表格兼容性影响。

用法：
    from feishu_card import md_to_card, send_card

    # 1. 只生成卡片消息体（自己控制发送）
    payload = md_to_card(md_text, title="每周巡检报告")

    # 2. OpenAPI 发送（im/v1/messages）
    #    msg_type="interactive"，content=json.dumps(payload["card"], ensure_ascii=False)

    # 3. 通过自定义机器人 webhook 直接发送
    send_card("https://open.feishu.cn/open-apis/bot/v2/hook/xxxx", md_text)

    # 4. webhook 开启签名校验时
    send_card(webhook_url, md_text, secret="xxxxxxxx")

注意：
    - 卡片 JSON 2.0 要求飞书客户端 >= 7.20，低版本客户端只显示标题+升级提示。
    - 单张卡片最多 5 个原生表格组件，超出的表格自动回退为 markdown 文本段。
    - 依赖：仅标准库，无需 pip install。
"""
import json
import re
import time
import hmac
import hashlib
import base64
import urllib.request
import urllib.error

__all__ = ["md_to_card", "send_card", "send_card_openapi"]

# 卡片消息体限制 30KB，单文本元素留 28KB 安全余量
_ELEMENT_MAX_BYTES = 28 * 1024
# 卡片 2.0 单卡最多 5 个原生 table 组件
_MAX_NATIVE_TABLES = 5


# ---------------------------------------------------------------------------
# 核心：Markdown -> 卡片 JSON 2.0
# ---------------------------------------------------------------------------
def md_to_card(md_text, title=None, template="blue"):
    """
    将 Markdown 文本转换为飞书卡片 JSON 2.0 消息 payload。

    Args:
        md_text:  Markdown 文本。支持标题/加粗/列表/分割线/代码块/表格。
        title:    卡片标题。不传则自动提取第一个一级标题（# xxx）；
                  没有一级标题时默认为"消息通知"。
        template: 头部颜色模板。可选：blue / green / red / orange / purple /
                  indigo / turquoise / yellow / grey / wathet

    Returns:
        dict，形如 {"msg_type": "interactive", "card": {...}}。
        webhook：整个 dict 直接 json.dumps 后 POST；
        OpenAPI：取 ["card"] 部分 json.dumps 后作为 content，msg_type="interactive"。
    """
    content = (md_text or "").strip()
    content = _fix_tables(content)

    # 提取标题
    if title is None:
        m = re.search(r"^#\s+(.+?)\s*$", content, re.MULTILINE)
        if m:
            title = m.group(1).strip()
            content = (content[: m.start()] + content[m.end():]).strip()
    if not title:
        title = "消息通知"
    else:
        # 显式传了 title 时，也移除正文中匹配的 H1，避免标题栏重复
        content = re.sub(
            r"^#\s+" + re.escape(title) + r"\s*$", "", content, flags=re.MULTILINE
        ).strip()

    # 切分文本段 / 表格段
    segments = _split_segments(content)

    elements = []
    table_count = 0
    for seg in segments:
        if seg[0] == "table" and table_count < _MAX_NATIVE_TABLES:
            elements.append(_build_table_element(seg[1], seg[2]))
            table_count += 1
        else:
            text = seg[1] if seg[0] == "text" else _table_to_md(seg[1], seg[2])
            for chunk in _split_md(text.strip(), _ELEMENT_MAX_BYTES):
                if chunk.strip():
                    elements.append({"tag": "markdown", "content": chunk})

    if not elements:
        elements = [{"tag": "markdown", "content": "（无内容）"}]

    # 底部添加"发送给 Studio"跳转按钮
    elements.append({
        "tag": "action",
        "actions": [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "📥 发送给 Studio"},
                "type": "default",
                "multi_url": {"url": "http://10.10.10.12:8648/"},
            }
        ],
    })

    return {
        "msg_type": "interactive",
        "card": {
            "schema": "2.0",
            "config": {
                "wide_screen_mode": False,
            },
            "header": {
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            },
            "body": {"elements": elements},
        },
    }


# ---------------------------------------------------------------------------
# 发送
# ---------------------------------------------------------------------------
def send_card(webhook_url, md_text, title=None, template="blue", secret=None,
              timeout=10):
    """
    组装卡片并 POST 到飞书自定义机器人 webhook。

    Args:
        webhook_url: 机器人 webhook 地址
        md_text / title / template: 同 md_to_card
        secret: webhook 开启"签名校验"时的密钥；未开启则不用传
        timeout: 请求超时秒数

    Returns:
        (ok: bool, resp: dict)  —— ok=True 表示飞书返回 code=0
    """
    payload = md_to_card(md_text, title=title, template=template)

    if secret:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = _gen_sign(ts, secret)

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook_url, data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            ok = data.get("code") == 0 or data.get("StatusCode") == 0
            return ok, data
    except urllib.error.URLError as e:
        return False, {"error": str(e)}


def send_card_openapi(tenant_token, receive_id, md_text, title=None,
                      template="blue", receive_id_type="open_id", timeout=10):
    """
    通过 OpenAPI 以应用身份发送卡片消息给指定用户/群。

    Args:
        tenant_token:  飞书 tenant_access_token。
        receive_id:    接收方 ID（open_id / user_id / chat_id）。
        md_text:       Markdown 文本。
        title:         卡片标题（同 md_to_card）。
        template:      颜色模板（同 md_to_card）。
        receive_id_type: ID 类型，默认 open_id，可选 open_id / user_id / chat_id。
        timeout:       请求超时秒数。

    Returns:
        (ok: bool, resp: dict)
    """
    result = md_to_card(md_text, title=title, template=template)
    body = json.dumps({
        "receive_id": receive_id,
        "msg_type": "interactive",
        "content": json.dumps(result["card"], ensure_ascii=False),
    }, ensure_ascii=False).encode("utf-8")

    url = (
        f"https://open.feishu.cn/open-apis/im/v1/messages"
        f"?receive_id_type={receive_id_type}"
    )
    req = urllib.request.Request(
        url, data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {tenant_token}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            ok = data.get("code") == 0
            return ok, data
    except urllib.error.URLError as e:
        return False, {"error": str(e)}


def _gen_sign(timestamp, secret):
    """生成 webhook 签名校验的 sign 值"""
    string_to_sign = "{}\n{}".format(timestamp, secret)
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"), digestmod=hashlib.sha256
    ).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


# ---------------------------------------------------------------------------
# 内部工具：段落切分 & 原生表格
# ---------------------------------------------------------------------------
def _split_segments(md_text):
    """
    把 Markdown 切成有序片段：
      ("text", 文本) 或 ("table", 表头list, 数据行list[list])
    """
    lines = md_text.split("\n")
    segments = []
    buf = []
    i = 0
    while i < len(lines):
        if _is_table_start(lines, i):
            if buf:
                segments.append(("text", "\n".join(buf)))
                buf = []
            header = _split_row(lines[i])
            i += 2  # 跳过表头行和分隔行
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_split_row(lines[i]))
                i += 1
            segments.append(("table", header, rows))
        else:
            buf.append(lines[i])
            i += 1
    if buf:
        segments.append(("text", "\n".join(buf)))
    return segments


def _is_table_start(lines, i):
    """当前行是表头、下一行是分隔行，且列数 >= 2 才判定为表格起点"""
    if i + 1 >= len(lines):
        return False
    cur, nxt = lines[i].strip(), lines[i + 1].strip()
    if not cur.startswith("|"):
        return False
    if not re.match(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$", nxt):
        return False
    return len(_split_row(cur)) >= 2


def _split_row(row):
    row = row.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|"):
        row = row[:-1]
    return [c.strip() for c in row.split("|")]


def _clean_cell(text):
    """text 类型单元格不渲染 markdown，去掉加粗/行内代码标记"""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"`(.+?)`", r"\1", text)
    return text.strip()


def _build_table_element(header, rows):
    """markdown 表格 -> 卡片 2.0 原生 table 组件"""
    ncol = len(header)
    columns = [
        {
            "name": "c{}".format(idx),
            "display_name": _clean_cell(h),
            "data_type": "text",
            "width": "auto",
            "horizontal_align": "left",
        }
        for idx, h in enumerate(header)
    ]
    row_objs = []
    for r in rows:
        cells = (r + [""] * ncol)[:ncol]
        row_objs.append({
            "c{}".format(idx): _clean_cell(c) for idx, c in enumerate(cells)
        })
    return {
        "tag": "table",
        "page_size": min(10, max(1, len(row_objs))),
        "row_height": "low",
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "bold": True,
            "lines": 1,
        },
        "columns": columns,
        "rows": row_objs,
    }


def _table_to_md(header, rows):
    """超出原生表格数量上限时，回退为 markdown 文本表格"""
    out = ["| " + " | ".join(header) + " |",
           "|" + "---|" * len(header)]
    for r in rows:
        cells = (r + [""] * len(header))[:len(header)]
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# 内部工具：表格规范化 & 长文切分
# ---------------------------------------------------------------------------
def _split_md(md_text, max_bytes):
    """
    按 UTF-8 字节上限切分 Markdown。
    优先在空行（段落）边界切，单段落超长再按行切，尽量避免截断表格。
    """
    if not md_text:
        return []
    if len(md_text.encode("utf-8")) <= max_bytes:
        return [md_text]

    chunks, current = [], ""
    for para in re.split(r"\n{2,}", md_text):
        candidate = current + "\n\n" + para if current else para
        if len(candidate.encode("utf-8")) <= max_bytes:
            current = candidate
            continue
        if current:
            chunks.append(current)
        # 单个段落自身超长 -> 按行切
        if len(para.encode("utf-8")) > max_bytes:
            buf = ""
            for line in para.split("\n"):
                cand = buf + "\n" + line if buf else line
                if len(cand.encode("utf-8")) <= max_bytes:
                    buf = cand
                else:
                    if buf:
                        chunks.append(buf)
                    buf = line
            current = buf
        else:
            current = para
    if current:
        chunks.append(current)
    return chunks


def _fix_tables(md_text):
    """
    规范化 Markdown 表格：
    1. 补齐行首/行尾缺失的 | ；
    2. 表头下方自动补分隔行（缺失时，列数按表头推断）；
    3. 列数与表头不一致的数据行，截断或补空对齐。
    """
    lines = md_text.split("\n")
    out = []
    i = 0
    while i < len(lines):
        line = lines[i]
        # 粗判：含 | 的行可能是表格的一部分
        if "|" in line:
            block = []
            while i < len(lines) and "|" in lines[i]:
                block.append(lines[i])
                i += 1
            out.extend(_normalize_table_block(block))
        else:
            out.append(line)
            i += 1
    return "\n".join(out)


def _normalize_table_block(block):
    if not block:
        return block

    header = _split_row(block[0])
    ncol = len(header)
    if ncol < 2:
        return block  # 不像表格，原样返回

    normalized = ["| " + " | ".join(header) + " |"]

    # 第二行是否为分隔行
    idx = 1
    if len(block) > 1 and re.match(
        r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$", block[1]
    ):
        idx = 2
    normalized.append("|" + "---|" * ncol)

    for row in block[idx:]:
        cells = _split_row(row)
        cells = (cells + [""] * ncol)[:ncol]  # 对齐列数
        normalized.append("| " + " | ".join(cells) + " |")
    return normalized


# ---------------------------------------------------------------------------
# 自测
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    demo = """# 每周巡检报告

**巡检时间**：2026-07-21

## 一、概览

- 虚拟机总数：1165 台
- 运行中：1100 台

## 二、明细

| 项目 | 负责人 | 状态 |
|---|---|---|
| 城市轨道交通编播中心 | 付兆强 | 进行中 |
| 鲁信集团AI服务器采购 | 付兆强 | 已交付 |

> 以上为自动生成的示例。"""
    payload = md_to_card(demo, template="turquoise")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
