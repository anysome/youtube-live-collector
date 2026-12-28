# YouTube 采集器事件契约（独立仓）

组件 id `youtube-live-collector`；本文是家仓 `docs/COLLECTOR-YOUTUBE.md` 在独立仓的镜像，
接口与场次归属唯一事实源是家仓 `docs/COMPONENT-INTEGRATION.md` / `docs/HOME-API.md`。

## 事件映射

| YouTube 原生（chat-downloader-fork `message_type`） | 规范 `kind` |
|---|---|
| `text_message` | `chat` |
| `paid_message` / `paid_sticker` / `ticker_paid_message_item` / `ticker_paid_sticker_item` / `donation_announcement` / `gift_message_view_model` / `sponsorships_gift_purchase_announcement` | `superchat` |
| `membership_item` / `ticker_sponsor_item` | `superchat` |
| `chat_ended`（源自然结束） | 写 `source.offline` 后终态退出 |
| `members_only_mode_message` / `slow_mode_message` 等房间开关提示 | 丢弃（不是会话信号） |
| 其它 | 丢弃（不猜、不降级成 chat） |

`system` 只用于掉线信号 `source.offline`；采集器不得写 `session.start` / `session.end`
（直播结束由 `session.end` 降级为 `source.offline`，见家仓 `docs/ARCHITECTURE-REFACTOR.md` P1-6）。

金额：chat-downloader 的 `money.amount` + `money.currency` 统一换算成元写进 `amount`（Super Chat / Super Sticker / 会员）。
换算表（`CURRENCY_YUAN`）：CNY 1 / USD 7.2 / HKD 0.92 / TWD 0.23 / JPY 0.048 / EUR 7.8 / GBP 9.1，
未知币种按 7.2 兜底 —— 近似值，只用于「礼物大小」量级判断，不做账。

## 写出去的形状

```
POST {homeUrl}/funlive/home/events
{ "session": "20261216-001",
  "events": [ { "id": "youtube:abc", "kind": "chat", "platform": "youtube",
                "session": "20261216-001", "ts": 1742000000123,
                "user": { "uid": "UC...", "name": "小王", "masked": false,
                          "guardLevel": 0, "isAdmin": false },
                "text": "你好" } ] }
```

- `id`：优先用平台 msg id（`youtube:<message_id>`）；没有就按
  `platform|kind|ts|uid|text` 的 sha1 前 24 位合成，重连补读能算出同一个值，家按它去重。
- 必填三件套 `id / kind / ts` 一定带上，`user` 缺失时按匿名观众（`name: "观众"`）。
- `amount` 只在 `superchat` 出现（含 Super Chat / Super Sticker / 会员 / 打赏）。
- 只走 `/funlive/home/events` 一条写入路径；写入失败（含 404 / 502）整批放回缓冲下一轮重试，不降级旧接口。

## 场次归属

- 场次以**舞台**为界：起/关舞台 = 开/收场；采集器 start/stop/restart 一律不 new/end 场次。
- 家启动采集器时经 `--session={session}` 显式注入当前 live 场次 id；进程期内认死该场写同一分片。
- 不带 `session` 时归属由家按 `显式 > live 场次 > 无 meta.json 的日期命名采集分片目录 > _default` 判定，已 ended 场次不吃缺省归属事件。
- 私有运行数据落 `DATA_ROOT/youtube-live-collector/`（按新 id），不读家仓的 `paths.py` / `portcfg` / `cordis.patch.yml`。

## 稳定性

- **断线退避重连**：采集异常 1s → 2s → 4s …封顶 60s，同时写一条 `system` 事件 `source.offline: <原因>`；
  不再以「连续两轮无新消息」判直播结束，避免直播进行中静默误判。
- **直播结束**：仅在 `chat-downloader-fork` 源给出 `chat_ended` 或自然耗尽时写 `source.offline` 后终态退出，
  不写 `session.end`，不再重连同一个房间。
- **静默处理**：直播中短时无消息不再视为结束或卡死；`stale-after-ms` 仅保留命令行兼容，不再传给源。
- **批内去重**：10 分钟窗口、2048 条上限，重连期间的重复投递在这里挡一次，家再挡一次。
- **上报失败**：整批放回缓冲，按 0.5s 起指数退避（封顶 15s）重试，不丢、不乱序；
  失败条数记在 `failed` 里。home 请求始终使用 `ProxyHandler({})` 直连，不受 `--proxy` / 宿主代理影响。
