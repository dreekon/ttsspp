# 提交剧本（2026-11-23）

> 状态：**待调度者手工执行**。本文件由 developer 按 `.cao/dev_flow/commit-cleanup-20261123/plan_final.md`
> 落盘，只描述提交动作；developer 全程未执行任何 git 写操作。
>
> 基线 HEAD：`dbbd80c5bd584ce23bc74b582c5ba8ea4369a6c3`
> 通用卫生规则：每批只用**显式路径** `git add`（禁止 `git add -A`），暂存后核对
> `git show --stat --name-status` 路径集合与本批清单逐字一致再 commit；消息用 `git commit -s`。

## 批次顺序与依赖

```
批次 1 (gitignore) → 批次 2 (LGDB 下线收尾) → 批次 3 (数据质量体检)
                   → 批次 4 (新闻板块切 AxData) → 批次 5 (LGDB 分钟测退役)
```

- 批次 1 必须最先：生效后根 `logs/`、`.omd/` 由 `??` 变为 `!!`，后续批次的 `git status` 才干净。
- 批次 3 内部强依赖：`data_collection_report.py` 在 `dqc is None` 时返回错误串，
  **必须与 `data_quality_check.py` 同批提交，不可拆分**。
- 批次 2、4、5 相互独立，可在批次 1 之后任意顺序执行；本文按主题顺序给出。

---

## 批次 1：忽略仓库根运行态目录

**git add 路径（1 文件）**

```
git add .gitignore
```

**提交**

```
git commit -s -m "chore(repo): 忽略仓库根 logs/、.omd/ 与 .cao/ 运行态目录"
```

**验证命令与通过判据**

- 暂存后：`git diff --cached --numstat -- .gitignore` = `5 0`
  （基线已有的 `.cao/` 3 行 + 本轮 `/logs/`、`/.omd/` 2 行；三者同属「运行态目录不入库」语义，同批提交合理）
- `git show --stat --name-status HEAD` → 仅 `.gitignore` 1 文件。
- `git check-ignore -v logs/data_quality_20261122.txt` 与 `git check-ignore -v .omd/notepad.md` 均 rc=0，
  分别打印 `/logs/`、`/.omd/`。
- `git status --porcelain --ignored | grep -E '^!! (logs/|\.omd/)'` 各命中 1 行。

**回滚**

- 未提交：`git reset HEAD .gitignore`
- 已提交：`git revert <sha>`

> ⚠️ 不要为了让 numstat 变成 `2 0` 而回滚基线里的 `.cao/` 三行——那是前序会话的合法改动。

---

## 批次 2：LGDB 下线收尾

**git add 路径（15 个修改 + 2 个删除 = 17 行）**

```
git add \
  AGENTS.md \
  docs/data-dictionary.md \
  docs/data-source-capability-matrix.md \
  docs/data-structure.md \
  docs/data-source-landing-map.md \
  docs/agent-facts.yaml \
  docs/features.md \
  docs/axdata-gaps-2026-11-22.md \
  .agents/skills/tsp-verify-data-source/SKILL.md \
  .agents/skills/tsp-verify-data-source/references/classification.md \
  .agents/skills/tsp-verify-data-source/references/lgdb-sync.md \
  .agents/skills/tsp-verify-data-source/references/probes.md \
  .agents/skills/tsp-verify-data-source/references/units.md \
  scripts/trading/scripts/lgdb_schema.py \
  scripts/trading/hermes_scripts/briefing_materials.sh \
  scripts/trading/scripts/sync_watchlist_lgdb.py \
  scripts/trading/scripts/lgdb_smoke_test.py
```

（15 个 M：上面清单里的前 15 个路径（含 `lgdb_schema.py`）；2 个 D：最后两个脚本。Git 2.x 下
`git add <已删除路径>` 即记录 D，**不要用 `git add -A -- <路径>`**。
注：`plan_final.md` 步骤 9 写作「16 个修改文件」，但该处逐行枚举的也只有 15 个路径，属计划笔误；
本批以**显式路径清单**为准，计数为 15 M + 2 D = 17 行。）

**提交**

```
git commit -s -m "refactor(lgdb): LGDB 下线收尾——退役两个失效脚本并把文档口径统一为已停用"
```

**验证命令与通过判据**

- `git diff --cached --name-status` = 15 个 `M` + 2 个 `D`（合计 17 行），无其他路径
  （`plan_final.md` 步骤 9 及验收条件里的「16 M / 18 行」为计划笔误，以其枚举清单为准）。
- `grep -rn 'sync_watchlist_lgdb\|lgdb_smoke_test' backend/app scripts/trading scripts/ops .agents docs`：
  `backend/app`、`.agents`、`scripts/trading`（除 README_LGDB.md）、`scripts/ops` 零命中；
  仅 `scripts/trading/scripts/README_LGDB.md` 尚有历史引用（该文件本轮不改，见遗留项）。
- `grep -rn 'sync_watchlist_lgdb\|lgdb_smoke_test' backend/app scripts .agents docs`（无 include，验收原命令）：
  除上述 README_LGDB.md 历史存档与本剧本自身（含待删路径列表与遗留登记）外零命中；
  若含 `__pycache__` 会命中年份早于本轮、且被 .gitignore 忽略的陈旧 `.pyc`，属缓存假阳性，以源文件判定。
- `cd scripts/trading/scripts && /usr/bin/python3 -c "import lgdb_schema; print(len(lgdb_schema.CUSTOM_TABLES))"` → `1`
- `/usr/bin/python3 -c "import lgdb_client, lgdb_writer"` 成功。

**回滚**：`git revert <sha>`

**说明**：`docs/axdata-gaps-2026-11-22.md` 主体是两融无落盘路径，与 LGDB 下线同主题，只在本批提交，
批次 3 不再重复列出。`scripts/trading/scripts/README_LGDB.md` **不在本批**（实测工作区无改动）。

---

## 批次 3：数据质量体检

**git add 路径（7 文件）**

```
git add \
  scripts/trading/scripts/data_quality_check.py \
  scripts/trading/scripts/data_collection_report.py \
  scripts/daily_data_report.py \
  backend/tests/test_data_quality_check.py \
  backend/tests/test_daily_data_report_news.py \
  docs/data-quality-residual-2026-11-23.md \
  docs/known-gaps.yaml
```

**提交**

```
git commit -s -m "feat(data-quality): 新增数据质量体检并接入采集日报与新闻链路探针"
```

**验证命令与通过判据**

- `git diff --cached --name-status` = 7 行，无其他路径。
- `cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet --with pytest --with pytest-asyncio python -m pytest tests/test_data_quality_check.py tests/test_daily_data_report_news.py -q` → **35 passed**。
- `/usr/bin/python3 scripts/trading/scripts/data_quality_check.py --date 2026-11-23 --no-write` → 正常输出 3 项 P0。
- `/usr/bin/python3 -c "import sys; sys.path.insert(0,'scripts/trading/scripts'); import data_collection_report; print('ok')"` → `ok`。
- known-gaps 证据链（改用 Python 内联断言，避免 shell 引号问题）：

```
/usr/bin/python3 - <<'PY'
import yaml
y = yaml.safe_load(open('docs/known-gaps.yaml'))
gaps = y['gaps'] if isinstance(y, dict) else y
g = [x for x in gaps if x['id'] == 'bj-minute-missing-2026-11-10']
assert len(g) == 1 and g[0]['status'] == 'closed'
r = (g[0].get('reason') or '') + (g[0].get('mitigation') or '')
assert 'source=tdx' in r.replace(' ', '')
assert '104 个' in r and '2026-07-01' in r
print('ok')
PY
```

**回滚**：`git revert <sha>`

> 依赖：`data_collection_report.py` 依赖 `data_quality_check.py`，二者同批，不可拆。

---

## 批次 4：新闻板块切 AxData

**git add 路径（2 文件）**

```
git add scripts/trading/scripts/news_sector_split.py scripts/trading/scripts/import_news_to_ext.py
```

**提交**

```
git commit -s -m "refactor(news): 板块映射切 AxData 与本地维表，新闻入库按过期时间选会话"
```

**验证命令与通过判据**

- `git diff --cached --name-status` = 2 行。
- `/usr/bin/python3 -c "import sys; sys.path.insert(0,'scripts/trading/scripts'); import news_sector_split, import_news_to_ext; print('ok')"` → `ok`。
- `bash -n scripts/trading/hermes_scripts/briefing_materials.sh` → rc=0（该脚本已归批次 2，本批不再列出）。
- `grep -n '已删除' scripts/trading/hermes_scripts/briefing_materials.sh` → 零命中。

**回滚**：`git revert <sha>`

---

## 批次 5：LGDB 分钟测退役

**git add 路径（1 文件）**

```
git add backend/tests/test_custom_minute_config.py
```

**提交**

```
git commit -s -m "test(minute): 守卫随 LGDB 下线一并退役" \
  -m "删除 test_lgdb_minute_datasets_declare_shares_to_lots_transform 与 test_lgdb_minute_volume_transform_actually_divides：两者守护 LGDB 分钟K volume 股→手 转换，data/data_sources/lgdb.yaml 已不存在（data/** 不入库），原靠 pytest.skip 兜底。"
```

**验证命令与通过判据**

- `git diff --cached --name-status` = 1 行。
- `cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet --with pytest --with pytest-asyncio python -m pytest tests/test_custom_minute_config.py -q` → 全绿。
- `grep -rn 'test_lgdb_minute_datasets_declare_shares_to_lots_transform\|test_lgdb_minute_volume_transform_actually_divides' backend/tests` → 零命中。

**回滚**：`git revert <sha>`

---

## 收尾（全部 5 批完成后）

> 本节三条为**提交后**判据，build 阶段无法验证；developer 交付时 `git log -1` 仍为基线 `dbbd80c5`、
> `git status` 非空、索引中两个脚本仍计数（工作区仅 ` D`），均属预期，不代表实现缺陷。

- `git status --porcelain` 应为空（若仍有 `README_LGDB.md` 等遗留项，见下节登记）。
- `git ls-files | grep -ci lgdb` → **12**（14 减本轮删的两个）。删除目前只在工作区（` D`），
  须批次 2 暂存并提交后才从索引消失；**暂存后先跑**
  `git diff --cached --name-only | grep -ci lgdb` 确认剩余索引命中 = 12，再提交。
- `git log --oneline -5` 显示 5 条新提交。
- 全量回归：`cd backend && env -u PYTHONPATH -u PYTHONHOME -u VIRTUAL_ENV uv run --quiet --with pytest --with pytest-asyncio python -m pytest tests -q`（约 390s，预期 5799 passed）。

## 遗留项登记（本轮不处理）

- `scripts/trading/scripts/README_LGDB.md` 仍引用已删的 `lgdb_smoke_test.py`（第 17/29/136 行）。
  该文件本轮**不在白名单、无改动**，历史存档保留；如需清理另立任务。
  **零命中口径**：除该历史存档与本剧本自身的路径引用外，`backend/app`、其余 `scripts/`、`.agents`、
  `docs`（其他文件）中无任何引用；代码与调度层零调用点。
- 3 个 `*.bak*` 文件（`lgdb_client.py.bak-20261015-lgdb15`、`lgdb_reader.py.bak.lgdb`、`trading_common.py.bak.lgdb`）
  被 .gitignore 匹配却仍在库，待调度者决定是否 `git rm --cached`。
- 仍 import 已裁表的脚本（`collect_nav_morning.py`、`midday_scan.py`、`collect_remote_aux.py`、`akshare_collect.py`、
  `daily_board_review_v6.py` 等）仍注册于 `backend/app/jobs/trading_scripts.py`，调度清理另立任务。
