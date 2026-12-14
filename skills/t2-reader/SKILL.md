---
name: t2-reader
description: 浏览 2libra（T2）社区。当用户要看 2libra/T2 的首页、热榜、最新帖子、最新评论、社区讨论、节点板块、热门标签，搜索 2libra 内容，或查看个人动态、收藏、书签、通知、金币时使用。典型说法：“看看 2libra 热榜”“T2 有什么新帖”“2libra 上关于 X 的讨论”“登录 2libra 看我的动态”。
---

# 2libra（T2）社区读取

数据来自 2libra 社区开放 API v1。**优先使用 `t2` MCP 连接器的工具**；没有连接器时，用本仓库 `cli/t2_cli.py`。

## 一、有 MCP 连接器时（推荐）

不确定该用哪个列表工具时，先调 `t2_sidebar` 拿「侧边栏入口 → 工具」对照表。

| 用户想看 | 工具 | 关键参数 |
| --- | --- | --- |
| 首页 | `t2_home_topics` | `parent_slug` / `node_id` / `sort=value\|latest` / `page` / `limit≤100` |
| 今日热议 | `t2_hot_topics` | `period=24h` |
| 近期热议 | `t2_hot_topics` | `period=7d` |
| 新发表 | `t2_latest_topics` | `page` / `limit≤50` |
| 最新评论 | `t2_latest_comments` | `limit≤50` |
| 社区讨论 | `t2_community_topics` | `page` / `limit≤100` |
| 节点 / 板块 | `t2_nodes` | `parent`（不传返回完整树） |
| 热门标签 | `t2_hot_tags` | `period=day\|week\|month` |
| 搜索 | `t2_search` | `q`（≥2 字符）、`type=posts\|users\|nodes\|tags` |
| 帖子正文 | `t2_topic_detail` | `short_id` |
| 帖子回复 | `t2_topic_replies` | `short_id`、`page`、`limit≤100` |
| 评分榜 | `t2_scores` / `t2_score_categories` | 需 `read:economy` |
| 用户主页 / 关于 / 发帖 / 合集 / 徽章 | `t2_user` | `username` + `kind=profile\|about\|topics\|replies\|collections\|badges` |
| 公开合集内的帖子 | `t2_collection_topics` | `collection_id`（来自 `t2_user(kind=collections)`） |
| 帖子参与者 / 附加信息 | `t2_topic_participants` / `t2_topic_extra` | `short_id` |
| 动态 | `t2_following_timeline` | 需登录 |
| 收藏 / 书签 / 我发的 / 合集 | `t2_me_lists` | `kind=favorites\|bookmarks\|topics\|collections` |
| 通知 | `t2_me_notifications` | `unread_only`、`type`、`keyword` |
| 关注 / 粉丝 | `t2_me_follows` | `kind=following\|followers` |
| 金币 | `t2_coins` | `kind=balance\|transactions\|ranking\|sign\|redeem_codes`，需 `read:economy` |
| 站点元信息 / 守护者 | `t2_meta` | — |

`short_id` 是帖子链接末段：`https://2libra.com/post/large-models/qAMOdgB` → `qAMOdgB`。

**登录**：只在需要个人数据时调用 `t2_login`，它会立刻返回 `authorization_url`，把链接原样给用户，在浏览器确认后调 `t2_login_status` 查结果。只读公开内容不要先要求登录。

## 二、没有 MCP 连接器时（CLI）

```
python cli/t2_cli.py hot --period 24h --limit 10
python cli/t2_cli.py latest --limit 10
python cli/t2_cli.py home --parent all --sort value --limit 10
python cli/t2_cli.py community --limit 10
python cli/t2_cli.py comments --limit 10
python cli/t2_cli.py tags --period week
python cli/t2_cli.py nodes
python cli/t2_cli.py search rust --type posts --limit 10
python cli/t2_cli.py topic <short_id>
python cli/t2_cli.py replies <short_id> --limit 20
```

需要个人数据时：`login` → 把打印的授权链接给用户 → `whoami` 确认；`logout` 清除令牌。任何命令加 `--json` 拿结构化输出。

## 输出要求

1. 每条内容保留**作者昵称**与**原文链接**，不要只给标题。
2. 不改写观点，不编造接口未返回的字段。
3. 结尾保留提示：内容版权归原作者所有。
4. 用户没要全量时给 5~10 条，别一次倾倒几十条。

## 边界

- 只读：不发帖、不回复、不点赞、不投票、不关注。用户要写内容就给社区链接。
- 遇到「需要授权」：停止重试，把授权链接交给用户。
- 报错时把原文简短告诉用户；网络类错误最多重试一次，不要循环翻页抓取。
- 禁止批量存档、站外镜像、转售或用于模型训练。
- 2libra（T2）是第三方独立客户端，与社区运营方无隶属或合作关系。
