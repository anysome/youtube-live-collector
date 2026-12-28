#!/usr/bin/env python3
"""离线契约自测：manifest + 零核心依赖 + 事件契约 + 发布包离线可跑。"""
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error
import urllib.request
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(ROOT, "collector.py"), encoding="utf-8") as f:
    SRC = f.read()
SPEC = importlib.util.spec_from_file_location("ytc", os.path.join(ROOT, "collector.py"))
M = importlib.util.module_from_spec(SPEC)
sys.modules["ytc"] = M
SPEC.loader.exec_module(M)


class ContractTest(unittest.TestCase):
    def test_manifest_id_and_cmd_template(self):
        with open(os.path.join(ROOT, "manifest.json"), encoding="utf-8") as f:
            m = json.load(f)
        self.assertEqual(m["id"], "youtube-live-collector")
        self.assertEqual(m["kind"], "collector")
        self.assertEqual(m["capabilities"], ["chat", "superchat", "membership", "system"])
        self.assertEqual(m["cmd"], [
            "{python}", "-u", "{collector}/collector.py",
            "--roomId={config.roomId}", "--home={homeUrl}", "--session={session}",
            "--proxy={config.proxy}",
        ])
        self.assertEqual([c["key"] for c in m["config"]], ["roomId", "proxy"])
        proxy_cfg = [c for c in m["config"] if c["key"] == "proxy"][0]
        self.assertEqual(proxy_cfg["type"], "string")

    def test_no_core_imports_and_default_home(self):
        for forbidden in ("import portcfg", "sys.path.insert(_BACKEND)", "cordis.patch.yml",
                          "_BACKEND", "session.start", "session.end", "pytchat"):
            self.assertNotIn(forbidden, SRC)
        self.assertEqual(M._DEFAULT_HOME, "http://127.0.0.1:7390")

    def test_normalize_and_id(self):
        item = {"message_type": "text_message", "message": "你好", "author_id": "UC1",
                "author_name": "小王", "timestamp": 1742000000123000, "message_id": "msg-1"}
        e = M.normalize(item, "dQw4w9WgXcQ", "s1")
        self.assertEqual(e["id"], "youtube:msg-1")
        self.assertEqual(e["kind"], "chat")
        self.assertEqual(e["platform"], "youtube")
        self.assertEqual(e["session"], "s1")
        self.assertNotIn("amount", e)
        self.assertIsNone(M.normalize({"message_type": "members_only_mode_message"}, "dQw4w9WgXcQ", "s1"))
        self.assertIsNone(M.normalize({"message_type": "chat_ended"}, "dQw4w9WgXcQ", "s1"))

    def test_currency_and_url(self):
        self.assertEqual(M.to_yuan(1000, "JPY"), 48.0)
        self.assertEqual(M.to_yuan(2.0, "USD"), 14.4)
        self.assertEqual(M.parse_video_id("https://www.youtube.com/live/dQw4w9WgXcQ?si=x"), "dQw4w9WgXcQ")
        self.assertEqual(M.parse_video_id("nope"), "")

    def test_poster_batch_retry_with_backoff(self):
        calls = [0]
        urls = []
        received = []

        class FakeResp:
            def read(self):
                return b'{"ok":true,"accepted":2,"dups":0}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        real_build_opener = urllib.request.build_opener

        class FakeOpener:
            def open(self, req, timeout=None):
                calls[0] += 1
                urls.append(req.full_url)
                if calls[0] == 1:
                    raise urllib.error.HTTPError(req.full_url, 503, "down", {}, None)
                received.append(json.loads(req.data))
                return FakeResp()

        with unittest.mock.patch.object(urllib.request, "build_opener", return_value=FakeOpener()):
            p = M.Poster("http://127.0.0.1:7390", "s1", batch=2, flush_ms=200)
            p._post_home([{"id": "a"}, {"id": "b"}])
            self.assertEqual(p.failed, 2)
            self.assertEqual(p.pending_len(), 2)
            self.assertGreater(p._next_retry_at, time.time())
            p._next_retry_at = 0
            p.flush()
            self.assertEqual(p.accepted, 2)
            self.assertEqual(p.pending_len(), 0)
            self.assertEqual(received, [{"session": "s1", "events": [{"id": "a"}, {"id": "b"}]}])
            self.assertEqual(urls, ["http://127.0.0.1:7390/funlive/home/events"] * 2)

    def test_vendor_discovery(self):
        """家仓 backend/collectors/<dir>/ 与解压包根目录两种布局都能找到 vendor。"""
        probe = (
            "import importlib.util, json, sys; "
            "spec = importlib.util.spec_from_file_location('ytc', sys.argv[1]); "
            "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
            "print(json.dumps(m._vendor_paths()))"
        )
        with tempfile.TemporaryDirectory() as tmp:
            pkg = os.path.join(tmp, "youtube-live-collector")
            os.makedirs(pkg)
            src = os.path.join(pkg, "collector.py")
            with open(src, "w", encoding="utf-8") as f:
                f.write(SRC)
            here_vendor = os.path.join(pkg, "vendor")
            os.makedirs(here_vendor)
            out = subprocess.check_output([sys.executable, "-c", probe, src], text=True)
            self.assertEqual(json.loads(out), [here_vendor])

            sub = os.path.join(tmp, "backend", "collectors", "youtube-live-collector")
            os.makedirs(sub)
            home_vendor = os.path.join(tmp, "backend", "vendor")
            os.makedirs(home_vendor)
            with open(os.path.join(sub, "collector.py"), "w", encoding="utf-8") as f:
                f.write(SRC)
            out = subprocess.check_output(
                [sys.executable, "-c", probe, os.path.join(sub, "collector.py")], text=True)
            self.assertEqual(json.loads(out), [home_vendor])

    def test_runtime_version_guard_and_syntax_hint(self):
        """低版本 Python 与 vendor 语法不兼容要给出可读提示，而不是裸 SyntaxError。"""
        self.assertIn("sys.version_info < (3, 12)", SRC)
        self.assertIn("except SyntaxError as e:", SRC)
        self.assertIn("Python 3.12+", SRC)
        p = M.Poster("http://127.0.0.1:7390", "s1")
        c = M.YouTubeCollector("dQw4w9WgXcQ", p)
        with unittest.mock.patch.object(M.sys, "version_info", (3, 11, 2)):
            self.assertIsNone(c._import_downloader())

    def test_proxy_only_for_youtube_home_always_direct(self):
        """--proxy 只给 chat-downloader，不污染 home 的直连请求。"""
        saved = dict(os.environ)
        try:
            for k in list(os.environ):
                if k.lower().endswith("_proxy") or k.lower() == "no_proxy":
                    os.environ.pop(k, None)
            os.environ["ALL_PROXY"] = "http://127.0.0.1::1]"
            os.environ["NO_PROXY"] = "[::1]"
            M._apply_proxy_exclude_home("http://127.0.0.1:7390", "http://127.0.0.1:2087")
            self.assertNotIn("ALL_PROXY", os.environ)
            self.assertNotIn("NO_PROXY", os.environ)
            self.assertEqual(M._runtime_proxy("http://127.0.0.1:2087"), "http://127.0.0.1:2087")
            self.assertEqual(M._runtime_proxy(""), "")

            seen = []
            holder = {}

            class FakeResp:
                def read(self):
                    return b'{"accepted":1}'

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            class FakeOpener:
                def open(self, req, timeout=None):
                    seen.append((req.full_url, holder["handler"].proxies))
                    return FakeResp()

            def fake_build_opener(handler):
                holder["handler"] = handler
                return FakeOpener()

            with unittest.mock.patch.object(urllib.request, "build_opener", side_effect=fake_build_opener):
                p = M.Poster("http://127.0.0.1:7390", "s1")
                p._post_home([{"id": "a"}])
            self.assertIsInstance(holder["handler"], urllib.request.ProxyHandler)
            self.assertEqual(seen, [("http://127.0.0.1:7390/funlive/home/events", {})])
            self.assertEqual(p.accepted, 1)
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_no_legacy_home_events_path(self):
        self.assertNotIn('"/home/events"', SRC)
        self.assertNotIn("'/home/events'", SRC)
        self.assertIn('f"{self.base}/funlive/home/events"', SRC)

    def test_chat_ended_is_terminal_and_emits_source_offline(self):
        class FakeChat:
            def __next__(self):
                raise StopIteration

            def close(self):
                pass

        class FakeDownloader:
            def __init__(self, proxy):
                self.proxy = proxy

            def get_chat(self, url, **kwargs):
                self.url = url
                self.kwargs = kwargs
                return FakeChat()

            def close(self):
                pass

        fake_mod = unittest.mock.Mock()
        fake_mod.ChatDownloader = FakeDownloader
        p = M.Poster("http://127.0.0.1:7390", "s1")
        c = M.YouTubeCollector("dQw4w9WgXcQ", p, proxy="http://127.0.0.1:2087")
        with unittest.mock.patch.object(M, "_runtime_error", return_value=""):
            c._consume(fake_mod)
        self.assertTrue(c.chat_ended)
        self.assertTrue(c._stop.is_set())
        self.assertEqual(len(p._buf), 1)
        self.assertEqual(p._buf[0]["kind"], "system")
        self.assertEqual(p._buf[0]["text"], "source.offline")

    def test_chat_downloader_runtime_error_reconnects_instead_of_exit(self):
        """普通采集异常走退避重连，不因单条消息直接结束进程。"""
        class FakeChat:
            def __next__(self):
                if not getattr(self, "done", False):
                    self.done = True
                    return {"message_type": "text_message", "message": "hi", "message_id": "m1",
                            "author_id": "U1", "author_name": "n", "timestamp": 1742000000123000}
                raise RuntimeError("transient network")

            def close(self):
                pass

        class FakeDownloader:
            def __init__(self, proxy):
                self.proxy = proxy

            def get_chat(self, url, **kwargs):
                return FakeChat()

            def close(self):
                pass

        fake_mod = unittest.mock.Mock()
        fake_mod.ChatDownloader = FakeDownloader
        p = M.Poster("http://127.0.0.1:7390", "s1")
        c = M.YouTubeCollector("dQw4w9WgXcQ", p, max_restarts=3)
        with unittest.mock.patch.object(M, "_runtime_error", return_value=""), \
             unittest.mock.patch.object(c, "emit_system") as mock_sys:
            with self.assertRaises(RuntimeError):
                c._consume(fake_mod)
        self.assertEqual(c.emitted, 1)
        self.assertFalse(c.chat_ended)
        self.assertFalse(c._stop.is_set())

    def test_release_package_offline(self):
        tgz = os.path.join(ROOT, "dist", "youtube-live-collector.tar.gz")
        if not os.path.isfile(tgz):
            self.skipTest("publish package not built; run scripts/pack-release.sh")
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["tar", "-xzf", tgz, "-C", tmp], check=True)
            pkg = os.path.join(tmp, "youtube-live-collector")
            for rel in ("manifest.json", "collector.py", "requirements.txt",
                        "vendor/chat_downloader/__init__.py"):
                self.assertTrue(os.path.isfile(os.path.join(pkg, rel)), rel)
            self.assertEqual(sorted(os.listdir(pkg)),
                             ["collector.py", "manifest.json", "requirements.txt", "vendor"])
            code = (
                "import sys, json; "
                "sys.path.insert(0, %r); "
                "sys.path.insert(0, %r); "
                "import chat_downloader, collector; "
                "assert collector._DEFAULT_HOME == 'http://127.0.0.1:7390'; "
                "assert json.load(open(%r))['id'] == 'youtube-live-collector'; "
                "print('OFFLINE_PKG_OK')"
            ) % (pkg, os.path.join(pkg, "vendor"), os.path.join(pkg, "manifest.json"))
            out = subprocess.check_output([sys.executable, "-c", code], cwd="/tmp", text=True)
            self.assertIn("OFFLINE_PKG_OK", out)
            res = subprocess.run([sys.executable, os.path.join(pkg, "collector.py")],
                                 cwd="/tmp", capture_output=True, text=True)
            self.assertEqual(res.returncode, 2)
            self.assertIn("缺少或无法解析视频 ID", res.stderr)



if __name__ == "__main__":
    unittest.main()
