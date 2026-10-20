#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从同花顺客户端本地缓存(cloud_store)导出用户自选股分组。
数据源: ~/Library/Containers/cn.com.10jqka.macstockPro/Data/Documents/cloud_store/
客户端登录并运行期间缓存实时刷新(实测分钟级)。只读, 不碰客户端。
输出: 标准输出 JSON {exported_at, groups:[{id,name,codes:[...]}]}
"""
import plistlib, os, base64, glob, json, sys, datetime

PUBLIC_DIR = os.path.expanduser(
    "~/Library/Containers/cn.com.10jqka.macstockPro/Data/Documents/cloud_store/"
    "blockstock_*/public/*.dat")


def varint(b):
    v = 0
    s = 0
    for c in b:
        v |= (c & 0x7f) << s
        if not (c & 0x80):
            return v
        s += 7
    return v


def parse_all():
    out = []
    for f in sorted(glob.glob(PUBLIC_DIR)):
        name = os.path.basename(f)
        b64 = name.split("__public__")[1].replace(".dat", "")
        try:
            raw_id = base64.b64decode(b64 + "=" * (-len(b64) % 4))
        except Exception:
            raw_id = b"?"
        with open(f, "rb") as fh:
            pl = plistlib.load(fh)
        objs = pl.get("$objects", [])
        if len(objs) < 4:
            continue
        ent = objs[1]
        v = ent.get("self.value")
        val = objs[v] if isinstance(v, plistlib.UID) else v
        raw = val if isinstance(val, bytes) else b""
        bname = ""
        stocks = ""
        rest = raw
        if len(raw) > 2 and raw[0] == 0x0a:
            ln = raw[1]
            seg = raw[2:2 + ln]
            try:
                nm = base64.b64decode(seg).decode("gbk", errors="replace")
            except Exception:
                nm = ""
            if nm.strip() and len(nm) <= 20:
                bname = nm
                rest = raw[2 + ln:]
        idx = rest.find(b"\x1a")
        if idx >= 0 and idx + 1 < len(rest):
            ln = rest[idx + 1]
            stocks = rest[idx + 2:idx + 2 + ln].decode(errors="replace")
        bid = varint(raw_id[1:]) if len(raw_id) > 1 and raw_id[0] == 0x08 else -1
        codes = [x for x in stocks.split(",")[0].split("|") if x.strip()]
        if codes:
            out.append({"id": bid, "name": bname or "(未命名)", "codes": codes})
    out.sort(key=lambda r: (r["id"]))
    return out


if __name__ == "__main__":
    groups = parse_all()
    result = {
        "exported_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "ths_local_cloud_store",
        "groups": groups,
    }
    json.dump(result, sys.stdout, ensure_ascii=False, indent=1)
    sys.stderr.write(f"共 {len(groups)} 组, "
                     f"{sum(len(g['codes']) for g in groups)} 只(含跨组重复)\n")
