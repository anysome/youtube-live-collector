#!/usr/bin/env python3
"""YouTube 采集器归一层的自测（不依赖 chat_downloader / 网络）。"""
import os
import importlib.util

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("ytc", os.path.join(ROOT, "collector.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def mk(**kw):
    return dict(kw)

# chat
it = mk(message_type="text_message", message="你好", author_id="UC1",
        author_name="小王", timestamp=1742000000123000, message_id="msg-1")
e = m.normalize(it, "vid", "s1")
assert e["kind"] == "chat" and e["user"]["uid"] == "UC1" and e["text"] == "你好" and e["id"] == "youtube:msg-1", e
assert "amount" not in e and e["ts"] == 1742000000123, e

# superchat (chat-downloader money dict)
it = mk(message_type="paid_message", message="打钱", author_id="UC2",
        author_name="土豪", timestamp=1742000000123000,
        money={"text": "¥1000", "amount": 1000, "currency": "JPY"}, message_id="sc-1")
e = m.normalize(it, "vid", "s1")
assert e["kind"] == "superchat" and e["amount"] == 48.0, e

# super sticker 无文本
it = mk(message_type="paid_sticker", message="", author_id="UC3",
        author_name="贴纸", timestamp=1742000000123000,
        money={"text": "$2", "amount": 2.0, "currency": "USD"}, message_id="ss-1")
e = m.normalize(it, "vid", "s1")
assert e["kind"] == "superchat" and e["text"] == "[Super Sticker]" and e["amount"] == 14.4, e

# membership
it = mk(message_type="membership_item", author_id="UC4",
        author_name="新会员", timestamp=1742000000123000,
        header_primary_text="加入了频道会员", message_id="mi-1")
e = m.normalize(it, "vid", "s1")
assert e["kind"] == "superchat" and e["text"] == "加入了频道会员", e

# 未知类型 / 终态标记 -> None
it = mk(message_type="unknown_event", message="x", author_id="u", author_name="n", timestamp=1742000000123000)
assert m.normalize(it, "vid", "s1") is None
assert m.normalize(mk(message_type="chat_ended"), "vid", "s1") is None

# 房间开关提示不会落到 system
assert m.normalize(mk(message_type="members_only_mode_message", message="仅会员可发言"), "vid", "s1") is None

# id 合成稳定
a = mk(message_type="text_message", message="hi", author_id="UC9",
       author_name="n", timestamp=1742000000123000)
e1 = m.normalize(a, "vid", "s1"); e2 = m.normalize(a, "vid", "s1")
assert e1["id"] == e2["id"] and e1["id"].startswith("youtube:")

# parse video id
assert m.parse_video_id("dQw4w9WgXcQ") == "dQw4w9WgXcQ"
assert m.parse_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
assert m.parse_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
assert m.parse_video_id("https://www.youtube.com/live/dQw4w9WgXcQ?si=x") == "dQw4w9WgXcQ"
assert m.parse_video_id("nope") == ""

# 降级链路已收掉
assert not hasattr(m, "legacy_shape") and not hasattr(m.Poster, "_post_legacy")
print("ALL OK")
