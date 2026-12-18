# 通过 MCP 归档和回读完整项目

项目任务把一棵目录树作为一个可交接的单位。上传先固定目录清单、相对路径、文件大小和 SHA-256。回读使用同一份受保护的清单和云端发布回执，可以在原始源目录已经离线时执行。回读需要原任务目录、状态密钥和账号。

## 宿主授权

按 [MCP 接入指南](mcp.md)配置 stdio。下面的选项适用于用户已授权上传和回读的场景。只需要一个方向时去掉另一个方向的开关。

```json
["--local-root", "D:/samples", "--cloud-root", "/samples",
 "--jobs-dir", "D:/private/baidupan-jobs", "--allow-projects",
 "--allow-upload", "--allow-download", "--queue-only"]
```

本例使用单次队列执行器。宿主退出后仍可从另一个进程完成任务。若宿主管理工作进程的生命周期，可以去掉 `--queue-only` 让服务启动执行进程。无项目授权的宿主不会列出项目，也不能恢复它。

## 一次完整操作

1. 选择专用的源目录和未占用的网盘目标。两者都必须是授权目录的严格子路径，网盘目标的父目录已存在。先调用 `baidupan_job_project_plan`。该操作在本地扫描并计算摘要，不提交任务。

```json
{"local":"D:/samples/experiment","remote":"/samples/experiment-01"}
```

2. 确认项目范围、文件数、目录数和字节数。确认源树的全部内容均可上传。给 `baidupan_job_project_start` 传入相同路径以及返回的 `data.digest`。下面的摘要是占位符。实际请求 ID 用 `secrets.token_hex(16)` 等方式随机生成，发起前保存。修改源内容、目录结构或目的地都需要重新规划。

```json
{"request_id":"0123456789abcdef0123456789abcdef",
 "local":"D:/samples/experiment","remote":"/samples/experiment-01",
 "digest":"<上一步返回的 64 位小写十六进制摘要>"}
```

3. 如状态为 `waiting`，宿主外的执行器用相同授权范围、账号和任务 ID 运行一次。每次只处理该任务，项目内部按相对路径的 Unicode 字符串顺序逐文件处理。

```bash
python -I -B bypy-enhanced/scripts/bdpan_runner.py --local-root D:/samples --cloud-root /samples --jobs-dir D:/private/baidupan-jobs --allow-projects --allow-upload --job-id 0123456789abcdef0123456789abcdef
```

4. 用 `baidupan_job_status` 观察进度。跨会话时先调用 `baidupan_job_list`，按 `kind=project`、方向和已保存的 ID 确认任务。遇到多个候选时不要猜。上传终态 `complete` 加 `verification=metadata` 表示文件已发布，已核对目录、文件标识和大小。该状态尚未验证所有云端字节。
5. 完整回读需要新请求 ID、新本地目录以及已完成上传的原 ID。调用 `baidupan_job_project_readback`。目标应位于授权范围内，父目录存在，并与原项目分开。若为 `waiting`，将上方执行命令的方向改为 `--allow-download`，ID 换为本次回读的请求 ID。

```json
{"request_id":"fedcba9876543210fedcba9876543210",
 "source_job_id":"0123456789abcdef0123456789abcdef","local":"D:/samples/restored-01"}
```

6. 回读结束需同时检查 `status=complete`、`verification=sha256`、`sha256_verified=true` 和文件、目录、字节总数。回读复核全树，包含空子目录。恢复可用性还取决于项目环境和外部依赖。工具不运行下载的程序，也不删除本地原件。

## 如何接续

- `files_complete` 只统计已经完成发布的文件。`files_skipped` 表示本次执行核对后跳过的已完成文件数。`directories` 与 `dirs_ready` 都不含项目根目录。
- `current_offset` 是当前文件的已确认字节。`committed` 与 `resumed_from` 是整个项目的累计字节偏移。`transferred` 记录本次执行新增的有效字节。网络请求、在途分片与元数据读取可能产生额外流量。进程异常退出时，单文件断点可能略领先于项目进度。
- `paused` 或 `interrupted` 用原 ID 调用 `baidupan_job_resume`。网络故障进入 `failed` 后仅按 `retryable` 提示使用 `baidupan_job_retry`。队列模式每次恢复后都要再运行一次执行器。续传先核对完整源清单和已发布文件身份，恢复下载还会复查本地已完成文件的 SHA-256。
- 遇到 `blocked`、目标冲突、目录创建或分片合并回执不明时保留现场，按[任务状态表](jobs.md)复核。完成项被替换、缺失或出现计划外文件时停止。远端文件标识和大小没有变化仍无法排除内容变化，因此重要项目应做完整回读。
- 启动和接续均可提供正整数 `pause_after_bytes`，含义与单文件任务相同。工具不会在系统重启后自动启动。不要通过改变请求 ID、去掉目录或删除任务记录来绕过失败。

## 使用范围

每次上传一棵目录树，最多 10,000 个非空文件和 999 个子目录。允许空子目录。空文件、空文件集、链接、重解析点、保留名称、路径别名或不能完整读取的目录会阻止整批启动，没有静默跳过。清单密文最大 64 MiB。按路径和字节归档，不保留权限、链接关系或全部文件系统元数据。每次接续会重新读取本地内容并查询云端元数据，需要预留时间和存储空间。保障条件见[安全说明](../../SECURITY.md)。
