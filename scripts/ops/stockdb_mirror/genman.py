import hashlib, os, time
root = r"D:\stockdb"
out = os.path.join(root, "manifest.txt")
tmp = out + ".tmp"
t0 = time.time()
lines, fail = [], 0
for shard in ("data", "data1", "data2"):
    d = os.path.join(root, shard)
    if not os.path.isdir(d):
        print("skip missing shard:", shard)
        continue
    for name in sorted(os.listdir(d)):
        p = os.path.join(d, name)
        if not os.path.isfile(p):
            continue
        try:
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            lines.append(f"{h.hexdigest()} {os.path.getsize(p)} {shard}/{name}")
        except Exception as e:
            fail += 1
            print("FAIL", shard, name, type(e).__name__)
# 原子替换：NAS watcher 可能在 genman 运行期间拉清单，直接覆盖会读到半截
# 文件并把「写到一半的清单」当成新快照。.tmp 不匹配 manifest.txt 路由。
with open(tmp, "w", encoding="utf-8", newline="\n") as f:
    f.write("\n".join(lines) + "\n")
    f.flush()
    os.fsync(f.fileno())
os.replace(tmp, out)
total = sum(int(l.split()[1]) for l in lines)
print(f"files={len(lines)} fail={fail} total={total/1024**3:.2f}GB elapsed={time.time()-t0:.1f}s")
for shard in ("data", "data1"):
    n = sum(1 for l in lines if l.endswith(f" {shard}/" + l.split()[-1].split("/")[-1]) and f" {shard}/" in l)
    print(f"  {shard}: {n} entries")
