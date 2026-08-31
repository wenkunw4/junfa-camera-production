# 视频巡检测试：飞书连接器

一个本地 MCP 插件，连接飞书自建应用，在多维表格中查询、新增、更新视频巡检结果，并上传巡检截图附件。
同一份代码同时支持 **Codex** 和 **Claude Code**。

- 应用名称：视频巡检测试
- App ID：`cli_aab15fa61bf8dcd6`（唯一来源在 `src/feishu_client.py` 的 `DEFAULT_APP_ID`）
- App Secret：不进入源码、插件清单或日志
- 运行依赖：Python 3.10+，无需安装第三方包

## 已提供的工具

只读：

- `check_feishu_connection`：验证应用鉴权和多维表格访问权限
- `list_inspection_tables`：列出数据表并发现 `table_id`
- `list_inspection_fields`：查看字段结构和单选/多选配置
- `search_inspection_records`：结构化筛选、排序和分页查询巡检记录
- `get_inspection_record`：读取单条记录

写入：

- `upload_inspection_attachment`：上传本地截图/文件，返回可直接写入附件字段的 `field_value`
- `create_inspection_record`：新增巡检结果（带 `client_token`，重试不会重复建记录）
- `update_inspection_record`：部分更新已有记录
- `batch_create_inspection_records`：批量新增，单次最多 1000 条
- `batch_update_inspection_records`：批量部分更新，每条必须带 `record_id`

连接器刻意不提供删除工具。

列表类工具返回 `truncated` 字段：为 `true` 表示还有记录没返回，需要提高上限或收窄筛选。

## 1. 配置飞书开放平台

在飞书开放平台为应用开通多维表格所需权限。只读操作至少需要“查看、评论和导出多维表格”或对应的细分读取权限；新增、更新还需要“查看、评论、编辑和管理多维表格”或对应的细分写权限。上传附件需要云文档素材上传权限。权限变更后发布应用版本。

应用身份还必须能访问目标多维表格。如果表格启用了高级权限，需确保应用身份具有足够的管理/访问权限，否则接口可能成功但查询结果为空。

## 2. 找到 app_token 和 table_id

打开目标多维表格：

- `/base/<app_token>` 中的值是 `app_token`
- URL 查询参数 `table=<table_id>` 中的值是 `table_id`

也可以只配置 `app_token`，然后让连接器调用 `list_inspection_tables` 获取表 ID。

## 3. 安全保存本机凭据

推荐运行交互式配置脚本。Secret 输入不回显，配置文件权限会设为 `600`：

```bash
python3 scripts/configure.py
```

默认保存到 `~/.config/feishu-video-inspection/config.json`。环境变量优先级更高，适合 CI 或临时会话：

```bash
export FEISHU_APP_ID='cli_aab15fa61bf8dcd6'
export FEISHU_APP_SECRET='替换为新密钥'
export FEISHU_APP_TOKEN='目标多维表格 app_token'
export FEISHU_TABLE_ID='默认巡检结果表 table_id'
```

可选变量：

- `FEISHU_USER_ID_TYPE`：人员字段返回的 ID 类型，`open_id`（默认）/ `union_id` / `user_id`
- `FEISHU_UPLOAD_ROOT`：**限制 `upload_inspection_attachment` 只能读取该目录下的文件**
- `FEISHU_API_TIMEOUT_SECONDS`：请求超时，默认 15 秒
- `FEISHU_CONNECTOR_CONFIG`：覆盖本机配置文件路径

不要把真实 Secret 写入 `.mcp.json`、Git 文件或聊天内容。

## 4. 两个宿主如何加载

两个宿主共用根目录的 `.mcp.json`，靠一段 shell 前缀各自解析插件根目录：

```json
"command": "/bin/sh",
"args": ["-c", "ROOT=\"${CLAUDE_PLUGIN_ROOT}\"; [ -x \"$ROOT/bin/feishu-video-inspection\" ] || ROOT=.; exec \"$ROOT/bin/feishu-video-inspection\""]
```

- **Claude Code** 把 `${CLAUDE_PLUGIN_ROOT}` 替换成插件绝对路径，直接 exec 该路径。
  Claude Code 不会把 `cwd` 解析成插件根目录，所以不能只写相对路径的 `command`。
- **Codex** 不替换该占位符，交给 `/bin/sh` 展开；变量为空时回退到 `.`，配合 `"cwd": "."` 指向插件根目录。

`.claude-plugin/plugin.json` 只提供元信息。**实测该 Claude Code 版本不读取 plugin.json 里声明的
`mcpServers`（内联和路径两种写法都被忽略），只认插件根目录的 `.mcp.json`**，所以 MCP 配置必须留在根目录。

## 5. 本地验证

运行单元和协议测试：

```bash
python3 -m unittest discover -s tests -v
```

手动验证 MCP 初始化（不调用飞书）：

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}' | ./bin/feishu-video-inspection
```

验证 Claude Code 能拉起连接器（从任意目录运行，确认不是靠 cwd 碰巧对上）：

```bash
cd /tmp && claude --plugin-dir /绝对路径/plugins/feishu-video-inspection mcp list
claude plugin validate /绝对路径/plugins/feishu-video-inspection
```

模拟 Codex 的启动方式：

```bash
env -u CLAUDE_PLUGIN_ROOT /bin/sh -c 'ROOT="${CLAUDE_PLUGIN_ROOT}"; [ -x "$ROOT/bin/feishu-video-inspection" ] || ROOT=.; exec "$ROOT/bin/feishu-video-inspection"' <<< '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}'
```

安装插件并启动新会话后，先让助手“检查视频巡检测试的飞书连接”。

## 安全说明

- tenant_access_token 只缓存在连接器进程内，并提前刷新；从不通过工具结果返回。
  探活默认复用缓存，只有显式 `force_refresh` 才重新签发，避免消耗飞书频控额度。
- API 错误信息不会包含 App Secret 或 access token。
- 所有写操作都使用精确的 app_token、table_id 和 record_id；更新采用字段级部分更新。
- 新增记录带 `client_token`：网络超时或 5xx 触发重试时不会产生重复记录。
- `upload_inspection_attachment` 会读取本机文件。**不设置 `FEISHU_UPLOAD_ROOT` 时，
  被提示注入的助手可以把本机任意可读文件传到飞书**，建议把它限制在截图目录。
- 本机配置脚本避免 Secret 进入 shell 历史，但配置仍属于敏感文件，请勿同步或提交。
