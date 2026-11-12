#!/usr/bin/env python3
"""ETF 复权因子：从 AxData `fund_etf_dividend` 事件表反推（补 2014–2025 历史）。

## 为什么需要第三条路

`adj_factor_etf` 现有两个来源，都补不了历史：

| 来源 | 覆盖 | 缺口原因 |
| :--- | :--- | :--- |
| 扶摇 `adj_factor` dump | 2026-07 起 / 194 只 | dump 明确「只含股票，不含 ETF/LOF/REIT」 |
| `etf_adj_factor_derive`（ext 反推） | 2026 年 / 全市场 | 依赖 `kline_etf_daily_ext.pre_close`，该列 2024 年之前 100% 为空 |

`axdata` 的 `daily.pre_close` 也不能救：实测 2025 年之前 ETF 段**全为 null**
（2022 年 181,797 行、0 条非空），所以「换一个源读 pre_close」是死路。

唯一能落到 2014 年之前的是**除权事件本身**：新浪 `hfq.js` 按事件下发累计分红
`u` 与累计份额折算倍数 `s`，AxData 已把它落成 `fund_etf_dividend` 表
（468 只 / 2,715 事件 / 2005-08-15 起）。本模块把事件换算成 `ex_factor`。

## 口径

    参考价 ref = (prev_close − (u_当 − u_前)) × s_前 / s_当
    ex_factor  = prev_close / ref

即交易所标准式 `(P − D) / (1 + S)`：**分红先减、再按折算比例缩放**。写成
`prev_close × s_前/s_当 − 分红` 是错的 —— 那样分红逃过了缩放，同日既分红又
折算的事件会偏。实测 `159922.SZ` 2024-12-02（1 份折 2.5 份、每份派 0.1292）：
正确参考价 2.411920，错式 2.334400，差 3.3%。全库 2,715 条事件里只有 1 条
ETF 事件同时含两种，所以这个错在 provider 对打里完全看不见。

`prev_close` 取**本地完整日K**的上一交易日收盘（不是 ext 的 `pre_close`）。
两个累计值都是运行总额，所以单次事件的量必须取差分。

**首条事件必须从基线起算**：新浪在 hfq.js 末尾固定下发
`1900-01-01, s=1, u=0` 的哨兵行，AxData 解析时按日期丢掉它，于是每只基金的
第一条事件没有前一行。不补 `s_前=1, u_前=0` 的话，纯份额折算的基金（往往只有
一条事件，如 `159558.SZ` 2026-07-09 的 3:1）会整只消失。实测这会让 267 条权威
provider 行少命中 52 条。

## 按代码段分流：`s` 对 LOF 有害

`kline_etf_daily` 里混着 LOF（`16xxxx` 段，284 只）。ETF 的 `s` 是份额折算，
LOF 的 `s` 在个别历史日发生过**单位换算**跳变。实测 `s` 变动 >5% 的行：

| 段 | 行数 | `s` 让隐含涨跌幅更合理 | `s` 让隐含涨跌幅更离谱 |
| :--- | ---: | ---: | ---: |
| ETF（159/51x/56x/58x） | 183 | **182** | 1（510500，重复状态行） |
| LOF（16x） | 5 | 0 | **5** |

LOF 那 5 行的 `s_前/s_当` 是 5.96×~33.56×（161903.SZ 2010-01-20：`s` 1.0 → 0.0298，
当日价格只跌 4.9%），照 `s` 缩放会把参考价算错 97%。所以：

* **ETF 段走双通道**（`s` + `u`）；
* **LOF 段只走 `u`**（`s` 记 1，等价于忽略）。

ETF 段唯一的反例是 `510500.SH` 2022-08-26，它的成因不是 `s` 本身错，而是
**新浪把同一个累计值重复挂在两个交易日上**：08-26 与 08-29 两行都是
`s=0.321081, u=0`，真实的 3.1× 折算只发生在 08-29。照搬会推出 08-26 一条
+14.3% 的假因子、08-29 一条 −12.7% 的假因子。**任何阈值都分不开它**（14.3%
落在正常拆分区间内），所以这里按「`(s, u)` 与上一行完全相同 ⇒ 不含新事件信息」
去重，保留该段的最后一行：08-26 被丢弃，08-29 的隐含涨跌幅变成 −0.06%。
全库 2,715 条事件里只有这一行命中。

## 与 provider 的实测一致性

TSP 权威 `adj_factor_etf`（`source=provider`，194 只 / 2026-07-01 起）267 条行，
本模块命中 **196 条**，相对误差中位 **0.006%**、p95 0.048%、最大 0.075%，
**0 条 >0.1%**。未命中的 71 条全部是 `180xxx` / `508xxx` 公募 REITs ——
新浪根本不为它们发布 hfq.js（HTTP 404），ETF 侧 0 失配。

## 用法

    python -m app.services.etf_adj_factor_from_events            # dry-run
    python -m app.services.etf_adj_factor_from_events --apply    # 写入
    python -m app.services.etf_adj_factor_from_events --apply --recompute
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

import polars as pl

from app.plugins.axdata.client import AxDataClient, AxDataClientError
from app.services import adj_factor_store

TABLE = "fund_etf_dividend"
FIELDS = (
    "instrument_id",
    "fund_code",
    "dividend_date",
    "accumulated_dividend",
    "accumulated_split",
)

#: 新浪 hfq.js 哨兵行被丢弃后，首条事件的「前一行状态」。见模块 docstring。
BASELINE_SPLIT = 1.0
BASELINE_DIVIDEND = 0.0

#: 来源标记。`adj_factor_store.SOURCE_RANK` 里 `derived`(2) 与 `derived_lgdb`(2)
#: 同级，本来源同样是「用除权参考价反推」，只是依据的事件表不同，故取同级。
SOURCE = "derived"

#: 事件换算出的事件因子与 1 的最小距离。小于此值视为无除权（价格取整噪声）。
TOL = 1e-3

#: 合理性守卫：按事件重算的参考价，与实际收盘的偏离超过此值即判为坏事件。
#: ETF 段实测 p99 = 6.42%（拆分日为主），取 25% 只拦真正的口径错。
#: 这个阈值**不**承担「识别新浪记错日期」的职责 —— 那种事（510500 2022-08-26）
#: 偏离只有 14.3%，与正常拆分分不开；识别它靠上面的重复行去重。
MAX_IMPLIED_MOVE = 0.25

#: `s` 变动超过此倍数才认为是真实折算，否则 `s` 的微小抖动不参与计算。
MIN_SPLIT_RATIO_MOVE = 0.05

#: LOF 代码段前缀（`16xxxx`）。这些标的的 `s` 含单位换算，不参与折算。
LOF_PREFIXES = ("160", "161", "162", "163", "164", "165", "166", "167", "168", "169")


def resolve_data_dir(start: Path | None = None) -> Path:
    here = (start or Path(__file__).resolve())
    for up in here.parents:
        if (up / "data" / "kline_etf_daily").is_dir():
            return up / "data"
    return Path("data")


def is_lof(symbol: str) -> bool:
    """`16xxxx` 段是 LOF，`s` 是单位换算而非份额折算。"""
    return symbol.split(".", 1)[0][:3] in LOF_PREFIXES


def fetch_events(client: AxDataClient | None = None) -> pl.DataFrame:
    """读全量事件表。失败必须抛错 —— 空表会被误读成「没有除权」。"""
    own = client is None
    client = client or AxDataClient()
    rows: list[dict] = []
    try:
        for page in client.query_paged(TABLE, fields=list(FIELDS)):
            rows.extend(page)
    except AxDataClientError:
        raise
    finally:
        if own:
            client.close()
    if not rows:
        return pl.DataFrame()
    frame = pl.DataFrame(rows)
    return frame.with_columns(
        pl.col("dividend_date").cast(pl.String).str.replace_all("-", "").str.to_date(
            "%Y%m%d", strict=False
        ).alias("trade_date"),
        pl.col("accumulated_dividend").cast(pl.Float64),
        pl.col("accumulated_split").cast(pl.Float64),
    ).filter(
        pl.col("instrument_id").is_not_null() & pl.col("trade_date").is_not_null()
    )


def load_daily_prev(data_dir: Path) -> pl.DataFrame:
    """`(symbol, date)` → 上一交易日收盘。取**未 join 的完整日K**。

    ext 的 `pre_close` 不能替代：它 2024 年之前全为空，而这里要的正是那段历史。
    上一根K线必须是上一交易日，否则整行跳过 —— 分区缺口会把「缺一天」放大成
    全市场假除权（2026-10-26 / 11-03 各 1700 只的伪信号就是这么来的）。
    """
    parts = sorted((data_dir / "kline_etf_daily").glob("date=*/part*.parquet"))
    if not parts:
        raise ValueError(f"找不到日K分区: {data_dir / 'kline_etf_daily'}")
    daily = (
        pl.concat(
            [
                pl.read_parquet(p, columns=["symbol", "date", "close"])
                for p in parts
            ],
            how="diagonal_relaxed",
        )
        .unique(["symbol", "date"])
        .filter(pl.col("close") > 0)
        .sort(["symbol", "date"])
    )
    return daily.select(
        pl.col("symbol"),
        pl.col("date").alias("trade_date"),
        pl.col("close").shift(1).over("symbol").alias("prev_close"),
        pl.col("date").shift(1).over("symbol").alias("prev_day"),
        pl.col("close").alias("cur_close"),
    ).filter(pl.col("prev_close").is_not_null())


def drop_repeated_states(events: pl.DataFrame) -> pl.DataFrame:
    """同一只基金里 `(s, u)` 与上一行完全相同的行 → 不是新事件，丢掉。

    新浪会把同一个累计值重复挂在相邻两个交易日上（`510500.SH` 2022-08-26 与
    08-29 都是 `s=0.321081, u=0`）。第一行不含任何新信息，却会因为「比上一行
    的 s 变了」而算出一个假因子。保留该连续段的**最后一行** —— 真实重定价
    发生在最后一个挂载日。

    实测：全库 2,715 条事件里只有这 1 行命中；去掉后 `510500` 2022-08-26 的
    +14.3% 假因子消失，08-29 的隐含涨跌幅从 −12.7% 收敛到 −0.06%。
    """
    if events.is_empty():
        return events
    ordered = events.sort(["instrument_id", "trade_date"])
    s = pl.col("accumulated_split")
    u = pl.col("accumulated_dividend")
    is_last_of_run = (
        (s != s.shift(-1).over("instrument_id"))
        | (u != u.shift(-1).over("instrument_id"))
        | s.shift(-1).over("instrument_id").is_null()
    )
    return ordered.filter(is_last_of_run)


def events_to_rows(events: pl.DataFrame, daily: pl.DataFrame) -> pl.DataFrame:
    """事件表 → 每个事件一行的 `ex_factor`（已过合理性守卫）。

    纯函数：输入输出都是 frame，便于用构造数据钉住口径。
    """
    if events.is_empty() or daily.is_empty():
        return pl.DataFrame(
            schema={
                "symbol": pl.String,
                "trade_date": pl.Date,
                "ex_factor": pl.Float64,
                "source": pl.String,
            }
        )

    ev = drop_repeated_states(events).with_columns(
        pl.col("accumulated_split")
        .shift(1)
        .over("instrument_id")
        .fill_null(BASELINE_SPLIT)
        .alias("s_prev"),
        pl.col("accumulated_dividend")
        .shift(1)
        .over("instrument_id")
        .fill_null(BASELINE_DIVIDEND)
        .alias("u_prev"),
    )
    ev = ev.with_columns(
        # LOF 的 `s` 是单位换算：置 1.0 让 s_前/s_当 = 1，等价于只走分红通道。
        pl.when(
            pl.col("instrument_id").map_elements(is_lof, return_dtype=pl.Boolean)
        )
        .then(pl.lit(1.0))
        .otherwise(pl.col("accumulated_split"))
        .alias("s_curr"),
        pl.when(
            pl.col("instrument_id").map_elements(is_lof, return_dtype=pl.Boolean)
        )
        .then(pl.lit(1.0))
        .otherwise(pl.col("s_prev"))
        .alias("s_prev"),
    )
    # 折算倍数几乎没动 → 视为无折算，避免 s 的末位抖动注入假因子。
    ev = ev.with_columns(
        pl.when(
            ((pl.col("s_prev") / pl.col("s_curr")) - 1).abs() < MIN_SPLIT_RATIO_MOVE
        )
        .then(pl.lit(1.0))
        .otherwise(pl.col("s_prev") / pl.col("s_curr"))
        .alias("s_scale"),
        (pl.col("accumulated_dividend") - pl.col("u_prev")).alias("cash"),
    )

    joined = ev.join(
        daily.rename({"symbol": "instrument_id"}), on=["instrument_id", "trade_date"],
        how="inner",
    )
    if joined.is_empty():
        return pl.DataFrame(
            schema={
                "symbol": pl.String,
                "trade_date": pl.Date,
                "ex_factor": pl.Float64,
                "source": pl.String,
            }
        )
    # 交易所口径：`ref = (P − D) / (1 + S)`，等价写法 `(P − D) × s_前/s_当`。
    # 分红**先减再缩放**，不是 `P×s − D` —— 后者让分红逃过了拆分缩放。
    # 实测 `159922.SZ` 2024-12-02（1 份折 2.5 份 + 每份派 0.1292）：正确参考价
    # 2.411920，错式给 2.334400，差 3.3%，因子差 3.2%。全库只有 1 条 ETF 事件
    # 同时含分红与折算，所以这个错在 provider 对打里看不见（provider 的
    # dividend/bonus 列全是 null）。
    out = joined.with_columns(
        ((pl.col("prev_close") - pl.col("cash")) * pl.col("s_scale")).alias("ref"),
    ).with_columns(
        (pl.col("prev_close") / pl.col("ref")).alias("ex_factor"),
        (pl.col("cur_close") / pl.col("ref") - 1).alias("implied"),
    )
    # 守卫 1：参考价必须为正（分红大于前收说明事件口径错）。
    # 守卫 2：按事件重算的参考价，与实际收盘的偏离不能超过正常波动区间。
    out = out.filter(
        (pl.col("ref") > 0)
        & ((pl.col("ex_factor") - 1).abs() > TOL)
        & (pl.col("implied").abs() <= MAX_IMPLIED_MOVE)
    )
    return out.select(
        pl.col("instrument_id").alias("symbol"),
        pl.col("trade_date"),
        pl.col("ex_factor").round(6),
        pl.lit(SOURCE).alias("source"),
    ).sort(["symbol", "trade_date"])


def review_against_provider(
    rows: pl.DataFrame, existing: pl.DataFrame, *, tol: float = 0.01
) -> pl.DataFrame:
    """事件推导值与 provider 值偏离超过 `tol` 的行 → 复核清单。

    这是唯一能发现「新浪把折算日记早一天」的手段。实测唯一命中是
    `510500.SH` 2022-08-26：新浪在那里就写了 0.280325 → 0.321081，但市场
    到 08-29 才重定价，于是 08-26 推出 +14.3%、08-29 推出 -12.7% 两个假事件。
    它的当日偏离（14.3%）落在正常拆分区间内，靠阈值分不开，只能靠权威值对打。

    本函数只产出清单，不删行 —— 事件表是源端事实，删掉就再也看不见了。
    """
    if rows.is_empty() or existing.is_empty() or "source" not in existing.columns:
        return pl.DataFrame()
    ref = existing.filter(pl.col("source") == "provider").select(
        "symbol", "trade_date", "ex_factor"
    )
    if ref.is_empty():
        return pl.DataFrame()
    diff = (
        rows.select("symbol", "trade_date", "ex_factor")
        .join(ref, on=["symbol", "trade_date"], how="inner", suffix="_provider")
        .filter(
            ((pl.col("ex_factor") - pl.col("ex_factor_provider")).abs()
             / pl.col("ex_factor_provider")) > tol
        )
        .sort(pl.col("ex_factor") - pl.col("ex_factor_provider"))
    )
    return diff


def derive(
    data_dir: Path | None = None,
    *,
    client: AxDataClient | None = None,
    stats: dict | None = None,
) -> pl.DataFrame:
    """读事件表 + 本地日K → 事件因子表。"""
    data_dir = data_dir or resolve_data_dir()
    events = fetch_events(client)
    if stats is not None:
        stats["events"] = events.height
        stats["funds"] = events["instrument_id"].n_unique() if events.height else 0
    daily = load_daily_prev(data_dir)
    out = events_to_rows(events, daily)
    if stats is not None:
        stats["rows"] = out.height
        stats["symbols"] = out["symbol"].n_unique() if out.height else 0
        if out.height:
            stats["first"] = out["trade_date"].min()
            stats["last"] = out["trade_date"].max()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="从 AxData 事件表反推 ETF 复权因子")
    ap.add_argument("--apply", action="store_true", help="写入 adj_factor_etf（默认 dry-run）")
    ap.add_argument("--data-dir", type=Path, default=None)
    ap.add_argument(
        "--recompute", action="store_true",
        help="写盘后重算受影响标的的 enriched（默认关闭，需显式开）",
    )
    ap.add_argument("--recompute-start", default=None, help="重算起点 ISO 日期")
    args = ap.parse_args(argv)

    data_dir = args.data_dir or resolve_data_dir()
    target = data_dir / "adj_factor_etf" / "all.parquet"
    existing = pl.read_parquet(target) if target.exists() else pl.DataFrame()

    stats: dict = {}
    try:
        rows = derive(data_dir, stats=stats)
    except AxDataClientError as exc:
        print(f"AxData 查询失败：{exc}")
        print("（这不是「没有除权」—— 事件表读不到时必须报错，不能静默返回空）")
        return 1

    print(f"事件表           : {stats.get('events', 0)} 行 / {stats.get('funds', 0)} 只")
    if rows.is_empty():
        print("没有可反推的事件（检查 fund_etf_dividend 与 kline_etf_daily）")
        return 1
    print(
        f"通过守卫的事件   : {rows.height} 行 / {rows['symbol'].n_unique()} 只 "
        f"({rows['trade_date'].min()} → {rows['trade_date'].max()})"
    )
    print(
        f"现有 adj_factor_etf: {existing.height} 行 / "
        f"{existing['symbol'].n_unique() if existing.height else 0} 只"
    )

    by_year = rows.with_columns(pl.col("trade_date").dt.year().alias("y")).group_by("y").len().sort("y")
    print("按年：" + "、".join(f"{r[0]}={r[1]}" for r in by_year.rows()))

    review = review_against_provider(rows, existing)
    if not review.is_empty():
        print(f"⚠ 与 provider 偏离 >1% 的事件: {review.height} 行（写入复核清单）")
        for row in review.head(10).rows(named=True):
            print(
                f"    {row['symbol']} {row['trade_date']} "
                f"derived={row['ex_factor']:.6f} provider={row['ex_factor_provider']:.6f}"
            )

    merged = adj_factor_store.merge(existing, rows, prefer="existing")
    print(f"合并后           : {merged.height} 行 / {merged['symbol'].n_unique()} 只")

    if not args.apply:
        print("\n[dry-run] 未写盘。确认后加 --apply")
        return 0

    review_path = data_dir / "adj_factor_etf" / "review_events.json"
    review_path.write_text(
        json.dumps(review.to_dicts(), ensure_ascii=False, default=str, indent=1),
        encoding="utf-8",
    )
    print(f"复核清单已写: {review_path}（{review.height} 行）")

    _, _, changed = adj_factor_store.write(
        target, rows, writer="etf_adj_factor_derive", prefer="existing",
        existing=existing,
    )
    print(f"已写入 {target}（{len(changed)} 只因子变化）")

    if changed and args.recompute:
        from app.indicators.pipeline import recompute_daily_symbols
        from app.services.etf_adj_factor_derive import first_daily_date
        from app.tickflow.repository import DataStore, KlineRepository

        start = (
            date.fromisoformat(args.recompute_start)
            if args.recompute_start
            else first_daily_date(data_dir, changed)
        )
        repo = KlineRepository(DataStore(data_dir))
        print(f"重算 {len(changed)} 只 ETF 的 enriched，起点 {start} ...")
        n = recompute_daily_symbols(repo, "etf", start=start, symbols=changed)
        print(f"重算完成，{n} 行")
    elif changed:
        print(
            f"⚠ {len(changed)} 只因子变化但未重算 enriched —— "
            "前复权价仍是旧口径，需要时加 --recompute"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
