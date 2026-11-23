# 字段口径验证（volume 股→手 / pre_close / 股本）

> 由 `SKILL.md` 拆出（体积治理）。核心结论见 SKILL.md，完整对照表与验证脚本在此。

拿到数据后**必须验单位**，否则数对但量级错 100 倍：

| 项 | 事实（2026-10-23 实测） | 怎么验 |
| :--- | :--- | :--- |
| ~~LGDB volume~~（LGDB 已下线） | **股**，TSP 契约 **手**，须 ÷100 | 比对同日 fuyao 日K：600519 桥 3351400 vs 本地 33514，恰 100 倍 |
| ~~LGDB amount~~（LGDB 已下线） | **元**，与 TSP 一致，不换算 | 桥与本地 amount 比中位数 = 1.000000 |
| `pre_close` | **只在早年错**：2014 年区间恒为前日 close 的 0.42~0.44 倍（未复权），近 6 日 0 异常 | 逐日比 `pre_close` vs 前一日 `close`，分早年/近期两组 |
| `total_share`/`float_share` | 错（股本停在除权时点）；但 `total_mv`/`float_mv` 可信 | 算 `total_mv/total_share/close`，恒不等于 1 即股本没更新 |

**换算函数不统一，别照抄相邻文件**：`plugins/fuyao/provider.py`、`plugins/tdxquant/provider.py`
用 `math.floor(股/100)`，而历史上那批 LGDB 回补脚本（**均已删除**）用 `round(股/100)`
（**全部已删除**：2026-11-13 删 4 个，2026-11-14 删最后 3 个）。
整百股等价，非整百股差 1 手 —— 改回补代码前先看目标文件用的是哪个。
**AxData 侧不换算**：`daily.vol` 已是手，`mapping.norm_vol` 只放行
`vol_unit="lot"`，再 ÷100 就是错。

```bash
# 验单位：桥 vs 本地同日同标的
cd ~/projects/tsp && backend/.venv/bin/python - <<'EOF'
import polars as pl, httpx, statistics
df = pl.read_parquet("data/kline_minute/date=2026-10-21/part.parquet").filter(pl.col("symbol")=="600519.SH")
local = {str(r["datetime"]).strip(): r for r in df.iter_rows(named=True)}
r = httpx.post("http://10.10.10.10:3021/minute", json={"symbols":["600519.SH"],
    "start_time":"2026-10-21 09:30:00","end_time":"2026-10-21 15:00:00"}, timeout=40)
bridge = {x["datetime"]: x for x in r.json()["data"]}
rv = [bridge[t]["volume"]/local[t]["volume"] for t in set(local)&set(bridge) if local[t]["volume"]]
ra = [bridge[t]["amount"]/local[t]["amount"] for t in set(local)&set(bridge) if local[t]["amount"]]
print(f"volume 比 中位数={statistics.median(rv):.2f}（应≈100）")
print(f"amount 比 中位数={statistics.median(ra):.6f}（应≈1）")
EOF
```

## 硬缺口的判真方式：source 列能骗人

**有行 ≠ 有官方数据。** 判据用**构成式**表达，不写死行数（盘中每轮都在涨）：

```bash
backend/.venv/bin/python - <<'EOF'
import polars as pl, collections
df = pl.read_parquet("data/kline_minute/date=2026-10-23/part.parquet")
bj = df.filter(pl.col("symbol").str.ends_with(".BJ"))
print("BJ 行:", bj.height, "| source:", dict(collections.Counter(bj["source"].to_list())))
# 判据: source 出现 gtimg/lgdb 才是官方数据；只有 intraday_buffer = 快照合成
EOF
```

**北交所分钟：axdata 有，gtimg/桥没有。** gtimg `mkline?param=bj920000,m1,,320` → `m1: []`；
桥 `POST /minute` 对 `920000.BJ` → `{"data": []}`（沪深同参数返 242 根）；
TickFlow Free 档无 `minute` 能力。但 axdata `table=minute` 返回 BJ：2026-11-20 有 7,743 个代码、
其中 356 个 `.BJ`；TSP 同日 `kline_minute` 也是 356 只 BJ / 86,152 行，source 全为 `axdata`。
真实缺口是窗口：2026-01-21~2026-06-30 共 104 个交易日，两侧同时零 BJ（`docs/known-gaps.yaml`
的 `bj-minute-missing-2026-11-10`）。
