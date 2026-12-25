#!/usr/bin/env python3
"""YouTube 采集器归一层的自测（不依赖 pytchat / 网络）。"""
import os
import importlib.util

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("ytc", os.path.join(ROOT, "collector.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

class A: pass
class S: pass

def mk(**kw):
    it = A()
    for k,v in kw.items(): setattr(it,k,v)
    return it

# chat
it = mk(type="textMessage", messageType="textMessageEvent", message="你好",
        author=mk(channelId="UC1", name="小王"), timestamp=1742000000123, id="msg-1")
e = m.normalize(it, "vid", "s1")
assert e["kind"]=="chat" and e["user"]["uid"]=="UC1" and e["text"]=="你好" and e["id"]=="youtube:msg-1", e
assert "amount" not in e

# superchat
it = mk(type="superChat", messageType="superChatEvent", message="打钱",
        author=mk(channelId="UC2", name="土豪"), timestamp=1742000000123,
        amountValue=1000, currency="JPY", id="sc-1")
e = m.normalize(it, "vid", "s1")
assert e["kind"]=="superchat" and e["amount"]==48.0, e

# super sticker 无文本
it = mk(type="superSticker", messageType="superStickerEvent", message="",
        author=mk(channelId="UC3", name="贴纸"), timestamp=1742000000123,
        amountValue=2.0, currency="USD", id="ss-1")
e = m.normalize(it, "vid", "s1")
assert e["kind"]=="superchat" and e["text"]=="[Super Sticker]" and e["amount"]==14.4, e

# membership
it = mk(type="newSponsor", messageType="newSponsorEvent", message="",
        author=mk(channelId="UC4", name="新会员"), timestamp=1742000000123, id="ns-1")
e = m.normalize(it, "vid", "s1")
assert e["kind"]=="membership" and e["text"]=="[New Sponsor]", e

# 未知类型 -> None
it = mk(type="unknown", messageType="unknownEvent", message="x", author=mk(channelId="u", name="n"), timestamp=1742000000123)
assert m.normalize(it, "vid", "s1") is None

# id 合成稳定
a = mk(type="textMessage", messageType="textMessageEvent", message="hi",
       author=mk(channelId="UC9", name="n"), timestamp=1742000000123)
e1 = m.normalize(a, "vid", "s1"); e2 = m.normalize(a, "vid", "s1")
assert e1["id"]==e2["id"] and e1["id"].startswith("youtube:")

# parse video id
assert m.parse_video_id("dQw4w9WgXcQ")=="dQw4w9WgXcQ"
assert m.parse_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ")=="dQw4w9WgXcQ"
assert m.parse_video_id("https://youtu.be/dQw4w9WgXcQ")=="dQw4w9WgXcQ"
assert m.parse_video_id("https://www.youtube.com/live/dQw4w9WgXcQ?si=x")=="dQw4w9WgXcQ"
assert m.parse_video_id("nope")==""

# 降级链路已收掉：不再有 legacy_shape / legacy 模式
assert not hasattr(m, "legacy_shape") and not hasattr(m.Poster, "_post_legacy")

# sponsorOnlyModeMessage 是房间开关提示，不是会话信号 -> 丢弃，不能落到 system
it = mk(type="sponsorOnlyModeMessage", messageType="sponsorOnlyModeMessage", message="仅会员可发言",
        author=mk(channelId="UC5", name="房管"), timestamp=1742000000123, id="som-1")
assert m.normalize(it, "vid", "s1") is None, m.normalize(it, "vid", "s1")
print("ALL OK")
