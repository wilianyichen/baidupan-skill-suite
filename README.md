# baidupan-skill-suite

**让 Agent 把整个项目存入百度网盘，换个会话继续传，最后把文件取回来逐一核对。**

支持 MCP、命令行和 Agent Skill。适合课程资料归档、项目交接和跨目录内容比对。你可以只开放某个目录的检索权限，也可以分别授权上传和回读。默认启动的 MCP 服务只提供离线自检。

[快速开始](#快速开始) · [接入 Agent](#接入-agent) · [项目归档实测](#项目归档实测) · [工具对比](#如何选择三种工具) · [同步判据](#同步判据) · [功能索引](#能力概览) · [安全说明](./SECURITY.md)

## 项目归档实测

一个包含 **12 个文件、14 个子目录** 的 Python 项目，上传到第 11 个文件时进程被强制终止。新开的 Codex 会话没有收到任务 ID。它通过 MCP 找到唯一中断的项目，核对断点后将原任务重新入队。独立执行器只处理了第 11、12 个文件。

下载时重复这项实验，另一个会话也接续成功。

- **上传**在第 11 个文件确认 4 MiB 后中断。恢复时跳过前 10 个文件，从 4 MiB 继续。一个已发出但尚未确认的分片重新请求了一次。
- **下载**在同一文件确认 1 MiB 后中断。恢复时服务器返回 HTTP 206，未重新下载前 10 个文件。
- **验收**先检查恢复出来的目录，再按独立清单重新下载到第二个新目录。两份副本的文件集合、空目录、SHA-256 和全部 12,611,019 字节均与原件一致。两个不同目录里的同名、等长文件保留了各自的内容。

实测使用原生 Windows、真实网盘的隔离目录和合成数据。测试人员在比对文件后运行了两份副本的分析程序与单元测试，结果均一致。工具本身不会执行下载的代码。这个样本验证了跨会话接续，尚未覆盖大规模目录、断电或 Linux 联网传输。

## 快速开始

使用 Python 3.11 或 3.12。在克隆仓库或解压源码后，进入包含 `VERSION` 和 `scripts` 的项目根目录。下面安装包含 MCP 的依赖，并在没有网盘授权的情况下检查本机环境。

**Windows PowerShell**

```powershell
python .\scripts\bootstrap_min_venv.py --requirements requirements.mcp.txt
.\.venv\Scripts\python.exe -I -B -X utf8 bypy-enhanced/scripts/bdpan_enhanced.py doctor
```

**Linux**

```bash
python3 ./scripts/bootstrap_min_venv.py --requirements requirements.mcp.txt
./.venv/bin/python -I -B -X utf8 bypy-enhanced/scripts/bdpan_enhanced.py doctor
```

看到 `"offline": true` 和 `"account_checked": false` 表示完成了本地检查。只使用 CLI 时可以省略安装命令中的 `--requirements requirements.mcp.txt`。下文用 `python` 代指刚才创建的虚拟环境解释器，Windows 使用 `.\.venv\Scripts\python.exe`，Linux 使用 `./.venv/bin/python`。

### 首次连接网盘

1. 已有授权时，将环境变量 `BYPY_TOKEN_FILE` 指向仓库外的私有 JSON 文件，顶层应包含 `access_token`。设置后只试该文件。未设置时，依次选取 `~/.bypy/bypy.token.json`、`~/.bypy/bypy.json` 中第一个存在的文件。首个文件无效时需要先修正。
2. 需要通过 [ByPy 首次授权](https://github.com/houtianze/bypy/blob/d5a0a75d9d2a7df0041e4bf5ce5035e54f6ea6c3/README.md#L81-L85)时，在本机交互式终端运行 `.\.venv\Scripts\bypy.exe info` 或 `./.venv/bin/bypy info`，由账号持有人按提示操作。不要把授权码、令牌或完整授权链接发给 Agent。
3. 用 `python -I -B -X utf8 bypy-enhanced/scripts/bdpan_enhanced.py info` 读取容量。成功只说明能读取账号容量，目标目录的列举、写入和回读仍受应用与账号授权限制。

Windows 使用当前用户的 DPAPI 保护任务。Linux 在使用持久任务、断点上传或转存前，先按[密钥初始化指南](./SECURITY.md#linux-密钥初始化)配置 `BDPAN_STATE_KEY_FILE`。保留原密钥，不要在换会话时重新生成。

## 接入 Agent

### 先验证 MCP

在宿主中添加一个本地 stdio 服务。下面是支持 `mcpServers` 的配置示例。请把两处路径改为本机绝对路径，Linux 解释器位于 `.venv/bin/python`。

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

可以直接让 Agent 做一次离线验收。

> 只使用 baidupan MCP。列出可用工具，调用 baidupan_capabilities 并传入 {"schemas":true}。告诉我当前有哪些工具、是否检查了网盘账号。不要访问网盘。

默认只应发现 `baidupan_capabilities`，返回 `data.account_checked=false`。需要开放网盘操作时，按 [MCP 接入指南](./docs/guides/mcp.md)追加参数。宿主需要继承对应的私有授权文件路径与状态密钥路径。

### 用一个任务归档整棵目录树

下面的启动参数允许操作示例目录，可追加到上方 `args` 数组末尾。只开通实际需要的方向。任务目录要与源文件、同步目录和代码仓库分开。

```json
["--cloud-root", "/samples", "--local-root", "D:/samples",
 "--jobs-dir", "D:/private/baidupan-jobs", "--allow-projects",
 "--allow-upload", "--allow-download", "--queue-only"]
```

1. **规划**。调用 `baidupan_job_project_plan`，检查文件数、目录数、字节数和清单摘要。确认整个源目录都可上传，目标须为授权范围内尚不存在的目录。
2. **提交**。用刚才的摘要和新生成的请求 ID 调用 `baidupan_job_project_start`。首次提交前保存 ID。未收到结果时先查询原任务。
3. **接续**。新会话用 `baidupan_job_list` 和 `baidupan_job_status` 查找进度。匹配到多项时按原 ID 核对。仅对 `paused` 或 `interrupted` 调用 `baidupan_job_resume`。可重试的通信错误用 `baidupan_job_retry`，遇到 `blocked` 时先核实原因。
4. **回读**。上传的 `verification=metadata` 表示已核对发布结果。用原上传任务 ID、新请求 ID 和全新的本地目录调用 `baidupan_job_project_readback`。确认 `status=complete`、`sha256_verified=true`，并核对计数。原件保留。

**看到 `waiting` 后需要运行执行器。** 示例使用 `--queue-only`，适合关闭会话时会回收子进程的宿主。每次入队后在独立进程中运行一次 [单次执行器](./docs/guides/projects.md)。若希望由 MCP 直接拉起工作进程，可去掉该选项。两种模式都不安装常驻服务。

保留原任务目录、加密清单、逐文件断点以及相同的账号和授权根目录。项目回读依赖这些记录。当前按路径串行处理，支持空子目录。零字节文件、链接或不可完整读取的目录会阻止整批启动。详见[项目任务与边界](./docs/guides/projects.md)和[单文件任务](./docs/guides/jobs.md)。

### 直接调用 CLI

```bash
python -I -B -X utf8 bypy-enhanced/scripts/bdpan_enhanced.py agent capabilities --schemas
```

此入口返回六个不向网盘写入的操作定义。将 UTF-8 JSON 对象送入同一脚本的 `agent request` 标准输入即可调用。以下示例会按预算回读已授权目录中的文件，在本地检索正文。

```json
{
  "schema": "baidupan.agent.v1",
  "operation": "search-text",
  "arguments": {"remote_root": "/samples", "keyword": "实验报告", "recursive": true, "max_files": 10}
}
```

结果为空时检查 `status`。例如 `partial` 和 `file_budget` 表明尚有文件没查。详见 [Agent 协议](./docs/guides/agent.md)、[正文检索](./docs/guides/text-search.md)和[外发核对](./docs/guides/share-prepare.md)。

## 如何选择三种工具

- 需要百度官方授权流程、生成分享链接或服务端正文搜索，优先看 [百度官方 bdpan-storage](https://github.com/baidu-netdisk/bdpan-storage/blob/68cf5c7ba3246036ca350af96d4123de459c22b3/README.md#L84-L121)。
- 想在应用目录内直接跑递归上传、下载或单向同步命令，优先看 [ByPy](https://github.com/houtianze/bypy/blob/d5a0a75d9d2a7df0041e4bf5ce5035e54f6ea6c3/README.md#L38-L55)。
- 想让 Agent 根据实测证据决定跳过、核验或交给人处理，优先看本项目。主流程使用百度网盘接口，另含 ByPy 兼容入口。

| 使用场景 | 本项目 · 0.2.0-rc.1 | 百度官方 bdpan-storage | ByPy · 1.8.9 |
|---|---|---|---|
| 文件放在哪里 | 显式指定授权范围内的网盘路径，已在应用目录外的独立测试目录验证 | 官方 Skill 将文件操作限定在 `/apps/bdpan/` | 默认使用 `/apps/bypy/` 下的相对路径 |
| 遇到同名目标 | 主入口上传、下载拒绝覆盖。同步计划按内容区分相同、冲突和待核 | 上传默认同内容复用，内容不同另存，可显式覆盖单个文件 | CLI 默认覆盖，提供跳过和询问选项。分片合并另有行为，见下方说明 |
| 比较与同步 | 先出上传或下载建议，仅为新增项建议命令。默认最多回读 100 项、合计 64 MiB | 提供文件和目录传输。上传返回 `verification=metadata` 时只核对路径和大小 | `syncup`、`syncdown` 可直接执行。CLI 文件比较默认看大小，`-e` 增加 MD5 校验 |
| 接收和发出分享 | Windows、Linux 可按清单转存和核验。外发可核对账号、文件和期限，生成待确认材料，不创建链接 | 可选取分享内容转存、下载，也能生成分享链接 | `share` 和 `accept` 交换秒传参数，与常规分享链接不同 |
| 大文件和恢复 | 单文件和整项目可跨会话接续。上传按发布回执跳过完成项，回读逐文件核对 SHA-256 | 文档提供大文件后台下载和任务状态处理 | 支持分片上传恢复、下载续传和哈希缓存 |
| 查找与整理 | 多根目录树、快照差异、本地索引、文件名搜索、指定目录限量回读正文并返回行列位置 | 支持文件名搜索、正文读取和 SVIP 服务端正文搜索 | 递归列表、文件搜索、目录比较、多进程传输 |
| Agent 怎么接 | MCP、CLI 和 Skill。按目录和方向授权，换会话可发现任务、查断点、继续或重试 | 官方 Skill、CLI、结构化结果与后台任务 | 命令行和 Python 库，适合自行编排脚本 |
| 平台 | 原生 Windows 使用 DPAPI，Linux 使用独立密钥保护断点和转存日志 | macOS、Linux、Windows 下的 WSL，官方说明暂不支持原生 Windows | 以 Linux 为主，上游注明 Windows 测试有限 |

表中各项按下方链接固定的版本对照。官方 Skill 的路径约束只说明其产品行为。其他应用可访问的路径由百度授权、具体接口及账户状态共同决定。本项目没有继承官方 Skill 的授权，也不会通过指定路径取得额外权限。

本项目的 `bypy_cmd.py upload` 仍使用 ByPy 应用目录。上游 1.8.9 分片合并时传入 `overwrite`，即便上层要求另存。本项目在该调用处强制请求 `newcopy`。测试覆盖了合并请求参数，实际落点仍需复核。若目标必须不存在，请使用主入口 `bdpan_enhanced.py upload`。

对照依据包括[官方支持范围](https://github.com/baidu-netdisk/bdpan-storage/blob/68cf5c7ba3246036ca350af96d4123de459c22b3/README.md#L84-L121)、[同名处理与校验语义](https://github.com/baidu-netdisk/bdpan-storage/blob/68cf5c7ba3246036ca350af96d4123de459c22b3/skills/baidu-drive/reference/bdpan-commands.md#L138-L164)、[ByPy 功能与平台](https://github.com/houtianze/bypy/blob/d5a0a75d9d2a7df0041e4bf5ce5035e54f6ea6c3/README.md#L38-L55)、[目录比较](https://github.com/houtianze/bypy/blob/d5a0a75d9d2a7df0041e4bf5ce5035e54f6ea6c3/bypy/bypy.py#L2764-L2774)、[CLI 默认参数](https://github.com/houtianze/bypy/blob/d5a0a75d9d2a7df0041e4bf5ce5035e54f6ea6c3/bypy/bypy.py#L3621-L3635)、[分片合并](https://github.com/houtianze/bypy/blob/d5a0a75d9d2a7df0041e4bf5ce5035e54f6ea6c3/bypy/bypy.py#L1681-L1687)和[秒传分享](https://github.com/houtianze/bypy/blob/d5a0a75d9d2a7df0041e4bf5ce5035e54f6ea6c3/bypy/bypy.py#L3424-L3464)。

## 同步判据

本地和网盘各有一份 `实验报告.pdf`，同名、同大小、修改时间也相同，可以跳过吗？同步规划器默认在预算内流式回读同名等长文件，对比两侧的 SHA-256。只看元数据时会把无法判断的项目保留下来。

```bash
python -I -B -X utf8 baidupan-sync/scripts/bdpan_sync.py plan-up ./samples /samples --metadata-only
python -I -B -X utf8 baidupan-sync/scripts/bdpan_sync.py plan-down /samples ./samples --max-verify-files 10
```

| 证据 | 计划结果 | 后续动作 |
|---|---|---|
| 同名等长，完整 SHA-256 相同 | `skip` | 跳过，忽略时间漂移 |
| 同名但大小或完整 SHA-256 不同 | `conflict_content` | 保留两侧，人工决定版本 |
| 同名等长，预算不足、仅看元数据或回读失败 | `unverified` | 缩小范围或追加核验预算 |
| 仅来源侧存在 | `upload_new` / `download_new` | 执行前再确认目标空缺 |

默认共回读 64 MiB、最多 100 个文件，可用 `--max-verify-bytes`、`--max-verify-files` 和 `--include` 调整。流式回读消耗网络带宽。云端文件级 MD5 可能含非十六进制字符，原始时间与服务器时间也可能不同。详见[百度 JS SDK 的分片与文件摘要说明](https://github.com/baidu-netdisk/baidu-drive-sdk-js/blob/6dfb2dbf1bce0b5604187aed430d97c5e1cf1ff6/docs/pitfalls.md#L269-L293)。

同步计划用于差异判断，正式归档可另用 `verify-readback` 按独立保存的 SHA-256 清单下载至新目录。目录结构相同、传输成功或清单已生成，都不足以证明可恢复。

## 能力概览

[baidupan-suite](./baidupan-suite/SKILL.md) 是 Agent 的总入口，也可单独运行各工具。完整命令见[工作流示例](./docs/guides/cli-workflows.md)和[安装与升级](./docs/guides/linux-install-and-upgrade.md)。

| 任务 | 入口 |
|---|---|
| 浏览、传输、分享转存、断点与回读 | [bypy-enhanced](./bypy-enhanced/SKILL.md) · [ByPy 兼容入口](./bypy-baidu-netdisk/SKILL.md) |
| 比较内容、结构和变化 | [sync](./baidupan-sync/SKILL.md) · [reconcile](./baidupan-reconcile/SKILL.md) · [monitor](./baidupan-monitor/SKILL.md) |
| 本地索引和清理候选 | [index](./baidupan-index/SKILL.md) · [cleanup](./baidupan-cleanup/SKILL.md) |
| 规划操作、归档与批量任务 | [fs](./baidupan-fs/SKILL.md) · [archive](./baidupan-archive/SKILL.md) · [batch-runner](./baidupan-batch-runner/SKILL.md) |
| 检查前提并预览执行 | [verify](./baidupan-verify/SKILL.md) · [apply](./baidupan-apply/SKILL.md) |

`baidupan-apply` 默认预览目录变更清单。它不执行同步规划器输出的传输建议。直接调用上传、移动、删除等命令可能产生真实变更，请先核对目标和参数。

## 测试与发布

在 Git 源码检出目录中用完整 MCP 环境运行。离线测试使用临时目录与合成数据。Windows 和 WSL Alpine Linux 下的 Python 3.11、3.12 均已运行 211 项测试，平台不适用项会显式跳过。

```bash
python -I -B -X utf8 -m unittest discover -s tests -v
git diff --cached --check
python -I -B scripts/check_public_tree.py
python -I -B scripts/make_release.py --version 0.2.0-rc.1
python -I -B scripts/smoke_release.py dist/baidupan-skill-suite-v0.2.0-rc.1-linux.tar.gz
```

发布脚本只读取 Git 索引中的审核文件，检查已知敏感内容和关键组件，拒绝覆盖同名包。运行包不含 Git 历史、测试或发布工具。请勿将工作目录、个人授权和任务日志整体打包。

[安全与凭证](./SECURITY.md) · [候选版说明](./docs/releases/v0.2.0-rc.1.md) · [上一版本](./docs/releases/v0.1.0.md) · [MIT 许可证](./LICENSE)
