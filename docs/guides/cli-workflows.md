# 命令与工作流示例

下文以 Linux 的虚拟环境路径为例。从仓库根目录运行，先替换示例中的本地目录与云端路径，日志和清单请保存在仓库外。所有涉及真实网盘的命令均需要事先授权。

## 查询性能

浏览目录和递归统计可以分开进行。

- `tree` 默认推荐 `--size none`，避免浅层浏览时递归扫完整个网盘
- `du` 使用 `xpan/multimedia?method=listall` 递归分页统计目录大小
- `stats` 使用 `listall` 做流式聚合统计，而不是逐目录 DFS
- `search` 使用百度原生 `method=search`
- `metas` / 批量元信息使用 `method=filemetas`
- `whoami` 使用 `xpan/nas?method=uinfo`
- 长时间 `du` 支持 checkpoint 文件，默认保存在 `.bypy_runtime/listall-checkpoints/`
- 多路径 `du` 支持受控并行；单一路径的 `listall` cursor 分页保持顺序，不强行并行

## 作为一个总 skill 给 Codex 使用

推荐在 Linux 上安装总 skill：

```bash
bash ~/tools/baidupan-tools/scripts/install_codex_suite_skill.sh
```

这会创建：

```bash
~/.codex/skills/baidupan-suite -> ~/tools/baidupan-tools/baidupan-suite
```

手动方式：

```bash
mkdir -p ~/.codex/skills
ln -sfn ~/tools/baidupan-tools/baidupan-suite ~/.codex/skills/baidupan-suite
```

然后新开一个 Codex 会话。

推荐触发词：

- `用 baidupan-suite 查看百度网盘根目录`
- `用 baidupan-suite 监视 /课程/录屏整理`
- `用 baidupan-suite 比较本地目录和 /课程/录屏整理`
- `用 baidupan-suite 预览 archive manifest`

## 典型工作流

### 1. 浏览与传输

```bash
./.venv/bin/python ./bypy-enhanced/scripts/bdpan_enhanced.py info
./.venv/bin/python ./bypy-enhanced/scripts/bdpan_enhanced.py whoami
./.venv/bin/python ./bypy-enhanced/scripts/bdpan_enhanced.py list /
./.venv/bin/python ./bypy-enhanced/scripts/bdpan_enhanced.py tree /课程 -d 2 --size none
./.venv/bin/python ./bypy-enhanced/scripts/bdpan_enhanced.py tree /课程 -d 2 --size recursive
./.venv/bin/python ./bypy-enhanced/scripts/bdpan_enhanced.py du /课程
./.venv/bin/python ./bypy-enhanced/scripts/bdpan_enhanced.py du /课程 /学习 --concurrency 2
./.venv/bin/python ./bypy-enhanced/scripts/bdpan_enhanced.py search Python / --limit 20
./.venv/bin/python ./bypy-enhanced/scripts/bdpan_enhanced.py metas /Python\ 编程指南.pdf
```

### 2. 监视与结构比较

```bash
./.venv/bin/python ./baidupan-monitor/scripts/bdpan_monitor.py init /课程/录屏整理 --name sample-recordings
./.venv/bin/python ./baidupan-monitor/scripts/bdpan_monitor.py compare /课程/录屏整理 视频整理 音频 --name sample-recordings --ignore-extension --output compare.txt
```

### 3. 差异对账

```bash
./.venv/bin/python ./baidupan-reconcile/scripts/bdpan_reconcile.py compare-local ./local-dir /课程/录屏整理 --ignore-extension --output report.txt --json-output report.json
./.venv/bin/python ./baidupan-reconcile/scripts/bdpan_reconcile.py folder-summary report.json --output folders.txt
./.venv/bin/python ./baidupan-reconcile/scripts/bdpan_reconcile.py partial-files report.json --output partial-files.txt
```

### 4. 归档优先的执行链

```bash
./.venv/bin/python ./baidupan-archive/scripts/bdpan_archive.py from-report report.json --source right --archive-root /归档整理 --output archive.json
./.venv/bin/python ./baidupan-verify/scripts/bdpan_verify.py manifest archive.json
./.venv/bin/python ./baidupan-apply/scripts/bdpan_apply.py manifest archive.json
# 以下一条命令会写入网盘，确认清单和权限后再单独执行
# ./.venv/bin/python ./baidupan-apply/scripts/bdpan_apply.py manifest archive.json --execute --yes --log apply-log.json
./.venv/bin/python ./baidupan-batch-runner/scripts/bdpan_batch_runner.py runbook archive.json --output runbook.txt
```
