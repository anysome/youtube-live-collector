# YouTube 采集器

YouTube 直播采集器独立组件，组件 id 为 `youtube-live-collector`。
从家仓 `asfun/dsh-fun-live` 的 `backend/collectors/youtube/` 拆出（Ref asfun/dsh-fun-live#119、asfun/youtube-live-collector#1）。

- 只做三件事：用 `pytchat` 拉四类直播事件（普通弹幕 / Super Chat / Super Sticker / 新会员）、
  把平台字段翻译成规范事件、批量 `POST /funlive/home/events` 到家。
- 不聚合、不推理、不碰音频、不知道舞台存在；不 import 家或舞台的任何模块，不读 `cordis.patch.yml` / `portcfg`。
- 唯一握手点 `--home=<homeUrl>`（默认 `http://127.0.0.1:7390`，运行时由家注入 `{homeUrl}`）。

## 交付与接入

**兼容性前提：须家仓 `asfun/dsh-fun-live` ≥ 0.3.0**（接口迁移见 asfun/dsh-fun-live#133）。
本采集器只向 `POST /funlive/home/events` 上报；家仓 0.2.x 及更早版本仅提供 `/home/events`（新路径落 404），
混用会导致整批事件反复重试并刷日志，请先升级家仓再接入本组件。

从本仓 [Release 附件](https://cnb.cool/asfun/youtube-live-collector/-/releases/download/v0.3.0/youtube-live-collector.tar.gz)
下载可运行包 `youtube-live-collector.tar.gz`（已含 `pytchat` 及全部传递依赖，位于 `vendor/`），
**解压到家仓 `backend/collectors/youtube-live-collector/`**：

```sh
curl -fLO https://cnb.cool/asfun/youtube-live-collector/-/releases/download/v0.3.0/youtube-live-collector.tar.gz
tar -xzf youtube-live-collector.tar.gz -C <dsh-fun-live>/backend/collectors/
```

- 解压即用，不执行 `pip install`、不联网安装。
- 家按 `manifest.id` 发现组件（与目录名无关），装载边界本期不改造，`components.scan()` 仍只扫仓内 `backend/collectors/*`。
- 私有运行数据按新 id 落 `DATA_ROOT/youtube-live-collector/`，旧 `DATA_ROOT/youtube-collector/` 不自动迁移。
- 解压目录需由家仓 `.gitignore` 排除；切换前先清空旧副本，避免同 id 被 `components.scan()` 静默去重跳过一个。

包内根目录：`manifest.json`、`collector.py`、`requirements.txt`、`vendor/`
（只含运行必需文件，不含文档与测试代码）。

## 手动启动

```sh
python3 collector.py --roomId dQw4w9WgXcQ --home http://127.0.0.1:7390 --session 20261216-001
```

| 参数 | 说明 |
|---|---|
| `--roomId` | 视频 ID（11 位）或任意 YouTube 直播链接，链接会被解析成 ID |
| `--home` | 家的地址（控制端口 7390 常开那个，默认字面量 `http://127.0.0.1:7390`） |
| `--session` | 场次 id，由控制面从当前 live 场次显式注入；无 live 场次时该项被渲染器丢掉，落日期命名且无 `meta.json` 的采集分片目录 |
| `--batch` / `--flush-ms` | 批量上报条数与间隔（默认 20 条 / 200ms） |
| `--stale-after-ms` | 多久没事件判卡死并重连（默认 120s） |
| `--max-restarts` | 连续重连上限（默认 20） |
| `--proxy` | 代理地址（对应 manifest 的 `config.proxy`）；非空时给采集器进程设置 `HTTP_PROXY` 与 `HTTPS_PROXY`，为空则不改宿主环境变量 |

**运行期要求 Python ≥ 3.10（推荐 3.12）**：离线依赖 `anyio 4.16` 用了 3.10 的 `match` 语法；
若用 Python 3.9 等低版本启动 `vendor/pytchat`，会报 `SyntaxError: invalid syntax (_lazyimport.py, line 131)`。
出现该报错时检查 `python3 --version`，改用 3.10+ 的解释器（如 `python3.12 collector.py ...`）即可，
不用重装依赖。`pytchat` 随包分发；缺失时采集器不崩，打日志空跑，其它采集器链路照常跑。
若宿主 `NO_PROXY` 含 `[::1]`、IPv6 CIDR（如 `::1/128`、`fe80::/10`），或任意 `*_proxy` 变量是畸形代理地址
（如 `HTTP_PROXY=http://127.0.0.1::1]`），`pytchat==0.5.5` 内置的 `httpx==0.29.0` 会在构造 `httpx.Client(http2=True)`
时把每条 `NO_PROXY` 项拼成 URLPattern，抛 `InvalidURL: Invalid port: ':1]'` 导致加载失败、采集器空跑。
采集器只在加载 `pytchat` 期间临时剔除这类非法条目并打日志，不改宿主进程环境；
正常代理与 `NO_PROXY` 条目仍生效。配置 `--proxy` 后清除宿主其余代理变量，
只以指定代理作为出口，避免 `ALL_PROXY` 等残留值破坏加载或抢占请求；
且该代理在 import `pytchat` 前就生效（默认 `httpx.Client(http2=True)` 在 import 期构造）。
macOS 上若环境变量里没有任何 `*_proxy`，`urllib.getproxies()` 还会回落到 `scutil --proxy` 读取系统代理；
系统代理含畸形 IPv6 端口时，手动 shell 与 procman 子进程的 `env` 完全相同也会报 `InvalidURL`。
采集器在 import 窗口内用 `NO_PROXY=*` 阻止回落（导入后恢复）；配置 `--proxy` 时清掉 `NO_PROXY` 并独占代理出口。
加载失败日志会列出可疑代理变量（含 macOS 系统代理）；若排除宿主环境后仍报 `InvalidURL`，
请确认启动器（如 procman/systemd/launchd）给子进程注入的 `env` 中是否额外设置了 `*_proxy` / `NO_PROXY`。
看到 `缺 pytchat（ModuleNotFoundError: No module named 'pytchat'）` 说明当前跑的是仓库源码或未解压发布包的目录：
请从 [Release 附件](https://cnb.cool/asfun/youtube-live-collector/-/releases) 下载 `youtube-live-collector.tar.gz`
并解压到家仓 `backend/collectors/`，确保 `vendor/pytchat` 与 `collector.py` 在同一目录（或家仓 `backend/vendor/`）。
仓库源码本身不提交 `vendor/`，由 `scripts/pack-release.sh` 从 `wheels/` 离线装入发布包。

## 事件契约

规范事件与场次归属以家仓 `docs/COMPONENT-INTEGRATION.md` / `docs/HOME-API.md` 为唯一事实源，
完整映射、金额换算与稳定性说明见 [`docs/COLLECTOR-YOUTUBE.md`](docs/COLLECTOR-YOUTUBE.md)。

- 只走 `POST /funlive/home/events` 一条写入路径，无 `/api/*` 依赖。
- 稳定 `id`：平台 `msgId` 优先（`youtube:<msgId>`），否则按 `platform|kind|ts|uid|text` 的 sha1 前 24 位合成，重连补读值一致。
- `system` 事件只写 `source.offline`（掉线 / 直播结束），**不写 `session.start` / `session.end`**（收场写权只归家）。

## 开发与发包

```sh
python3 -m unittest discover -s tests -v   # 离线契约自测，不依赖 YouTube 真直播 / 网络 / Chrome
sh scripts/pack-release.sh                 # 从 wheels/ 离线装生产依赖到 vendor/，产出 dist/youtube-live-collector.tar.gz
```

构建期依赖 `wheels/` 内的 `pytchat` 及传递依赖 wheel（已随仓库提交，固定 `pytchat==0.5.5`）；
更新依赖时用 `python3 -m pip download -r requirements.txt -d wheels` 同步 wheel，再跑打包脚本。
运行期零联网、零 `pip install`。

## 发布流程

1. 按 Tag 发布：先在 CNB 页面创建 `<tag>` 的 Release，再推同名 `v*` Tag；
   `tag_push` 流水线跑全量离线契约自测、打包，并由 `cnbcool/attachments` 把包上传到该 Tag 的 Release 附件。
2. 若 Release 已存在而需重发附件，触发 `api_trigger_publish` 并传入 `RELEASE_TAG=<tag>` 覆盖上传。
3. 下载链接固定为 `https://cnb.cool/asfun/youtube-live-collector/-/releases/download/<tag>/youtube-live-collector.tar.gz`。
   注意 `git:release` 不上传附件，附件上传由 `cnbcool/attachments` 完成。

真机回归（YouTube 登录态 / 4 类事件 / `source.offline` / 场次归属）由用户本机执行，CI 只守离线契约。
