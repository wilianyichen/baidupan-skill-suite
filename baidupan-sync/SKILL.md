---
name: baidupan-sync
description: 百度网盘同步规划技能。比较本地目录和网盘目录，生成 upload、download、conflict、delete-extra 计划与待执行命令。
---

# 百度网盘同步规划技能

这个技能不直接盲目同步，而是先把差异算清楚，再生成命令。适合做“上传前检查”“下载前检查”“备份演练”。

## 典型场景

- 我想把本地目录同步到百度网盘，但先看看会发生什么
- 我想把网盘目录拉到本地，先列出哪些文件需要下载
- 我想生成一份同步清单，交给后续步骤执行

## 命令入口

```bash
python ./baidupan-sync/scripts/bdpan_sync.py plan-up ./local-dir /网盘/目录 --manifest sync-up.json
python ./baidupan-sync/scripts/bdpan_sync.py plan-down /网盘/目录 ./local-dir --manifest sync-down.json
python ./baidupan-sync/scripts/bdpan_sync.py commands-up ./local-dir /网盘/目录
python ./baidupan-sync/scripts/bdpan_sync.py commands-down /网盘/目录 ./local-dir
```

## 判定与费用

- 只读规划。先运行 `plan-up` 或 `plan-down`。目标网盘目录必须已存在。清单写入新文件，请保存在同步树和 Git 仓库之外。
- 仅一侧存在的文件可列入新增。命令只建议新增操作，执行前须再次核实目标空缺。只有明确要求镜像时才加 `--delete-extra`，该选项仅列候选。
- 双方同名文件大小不同即列 `conflict_content`。等长文件默认整文件流式回读并计算 SHA-256，结果相同才列 `skip`。同名异内容不得按新旧自动覆盖。
- 远端 MD5 可能并非标准十六进制摘要。原始修改时间和服务器修改时间均保留供参考，二者均不能证明内容相同。
- 每次计划最多回读 100 个文件、合计 67108864 字节。用 `--max-verify-files` 和 `--max-verify-bytes` 调整预算。仅比较元数据用 `--metadata-only`。预算不足或回读失败列 `unverified`。可用 `--include` 分组复核。
- 路径歧义、目录读取失败或前后快照变化会中止计划。快照比对不提供原子锁。回读流只参与哈希计算，不保留下载副本。
