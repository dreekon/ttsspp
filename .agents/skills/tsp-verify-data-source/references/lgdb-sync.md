> ⚠️ **2026-11-22：LGDB 已下线，本文件仅作历史存档。**
> TSP 侧 `data/data_sources/lgdb.yaml` 已删除、多数 LGDB 采集/分析脚本已停用（文件仍保留），读服务 `10.10.10.10:7899` 不可达，
> 两融 `collect_margin` 仍依赖 `lgdb_client.py`/`lgdb_writer.py`；`collect_nav_morning.py` 与 `daily_board_review_v6.py` 文件仍在库且仍被现有调度引用，另行处理，
> **7899 探针返 Connection refused 现在是预期结果，不是「同步期」。**
> 下文排查 `.part` / `数据更新.exe` 的流程只在「上游恢复并要重新接回两融」时才可能用上。
> 当前唯一仍依赖 LGDB 的数据是两融（`daily_margin`）。

## LGDB「7899 不通」：先分清是同步期还是真挂了

**7899 在每日同步期间必然不通** —— 编排脚本第一步就是 `schtasks /end stockdb-service`
停服释放 LevelDB 锁，同步完成才 `schtasks /run` 重启。所以这个 TCP 探针在同步窗口报 FAIL 是**正常**的。

判定顺序（别一上来就 ssh 修服务）：

```bash
# ① 主机通吗 → 不通才是网络/机器问题
ping -c 1 -W 2000 10.10.10.15

# ② 同步进程在跑吗 → 在跑就是正常同步期
ssh administrator@10.10.10.15 "powershell -NoProfile -Command \"Get-Process stockdb*, '数据更新*' -ErrorAction SilentlyContinue | Select-Object Name,Id\""

# ③ 哪个分片在下 → .part 才是真进度, 目录 mtime 变化不算
ssh administrator@10.10.10.15 "powershell -NoProfile -Command \"Get-ChildItem D:\stockdb\data*\*.part -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum\""
```

| 现象 | 结论 |
|---|---|
| ping 通 + 有 `数据更新.exe` + 有 `.part` | **正常同步中**，7899 不通是对的 |
| ping 通 + 无进程 + 7899 不通 | **真挂了** → 查 `stockdb-service` 计划任务 |
| ping 不通 | 机器/网络问题 |

**判同步真伪只看 `.part` 数量与字节数**，不看目录 mtime（LevelDB 元文件更新也会改 mtime，
曾据此误判「同步完成」）。`data*/disable` 是完成标记：生成=该分片已同步完；不删它则永不同步。
