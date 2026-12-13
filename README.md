# 有成本的公开认可

Nostr 上的打赏（Zap）是带着金额的公开表态。点赞没有金额。这批数据收公开继电器上的打赏回执，以及被打赏的那条帖子。

私钥消息不收。kind 4 的加密内容直接丢掉。

## 时间

从 2025-09-15 收到抓取当天。这一天之后的公开事件，比已发表的那份 Nostr 网络结构数据更新；那份数据做到 2025-09-14，而且没有把打赏当成心理学材料。

## 从哪里来

公开继电器，不登录。2026-12-11 能读到打赏的是：

- wss://relay.primal.net
- wss://nostr.bitcoiner.social
- wss://nos.lol
- wss://nostr.mom
- wss://offchain.pub
- wss://relay.nostr.net
- wss://relay.damus.io
- wss://relay.snort.social
- wss://nostr.oxtr.dev

一家继电器只保有自己收到的事件。九家合在一起仍不是整个协议。付费继电器和要登录的继电器没有进这个名单。

## 文件

| 文件 | 内容 |
| --- | --- |
| `zaps.sqlite` | 打赏回执、帖子、点赞计数。约 721MB，不放进 git，附在 [Release](https://github.com/xiaoyangyyy/nostr-zaps/releases) 上 |
| `status.json` | 当前条数、最早和最晚的日期、移动硬盘剩余空间 |

本机继续抓时，`python crawl.py` 把库写到 `E:\qu\q\social\nostr-zaps\data\zaps.sqlite`。

`zaps` 每一行是一笔已经公开的打赏回执。

| 列 | 含义 |
| --- | --- |
| `sender` | 付钱的人的公钥。回执上的 `P` |
| `recipient` | 收钱的人的公钥。回执上的 `p` |
| `target_event` | 被打赏的帖子。空着就是打赏到人，不是打赏到某一条帖子 |
| `amount_msat` | 金额，毫聪。21000 毫聪 = 21 聪。从发票读出 |
| `comment` | 打赏时附的短句，最长 500 字 |
| `created_at` | 客户端自己填的 unix 秒，不是继电器收到的时间 |

`notes` 是这些帖子当时还在继电器上的文本，最长 2000 字。`deleted=1` 表示作者后来发了删除，原文已清掉。`reaction_count` 是 primal 上数到的免费点赞（kind 7），只覆盖这一家继电器，比全网少。

同一条帖子被打赏几次、一共多少毫聪，按 `target_event` 聚合。

## 继续

`python crawl.py` 会从上次停下的位置接着收。磁盘剩余低于 80MB 时自己停，腾出空间后再跑。

## 这批数据回答不了的事

发票金额是公开的，付款人的真实姓名不是。公钥不要反查到人。点赞数是一家继电器的下界，不能当成全网点赞。
