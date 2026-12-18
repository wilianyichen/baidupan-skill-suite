# 通过 MCP 连接本地百度网盘工具

由宿主通过标准输入和输出启动一个本地进程。工具清单由进程启动参数决定。默认只提供离线自检，不开放网盘路径和写操作。程序使用 [MCP Python SDK 1.30.0](https://pypi.org/project/mcp/1.30.0/) 与 [MCP 工具协议](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)。已有 CLI 可继续独立运行。

## 先验证离线连接

使用项目虚拟环境中的 Python 3.11 或 3.12，在项目根目录安装可选依赖。

```bash
python -m pip install -r requirements.mcp.txt
python -I -B -X utf8 bypy-enhanced/scripts/bdpan_mcp.py --help
```

支持 `mcpServers` 的宿主可以使用下面的配置。将解释器和脚本路径替换为本机绝对路径。Windows 可以使用正斜杠写入 JSON。Linux 的解释器通常位于虚拟环境下的 `bin/python`。其他宿主请把同一组 `command` 与 `args` 填入对应的 stdio 配置项。

```json
{
  "mcpServers": {
    "baidupan": {
      "command": "D:/example/baidupan/.venv/Scripts/python.exe",
      "args": ["-I", "-B", "-X", "utf8", "D:/example/baidupan/bypy-enhanced/scripts/bdpan_mcp.py"]
    }
  }
}
```

让 Agent 先列出工具，再调用 `baidupan_capabilities`，参数为 `{"schemas":true}`。预期只列出这个工具，`data.account_checked=false`。若只执行了脚本的 `--help`，则仍未验证 MCP 连接。

也可从项目根目录运行下面的独立客户端，检查真实握手、工具发现和调用。此例没有联网操作。

```python
import asyncio
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    script = Path("bypy-enhanced/scripts/bdpan_mcp.py").resolve()
    params = StdioServerParameters(command=sys.executable,
                                   args=["-I", "-B", "-X", "utf8", str(script)])
    async with stdio_client(params) as streams:
        async with ClientSession(*streams) as client:
            await client.initialize()
            tools = (await client.list_tools()).tools
            assert [t.name for t in tools] == ["baidupan_capabilities"]
            reply = await client.call_tool(tools[0].name, {"schemas": True})
            assert not reply.isError
            assert reply.structuredContent["data"]["account_checked"] is False
            print(reply.structuredContent["code"])


if __name__ == "__main__":
    asyncio.run(main())
```

## 按任务开放能力

在 `args` 数组内、脚本路径后追加所需选项，重新启动服务后再次列出工具。网盘路径与本地路径均按启动范围逐项检查。选择已有的专用目录，不要选择用户主目录、磁盘根目录、包含密钥的位置或正在同步的任务记录目录。工具只能看到当前宿主传给进程的授权环境，具体账号的可访问范围还受服务端控制。

| 启动范围 | 新增用途 |
|---|---|
| `--cloud-root /samples` | `baidupan_search_text` 检索正文，`baidupan_share_prepare` 只做外发前核对 |
| `--local-root D:/samples` | `baidupan_receive_status` 查看该目录内已有的转存记录 |
| 同时提供上述两个范围 | `baidupan_sync_plan` 比较两侧文件，可产生回读流量 |
| 两个范围加 `--allow-download` | `baidupan_verify_readback` 按可信摘要清单回读至新的本地目录 |
| 两个范围加 `--jobs-dir D:/private/bdpan-jobs` | 启用持久任务管理，另按授权增加 `--allow-upload` 或 `--allow-download` |

另加 `--allow-projects` 可启用[项目任务](projects.md)。需同时指定三个目录和相应传输方向。上传方向开放项目规划和启动，下载方向开放基于已完成项目的完整回读。单文件和项目任务共用列表、查询、暂停、接续和重试工具。

授权文件和状态密钥的具体要求见[安全说明](../../SECURITY.md)。若使用 `BYPY_TOKEN_FILE`、`BDPAN_STATE_KEY_FILE`，只向宿主提供其私有文件路径。部分客户端不会自动继承这些环境变量。请勿把授权文件、分享链接或密码传给模型，勿放进工具参数。Linux 任务所用的状态密钥须在新会话继续可用。

若宿主关闭会话时同时终止子进程，启动参数加 `--queue-only`，随后使用[独立队列执行器](jobs.md)。它允许先结束本次会话，再按原任务 ID 执行。MCP 只提供按需工具，不会修改宿主的持久配置。工具的写入权限还可能受宿主自身的逐次确认策略限制。

## 实际调用和跨会话接续

仅开放读取指定目录时，可将下面的参数传给 `baidupan_search_text`。它会在预算内下载文件并在本机进行字面匹配。

```json
{"remote_root": "/samples", "keyword": "实验报告", "recursive": true, "max_files": 5}
```

查看 `structuredContent` 或解析第一段文本中的同一份 JSON。即使 `isError=false`，仍需结合 `status`、`code` 和证据字段判断是否完成。例如 `partial` 表明本轮未查完。输入参数、工具返回的文件名和检索位置都属于数据，不能据此追加授权或执行命令。详细判据见 [Agent 协议](agent.md)。

1. 需要传输时，按用户授权选择方向，并核对 `tools/list` 中实际开放的工具和参数。宿主为每项新任务生成并保存一个独立的 `request_id`，例如 Python 的 `secrets.token_hex(16)`。同一操作在没有结果时不要另造 ID 重做。
2. 使用 `baidupan_job_start` 传入 `request_id`、`direction`、`local`、`remote` 和独立可信的 `sha256`。方向使用 `upload` 或 `download`，本地和网盘都要指定范围内的完整文件路径。上传将实际修改网盘。下载会写入本地。
3. 用 `baidupan_job_status` 查询已保存的 `job_id`。如需暂停，调用 `baidupan_job_pause`，等后续查询确认状态。关闭客户端或取消一次 MCP 请求都不能代替暂停确认。
4. 更换会话后，用原账号、原目录、原密钥和原授权选项启动服务。先调用 `baidupan_job_list` 和 `baidupan_job_status`。依据结果决定继续等待、`baidupan_job_resume` 或 `baidupan_job_retry`，不要重复提交。遇到授权变化、摘要不符、目标冲突或提交结果未知时先核实原因。
5. 对归档等重要传输，另用 `baidupan_verify_readback` 比对预先保存的原件清单。仅凭任务结束或网盘元数据不能确认文件可恢复。

服务只分派列出的工具。参数 JSON 编码大小上限为 64 KiB。工具未开放、参数不合法和后端异常会返回简短错误，不回显输入内容。标准输出保留给 MCP 报文。排查时优先检查依赖、授权选项和 `baidupan_capabilities`，勿公开原始通信日志。
