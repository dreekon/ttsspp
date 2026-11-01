# .15 侧：下载完成后写 ready 标记，供 NAS 探测
import json, os, time
p = r"D:\stockdb\sync_ready.json"
data = {"ts": int(time.time()), "iso": time.strftime("%Y-%m-%d %H:%M:%S")}
with open(p, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False)
print("ready marker written:", p, data)
