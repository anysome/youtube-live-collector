# YouTube 采集器事件契约（独立仓）

组件 id `youtube-live-collector`；本文是家仓 `docs/COLLECTOR-YOUTUBE.md` 在独立仓的镜像，
接口与场次归属唯一事实源是家仓 `docs/COMPONENT-INTEGRATION.md` / `docs/HOME-API.md`。

## 事件映射

| YouTube 原生（pytchat） | 规范 `kind` |
|---|---|
| `textMessageEvent` | `chat` |
| `superChatEvent` | `superchat` |
| `superStickerEvent` | `superchat`（无文本时 `text` 填 `[Super Sticker]`） |
| `newSponsorEvent` | `membership` |
| `sponsorOnlyModeMessage` | 丢弃（房间开关提示，不是会话信号） |
| 其它 | 丢弃（不猜、不降级成 chat） |

`system` 只用于掉线信号 `source.offline`；采集器不得写 `session.start` / `session.end`
（直播结束由 `session.end` 降级为 `source.offline`，见家仓 `docs/ARCHITECTURE-REFACTOR.md` P1-6）。

金额：`amountValue` + `currency` 统一换算成元写进 `amount`（Super Chat / Super Sticker / 会员）。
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

- `id`：优先用平台 msg id（`youtube:<msgId>`）；没有就按
  `platform|kind|ts|uid|text` 的 sha1 前 24 位合成，重连补读能算出同一个值，家按它去重。
- 必填三件套 `id / kind / ts` 一定带上，`user` 缺失时按匿名观众（`name: "观众"`）。
- `amount` 只在 `superchat` / `membership` 出现；`gift` 只在 `membership` 出现。
- 只走 `/funlive/home/events` 一条写入路径；写入失败（含 404）整批放回缓冲下一轮重试，不降级旧接口。

## 场次归属

- 场次以**舞台**为界：起/关舞台 = 开/收场；采集器 start/stop/restart 一律不 new/end 场次。
- 家启动采集器时经 `--session={session}` 显式注入当前 live 场次 id；进程期内认死该场写同一分片。
- 不带 `session` 时归属由家按 `显式 > live 场次 > 无 meta.json 的日期命名采集分片目录 > _default` 判定，已 ended 场次不吃缺省归属事件。
- 私有运行数据落 `DATA_ROOT/youtube-live-collector/`（按新 id），不读家仓的 `paths.py` / `portcfg` / `cordis.patch.yml`。

## 稳定性

- **断线退避重连**：1s → 2s → 4s …封顶 60s，同时写一条 `system` 事件 `source.offline: <原因>`。
- **卡死判定**：`stale-after-ms` 内没新事件 → 强制重连。
- **直播结束**：连续两轮无新消息 → 写 `source.offline` 后**终态退出**，不写 `session.end`，不再重连同一个房间。
- **批内去重**：10 分钟窗口、2048 条上限，重连期间的重复投递在这里挡一次，家再挡一次。
- **上报失败**：整批放回缓冲下一轮重试，不丢、不乱序，失败条数记在 `failed` 里。
