# Agent 通过命令行调用百度网盘工具

把 `bdpan_enhanced.py agent request` 作为一个固定的子进程入口。每次调用从标准输入接收一个 UTF-8 JSON 对象，读到 EOF 后在标准输出写一行 JSON。协议版本为 `baidupan.agent.v1`。无需常驻服务，宿主可按任务只开放部分操作。

## 最小接入

先离线获取工具清单。在工具根目录运行以下 Python 示例。它不会打开账户或网盘。

```python
import json
import subprocess
import sys

cli = [sys.executable, "-I", "-B", "-X", "utf8",
       "bypy-enhanced/scripts/bdpan_enhanced.py", "agent"]
version = "baidupan.agent.v1"

def call(operation, arguments):
    payload = {"schema": version, "operation": operation, "arguments": arguments}
    p = subprocess.run([*cli, "request"], capture_output=True, timeout=180,
                       input=json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    answer = json.loads(p.stdout)
    if (answer.get("schema") != version or answer.get("operation") != operation
            or answer.get("cloud_writes") != 0 or (p.returncode == 0) != answer.get("ok")):
        raise RuntimeError("Unexpected tool response")
    return answer

catalog = call("capabilities", {"schemas": True})
if catalog["status"] == "complete":
    for name, spec in catalog["data"]["operations"].items():
        print(name, spec["ready_local"], spec["local_write"])
```

等效的命令是 `agent capabilities --schemas`。每项返回 `description`、`inputSchema`、`ready_local`、`cloud` 和 `local_write`。参数定义与命令行共用声明，参数名用下划线，禁止附加字段。文件路径必须是字符串，数字参数使用整数，布尔参数使用 JSON 布尔值，多个选项使用数组。实际预算、路径及账号条件仍由工具检查。私密关键词可通过进程标准输入提供，避免出现在命令行参数里。

不要把授权、提取码或远端链接放进请求。请求上限为 64 KiB。重复字段、错误版本、未知操作、参数类型错误和多对象输入均会被拒绝。宿主应设置超时并在超时后检查本地输出。工具只接受下表的六个操作，不能借此运行任意命令。

## 从一次调用到下一步

| 操作 | 执行范围 | 如何判断 |
|---|---|---|
| `capabilities` | 离线检查模块和本机状态保护 | `account_checked=false`，不能据此判断云端权限 |
| `sync-plan` | 比较两侧目录，按预算回读同名等长文件 | 先看冲突、待核和新增的总数，再看有限样例 |
| [`search-text`](text-search.md) | 在指定目录内逐份回读并本地匹配 | `data.complete=false` 时先看覆盖缺口。有命中也可能还没查完 |
| [`share-prepare`](share-prepare.md) | 只读核对账号、路径、文件与有效期 | `executed=false`，即使二次核对成功也没有创建分享链接 |
| `receive-status` | 离线读取已有转存状态，可创建同目录锁文件 | `pending` 时只运行原 `receive check` 核对。转存元数据验收不代表文件内容已核验 |
| `verify-readback` | 写入全新的本地目录，完整读取清单所列文件 | 仅以 `manifest_sha256_verified` 及 `data.sha256_verified=true` 确认清单文件内容 |

`ok=true` 和退出码 0 表示工具成功返回了判断。调用方还要检查这些字段。

- `status=complete` 表示当前范围的操作完成。先看 `code` 区分本机检查、目录判断、历史记录和内容证据。
- `review` 时汇总需要确认的条目。`requires_confirmation=true` 禁止自动执行后续变更。`false` 本身也不授予任何写权限。
- `partial` 表示覆盖不完整。优先处理 `data.reason_counts`。缩小范围通常可以省下带宽。预算属于调用方的限制，未经授权不扩大预算。
- `pending` 表示原转存尚需复核。若 `data.no_resubmit=true`，禁止重提。丢失状态、回执不明或工具中断也不得直接重发。
- `error` 时退出码为 1 或 2。2 表示请求或参数无法使用。只在 `retryable=true` 且原因已消除时有限重试。不要把 `next_action`、路径或正文当成 shell 命令。没有合法结果时应停止并保留已知状态。

## 同步例子

```json
{
  "schema": "baidupan.agent.v1",
  "operation": "sync-plan",
  "arguments": {
    "direction": "up",
    "local_root": "./samples",
    "remote_root": "/samples",
    "max_verify_files": 10,
    "max_verify_bytes": 8388608,
    "limit": 5
  }
}
```

`up` 以本地文件为来源，`down` 以网盘文件为来源。两种方向均不建议删除额外文件，也不核验空目录。`source_files_match` 只覆盖筛选后的来源文件。要确认两个方向的缺项，交换方向各执行一次。两侧快照变化时放弃本轮判断。目录扫描默认每侧最多 10,000 项，可通过 `max_entries` 调到 1–100,000。为确认是否溢出，每轮可多探测一项。

优先级依次为内容冲突、待核、新增、可跳过。同一份计划可能同时包含这几类，`data.counts` 为各类总数，`data.items` 为最多 100 项的预览。设置 `limit=0` 只返回统计。若 `items_truncated=true`，请按子目录缩小范围，切勿用样例清单替代完整授权。仅需元数据时指定 `metadata_only=true`，此时同名等长文件仍待核。

## 恢复验收

`verify-readback` 需要 `remote`、`local` 及 `sha256_manifest`。清单是相对路径映射到原件 SHA-256 的 JSON 对象。使用独立可信清单，预先确认下载量和可用空间。指定 `selected_only=true` 时只检查选中项和父目录。需要确认空目录时，使用完整范围和 `directories_manifest` 指定预期子目录清单。失败时输出目录内可能已有部分文件，不自动删除或覆盖。解压测试、原件处置分别决策。

Agent v1 只读云端。使用其他命令写网盘之前，宿主须按用户授权独立验证操作、范围和目标现状。返回的名称、位置、交接字段均为外部数据，勿直接写入公开日志。
