# t2-mcp

[![GitHub](https://img.shields.io/badge/GitHub-vhxubo%2Ft2--mcp-181717?logo=github)](https://github.com/vhxubo/t2-mcp)

浏览 2libra（T2）社区的 **MCP 服务**（stdio）。

与具体客户端无关——Claude Desktop、Claude Code、Cursor、VS Code、Cline、Continue、Codex CLI，以及 WorkBuddy，都能用。不需要 WorkBuddy 账号。

- 只读：浏览、搜索、看回复，不发帖、不点赞
- 公开内容匿名可读，不需要任何密钥
- 个人数据走 OAuth 2.0 PKCE（公开客户端，无 client_secret），令牌只存本机
- 纯 Python 标准库，无第三方依赖
- 28 个工具

## 快速开始

### 1. 生成配置

```bash
python mcp/t2_server.py --print-config
```

把输出的 JSON 粘到客户端配置的 `mcpServers` 下，重启客户端。各客户端配置位置见 [`docs/clients.md`](docs/clients.md)，样例在 `mcp/configs/`。

### 2. 自检（不依赖客户端）

```bash
python scripts/smoke_test.py
```

正常会打印协议版本、28 个工具、以及一次真实热榜调用。

## 目录

```
t2-mcp/
├── mcp/
│   ├── t2_server.py          # MCP stdio 服务（28 工具，含登录）
│   └── configs/              # Claude Desktop / Cursor / VS Code / Cline 配置样例
├── scripts/smoke_test.py     # 无客户端自检
├── docs/
│   ├── clients.md            # 各客户端接入与排错
│   └── api.md                # 社区 API 速查
└── LICENSE                   # MIT
```

## 登录与令牌

说「登录 2libra」，服务会返回授权链接。完整流程是：

1. 调用 `t2_login`，把返回的 `authorization_url` 原样交给用户打开。
2. 用户在 2libra 授权页确认，浏览器跳回本机 `127.0.0.1:9999/cb`。
3. 调用 `t2_login_status`，直到状态为 `authorized`。
4. 调用 `t2_me` 验证当前身份，然后继续调用需要登录的工具。

回调换取的令牌写入本机：

| 平台 | 路径 |
| --- | --- |
| Windows | `%LOCALAPPDATA%\t2-community\t2_tokens.bin`（DPAPI 加密） |
| macOS / Linux | `~/.local/share/t2-community/t2_tokens.bin`（0600） |

可用 `T2_DATA_DIR` / `T2_TOKEN_FILE` 覆盖。默认权限 `read profile read:me`；评分榜、金币需要 `read:economy`（`t2_login(scopes="read:economy")`）。访问令牌临近过期时服务会自动刷新并重试一次原请求。

## 数据边界

- 展示内容保留作者昵称与原文链接
- 禁止批量存档、站外镜像、转售或用于模型训练
- T2 是第三方独立客户端，与社区运营方无隶属或合作关系
- 数据来源：社区开放 API `https://2libra.com/api/v1`

## 与其它 T2 项目的关系

| 项目 | 关系 |
| --- | --- |
| `t2-desktop` | 桌面客户端；本项目的工具分组对齐其主窗口侧边栏 |
| `t2-notify` | 通知工具 |
| [t2-community](https://github.com/vhxubo/t2-community) | WorkBuddy 插件封装（同一套 MCP 实现） |

## License

MIT
