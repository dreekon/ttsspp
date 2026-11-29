"""CI 禁令：禁止「按 `date=` 分区拼 `part.parquet`」这类读点（阶段 2）。

## 为什么只禁这一类

2026-11-12 实测：`backend/app` 下 46 行 / 28 文件含 `part.parquet` 字面量。
但它们不是一类东西，混在一起数会逼着人去改本来正确的代码：

- **`date=YYYY-MM-DD/part.parquet` 拼接** —— 真问题。上游首次写入分区落的是
  `part-stream-{i}.parquet`，第二次追加才合并成 `part.parquet`。自己拼后者的
  读点会读不到「刚写第一天」的数据，2026-11-09 那次「最新一天静默不可见」就是
  这个写法造成的。正确做法是走 `partition_parquets()` / `read_table()`。
- **单文件表** —— `financials/`、`ext_data/<id>/`、`fund_nav/`、`user_trades/`、
  `share_capital`、`regime_builder`、`market_mainline` 等根本没有 `date=` 分区，
  落盘名就叫 `part.parquet`，这是契约本身，不是 bug。
- **写路径** —— 往 `date=` 分区里写 `part.parquet` 是落盘约定；改成别的名字反而
  破坏了 `repository.partition_parquets` 的合并语义。见 `WRITE_PATHS`。

所以禁令的靶子是**第一类**，基线也只数第一类。

## 计数口径

一个命中 = 一条语句同时满足「路径里出现 `date=`」和「文件名是 `part.parquet`」：

1. `... / f"date={d}" / "part.parquet"` —— 直接拼；
2. `for d in root.glob("date=*"): ... d / "part.parquet"` —— 变量中转，靠展开
   本文件内的赋值/循环变量还原（深度 3，够用且不会误连）；
3. `base.glob("date=*/part.parquet")` —— 一次性 glob。

注释与文档串里的提及不计（`ast` 解析，不是正则扫行）——否则一份好注释会被判违规。

## 白名单（迁移期，带退出条件）

| 路径 | 为什么允许 | 退出条件 |
|---|---|---|
| `app/tickflow/repository.py` | `partition_parquets` 定义处；写路径本来就要拼 `part.parquet` | 不退出 |
| `app/services/table_reader.py` | 读路径收敛的实现处 | 不退出 |
| `app/plugins/**` | 插件自带写路径，且不 import `app.services` | 插件改走 read_table 后 |
| `app/services/kline_ext_schema.py` | `lgdb_daily_ext_backfill` 的继任者（2026-11-13 逐字搬运），沿用它原有的 `lgdb_` 前缀豁免 | 该模块迁到 `scripts/ops/` 或改用 `partition_parquets` 后 |
| `app/indicators/pipeline.py` | 指标管道写 enriched 分区 | 写路径，不退出 |

## `scripts/ops/` 也已纳入扫描（2026-11-13）

运维脚本读的是同一批 `date=` 分区，只认 `part.parquet` 同样会漏掉 stream 命名的
交易日（2026-11-09 事故的同一根因）。这里用**同一套**判定与基线：迁移完成后
`SCRIPTS_BASELINE_*` 为 0，只许降不许升。脚本层的写路径（把整个分区合并后落
`part.parquet`）与 app 层一样进 `SCRIPTS_WRITE_PATHS` 白名单，函数改名会让
`test_scripts_write_path_allowlist_is_still_accurate` 失败，提醒复核。

## 怎么让它变绿

不要改这个文件里的数字来「修」失败。正确做法是把读点迁到
`from app.services.table_reader import read_table` / `partition_parquets`，
然后**下调** `BASELINE_*`。基线只许降，不许升 —— 升基线等于承认又长回来了。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

APP_ROOT = Path(__file__).resolve().parents[1] / "app"
SCRIPTS_ROOT = Path(__file__).resolve().parents[2] / "scripts" / "ops"

PART_FILENAME = "part.parquet"
PARTITION_PREFIX = "date="

# 迁移期白名单：路径前缀 → 理由（与上面表格一一对应）。
WHITELIST_PREFIXES = (
    "tickflow/repository.py",
    "services/table_reader.py",
    "plugins/",
    "services/kline_ext_schema.py",
    "indicators/pipeline.py",
)

# 写路径：往 `date=` 分区里写 `part.parquet` 是落盘契约本身，不算读点。
# 按 (文件, 函数名) 精确匹配 —— 函数改名会在这里失败，提醒复核而不是静默放过。
WRITE_PATHS = {
    ("services/depth_service.py", "DepthService._persist"),
    ("services/kline_sync.py", "_write_minute_partition"),
    # v0.4.3：定日重拉把读到的分片合并后**整分区重写**为 part.parquet（写契约本身）。
    # 读侧已改走 partition_day_files，只有写目标仍拼字面量。
    ("services/kline_sync.py", "reload_minute_day"),
}

# 可迁移读点的现状（2026-11-12 迁移完成后：0）。只许下调，不许升。
BASELINE_LINES = 0
BASELINE_FILES = 0

# scripts/ops 目前没有需要永久豁免的路径：正确的 glob / 单文件表探测不会被本扫描
# 命中（本扫描只认「date= 分区 + part.parquet」这一种组合）。
SCRIPTS_WHITELIST_PREFIXES: tuple[str, ...] = ()

# scripts/ops 的整分区重写：读全部分片后落 `part.parquet` 并清掉旧分片，是落盘
# 契约本身（与 `minute_adjust` 的合并语义一致），不算「只认 part.parquet 的读点」。
SCRIPTS_WRITE_PATHS = {
    ("backfill_ext_ref_close.py", "main"),
    ("repair_daily_partitions.py", "_repair"),
    ("repair_ext_boundary.py", "repair"),
    ("repair_minute_volume_unit.py", "repair_day"),
}

# scripts/ops 迁移完成后：0。只许下调，不许升。
SCRIPTS_BASELINE_LINES = 0
SCRIPTS_BASELINE_FILES = 0


def _is_whitelisted(rel: str, prefixes: tuple[str, ...] = WHITELIST_PREFIXES) -> bool:
    return any(rel == p or rel.startswith(p) for p in prefixes)


def _qualnames(tree: ast.AST) -> dict[int, str]:
    """行号 → 所在函数/方法的限定名；用于把命中归到函数上。"""
    out: dict[int, str] = {}

    def walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}{child.name}"
                end = getattr(child, "end_lineno", None) or child.lineno
                for lineno in range(child.lineno, end + 1):
                    out[lineno] = name
                walk(child, f"{name}.")

    walk(tree, "")
    return out


def _bindings(tree: ast.AST) -> dict[str, list[ast.AST]]:
    """变量名 → 可能的取值表达式（赋值 + for 循环变量）。"""
    found: dict[str, list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    found.setdefault(target.id, []).append(node.value)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.value is not None:
                found.setdefault(node.target.id, []).append(node.value)
        elif isinstance(node, (ast.For, ast.comprehension)):
            if isinstance(node.target, ast.Name):
                found.setdefault(node.target.id, []).append(node.iter)
    return found


def _expand(
    node: ast.AST | None,
    src: str,
    binds: dict[str, list[ast.AST]],
    depth: int = 3,
    seen: frozenset[str] = frozenset(),
) -> str:
    """把一个路径表达式展开成「所有可能来源的源码文本」，用于判断是否含 `date=`。"""
    if node is None or depth <= 0:
        return ""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _expand(node.left, src, binds, depth - 1, seen)
        right = _expand(node.right, src, binds, depth - 1, seen)
        return f"{left} / {right}"
    if isinstance(node, ast.Name):
        if node.id in seen or node.id not in binds:
            return node.id
        inner = frozenset(seen | {node.id})
        parts = [_expand(t, src, binds, depth - 1, inner) for t in binds[node.id]]
        return " | ".join(parts)
    segment = ast.get_source_segment(src, node) or ""
    if depth <= 0:
        return segment
    extra: list[str] = []
    for child in ast.walk(node):
        if not isinstance(child, ast.Name) or child is node:
            continue
        if child.id in binds and child.id not in seen:
            inner = frozenset(seen | {child.id})
            extra.append(" | ".join(_expand(t, src, binds, depth - 1, inner) for t in binds[child.id]))
    return " ".join([segment, *extra])


def _has_part_filename(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Constant) and child.value == PART_FILENAME
        for child in ast.walk(node)
    )


def _partition_hits(rel: str, src: str) -> list[tuple[str, int, str, str]]:
    """返回 [(文件, 行号, 限定名, 源码行)] —— 只报「date= 分区 + part.parquet」。"""
    try:
        tree = ast.parse(src)
    except SyntaxError:  # 语法错误的文件交给其他测试报，这里不重复失败
        return []
    binds = _bindings(tree)
    quals = _qualnames(tree)
    lines = src.splitlines()
    hits: list[tuple[int, str]] = []

    # 形式 3：glob("date=*/part.parquet")
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "glob"
        ):
            segment = ast.get_source_segment(src, node) or ""
            if PARTITION_PREFIX in segment and PART_FILENAME in segment:
                hits.append((node.lineno, segment))

    # 形式 1/2：`... / "part.parquet"`，展开变量后含 date=
    seen_lines = {lineno for lineno, _ in hits}
    for node in ast.walk(tree):
        if not isinstance(node, ast.BinOp) or not isinstance(node.op, ast.Div):
            continue
        if not _has_part_filename(node) or node.lineno in seen_lines:
            continue
        if PARTITION_PREFIX in _expand(node, src, binds):
            hits.append((node.lineno, ast.get_source_segment(src, node) or ""))

    out: list[tuple[str, int, str, str]] = []
    for lineno, segment in sorted(hits):
        line = lines[lineno - 1].strip() if 0 < lineno <= len(lines) else segment.strip()
        out.append((rel, lineno, quals.get(lineno, "<module>"), line))
    return out


def _scan(
    root: Path = APP_ROOT,
    *,
    whitelist: tuple[str, ...] = WHITELIST_PREFIXES,
    write_paths: set[tuple[str, str]] = WRITE_PATHS,
) -> tuple[list[tuple[str, int, str, str]], set[str]]:
    """扫描非白名单文件，返回 (可迁移读点命中, 全部含分区拼接的文件集合)。"""
    hits: list[tuple[str, int, str, str]] = []
    all_files: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if _is_whitelisted(rel, whitelist):
            continue
        try:
            src = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for hit in _partition_hits(rel, src):
            all_files.add(rel)
            if (rel, hit[2]) in write_paths:
                continue
            hits.append(hit)
    return hits, all_files


def test_no_new_partition_part_parquet_reads():
    """可迁移的「date= 分区拼 part.parquet」读点不得增长。失败请迁移，不要上调 BASELINE。"""
    hits, _ = _scan()
    files = {rel for rel, *_ in hits}

    detail = "\n".join(f"  {rel}:{lineno}  [{qual}]  {line}" for rel, lineno, qual, line in hits)
    assert len(hits) <= BASELINE_LINES, (
        f"「date= 分区拼 part.parquet」读点从 {BASELINE_LINES} 涨到 {len(hits)} 行。\n"
        f"请改用 `from app.services.table_reader import read_table`（单日）或\n"
        f"`partition_parquets(day_dir)`（要文件列表）。\n当前全部命中：\n{detail}"
    )
    assert len(files) <= BASELINE_FILES, (
        f"含此类读点的文件从 {BASELINE_FILES} 涨到 {len(files)} 个：{sorted(files)}\n{detail}"
    )


def test_no_new_partition_part_parquet_reads_in_scripts_ops():
    """`scripts/ops/` 同样不得出现「date= 分区拼 part.parquet」读点。

    运维脚本读的是同一批分区，只认 `part.parquet` 会漏掉 stream 命名的交易日
    （2026-11-09 事故根因），修数脚本会因此静默跳过或拿不完整基底覆盖。
    """
    hits, _ = _scan(
        SCRIPTS_ROOT,
        whitelist=SCRIPTS_WHITELIST_PREFIXES,
        write_paths=SCRIPTS_WRITE_PATHS,
    )
    files = {rel for rel, *_ in hits}

    detail = "\n".join(f"  {rel}:{lineno}  [{qual}]  {line}" for rel, lineno, qual, line in hits)
    assert len(hits) <= SCRIPTS_BASELINE_LINES, (
        f"scripts/ops 的「date= 分区拼 part.parquet」读点从 {SCRIPTS_BASELINE_LINES} "
        f"涨到 {len(hits)} 行。\n"
        f"请改用 `partition_parquets(day_dir)`（脚本已在 sys.path 里加 backend 时）\n"
        f"或 `sorted(day_dir.glob('part*.parquet'))`。\n当前全部命中：\n{detail}"
    )
    assert len(files) <= SCRIPTS_BASELINE_FILES, (
        f"scripts/ops 含此类读点的文件从 {SCRIPTS_BASELINE_FILES} 涨到 "
        f"{len(files)} 个：{sorted(files)}\n{detail}"
    )


def test_write_path_allowlist_is_still_accurate():
    """写路径清单必须仍能对上真实命中 —— 函数改名后要复核，而不是静默失效。"""
    _, all_files = _scan()
    seen: set[tuple[str, str]] = set()
    for rel in all_files:
        src = (APP_ROOT / rel).read_text(encoding="utf-8")
        for hit in _partition_hits(rel, src):
            seen.add((hit[0], hit[2]))
    stale = sorted(WRITE_PATHS - seen)
    assert not stale, (
        "这些写路径已经不再有 date= 分区拼接命中，请从 WRITE_PATHS 删除"
        f"（否则白名单会无限期变大）：{stale}"
    )


def test_scripts_write_path_allowlist_is_still_accurate():
    """scripts/ops 的写路径白名单同样必须对得上真实命中。"""
    _, all_files = _scan(
        SCRIPTS_ROOT,
        whitelist=SCRIPTS_WHITELIST_PREFIXES,
        write_paths=SCRIPTS_WRITE_PATHS,
    )
    seen: set[tuple[str, str]] = set()
    for rel in all_files:
        src = (SCRIPTS_ROOT / rel).read_text(encoding="utf-8")
        for hit in _partition_hits(rel, src):
            seen.add((hit[0], hit[2]))
    stale = sorted(SCRIPTS_WRITE_PATHS - seen)
    assert not stale, (
        "这些 scripts/ops 写路径已经不再有 date= 分区拼接命中，请从 "
        f"SCRIPTS_WRITE_PATHS 删除（否则白名单会无限期变大）：{stale}"
    )


def test_whitelist_entries_are_still_needed():
    """白名单里的路径如果已经没人用了，就该从白名单删掉。"""
    present = {
        path.relative_to(APP_ROOT).as_posix()
        for path in APP_ROOT.rglob("*.py")
        if PART_FILENAME in path.read_text(encoding="utf-8", errors="replace")
    }
    unused = [
        p for p in WHITELIST_PREFIXES
        if not any(rel == p or rel.startswith(p) for rel in present)
    ]
    assert not unused, f"白名单里这些路径已经没有 part.parquet 了，请删除：{unused}"


def test_partition_parquets_is_the_only_reader_helper():
    """`partition_parquets` 必须仍从 repository 导出 —— 迁移目标不能半路消失。"""
    from app.tickflow.repository import partition_parquets

    assert callable(partition_parquets)


def test_table_reader_does_not_splice_partitions():
    """收敛目标本身不能再拼 date= 分区（否则这条禁令自相矛盾）。"""
    src = (APP_ROOT / "services" / "table_reader.py").read_text(encoding="utf-8")
    hits = _partition_hits("services/table_reader.py", src)
    assert not hits, f"table_reader 里出现了分区拼接：{hits}"


@pytest.mark.parametrize("table", ["kline_daily", "kline_daily_enriched", "kline_daily_ext"])
def test_high_traffic_tables_have_a_registry_entry(table):
    """迁移按表推进，先钉住三张日K表都在 registry 里，否则 read_table 无 schema 可用。"""
    from app.services.schema_registry import get_schema

    assert get_schema(table) is not None
