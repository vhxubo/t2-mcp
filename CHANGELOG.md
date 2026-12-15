# Changelog

## 1.1.1 — 2026-12-15

- OAuth 授权完成后统一复用认证请求链路，业务工具会在令牌临近过期时自动刷新并重试。
- 刷新响应未返回 `refresh_token` 时保留旧令牌，兼容不轮换 refresh token 的 OAuth 服务。
- 支持标准 OAuth token 响应和项目统一信封响应，补齐回调缺少 code、刷新失败等错误信息。
- 登录状态的下一步提示随 `pending`、`authorized`、`expired`、`error` 状态变化。

## 1.1.0 — 2026-12-15

精简为仅 MCP 形式：移除 CLI（`cli/`、`scripts/run-cli.sh`）与技能（`skills/`），仓库只保留 MCP 服务、客户端配置样例、文档与自检脚本。

## 1.0.0 — 2026-12-14

首个独立发布：从 WorkBuddy 插件 `t2-community` 拆出，改为客户端无关。

- MCP 服务 `mcp/t2_server.py`：28 个工具；协议版本按客户端请求回显（2025-06-18 / 2025-03-26 / 2024-11-05）；新增 `--print-config` 生成可直接粘贴的客户端配置
- CLI `cli/t2_cli.py`：公开内容只读 + OAuth PKCE 登录 + `--json`
- 技能 `skills/t2-reader/SKILL.md`：优先用 MCP 工具，无连接器时用 CLI
- 客户端配置样例：Claude Desktop、Cursor、VS Code、Cline
- 文档：`docs/clients.md`（接入与排错）、`docs/api.md`（API 速查）
- 自检：`scripts/smoke_test.py`，不依赖任何客户端
