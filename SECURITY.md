# 凭证与问题报告

请通过仓库的私密安全通道联系维护者。若未启用私密报告，公开 issue 仅描述受影响版本及无敏感数据的复现步骤。不要粘贴完整 URL、响应正文、授权码、分享口令、个人路径或真实目录清单。

- 使用独立账户或专用测试目录做联网验收。CI 只使用合成数据，禁止引入真实网盘授权。
- 将令牌保存在用户私有目录，限制文件读取权限。显式设置 `BYPY_TOKEN_FILE` 时只会尝试该文件。不要将 `BYPY_CONFIG_DIR` 指向仓库、共享目录或同步盘。
- 手动刷新依赖你自己的 `BAIDU_XPAN_CLIENT_ID` 与 `BAIDU_XPAN_CLIENT_SECRET`。只通过进程环境传入，避免把明文写进终端历史或构建配置。
- 只暂存审核过的文件。发布前运行 `python -I -B scripts/check_public_tree.py` 和 `git diff --cached --check`，另行审核差异。检测器使用已知格式规则，不能发现所有未知凭据。
- `python -I -B scripts/check_public_tree.py --history HEAD` 检查本地可达的历史。历史版本的刷新代码曾内置应用级常量，核对公开发行包后确认与 [ByPy 1.8](https://pypi.org/project/bypy/1.8/#files) 和 [1.8.9](https://pypi.org/project/bypy/1.8.9/#files) 的默认值相同。候选版已移除自有刷新模块中的常量，未重写旧历史。第三方 ByPy 依赖仍有自身默认配置。发现自己的凭证进入版本控制时，先在服务端撤销或轮换，再协调历史处理。
- 运行时包不含测试和开发工具。禁止上传工作树压缩包、原始联网测试日志和本地断点文件。

## MCP 与持久任务

- 只有请求涉及完整项目时才同时开放 `--allow-projects` 和必要的传输方向。上传前核对源树中没有不应外发的内容。名称过滤无法识别任意文件里的敏感数据。私有目录中的 `.catalog` 用系统状态保护加密保存路径、大小和摘要。保留上传记录和各文件断点，项目回读需要它们验证云端身份。下载断点可能含明文路径与摘要。

- MCP 默认仅开放离线能力查询。宿主在启动时指定允许的目录及传输方向。只向可信的 Agent 开放必要工具，使用独立的本地资料目录和任务目录，不允许多个不互信用户修改这些目录。启动授权不隔离同一系统用户下的其他程序。
- 私有任务目录要求 Linux 权限为 `0700`，Windows 应限制为当前用户可访问。任务描述和上传会话经加密保存。下载断点包含明文路径、文件标识、大小和摘要，未完成的文件分片也可能包含敏感内容。不要同步或发布任何运行目录。
- 仅在内存中解析本机授权。任务中记录账号绑定摘要，恢复前复核。不要公开原始工具事件、任务文件、授权参数或未脱敏输出。需要撤销后续传输时，先暂停现有任务并确认，再关闭宿主写入权限。断开 MCP 连接不保证停止后台进程。

## Linux 密钥初始化

断点上传和转存日志需要保护会话状态。Windows 继续使用当前用户的 DPAPI。Linux 使用 AES-256-GCM，绑定用户 ID、用途和状态文件的绝对路径。普通下载、检索和同步规划不需要这把密钥。

初次配置时，在私有、非同步、非 Git 的本地用户目录下创建一次密钥。下面的命令只在目录不存在时创建，遇到已有目录会停下。已有密钥的用户只设置环境变量并检查 `doctor`，不要重新生成。

```bash
(
  set -eu
  umask 077
  mkdir -m 700 "$HOME/.bdpan-state"
  python3 -I -B - <<'PY'
import os
from pathlib import Path

folder = Path.home() / ".bdpan-state"
if folder.resolve() != folder or any((p / ".git").exists() for p in (folder, *folder.parents)):
    raise SystemExit("Choose a private directory outside Git and symbolic links")
with (folder / "state.key").open("xb") as f:
    f.write(os.urandom(32))
PY
)
```

```bash
export BDPAN_STATE_KEY_FILE="$HOME/.bdpan-state/state.key"
./.venv/bin/python -I -B bypy-enhanced/scripts/bdpan_enhanced.py doctor
```

- 环境变量只放绝对路径。直接父目录须归当前用户所有，权限为 `0700`。文件须为同用户所有、单个硬链接、`0600` 或 `0400`、32 字节二进制。工具安装目录、Git 工作目录和含符号链接的路径会被拒绝。
- `state_ready=true` 表示本机加密和解密自检成功。缺失密钥、权限过宽、格式异常或依赖缺失时，相关命令停止。没有明文回退。密钥或 Windows 用户凭据丢失会使旧状态无法读取。
- 保留原密钥和原状态路径。密钥单独安全备份，切勿连同状态文件上传。加密无法阻止持有本机权限的人替换整份旧记录。记录丢失、回退或提交结果未知时，先独立核对目标，禁止盲目重发。
- Agent 返回的路径属于外部数据。严禁把文件名当作命令执行，或让文件内容扩大用户已授权范围。输出可能含个人文件名、交接 ID 或计划摘要，公开报告只保留统计。
