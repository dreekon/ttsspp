"""核实 001309.SZ 2026-10-13 除权的三种昨收口径。只读。"""
import sys, pathlib
sys.path.insert(0, "/Users/admin/projects/tsp/backend")
import polars as pl
from app.services.table_reader import read_table
from app.core_rules.ref_price import ex_rights_ref_price
from datetime import date

D = pathlib.Path("/Users/admin/projects/tsp/data")
SYM = "001309.SZ"

# 因子表
f = pl.read_parquet(str(D / "adj_factor" / "all.parquet"))
sub = f.filter(pl.col("symbol") == SYM).sort("trade_date")
print("=== adj_factor 事件 ===")
for r in sub.to_dicts():
    print(f"  {r['trade_date']}  ex_factor={r['ex_factor']:.6f}  分红={r['dividend']} 送转={r['bonus']} "
          f"配股={r['allot']} 配股价={r['allot_price']}  prev_close={r['prev_close']}")

# 除权日 2026-10-13 的事件
ev = sub.filter(pl.col("trade_date") == date(2026, 10, 13))
print(f"\n除权日 2026-10-13 事件行数: {ev.height}")
if ev.height:
    e = ev.to_dicts()[0]
    prev = e["prev_close"]
    ref = ex_rights_ref_price(prev, e["dividend"], e["bonus"], e["allot"], e["allot_price"])
    print(f"  原始昨收 prev_close = {prev}")
    print(f"  除权参考价 ex_rights_ref_price = {ref}")
    print(f"  理论 ex_factor = prev/ref = {prev/ref:.6f}")
    print(f"  表里 ex_factor            = {e['ex_factor']:.6f}")

    raw_ex = 233.78
    print(f"\n=== 除权日 2026-10-13 实际收盘 {raw_ex} 的三种涨跌幅口径 ===")
    print(f"  ① 原始昨收 {prev}:            {(raw_ex/prev-1)*100:+.2f}%   ← 假暴跌")
    if ref:
        print(f"  ② 交易所除权参考价 {ref}:  {(raw_ex/ref-1)*100:+.2f}%   ← 交易所公布口径（正确）")
    enr_prev = prev / e["ex_factor"]
    print(f"  ③ 前复权昨收 {enr_prev:.2f}:        {(raw_ex/enr_prev-1)*100:+.2f}%   ← enriched 口径")

print("\n=== 结论 ===")
print("  分时图【价格】显示原始价（你拍板的，对：要能对上交易软件下单价）")
print("  分时图【涨跌幅分母】必须用除权参考价，不能用原始昨收")
print("  → 两件事，方案 §1.7 混成一件了")
