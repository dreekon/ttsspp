#!/usr/bin/env python3
"""Verify baostock data quality by re-fetching 10 random stocks via baostock API."""
import os, sys
import baostock as bs
from db import get_conn

# 10 random stocks to verify
stocks = [
    ("589990", 128),
    ("511620", 128),
    ("000670", 730),
    ("513550", 128),
    ("399003", 2070),
    ("561100", 128),
    ("000702", 730),
    ("159821", 128),
    ("159719", 128),
    ("000032", 730),
]

lg = bs.login()
if lg.error_code != "0":
    print(f"baostock login failed: {lg.error_msg}")
    sys.exit(1)

conn = get_conn().__enter__()

FIELDS = "date,open,high,low,close,preclose,volume,amount,turn,pctChg,peTTM,pbMRQ,isST"

print("=" * 130)
print(f"{'CODE':<8} {'DATE_RANGE':<22} {'ROWS':<6} {'MATCH':<8} {'RATE':<8} STATUS")
print("=" * 130)

total_rows = 0
match_rows = 0
mismatch_details = []

for code, expected_rows in stocks:
    bs_code = f"sh.{code}" if code.startswith(("5", "6")) else f"sz.{code}"
    
    db_rows = conn.execute(
        "SELECT * FROM stock_klines WHERE code=? AND source='baostock' ORDER BY date",
        (code,)
    ).fetchall()
    
    if not db_rows:
        print(f"{code:<8} NO DATA IN DB")
        continue
    
    min_date = db_rows[0]["date"]
    max_date = db_rows[-1]["date"]
    
    rs = bs.query_history_k_data_plus(
        bs_code, FIELDS,
        start_date=min_date, end_date=max_date,
        frequency="d", adjustflag="2",
    )
    
    api_data = {}
    while rs.next():
        row = rs.get_row_data()
        d = row[0]
        if d:
            def sf(v):
                if v and v.strip():
                    try: return float(v)
                    except (ValueError, TypeError): return 0.0
                return 0.0
            api_data[d] = {
                "open": sf(row[1]), "high": sf(row[2]), "low": sf(row[3]),
                "close": sf(row[4]), "preclose": sf(row[5]),
                "volume": sf(row[6]), "amount": sf(row[7]), "turn": sf(row[8]),
                "pctChg": sf(row[9]), "peTTM": sf(row[10]), "pbMRQ": sf(row[11]),
                "isST": int(sf(row[12])),
            }
    
    code_match = 0
    code_total = 0
    
    for db_row in db_rows:
        d = db_row["date"]
        code_total += 1
        
        if d not in api_data:
            continue
        
        api = api_data[d]
        
        close_match = abs(db_row["close"] - api["close"]) < 0.005 if api["close"] != 0 else abs(db_row["close"]) < 0.005
        pct_match = abs(db_row["pctChg"] - api["pctChg"]) < 0.01 if abs(api["pctChg"]) > 0.01 else abs(db_row["pctChg"] - api["pctChg"]) < 0.01
        vol_match = abs(db_row["volume"] - api["volume"]) < 1.0
        pe_match = abs((db_row["peTTM"] or 0) - api["peTTM"]) < 0.01 if api["peTTM"] != 0 else abs((db_row["peTTM"] or 0)) < 0.01
        pb_match = abs((db_row["pbMRQ"] or 0) - api["pbMRQ"]) < 0.01 if api["pbMRQ"] != 0 else abs((db_row["pbMRQ"] or 0)) < 0.01
        
        all_match = close_match and pct_match and vol_match and pe_match and pb_match
        
        if all_match:
            code_match += 1
        else:
            mismatch_details.append((code, d, db_row["close"], api["close"], db_row["pctChg"], api["pctChg"], db_row["volume"], api["volume"], db_row["peTTM"], api["peTTM"], db_row["pbMRQ"], api["pbMRQ"]))
    
    match_rate = code_match / code_total * 100 if code_total > 0 else 0
    total_rows += code_total
    match_rows += code_match
    
    status = "OK" if match_rate > 95 else "ISSUE"
    print(f"{code:<8} {min_date} ~ {max_date:<7} {code_total:>4}   {code_match:>4}/{code_total:<4} {match_rate:5.1f}%  [{status}]")

bs.logout()
conn.__exit__(None, None, None)

print("=" * 130)
print(f"\nOverall: {match_rows}/{total_rows} rows match ({match_rows/total_rows*100:.1f}%)")

if mismatch_details:
    print(f"\nMISMATCH DETAILS ({len(mismatch_details)} rows, showing up to 30):")
    print(f"{'CODE':<8} {'DATE':<12} {'DB_close':<10} {'API_close':<10} {'DB_pctChg':<10} {'API_pctChg':<10} {'DB_vol':<12} {'API_vol':<12} {'DB_pe':<8} {'API_pe':<8} {'DB_pb':<8} {'API_pb':<8}")
    print("-" * 130)
    for md in mismatch_details[:30]:
        print(f"{md[0]:<8} {md[1]:<12} {md[2]:<10.4f} {md[3]:<10.4f} {md[4]:<10.4f} {md[5]:<10.4f} {md[6]:<12.1f} {md[7]:<12.1f} {md[8] if md[8] else 0:<8.2f} {md[9]:<8.2f} {md[10] if md[10] else 0:<8.2f} {md[11]:<8.2f}")
