# 在各类 MCP 客户端里接入 2libra（T2）

同一个 `mcp/t2_server.py` 可被任何支持 **stdio MCP** 的客户端使用，不需要 WorkBuddy。

## 通用三步

1. 确认有 Python 3.10+：`python --version`（macOS/Linux 通常是 `python3 --version`）。
2. 生成配置（会自动填好本机 Python 与脚本绝对路径）：
   ```
   python mcp/t2_server.py --print-config
   ```
3. 把输出粘到对应客户端的配置文件里，重启客户端。

> 配置里 `command` 用的是当前解释器绝对路径。想换可移植写法，把 `command` 改成 `python`（Windows）或 `python3`（macOS/Linux）即可。

## Claude Desktop

- 配置位置
  - Windows：`%APPDATA%\Claude\claude_desktop_config.json`
  - macOS：`~/Library/Application Support/Claude/claude_desktop_config.json`
- 合并 `mcp/configs/claude_desktop_config.json` 的内容到 `mcpServers` 下。
- 完全退出 Claude Desktop（托盘也要退）再启动。
- 验证：输入框下方出现工具图标，或直接问「看看 2libra 热榜」。

## Cursor

- 配置位置：项目内 `.cursor/mcp.json`，或全局 `~/.cursor/mcp.json`
- 用 `mcp/configs/cursor-mcp.json` 的内容。
- Settings → MCP 里确认 `2libra` 为绿灯；在 Agent 模式对话中使用。

## VS Code（原生 MCP）

- 配置位置：工作区 `.vscode/mcp.json`
- 用 `mcp/configs/vscode-mcp.json`（注意是 `servers`，且每项要 `"type": "stdio"`）。
- 命令面板执行 `MCP: List Servers` → 启动 `2libra`。

## Cline（VS Code 扩展）

- 在 Cline 的 MCP Servers → Configure 里粘贴 `mcp/configs/cline-mcp.json` 的 `2libra` 项。
- `autoApprove` 只放了只读工具，写操作类本服务不提供。

## Codex CLI / 其它 TOML 型客户端

以官方文档为准，stdio 服务通常长这样：

```toml
[mcp_servers.2libra]
command = "python"
args = ["C:/path/to/t2-mcp/mcp/t2_server.py"]
```

## 带登录的客户端

按以下顺序调用工具：

1. `t2_login`，把返回的 `authorization_url` 原样发给用户浏览器。
2. 用户确认后调用 `t2_login_status`，直到 `status=authorized`。
3. 调用 `t2_me` 验证身份，再调用其它登录工具。

授权回调使用本机 `http://127.0.0.1:9999/cb`，该端口需要能监听且不能被其它程序占用。服务会在访问令牌临近过期时自动刷新，并重试一次原请求。
令牌只存本机：

| 平台 | 路径 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\t2-community\t2_tokens.bin`（DPAPI 加密） |
| macOS / Linux | `~/.local/share/t2-community/t2_tokens.bin`（0600） |

想换位置，设环境变量 `T2_DATA_DIR`（目录）或 `T2_TOKEN_FILE`（具体文件）。

## 排错

| 现象 | 处理 |
| --- | --- |
| 客户端显示服务已连接但无工具 | 客户端协议较老或被缓存：重启客户端；`python scripts/smoke_test.py` 自检服务本身 |
| 工具返回乱码 | 客户端未按 UTF-8 读取 stdout；本服务强制 UTF-8，属客户端问题，升级客户端 |
| `t2_login` 报端口占用 | 9999 被占用，关掉占用程序后重试 |
| 需要「评分榜 / 金币」 | 授权时补 `read:economy` 权限（客户端里调用 `t2_login(scopes="read:economy")`） |
