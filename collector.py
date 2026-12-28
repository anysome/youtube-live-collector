#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YouTube 直播采集器（独立进程，不 import 家 / 舞台的代码）
=========================================================

它只做三件事（架构 §4）：
  1. 用 pytchat 免 Key 拉四类直播事件（普通弹幕 / Super Chat / Super Sticker / 新会员）；
  2. 把平台字段**翻译**成规范事件（`gift.valueYuan` 这种，平台字段不出采集器）；
  3. 批量 POST 到家（默认 `http://127.0.0.1:7390/funlive/home/events`）。
不做聚合、不推理、不碰音频、不知道舞台存在。

契约见 docs/HOME-API.md。只走 `POST /funlive/home/events` 一条写入路径，不降级旧接口。

用法：
  python3 collector.py --roomId dQw4w9WgXcQ --home http://127.0.0.1:7390

依赖：pytchat 已随组件发布包分发（vendor/），要求 Python ≥ 3.10（anyio 4.16 用了 3.10 的 match 语法）；
缺失或运行期不满足时打日志空跑，不崩、不影响其它采集器
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

PLATFORM = "youtube"

# 唯一握手点是 --home（家注入 {homeUrl}）；不读家的配置文件。
_DEFAULT_HOME = "http://127.0.0.1:7390"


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


# macOS 上 httpx 0.29 的 get_environment_proxies() 走 urllib.request.getproxies()：
# 环境变量里没有任何 *_proxy 时，会回落到 scutil --proxy 读取系统代理配置。
# 若系统代理里有畸形 IPv6 端口（如 http://127.0.0.1::1]），
# 构造 httpx.Client(http2=True) 时仍会抛 InvalidURL: Invalid port: ':1]'，
# 于是 import pytchat 直接失败。手动 shell 与 procman 子进程的环境变量可以完全一致，
# 差别只在启动器是否让子进程继承系统代理上下文。
# 同时 NO_PROXY 中带方括号或 CIDR 的 IPv6（如 [::1]、::1/128、fe80::/10）
# 会被拼成 all://*[::1] / all://[::1/128]，同样触发 InvalidURL；
# 任意畸形 <scheme>_proxy 环境变量亦然。
def _bad_proxy_url(value: str) -> bool:
    """粗判代理 URL 端口段是否为残缺 IPv6 括号 / 非数字端口。"""
    if "://" not in value:
        return False
    authority = value.split("://", 1)[1].split("/", 1)[0].rsplit("@", 1)[-1]
    if "[" in authority or "]" in authority:
        host, sep, port = authority.partition("]")
        if not sep or not host.startswith("["):
            return True
        return not (port == "" or port.startswith(":") and port[1:].isdigit())
    host, sep, port = authority.rpartition(":")
    if not sep:
        return False
    return port != "" and not port.isdigit()


def _bad_no_proxy(entry: str) -> bool:
    """NO_PROXY 中 httpx 0.29 无法构造 URLPattern 的 IPv6 条目。"""
    host = entry.strip().split("/", 1)[0]
    if "[" in host or "]" in host:
        return True
    try:
        ipaddress.IPv6Address(host)
    except ValueError:
        return False
    # httpx 对 IPv6 CIDR 只 ipaddress.IPv6Address(host.split('/')[0])，带 / 时必失败
    return "/" in entry.strip()


def _proxy_env_snapshot() -> Dict[str, str]:
    """所有 <scheme>_proxy / no_proxy 环境变量（httpx 经 urllib.getproxies 实际读取的集合）。"""
    return {k: v for k, v in os.environ.items()
            if v and (k.lower().endswith("_proxy") or k.lower() == "no_proxy")}


def _macos_system_proxy() -> str:
    """macOS 系统代理（scutil --proxy），urllib.getproxies 在无环境变量时回落读它。"""
    if sys.platform != "darwin":
        return ""
    try:
        out = subprocess.run(["scutil", "--proxy"], capture_output=True, text=True, timeout=3)
    except Exception:  # noqa: BLE001 - scutil 缺失/超时都不该影响启动
        return ""
    if out.returncode != 0:
        return ""
    cfg = {}
    for line in out.stdout.splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            cfg[k.strip()] = v.strip()
    for key in ("HTTPProxy", "HTTPSProxy"):
        val = cfg.get(key) or ""
        if val:
            return val if "://" in val else f"http://{val}"
    return ""


def _system_proxy_bad() -> bool:
    return _bad_proxy_url(_macos_system_proxy())


def _clean_no_proxy(value: str) -> str:
    """剔除 NO_PROXY 中会令 httpx 0.29 URLPattern 抛 InvalidURL 的 IPv6 条目。"""
    kept = [e.strip() for e in value.split(",")
            if e.strip() and not _bad_no_proxy(e)]
    if not kept:
        return ""
    return ",".join(kept)


NO_PROXY_KEYS = ("NO_PROXY", "no_proxy")


def _proxy_env_issue() -> str:
    """给出本次加载失败的可疑代理变量，便于定位是哪项环境值触发 InvalidURL。"""
    snapshot = _proxy_env_snapshot()
    bad = sorted(k for k, v in snapshot.items()
                 if k.lower() != "no_proxy" and _bad_proxy_url(v))
    bad_no_proxy = sorted(k for k, v in snapshot.items()
                          if k.lower() == "no_proxy" and _clean_no_proxy(v) != v)
    ignored = bad + bad_no_proxy
    if _system_proxy_bad():
        ignored.append("macOS 系统代理(scutil --proxy)")
    return ("；可疑代理环境变量：" + ", ".join(ignored)) if ignored else ""


@contextlib.contextmanager
def _import_pytchat_env(proxy: str):
    """加载 pytchat 前按当前启动参数调整代理环境，并在退出时恢复宿主环境。"""
    explicit = bool((proxy or "").strip())
    before = dict(os.environ)
    # 没有显式 --proxy 时即便宿主 env 干净，macOS 仍可能回落到畸形系统代理；
    # 设 NO_PROXY=* 让 urllib.getproxies() 不再回落读系统代理，导入后恢复。
    use_guard = not explicit and not _proxy_env_snapshot() and _system_proxy_bad()
    with _clean_proxy_env(only_bad=not explicit):
        if explicit:
            # pytchat==0.5.5 的 PytchatCore.__init__ 默认参数
            # client=httpx.Client(http2=True) 在 import 阶段就构造，
            # 早于 apply_proxy()/pytchat.create() 生效，必须在 import 窗口内设好代理。
            os.environ["HTTP_PROXY"] = proxy.strip()
            os.environ["HTTPS_PROXY"] = proxy.strip()
        elif use_guard:
            apply_proxy("")
        try:
            yield
        finally:
            if use_guard:
                for k in ("NO_PROXY", "no_proxy"):
                    os.environ.pop(k, None)
    if explicit:
        os.environ.clear()
        os.environ.update(before)


@contextlib.contextmanager
def _clean_proxy_env(only_bad: bool = True):
    """屏蔽畸形代理变量；only_bad=False 时连合法宿主代理一起清掉，供 --proxy 独占生效。

    NO_PROXY 的 IPv6 条目单独清洗，仅在确实剔除了条目时打日志。
    """
    proxy_snapshot = _proxy_env_snapshot()
    saved = {k: v for k, v in proxy_snapshot.items() if k.lower() != "no_proxy"}
    bad = [k for k, v in saved.items() if _bad_proxy_url(v)]
    drop = bad if only_bad else list(saved)
    saved_no_proxy = {k: proxy_snapshot[k] for k in NO_PROXY_KEYS if k in proxy_snapshot}
    cleaned_no_proxy = {k: _clean_no_proxy(v) for k, v in saved_no_proxy.items()}
    bad_no_proxy = [k for k, v in cleaned_no_proxy.items() if v != saved_no_proxy[k]]
    changed = bool(drop or bad_no_proxy)
    if not changed:
        yield
        return
    for k in drop:
        os.environ.pop(k, None)
    for k, v in cleaned_no_proxy.items():
        if v != saved_no_proxy[k]:
            if v:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)
    try:
        yield
    finally:
        for k, v in saved.items():
            os.environ[k] = v
        for k, v in saved_no_proxy.items():
            os.environ[k] = v
    ignored = sorted(bad + bad_no_proxy)
    if ignored:
        print(f"[{PLATFORM}] 忽略异常代理环境变量（{', '.join(ignored)}）",
              file=sys.stderr, flush=True)


def _runtime_error() -> str:
    """发布包离线依赖（anyio 4.16 等）需要 Python ≥ 3.10；低版本先于 import 拦住。"""
    if sys.version_info < (3, 10):
        return (f"Python {sys.version_info[0]}.{sys.version_info[1]} < 3.10；"
                "离线依赖 anyio 4.16 使用 3.10 的 match 语法，请改用 Python 3.10+（推荐 3.12）")
    return ""


# pytchat 消息类型 → 规范事件 kind（docs/HOME-API.md 的枚举）
KIND_MAP = {
    "textMessageEvent": "chat",
    "superChatEvent": "superchat",
    "superStickerEvent": "superchat",
    "newSponsorEvent": "membership",
}
# 注意：sponsorOnlyModeMessage（仅会员可发言）是房间开关提示，不是会话信号，
# 不入 KIND_MAP —— 落在「未知类型」里直接丢弃，别借 system 通道往上顶。

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
URL_RES = (
    re.compile(r"(?:youtube\.com|youtu\.be)/(?:live|watch|embed|shorts)?[/=]?([A-Za-z0-9_-]{11})"),
    re.compile(r"[?&]v=([A-Za-z0-9_-]{11})"),
)

# 金额：pytchat 的 amountValue 对某些币种是「显示单位」，currency 里能看出是哪种。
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
    """兼容秒/毫秒/字符串/None；None 用当前时间。"""
    now = int(time.time() * 1000)
    if v is None or isinstance(v, bool):
        return now
    if isinstance(v, (int, float)):
        n = int(v)
        return n * 1000 if n < 1_000_000_000_000 else n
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


def normalize(item: Any, video_id: str, session: str) -> Optional[Dict[str, Any]]:
    """pytchat 的一条消息 → 一条规范事件。解析不出来返回 None（不抛错）。"""
    native_type = to_text(getattr(item, "type", ""))
    message_type = to_text(getattr(item, "messageType", ""))
    # pytchat 的 type 是 "textMessage"/"superChat"，messageType 带 "...Event"
    if native_type and not native_type.endswith("Event"):
        native_type = f"{native_type}Event"
    kind = KIND_MAP.get(message_type) or KIND_MAP.get(native_type)
    if kind is None:
        return None

    author = getattr(item, "author", None)
    snippet = getattr(item, "snippet", None)
    uid = to_text(getattr(author, "channelId", "") if author is not None else "")
    name = to_text(getattr(author, "name", "") if author is not None else "")
    text = to_text(getattr(item, "message", ""))
    ts = to_millis(getattr(item, "timestamp", None))

    amount = 0.0
    currency = to_text(getattr(item, "currency", ""))
    if kind == "superchat":
        amount_value = getattr(item, "amountValue", None)
        if amount_value is None and snippet is not None:
            amount_value = getattr(snippet, "displayMessage", None)
        if currency == "" and snippet is not None:
            currency = to_text(getattr(snippet, "currency", ""))
        amount = to_yuan(to_number(amount_value), currency)
        if not text:
            text = "[Super Sticker]" if message_type == "superStickerEvent" else "[Super Chat]"

    if kind == "membership" and not text:
        text = "[New Sponsor]"

    evt: Dict[str, Any] = {
        "id": event_id(to_text(getattr(item, "id", "")), kind, ts, uid, text),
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
        # 只给 superchat / membership 带 amount，符合「字段只加不删」的最小面
    }
    if kind == "superchat" or kind == "membership":
        evt["amount"] = amount
    if kind == "membership":
        evt["gift"] = {"name": "会员", "count": 1, "valueYuan": amount}
    return evt


class Poster:
    """批量上报：攒一批一次性 POST 到 /funlive/home/events，失败的放回缓冲下轮重试。"""

    def __init__(self, home: str, session: str, batch: int = 20, flush_ms: int = 200,
                 timeout: float = 5.0) -> None:
        self.base = home.rstrip("/")
        self.session = session
        self.batch = max(1, batch)
        self.flush_s = max(0.02, flush_ms / 1000.0)
        self.timeout = timeout
        self._buf: List[Dict[str, Any]] = []
        self._pending: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._last_flush = time.time()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.accepted = 0
        self.dups = 0
        self.rejected = 0
        self.failed = 0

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
        self.flush()
        self.flush()   # 收尾再吐一次，把上一轮失败进 _pending 的重播放出去

    def pending_len(self) -> int:
        """还没吐出去、等着下轮重试的条数（等于 _buf 里待重发的量）。"""
        with self._lock:
            return len(self._pending) + len(self._buf)

    # ---- 内部 ----

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self.flush_s)
            self.flush()

    def flush(self) -> None:
        with self._lock:
            if not self._buf:
                return
            items, self._buf = self._buf, []
            self._last_flush = time.time()
        self._post_home(items)
        self._requeue()

    def _requeue(self) -> None:
        """没吐出去的重放回缓冲（保序），下一轮重试。"""
        with self._lock:
            if not self._pending:
                return
            self._buf = self._pending + self._buf
            self._pending = []

    def _post_home(self, items: List[Dict[str, Any]]) -> None:
        body = json.dumps({"session": self.session, "events": items}, ensure_ascii=False).encode()
        req = urllib.request.Request(
            f"{self.base}/funlive/home/events", data=body, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read() or b"{}")
            self.accepted += int(data.get("accepted") or 0)
            self.dups += int(data.get("dups") or 0)
            self.rejected += len(data.get("rejected") or [])
            for r in (data.get("rejected") or [])[:3]:
                print(f"[{PLATFORM}] 家拒收 #{r.get('index')}: {r.get('reason')}", file=sys.stderr, flush=True)
            return
        except urllib.error.HTTPError as e:
            self.failed += len(items)
            self._pending = items
            print(f"[{PLATFORM}] 上报失败 HTTP {e.code}，{len(items)} 条下轮重试", file=sys.stderr, flush=True)
        except Exception as e:  # noqa: BLE001 - 网络抖动不该让采集器挂掉
            self.failed += len(items)
            self._pending = items
            print(f"[{PLATFORM}] 上报失败 {e}，{len(items)} 条下轮重试", file=sys.stderr, flush=True)


class YouTubeCollector:
    """pytchat 采集：断线退避重连 + 断点续传（以 id 去重为主，家兜底）。"""

    def __init__(self, video_id: str, poster: Poster, max_restarts: int = 20,
                 stale_after_ms: int = 120_000, proxy: str = "") -> None:
        self.video_id = video_id
        self.poster = poster
        self.proxy = proxy
        self.max_restarts = max_restarts
        self.stale_after_ms = stale_after_ms
        self._stop = threading.Event()
        self._seen: Dict[str, float] = {}
        self._last_event_at = int(time.time() * 1000)
        self._chat: Any = None
        self.emitted = 0
        self.duplicates = 0

    def stop(self) -> None:
        self._stop.set()
        self.close()

    def close(self) -> None:
        chat, self._chat = self._chat, None
        if chat is None:
            return
        for name in ("terminate", "close"):
            fn = getattr(chat, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
                break

    def run(self) -> None:
        pytchat = self._import_pytchat()
        if pytchat is None:
            while not self._stop.is_set():
                self._stop.wait(1.0)
            return
        restarts = 0
        while not self._stop.is_set():
            try:
                self._consume(pytchat)
                restarts = 0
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

    def _import_pytchat(self) -> Any:
        bad_runtime = _runtime_error()
        if bad_runtime:
            print(f"[{PLATFORM}] 运行期不兼容：{bad_runtime}；当前空跑。",
                  file=sys.stderr, flush=True)
            return None
        try:
            with _import_pytchat_env(self.proxy):
                import pytchat  # type: ignore
            return pytchat
        except ImportError as e:
            if e.name != "pytchat":
                raise
            print(f"[{PLATFORM}] 缺 pytchat（{e.__class__.__name__}: {e}）；"
                  f"请解压组件发布包 vendor/pytchat 后再启动；当前空跑。", file=sys.stderr, flush=True)
            return None
        except SyntaxError as e:
            print(f"[{PLATFORM}] 加载 pytchat 失败（SyntaxError: {e}，{e.filename}:{e.lineno}）；"
                  "多为 vendor/ 内传递依赖与当前 Python 版本不匹配（需 ≥ 3.10，推荐 3.12）；"
                  "请确认用发布包配套 Python 启动，当前空跑。", file=sys.stderr, flush=True)
            return None
        except Exception as e:  # noqa: BLE001
            print(f"[{PLATFORM}] 加载 pytchat 失败（{e.__class__.__name__}: {e}）"
                  f"{_proxy_env_issue()}；当前空跑。",
                  file=sys.stderr, flush=True)
            return None

    @staticmethod
    def _alive(chat: Any) -> bool:
        """pytchat 的 is_alive 是属性（旧版可能是方法），两种都兼容。"""
        value = getattr(chat, "is_alive", True)
        return bool(value() if callable(value) else value)

    def _consume(self, pytchat: Any) -> None:
        print(f"[{PLATFORM}] 连接视频 {self.video_id}", file=sys.stderr, flush=True)
        chat = pytchat.create(video_id=self.video_id, interruptable=False)
        self._chat = chat
        try:
            empty_rounds = 0
            while not self._stop.is_set() and self._alive(chat):
                n = self._drain(chat)
                empty_rounds = 0 if n > 0 else empty_rounds + 1
                if empty_rounds >= 2:
                    print(f"[{PLATFORM}] 直播已结束（无新消息）", file=sys.stderr, flush=True)
                    self.emit_system("source.offline")
                    # 终态：判直播结束就不再重连。只 return 的话 run() 的 while 会立刻
                    # 重新拉同一个房间，2 秒后再判一次结束 → 无限刷 source.offline。
                    self._stop.set()
                    return
                if self._stop.wait(1.0):
                    return
                if int(time.time() * 1000) - self._last_event_at > self.stale_after_ms:
                    raise TimeoutError("长时间无事件，强制重连")
        finally:
            self.close()

    def _drain(self, chat: Any) -> int:
        try:
            items = chat.get()
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"pytchat.get failed: {e}") from e
        if not items:
            return 0
        try:
            batch: List[Any] = list(items.sync_items())
        except AttributeError:
            batch = items if isinstance(items, list) else list(items)
        count = 0
        for item in batch:
            if self._stop.is_set():
                break
            evt = normalize(item, self.video_id, self.poster.session)
            if evt is None:
                continue
            if self._is_duplicate(evt["id"]):
                self.duplicates += 1
                continue
            count += 1
            self.emitted += 1
            self._last_event_at = int(time.time() * 1000)
            self.poster.add(evt)
            print(f"[{PLATFORM}] {evt['kind']} {evt['user']['name']}: {evt['text'][:40]}",
                  file=sys.stderr, flush=True)
        return count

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
    """manifest 的 proxy 有值时清除宿主代理并设置 HTTP_PROXY / HTTPS_PROXY。

    宿主可能还有 ALL_PROXY / 其它 <scheme>_proxy 或 macOS 系统代理残留；
    httpx 会用 getproxies() 把它们全部载入代理映射，畸形值会让 import pytchat 报 InvalidURL，
    合法值也可能抢占目标请求。显式配置 --proxy 时以它独占代理出口。
    未配置 proxy 且 macOS 系统代理畸形时，用 NO_PROXY=* 阻止回落读系统代理。
    """
    value = (proxy or "").strip()
    if not value:
        if not _proxy_env_snapshot() and _system_proxy_bad():
            os.environ["NO_PROXY"] = "*"
        return
    for k in _proxy_env_snapshot():
        os.environ.pop(k, None)
    os.environ["HTTP_PROXY"] = value
    os.environ["HTTPS_PROXY"] = value
    os.environ.pop("NO_PROXY", None)
    os.environ.pop("no_proxy", None)


def main() -> int:
    ap = argparse.ArgumentParser(description="YouTube 直播采集器")
    ap.add_argument("--roomId", default="", help="videoId 或直播间链接")
    ap.add_argument("--home", default=_DEFAULT_HOME, help="家的地址（控制端口）")
    ap.add_argument("--session", default="", help="场次 id，缺省由家分配")
    ap.add_argument("--proxy", default="", help="代理地址，配置后设 HTTP_PROXY / HTTPS_PROXY")
    ap.add_argument("--batch", type=int, default=20, help="批量上报条数")
    ap.add_argument("--flush-ms", type=int, default=200, help="批量上报间隔")
    ap.add_argument("--stale-after-ms", type=int, default=120_000, help="多久没事件判卡死")
    ap.add_argument("--max-restarts", type=int, default=20)
    args = ap.parse_args()

    apply_proxy(args.proxy)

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
