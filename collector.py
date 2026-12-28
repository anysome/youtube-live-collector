#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YouTube 直播采集器（独立进程，不 import 家 / 舞台的代码）
=========================================================

它只做三件事（架构 §4）：
  1. 用 chat-downloader-fork 免 Key 拉四类直播事件（普通弹幕 / Super Chat / Super Sticker / 新会员）；
  2. 把平台字段**翻译**成规范事件（`gift.valueYuan` 这种，平台字段不出采集器）；
  3. 批量 POST 到家（默认 `http://127.0.0.1:7390/funlive/home/events`）。
不做聚合、不推理、不碰音频、不知道舞台存在。

契约见 docs/HOME-API.md。只走 `POST /funlive/home/events` 一条写入路径，不降级旧接口。

用法：
  python3 collector.py --roomId dQw4w9WgXcQ --home http://127.0.0.1:7390

依赖：chat-downloader-fork 已随组件发布包分发（vendor/），要求 Python ≥ 3.12；
缺失或运行期不满足时打日志空跑，不崩、不影响其它采集器
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

PLATFORM = "youtube"

# 唯一握手点是 --home（家注入 {homeUrl}）；不读家的配置文件。
_DEFAULT_HOME = "http://127.0.0.1:7390"

# 本地家地址不走代理；显式 --proxy 只作用于 YouTube 出口。

def _vendor_paths() -> List[str]:
    """兼容两种运行布局：家仓 backend/collectors/<dir>/ 与解压包根目录。"""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [os.path.join(here, "vendor")]
    collectors_dir = os.path.dirname(here)
    if os.path.basename(collectors_dir) == "collectors":
        candidates.append(os.path.join(os.path.dirname(collectors_dir), "vendor"))
    return [p for p in candidates if os.path.isdir(p)]


for _p in reversed(_vendor_paths()):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _runtime_error() -> str:
    """chat-downloader-fork 2.10.1 及传递依赖（cffi 2.1.1 等）需要 Python ≥ 3.12。"""
    if sys.version_info < (3, 12):
        return (f"Python {sys.version_info[0]}.{sys.version_info[1]} < 3.12；"
                "离线依赖 chat-downloader-fork 2.10.1 使用 3.12 语法，请改用 Python 3.12+；"
                "当前空跑")
    return ""


def _apply_proxy_exclude_home(home: str, proxy: str) -> None:
    """清掉宿主代理残留，--proxy 只传给 chat-downloader，不污染本机 home 上报。

    chat-downloader-fork 的 requests.Session 走 trust_env 读系统代理，
    若把 --proxy 写成全局 HTTP_PROXY/HTTPS_PROXY，POST home 也会被代理造成 502；
    这里只清空继承来的 *_proxy / NO_PROXY，代理地址由 ChatDownloader(proxy=...)
    单独持有，home 请求再用 ProxyHandler({}) 强制直连。
    """
    for k in list(os.environ):
        if k.lower().endswith("_proxy") or k.lower() == "no_proxy":
            os.environ.pop(k, None)


def _runtime_proxy(proxy: str) -> str:
    """传给 chat-downloader 的显式代理；为空时用 "" 强制直连，不回落宿主代理。"""
    return (proxy or "").strip()


# chat-downloader-fork 的 message_type → 规范事件 kind（docs/HOME-API.md 的枚举）
KIND_MAP = {
    "text_message": "chat",
    "paid_message": "superchat",
    "paid_sticker": "superchat",
    "ticker_paid_message_item": "superchat",
    "ticker_paid_sticker_item": "superchat",
    "membership_item": "superchat",
    "ticker_sponsor_item": "superchat",
    "sponsorships_gift_purchase_announcement": "superchat",
    "donation_announcement": "superchat",
    "gift_message_view_model": "superchat",
}
# 注意：members_only_mode_message / slow_mode_message 等房间开关提示不是会话信号，
# 不入 KIND_MAP —— 落在「未知类型」里直接丢弃，别借 system 通道往上顶。

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
URL_RES = (
    re.compile(r"(?:youtube\.com|youtu\.be)/(?:live|watch|embed|shorts)?[/=]?([A-Za-z0-9_-]{11})"),
    re.compile(r"[?&]v=([A-Za-z0-9_-]{11})"),
)

# 金额：chat-downloader 的 money.amount 是显示单位，currency 里能看出是哪种。
CURRENCY_YUAN = {"CNY": 1.0, "USD": 7.2, "HKD": 0.92, "TWD": 0.23, "JPY": 0.048, "EUR": 7.8, "GBP": 9.1}


def parse_video_id(room: str) -> str:
    """从 videoId 或各种 YouTube 链接里抠出 11 位 ID。"""
    value = (room or "").strip()
    if VIDEO_ID_RE.match(value):
        return value
    for pattern in URL_RES:
        m = pattern.search(value)
        if m:
            return m.group(1)
    return ""


def to_text(v: Any) -> str:
    return "" if v is None else (v if isinstance(v, str) else str(v))


def to_millis(v: Any) -> int:
    """兼容秒/微秒/毫秒/字符串/None；None 用当前时间。"""
    now = int(time.time() * 1000)
    if v is None or isinstance(v, bool):
        return now
    if isinstance(v, (int, float)):
        n = int(v)
        if n < 1_000_000_000_000:
            return n * 1000
        if n >= 1_000_000_000_000_000:  # YouTube timestampUsec
            return n // 1000
        return n
    if isinstance(v, str) and v.strip():
        try:
            return to_millis(float(v))
        except ValueError:
            return now
    return now


def to_number(v: Any) -> float:
    if v is None or isinstance(v, bool):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = re.search(r"-?\d+(?:\.\d+)?", v.replace(",", ""))
        return float(m.group(0)) if m else 0.0
    return 0.0


def to_yuan(amount: float, currency: str) -> float:
    """superchat 金额统一成元（规范事件只有 valueYuan 一个口径）。"""
    code = (currency or "CNY").upper()
    rate = CURRENCY_YUAN.get(code, 1.0 if not code else 7.2)
    return round(amount * rate, 2)


def event_id(native_id: str, kind: str, ts: int, uid: str, text: str) -> str:
    """稳定 id：平台有 msg id 就用，没有就按「同一条消息重连补读能算出同一个值」合成。"""
    if native_id:
        return f"{PLATFORM}:{native_id}"
    raw = "\x1f".join([PLATFORM, kind, str(ts), uid, text])
    return f"{PLATFORM}:{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:24]}"


def _get(item: Dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        v = item.get(k)
        if v is not None:
            return v
    return default


def _money(item: Dict[str, Any]) -> tuple[float, str]:
    """chat-downloader 的 money 字段是 {text, amount, currency, currency_symbol}。"""
    money = item.get("money")
    if isinstance(money, dict):
        return to_number(money.get("amount")), to_text(money.get("currency") or "")
    amount = to_number(_get(item, "amount", "purchase_amount"))
    currency = to_text(item.get("currency") or "")
    if isinstance(money, str):
        if not amount:
            amount = to_number(money)
        if not currency:
            m = re.match(r"\s*([A-Za-z$€£¥₩]+)", money)
            currency = m.group(1) if m else ""
    return amount, currency


def _membership_message(item: Dict[str, Any]) -> str:
    for key in ("header_primary_text", "header_secondary_text", "message"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val
        if isinstance(val, dict):
            text = to_text(val.get("simple_text") or val.get("text") or "")
            if text.strip():
                return text
        if isinstance(val, list):
            text = "".join(to_text(p.get("text")) for p in val if isinstance(p, dict))
            if text.strip():
                return text
    return ""


def normalize(item: Any, video_id: str, session: str) -> Optional[Dict[str, Any]]:
    """chat-downloader-fork 的一条消息 dict → 一条规范事件；解析不出来返回 None。"""
    if not isinstance(item, dict):
        return None
    message_type = to_text(item.get("message_type"))
    kind = KIND_MAP.get(message_type)
    # 忽略终态标记与房间开关提示，不留进 system 通道
    if kind is None or message_type == "chat_ended":
        return None

    uid = to_text(_get(item, "author_id", "authorExternalChannelId"))
    name = to_text(_get(item, "author_name", "authorName"))
    text = to_text(item.get("message") or "")
    ts = to_millis(_get(item, "timestamp", "timestamp_usec"))
    native_id = to_text(_get(item, "message_id", "id"))

    amount = 0.0
    currency = ""
    if kind == "superchat":
        amount, currency = _money(item)
        amount = to_yuan(amount, currency)
        if message_type in ("paid_sticker", "ticker_paid_sticker_item") and not text:
            text = "[Super Sticker]"
        elif not text:
            text = _membership_message(item) or "[Super Chat]"

    evt: Dict[str, Any] = {
        "id": event_id(native_id, kind, ts, uid, text),
        "kind": kind,
        "platform": PLATFORM,
        "session": session,
        "ts": ts,
        "user": {
            "uid": uid,
            "name": name or "观众",
            "masked": False,
            "guardLevel": 0,
            "isAdmin": False,
        },
        "text": text,
        # 只给 superchat 带 amount，符合「字段只加不删」的最小面
    }
    if kind == "superchat":
        evt["amount"] = amount
    return evt


class Poster:
    """批量上报：攒一批一次性 POST 到 /funlive/home/events，失败的放回缓冲下轮重试。"""

    def __init__(self, home: str, session: str, batch: int = 20, flush_ms: int = 200,
                 timeout: float = 5.0, max_retries: int = 10) -> None:
        self.base = home.rstrip("/")
        self.session = session
        self.batch = max(1, batch)
        self.flush_s = max(0.02, flush_ms / 1000.0)
        self.timeout = timeout
        self.max_retries = max(1, max_retries)
        self._buf: List[Dict[str, Any]] = []
        self._pending: List[Dict[str, Any]] = []
        self._inflight = False
        self._lock = threading.Lock()
        self._last_flush = time.time()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.accepted = 0
        self.dups = 0
        self.rejected = 0
        self.failed = 0
        # 指数退避：0.5s 起，封顶 15s；避免 home 短暂不可用时疯狂刷 502
        self._next_retry_at = 0.0
        self._retry_round = 0

    # ---- 对外 ----

    def add(self, evt: Dict[str, Any]) -> None:
        with self._lock:
            self._buf.append(evt)
            due = len(self._buf) >= self.batch or (time.time() - self._last_flush) >= self.flush_s
        if due:
            self.flush()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        # 收尾再吐一次，把上一轮失败进 _pending 的重播放出去（无视退避等待）
        with self._lock:
            self._next_retry_at = 0.0
        for _ in range(2):
            if self.pending_len() == 0:
                break
            self.flush()

    def pending_len(self) -> int:
        """还没吐出去、等着下轮重试的条数。"""
        with self._lock:
            return len(self._pending) + len(self._buf)

    # ---- 内部 ----

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.flush_s)
            self.flush()

    def flush(self) -> None:
        with self._lock:
            if self._inflight:
                return
            now = time.time()
            if self._buf and self._pending and now < self._next_retry_at:
                return
            if not self._buf and not self._pending:
                return
            if self._pending and not self._buf:
                items, self._buf = self._pending, []
                self._pending = []
            else:
                items, self._buf = self._buf, []
                if self._pending:
                    items = self._pending + items
                    self._pending = []
            self._last_flush = now
            self._inflight = True
        try:
            self._post_home(items)
        finally:
            with self._lock:
                self._inflight = False

    def _requeue(self, items: List[Dict[str, Any]]) -> None:
        """没吐出去的重放回缓冲（保序），下一轮重试。"""
        with self._lock:
            self._buf = items + self._buf

    def _post_home(self, items: List[Dict[str, Any]]) -> None:
        body = json.dumps({"session": self.session, "events": items}, ensure_ascii=False).encode()
        req = urllib.request.Request(
            f"{self.base}/funlive/home/events", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        # home 是本机服务，绝不能走 --proxy 或宿主代理（否则 502）
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read() or b"{}")
            self.accepted += int(data.get("accepted") or 0)
            self.dups += int(data.get("dups") or 0)
            self.rejected += len(data.get("rejected") or [])
            for r in (data.get("rejected") or [])[:3]:
                print(f"[{PLATFORM}] 家拒收 #{r.get('index')}: {r.get('reason')}", file=sys.stderr, flush=True)
            self._retry_round = 0
            self._next_retry_at = 0.0
            return
        except urllib.error.HTTPError as e:
            err = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001 - 网络抖动不该让采集器挂掉
            err = str(e)
        self.failed += len(items)
        self._retry_round += 1
        delay = min(0.5 * (2 ** min(self._retry_round - 1, 5)), 15.0)
        self._next_retry_at = time.time() + delay
        self._requeue(items)
        if self._retry_round <= self.max_retries:
            print(f"[{PLATFORM}] 上报失败 {err}，{len(items)} 条 {delay:.1f}s 后重试",
                  file=sys.stderr, flush=True)
        else:
            print(f"[{PLATFORM}] 上报持续失败 {err}，{len(items)} 条保留待下轮继续重试",
                  file=sys.stderr, flush=True)


class YouTubeCollector:
    """chat-downloader-fork 采集：断线退避重连 + 断点续传（以 id 去重为主，家兜底）。"""

    def __init__(self, video_id: str, poster: Poster, max_restarts: int = 20,
                 stale_after_ms: int = 120_000, proxy: str = "") -> None:
        self.video_id = video_id
        self.poster = poster
        self.proxy = (proxy or "").strip()
        self.max_restarts = max_restarts
        self.stale_after_ms = stale_after_ms
        self._stop = threading.Event()
        self._seen: Dict[str, float] = {}
        self._last_event_at = int(time.time() * 1000)
        self.emitted = 0
        self.duplicates = 0
        self.chat_ended = False

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        mod = self._import_downloader()
        if mod is None:
            while not self._stop.is_set():
                self._stop.wait(1.0)
            return
        restarts = 0
        while not self._stop.is_set():
            try:
                self._consume(mod)
                restarts = 0
                if self.chat_ended:
                    return
            except Exception as e:  # noqa: BLE001 - 网络/协议异常一律重连
                restarts += 1
                delay = min(1.0 * (2 ** min(restarts - 1, 16)), 60.0)
                print(f"[{PLATFORM}] 采集异常 #{restarts}: {e}；{delay:.0f}s 后重连", file=sys.stderr, flush=True)
                self.emit_system(f"source.offline: {e}")
                if restarts >= self.max_restarts:
                    print(f"[{PLATFORM}] 重连 {restarts} 次仍失败，停采", file=sys.stderr, flush=True)
                    return
                if self._stop.wait(delay):
                    return

    def _import_downloader(self) -> Any:
        bad_runtime = _runtime_error()
        if bad_runtime:
            print(f"[{PLATFORM}] 运行期不兼容：{bad_runtime}", file=sys.stderr, flush=True)
            return None
        try:
            import chat_downloader  # type: ignore
            return chat_downloader
        except ImportError as e:
            if e.name != "chat_downloader" and not (e.name or "").startswith("chat_downloader."):
                raise
            print(f"[{PLATFORM}] 缺 chat_downloader（{e.__class__.__name__}: {e}）；"
                  "请解压组件发布包 vendor/chat_downloader 后再启动；当前空跑。", file=sys.stderr, flush=True)
            return None
        except SyntaxError as e:
            print(f"[{PLATFORM}] 加载 chat_downloader 失败（SyntaxError: {e}，{e.filename}:{e.lineno}）；"
                  "多为 vendor/ 内传递依赖与当前 Python 版本不匹配（需 ≥ 3.12，推荐 3.12）；"
                  "请确认用发布包配套 Python 启动，当前空跑。", file=sys.stderr, flush=True)
            return None
        except Exception as e:  # noqa: BLE001
            print(f"[{PLATFORM}] 加载 chat_downloader 失败（{e.__class__.__name__}: {e}）；当前空跑。",
                  file=sys.stderr, flush=True)
            return None

    def _consume(self, mod: Any) -> None:
        print(f"[{PLATFORM}] 连接视频 {self.video_id}", file=sys.stderr, flush=True)
        downloader = mod.ChatDownloader(proxy=_runtime_proxy(self.proxy))
        try:
            # message_groups=["all"] 让所有类型进入 normalize 由白名单筛选；
            # 不设 inactivity_timeout：直播中短时静默是常态，只按 chat_ended / 流耗尽判结束。
            chat = downloader.get_chat(
                f"https://www.youtube.com/watch?v={self.video_id}",
                message_groups=["all"],
                message_receive_timeout=1.0,
            )
            try:
                while not self._stop.is_set():
                    try:
                        item = next(chat)
                    except StopIteration:
                        # 源自然结束 → 直播已结束，不重连
                        self._finish("直播已结束（流结束）")
                        return
                    except Exception:  # noqa: BLE001 - 读源异常交给 run() 退避重连
                        raise
                    self._handle(item)
                    if self.chat_ended:
                        return
            finally:
                close = getattr(chat, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            close = getattr(downloader, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass

    def _handle(self, item: Any) -> int:
        """处理一条源消息；chat_ended 是直播终态信号。"""
        if isinstance(item, dict) and item.get("message_type") == "chat_ended":
            self._finish("直播已结束（chat_ended）")
            return 0
        evt = normalize(item, self.video_id, self.poster.session)
        if evt is None:
            return 0
        if self._is_duplicate(evt["id"]):
            self.duplicates += 1
            return 0
        self.emitted += 1
        self._last_event_at = int(time.time() * 1000)
        self.poster.add(evt)
        print(f"[{PLATFORM}] {evt['kind']} {evt['user']['name']}: {evt['text'][:40]}",
              file=sys.stderr, flush=True)
        return 1

    def _finish(self, reason: str) -> None:
        self.chat_ended = True
        print(f"[{PLATFORM}] {reason}", file=sys.stderr, flush=True)
        self.emit_system("source.offline")
        self._stop.set()

    def _is_duplicate(self, eid: str, window_ms: int = 10 * 60 * 1000) -> bool:
        now = int(time.time() * 1000)
        if len(self._seen) > 2048:
            self._seen = {k: v for k, v in self._seen.items() if v >= now - window_ms}
        if eid in self._seen:
            return True
        self._seen[eid] = now
        return False

    def emit_system(self, text: str) -> None:
        ts = int(time.time() * 1000)
        evt = {
            "id": event_id("", "system", ts, "", text),
            "kind": "system",
            "platform": PLATFORM,
            "session": self.poster.session,
            "ts": ts,
            "user": {"uid": "", "name": "system", "masked": False, "guardLevel": 0, "isAdmin": False},
            "text": text,
        }
        self._last_event_at = ts
        self.poster.add(evt)


def apply_proxy(proxy: str) -> None:
    """兼容旧调用入口：清除宿主代理，--proxy 只用于采集出口，不污染 home 直连。"""
    _apply_proxy_exclude_home(_DEFAULT_HOME, proxy)


def main() -> int:
    ap = argparse.ArgumentParser(description="YouTube 直播采集器")
    ap.add_argument("--roomId", default="", help="videoId 或直播间链接")
    ap.add_argument("--home", default=_DEFAULT_HOME, help="家的地址（控制端口）")
    ap.add_argument("--session", default="", help="场次 id，缺省由家分配")
    ap.add_argument("--proxy", default="", help="代理地址，仅作用于 YouTube 采集，不代理本机 home")
    ap.add_argument("--batch", type=int, default=20, help="批量上报条数")
    ap.add_argument("--flush-ms", type=int, default=200, help="批量上报间隔")
    ap.add_argument("--stale-after-ms", type=int, default=120_000, help="多久没事件判卡死")
    ap.add_argument("--max-restarts", type=int, default=20)
    args = ap.parse_args()

    _apply_proxy_exclude_home(args.home, args.proxy)

    session = args.session or time.strftime("%Y%m%d-%H%M%S")
    video_id = parse_video_id(args.roomId)
    if not video_id:
        print(f"[{PLATFORM}] 缺少或无法解析视频 ID：--roomId {args.roomId!r}", file=sys.stderr, flush=True)
        return 2

    poster = Poster(args.home, session, batch=args.batch, flush_ms=args.flush_ms)
    poster.start()
    collector = YouTubeCollector(video_id, poster, max_restarts=args.max_restarts,
                                 stale_after_ms=args.stale_after_ms, proxy=args.proxy)

    def _on_term(*_a: Any) -> None:
        collector.stop()

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)

    print(f"[{PLATFORM}] 启动：video={video_id} home={poster.base} session={session}",
          file=sys.stderr, flush=True)
    try:
        collector.run()
    finally:
        poster.stop()
        print(f"[{PLATFORM}] 退出：转发 {collector.emitted} 条，去重 {collector.duplicates} 条，"
              f"家收 {poster.accepted} 条，未投出 {poster.pending_len()} 条，失败 {poster.failed} 次",
              file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
