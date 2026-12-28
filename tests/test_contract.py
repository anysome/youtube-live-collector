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
import zipfile
import unittest.mock
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(ROOT, "collector.py"), encoding="utf-8") as f:
    SRC = f.read()
SPEC = importlib.util.spec_from_file_location("ytc", os.path.join(ROOT, "collector.py"))
M = importlib.util.module_from_spec(SPEC)
sys.modules["ytc"] = M
SPEC.loader.exec_module(M)


class Msg:
    def __init__(self, **kw):
        self.__dict__.update(kw)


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
                          "_BACKEND", "session.start", "session.end"):
            self.assertNotIn(forbidden, SRC)
        self.assertEqual(M._DEFAULT_HOME, "http://127.0.0.1:7390")

    def test_normalize_and_id(self):
        item = Msg(type="textMessage", messageType="textMessageEvent", message="你好",
                   author=Msg(channelId="UC1", name="小王"), timestamp=1742000000123, id="msg-1")
        e = M.normalize(item, "dQw4w9WgXcQ", "s1")
        self.assertEqual(e["id"], "youtube:msg-1")
        self.assertEqual(e["kind"], "chat")
        self.assertEqual(e["platform"], "youtube")
        self.assertEqual(e["session"], "s1")
        self.assertNotIn("amount", e)
        self.assertEqual(M.normalize(Msg(type="sponsorOnlyModeMessage", messageType="sponsorOnlyModeMessage"),
                                     "dQw4w9WgXcQ", "s1"), None)

    def test_currency_and_url(self):
        self.assertEqual(M.to_yuan(1000, "JPY"), 48.0)
        self.assertEqual(M.to_yuan(2.0, "USD"), 14.4)
        self.assertEqual(M.parse_video_id("https://www.youtube.com/live/dQw4w9WgXcQ?si=x"), "dQw4w9WgXcQ")
        self.assertEqual(M.parse_video_id("nope"), "")

    def test_poster_batch_retry(self):
        received = []

        class FakeResp:
            def __init__(self):
                self.status = 200

            def read(self):
                return b'{"ok":true,"accepted":2,"dups":0}'

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        real_urlopen = urllib.request.urlopen
        calls = [0]

        urls = []

        def fake_urlopen(req, timeout=None):
            calls[0] += 1
            urls.append(req.full_url)
            if calls[0] == 1:
                raise urllib.error.HTTPError(req.full_url, 503, "down", {}, None)
            received.append(json.loads(req.data))
            return FakeResp()

        urllib.request.urlopen = fake_urlopen
        try:
            p = M.Poster("http://127.0.0.1:7390", "s1", batch=2, flush_ms=200)
            p._post_home([{"id": "a"}, {"id": "b"}])
            self.assertEqual(p.failed, 2)
            self.assertEqual(len(p._pending), 2)
            p._requeue()
            p.flush()
            self.assertEqual(p.accepted, 2)
            self.assertEqual(received, [{"session": "s1", "events": [{"id": "a"}, {"id": "b"}]}])
            self.assertEqual(urls, ["http://127.0.0.1:7390/funlive/home/events"] * 2)
        finally:
            urllib.request.urlopen = real_urlopen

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
        self.assertIn("sys.version_info < (3, 10)", SRC)
        self.assertIn("except SyntaxError as e:", SRC)
        self.assertIn("Python 3.10+", SRC)
        p = M.Poster("http://127.0.0.1:7390", "s1")
        c = M.YouTubeCollector("dQw4w9WgXcQ", p)
        with unittest.mock.patch.object(M.sys, "version_info", (3, 9, 18)):
            self.assertIsNone(c._import_pytchat())

    def test_malformed_proxy_env_does_not_break_pytchat_import(self):
        """异常代理环境变量（如 ':1]'）不能让 pytchat 加载失败，也不能污染宿主环境。"""
        bad = "http://127.0.0.1::1]"
        self.assertTrue(M._bad_proxy_url(bad))
        for good in ("http://127.0.0.1:7890", "http://[::1]:7890", "http://proxy.local"):
            self.assertFalse(M._bad_proxy_url(good), good)
        saved = {k: os.environ.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY")}
        os.environ["HTTP_PROXY"] = bad
        os.environ["HTTPS_PROXY"] = bad
        try:
            with M._clean_proxy_env():
                self.assertIsNone(os.environ.get("HTTP_PROXY"))
                self.assertIsNone(os.environ.get("HTTPS_PROXY"))
            self.assertEqual(os.environ.get("HTTP_PROXY"), bad)
            self.assertEqual(os.environ.get("HTTPS_PROXY"), bad)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_proxy_config_sets_http_and_https_proxy(self):
        saved = dict(os.environ)
        try:
            for k in list(os.environ):
                if k.lower().endswith("_proxy"):
                    os.environ.pop(k, None)
            M.apply_proxy("http://127.0.0.1:7890")
            self.assertEqual(os.environ["HTTP_PROXY"], "http://127.0.0.1:7890")
            self.assertEqual(os.environ["HTTPS_PROXY"], "http://127.0.0.1:7890")
            os.environ.pop("HTTP_PROXY", None)
            os.environ.pop("HTTPS_PROXY", None)
            M.apply_proxy("")
            self.assertNotIn("HTTP_PROXY", os.environ)
            self.assertNotIn("HTTPS_PROXY", os.environ)
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_any_malformed_scheme_proxy_and_explicit_proxy_precedence(self):
        """任意 <scheme>_proxy 畸形值都不能破坏 pytchat import；显式 --proxy 独占出口。"""
        bad = "http://127.0.0.1::1]"
        saved = dict(os.environ)
        try:
            for k in list(os.environ):
                if k.lower().endswith("_proxy"):
                    os.environ.pop(k, None)
            os.environ["ALL_PROXY"] = bad
            os.environ["CUSTOM_PROXY"] = bad
            with M._clean_proxy_env():
                self.assertNotIn("ALL_PROXY", os.environ)
                self.assertNotIn("CUSTOM_PROXY", os.environ)
            self.assertEqual(os.environ["ALL_PROXY"], bad)

            M.apply_proxy("http://127.0.0.1:2087")
            self.assertEqual(os.environ["HTTP_PROXY"], "http://127.0.0.1:2087")
            self.assertEqual(os.environ["HTTPS_PROXY"], "http://127.0.0.1:2087")
            self.assertNotIn("ALL_PROXY", os.environ)
            self.assertNotIn("CUSTOM_PROXY", os.environ)
            with M._clean_proxy_env(only_bad="HTTP_PROXY" not in M._proxy_env_snapshot()):
                self.assertNotIn("HTTP_PROXY", os.environ)
                self.assertNotIn("HTTPS_PROXY", os.environ)
            self.assertEqual(os.environ["HTTP_PROXY"], "http://127.0.0.1:2087")
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def _httpx_utils(self):
        """从离线 wheels 加载 httpx 0.29 的内部代理工具（CI 基础镜像无 httpx）。"""
        wheel = os.path.join(ROOT, "wheels", "httpx-0.29.0-py3-none-any.whl")
        with zipfile.ZipFile(wheel) as z:
            names = [n for n in z.namelist()
                     if n.startswith("httpx/") and (n.endswith("/__init__.py") or n.endswith(".py"))]
            pkg_dir = os.path.join(self._httpx_dir, "httpx")
            os.makedirs(pkg_dir, exist_ok=True)
            for n in names:
                target = os.path.join(self._httpx_dir, n)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with z.open(n) as src, open(target, "wb") as dst:
                    dst.write(src.read())
        sys.path.insert(0, self._httpx_dir)
        try:
            from httpx._utils import get_environment_proxies, URLPattern
        finally:
            sys.path.remove(self._httpx_dir)
            sys.modules.pop("httpx", None)
            sys.modules.pop("httpx._utils", None)
        return get_environment_proxies, URLPattern

    def setUp(self):
        self._httpx_dir = tempfile.mkdtemp(prefix="ytc-httpx-")

    def tearDown(self):
        import shutil
        shutil.rmtree(self._httpx_dir, ignore_errors=True)

    def test_no_proxy_ipv6_entries_do_not_break_pytchat_import(self):
        """httpx 0.29 下 NO_PROXY 的 [::1] / IPv6 CIDR 会让 pytchat import 报 InvalidURL。"""
        get_environment_proxies, URLPattern = self._httpx_utils()

        for bad in ("[::1]", "::1/128", "fe80::/10", "[::ffff:127.0.0.1]"):
            self.assertTrue(M._bad_no_proxy(bad), bad)
        for good in ("::1", "127.0.0.1", "192.168.0.0/16", "localhost"):
            self.assertFalse(M._bad_no_proxy(good), good)
        saved = dict(os.environ)
        try:
            for k in list(os.environ):
                if k.lower().endswith("_proxy") or k.lower() == "no_proxy":
                    os.environ.pop(k, None)
            os.environ["HTTP_PROXY"] = "http://127.0.0.1:2087"
            os.environ["HTTPS_PROXY"] = "http://127.0.0.1:2087"
            for bad, good in (
                ("[::1]", ""),
                ("::1/128", ""),
                ("fe80::/10", ""),
                ("localhost,[::1],127.0.0.1", "localhost,127.0.0.1"),
                ("::1,192.168.0.0/16", "::1,192.168.0.0/16"),
            ):
                os.environ["NO_PROXY"] = bad
                with M._clean_proxy_env():
                    self.assertEqual(os.environ.get("NO_PROXY", ""), good, bad)
                    for pattern in get_environment_proxies():
                        URLPattern(pattern)
                self.assertEqual(os.environ["NO_PROXY"], bad)
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_pytchat_import_uses_explicit_proxy_even_without_host_proxy(self):
        """--proxy 要在 import 窗口内先生效，否则 pytchat 默认 httpx.Client 读不到代理。"""
        saved = dict(os.environ)
        try:
            for k in list(os.environ):
                if k.lower().endswith("_proxy") or k.lower() == "no_proxy":
                    os.environ.pop(k, None)
            with M._import_pytchat_env("http://127.0.0.1:2087"):
                self.assertEqual(os.environ["HTTP_PROXY"], "http://127.0.0.1:2087")
                self.assertEqual(os.environ["HTTPS_PROXY"], "http://127.0.0.1:2087")
                from urllib.request import getproxies
                self.assertEqual(getproxies()["http"], "http://127.0.0.1:2087")
            self.assertNotIn("HTTP_PROXY", os.environ)
            self.assertNotIn("HTTPS_PROXY", os.environ)

            os.environ["ALL_PROXY"] = "http://127.0.0.1::1]"
            with M._import_pytchat_env("http://127.0.0.1:2087"):
                self.assertNotIn("ALL_PROXY", os.environ)
                self.assertEqual(os.environ["HTTPS_PROXY"], "http://127.0.0.1:2087")
            self.assertEqual(os.environ["ALL_PROXY"], "http://127.0.0.1::1]")
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_pytchat_import_failure_reports_suspect_proxy_vars(self):
        """加载失败日志应点出可疑代理变量，便于区分进程环境与启动器注入环境。"""
        saved = dict(os.environ)
        try:
            for k in list(os.environ):
                if k.lower().endswith("_proxy") or k.lower() == "no_proxy":
                    os.environ.pop(k, None)
            os.environ["HTTP_PROXY"] = "http://127.0.0.1::1]"
            os.environ["NO_PROXY"] = "localhost,[::1]"
            self.assertIn("HTTP_PROXY", M._proxy_env_issue())
            self.assertIn("NO_PROXY", M._proxy_env_issue())
            p = M.Poster("http://127.0.0.1:7390", "s1")
            c = M.YouTubeCollector("dQw4w9WgXcQ", p)
            with unittest.mock.patch.object(M, "sys") as fake_sys:
                fake_sys.version_info = (3, 12, 0)
                fake_sys.stderr = io.StringIO()
                with unittest.mock.patch.dict(M.os.environ, {"HTTP_PROXY": "http://127.0.0.1::1]"}):
                    def boom():
                        raise RuntimeError("InvalidURL: Invalid port: ':1]'")
                    fake_import = unittest.mock.Mock(side_effect=boom)
                    with unittest.mock.patch("builtins.__import__", fake_import):
                        self.assertIsNone(c._import_pytchat())
                err = fake_sys.stderr.getvalue()
            self.assertIn("可疑代理环境变量：HTTP_PROXY, NO_PROXY", err)
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_macos_system_proxy_fallback_is_guarded(self):
        """macOS 无 env 代理时回落到畸形系统代理，也不该让 pytchat import 报 InvalidURL。"""
        get_environment_proxies, URLPattern = self._httpx_utils()
        saved = dict(os.environ)
        try:
            for k in list(os.environ):
                if k.lower().endswith("_proxy") or k.lower() == "no_proxy":
                    os.environ.pop(k, None)
            scutil_out = "HTTPEnable : 1\nHTTPProxy : 127.0.0.1::1]\nHTTPPort : 8080\n"
            with unittest.mock.patch.object(M.sys, "platform", "darwin"), \
                 unittest.mock.patch.object(M.subprocess, "run",
                                            return_value=unittest.mock.Mock(returncode=0, stdout=scutil_out)):
                self.assertTrue(M._system_proxy_bad())
                with M._import_pytchat_env(""):
                    self.assertEqual(os.environ["NO_PROXY"], "*")
                    self.assertEqual(get_environment_proxies(), {})
                    for pattern in get_environment_proxies():
                        URLPattern(pattern)
                self.assertNotIn("NO_PROXY", os.environ)
                M.apply_proxy("")
                self.assertEqual(os.environ["NO_PROXY"], "*")
                self.assertIn("scutil --proxy", M._proxy_env_issue())
                M.apply_proxy("http://127.0.0.1:2087")
                self.assertEqual(os.environ["HTTP_PROXY"], "http://127.0.0.1:2087")
                self.assertNotIn("NO_PROXY", os.environ)
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_no_legacy_home_events_path(self):
        self.assertNotIn('"/home/events"', SRC)
        self.assertNotIn("'/home/events'", SRC)
        self.assertIn('f"{self.base}/funlive/home/events"', SRC)

    def test_live_end_emits_source_offline(self):
        class EmptyItems:
            def sync_items(self):
                return []

        class DeadChat:
            is_alive = True
            empty_rounds = 0

            def get(self):
                self.empty_rounds += 1
                return EmptyItems()

        class FakePytchat:
            @staticmethod
            def create(video_id, interruptable):
                return DeadChat()

        p = M.Poster("http://127.0.0.1:7390", "s1")
        c = M.YouTubeCollector("dQw4w9WgXcQ", p)
        c._consume(FakePytchat)
        self.assertTrue(c._stop.is_set())
        self.assertEqual(len(p._buf), 1)
        self.assertEqual(p._buf[0]["kind"], "system")
        self.assertEqual(p._buf[0]["text"], "source.offline")

    def test_release_package_offline(self):
        tgz = os.path.join(ROOT, "dist", "youtube-live-collector.tar.gz")
        if not os.path.isfile(tgz):
            self.skipTest("publish package not built; run scripts/pack-release.sh")
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["tar", "-xzf", tgz, "-C", tmp], check=True)
            pkg = os.path.join(tmp, "youtube-live-collector")
            for rel in ("manifest.json", "collector.py", "requirements.txt",
                        "vendor/pytchat/__init__.py"):
                self.assertTrue(os.path.isfile(os.path.join(pkg, rel)), rel)
            self.assertEqual(sorted(os.listdir(pkg)),
                             ["collector.py", "manifest.json", "requirements.txt", "vendor"])
            code = (
                "import sys, json; "
                "sys.path.insert(0, %r); "
                "sys.path.insert(0, %r); "
                "import pytchat, collector; "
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
