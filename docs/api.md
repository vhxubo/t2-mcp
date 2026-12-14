# T2（2libra）公开 API 速查

- Base：`https://2libra.com/api/v1`
- 返回统一信封：`{"c": 0, "m": "", "d": <payload>, "t": ...}`；`c != 0` 或 HTTP ≥ 400 视为失败。
- 全部为匿名只读端点；带令牌会产生浏览量/计费类行为，本技能不带令牌。

## 端点

| 端点 | 参数 | 说明 |
| --- | --- | --- |
| `GET /topics` | `page` `limit` `parent_slug` `node_id` `tag` `sort=value\|latest` `dimensions=work\|life\|special` | 帖子列表；`dimensions=special` 即社区讨论 |
| `GET /topics/hot` | `period=24h\|7d` `limit` `page` | 热榜 |
| `GET /topics/latest` | `limit` `page` | 最新帖子 |
| `GET /topics/{short_id}` | — | 帖子详情 |
| `GET /topics/{short_id}/replies` | `page` `limit` | 回复列表（含置顶/楼中楼） |
| `GET /comments/latest` | `limit`(≤50) `page` | 全站最新评论 |
| `GET /search` | `q`(≥2) `type=posts\|users\|nodes\|tags` `page` `limit` | 全站搜索，单独限流 |
| `GET /nodes` | `parent`(可选) | 不带 `parent` 返回完整节点树 |
| `GET /tags/hot` | `period=day\|week\|month` | 热门标签 |

## 主要对象字段

**post（列表项）**：`id` `short_id` `title` `created_at` `comment_count` `latest_commented_at` `last_commented_by.username` `score` `status` `hotScore`（仅热榜）
- `node`：`id` `name` `slug` `parent_slug`
- `author`：`id` `username` `avatar_url` `is_pro`
- `tags`（详情里有）：`[{name}]`

**comment（最新评论项）**：`id` `floor`（0 表示楼中楼） `content` `created_at` `author.username` `post.short_id` `post.title` `post.node.slug`

**node**：`id` `name` `slug` `parent_id` `parent_slug` `post_count` `children[]` `dimensions` `require_login`

**tag**：`tag_id` `name` `count`

## 链接构造

- 帖子：`https://2libra.com/post/{node.slug}/{short_id}`（`slug` 缺失时用 `_`）
- 评论：帖子链接 + `?commentId={comment.id}`；`floor=0` 时路径为 `/post-flat/...`

## 时间

接口返回 UTC ISO8601，`t2_cli.py` 已统一转成东八区 `YYYY-MM-DD HH:MM`。

## 登录相关（OAuth 2.0 PKCE，公开客户端）

| 用途 | 端点 |
| --- | --- |
| 授权页 | `https://2libra.com/oauth/authorize`（`code_challenge_method=S256`） |
| 换令牌 | `POST https://2libra.com/api/oauth/token`（`grant_type=authorization_code` / `refresh_token`，无 `client_secret`） |
| 当前身份 | `GET /api/oauth/me` |

- 客户端：`client_id=e3cf9b14c5104d85af2c2b2a8ce2da36`；回调 `http://127.0.0.1:9999/cb`（回环，必须已登记在 OAuth 应用）。
- 默认权限 `read profile read:me`；`read:economy` 为评分榜/金币类端点所需，按需追加。
- 令牌结构含 `access_token` `refresh_token` `scope` `expires_in` `obtained_at`；401 时用 refresh_token 换新一次。

## 需登录的读端点

| 端点 | 说明 |
| --- | --- |
| `GET /me/follows/timeline` | 动态（帖子与评论混排，按条目形状判型） |
| `GET /me/favorites` | 我的收藏（帖子列表） |
| `GET /me/bookmarks` | 我的书签（帖子列表） |
| `GET /me/notifications` | 通知（`type` `is_read` `payload.*` `from_user.username`） |
| `GET /me/collections` | 我的合集 |
| `GET /me/follows/{following|followers}` | 关注/粉丝 |
| `GET /me/coins/balance-with-ranking` | 金币余额与排名（需 `read:economy`） |
