# 给 Agent 的对外分享准备

当用户明确列出打算对外分享的文件时，在仓库根目录运行 `agent share-prepare`。此命令只读网盘账号信息及指定文件的父目录清单，不创建链接、不调用 MCP，也不依赖官方 CLI。需要完全离线时可用 `share-plan create`。

## 先预览，再独立复核

```bash
python bypy-enhanced/scripts/bdpan_enhanced.py agent share-prepare "/示例/说明.txt" "/示例/清单.pdf" --days 7
```

每次指定 1 到 20 个文件绝对路径。有效期支持 1、7、30 天，默认 7 天。目录、根路径、重复文件和存在歧义的名称会被拒绝。路径可在应用目录之外，访问范围仍受账号及应用授权限制。

1. 把返回的文件路径、大小和有效期给用户核对。初次结果为 `status=review`、`code=not_shared`，其中 `data.handoff_ready=false`，没有文件 ID 和账号。用户尚未确认时停止。下文的计划和交接字段均在 `data` 内。
2. 取得用户对这份清单的明确确认后，按原顺序传入相同路径和天数，用首次结果的 `plan_sha256` 替换下例占位符。摘要只能检出计划变化，不能代替用户授权。
3. 第二次读取同一轮授权下的账号和文件清单。若账号、文件 ID、路径、顺序、大小、版本提示或有效期变化，旧确认失效。出现 `share_changed` 时重新预览并取得确认，遇到目录不明或版本提示缺失时也要停止。

```bash
python bypy-enhanced/scripts/bdpan_enhanced.py agent share-prepare "/示例/说明.txt" "/示例/清单.pdf" --days 7 --approved-sha256 "<已确认的64位小写十六进制摘要>"
```

## 如何解释交接结果

复核通过后，`code=handoff_only` 且 `handoff_ready=true`，仅表示可以交给独立的分享服务。两次结果均为 `executed=false`、`content_verified=false`、`requires_confirmation=true`。外部发布仍需单独授权。网盘的修改时间和 MD5 只作为变更提示。即使元数据相同也不能保证内容相同，复核后文件仍有可能变更。

- [百度网盘官方 MCP 的文件分享约定](https://github.com/baidu-netdisk/mcp/blob/b3983d330fea79c7b72e6b7014803e1830148d2c/README.md#L274-L285)规定了 `file_sharelink_set` 的输入和返回值。交接信息中的 `handoff.fields.fsid_list_json` 对应 `fsid_list`，是一段 JSON 文本，数组元素为十进制字符串。保留这些字符串以免长 ID 损失精度。`period_days` 对应 `period`。文件 ID 和路径仅交给获授权的接收方，勿写入公开日志。
- `handoff.callable=false`。不要把部分参数直接传给外部工具。独立服务须先确认自身已获[对应账号和应用授权](https://github.com/baidu-netdisk/mcp/blob/b3983d330fea79c7b72e6b7014803e1830148d2c/README.md#L317-L339)。用该服务读出的账号数字标识 `uk` 验证下式，三段按 ASCII 编码，用英文冒号拼接。取 SHA-256 的小写十六进制结果，与 `handoff.account_check_sha256` 比较。无法核对或结果不一致时停止。
- 外部服务还须在实际创建前核对目标，单独生成并安全传递 4 位随机提取码，字符取数字及小写字母，不用默认提取码。用户未授权创建时不得发布。只有独立服务确实返回创建成功及真实链接，才能报告已创建。

```text
SHA256("baidupan-share-account-v1:" + plan_sha256 + ":" + uk)
```

本项目的离线测试覆盖元数据复核、账号切换、别名冲突、参数脱敏和交接格式，没有验证外部服务的权限或实际发布效果。
