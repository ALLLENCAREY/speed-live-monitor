#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""开播监控 -> 微信推送（跑在飞牛 NAS 上）

检测 YouTube（走代理）和抖音（直连）是否开播，开播时通过微信 ClawBot 通道推送。
状态存同目录 state.json，同一场直播只推一次。

  python3 nas_monitor.py --once    # 检查一次（给 cron 用）
  python3 nas_monitor.py --loop    # 常驻，每 INTERVAL 秒一轮
  python3 nas_monitor.py --once --dry
  python3 nas_monitor.py --test    # 发一条测试消息

环境变量：
  PROXY_URL   访问 YouTube 用的代理，例如 http://user:pass@192.168.0.2:7890
  INTERVAL    常驻模式间隔秒数，默认 300
  APP_DIR     微信凭证所在目录，默认 /vol1/@appdata/antigravity-cli
"""

import base64
import gzip
import json
import os
import random
import re
import ssl
import sys
import time
import urllib.parse
import socket
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state.json")
APP = os.getenv("APP_DIR", "/vol1/@appdata/antigravity-cli")
def _proxy():
    v = os.getenv("PROXY_URL", "").strip()
    if v:
        return v
    p = os.path.join(HERE, "proxy.txt")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return f.read().strip()
    return ""


PROXY = _proxy()
TZ = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
INTERVAL = int(os.getenv("INTERVAL", "300"))

# 监控对象：yt:<handle> / dy:<sec_uid>
TARGETS = [
    "yt:@IShowSpeed",
    "dy:MS4wLjABAAAAkoOu5SKvN4ERbzoe_aK2HNdxD7vezPCP0QEn00VQOYc",
    # 抖音号 aKiha_KY（昵称 えええ）
    "dy:MS4wLjABAAAASB_1fq5_hzlCPzBpvDGhR4DiBxx6ZJq6wnj6cDmX8VhjEICX-DUiXO3YvOkseb4d",
    # 抖音号 1337986398（昵称 杰克 mc烂活王）
    # 抖音号 80731676094（昵称 妞妞）
]


def log(msg):
    print("[%s] %s" % (datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


_ops = {}


def op(kind, insecure=False):
    key = (kind, insecure)
    if key not in _ops:
        handlers = []
        if kind == "yt" and PROXY:
            handlers.append(urllib.request.ProxyHandler({"http": PROXY, "https": PROXY}))
        else:
            handlers.append(urllib.request.ProxyHandler({}))
        ctx = ssl.create_default_context()
        if insecure:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
        _ops[key] = urllib.request.build_opener(*handlers)
    return _ops[key]


def fetch(url, kind, headers=None, timeout=25):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    for insecure in (False, True):
        try:
            req = urllib.request.Request(url, headers=h)
            with op(kind, insecure).open(req, timeout=timeout) as r:
                raw = r.read()
                if "gzip" in (r.headers.get("Content-Encoding") or "").lower():
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            if "CERTIFICATE_VERIFY" in str(e) and not insecure:
                continue
            raise
    raise RuntimeError("fetch failed")


def detect_yt(handle):
    html = fetch("https://www.youtube.com/%s/live" % handle, "yt")

    def _title():
        # 拦截页上 videoDetails 里的 title 可能是观看人数（如 "5.4万"），覆盖层 simpleText 才是真实标题
        t = ""
        om = re.search(r'"playerOverlayVideoDetailsRenderer":\{"title":\{"simpleText":"((?:[^"\\]|\\.){0,300})"', html)
        if om:
            try:
                t = json.loads('"%s"' % om.group(1))
            except Exception:  # noqa: BLE001
                t = om.group(1)
        if not t:
            tm = re.search(r'"videoDetails":\{.{0,6000}?"title":"((?:[^"\\]|\\.){0,300})"', html, re.S)
            if tm:
                try:
                    t = json.loads('"%s"' % tm.group(1))
                except Exception:  # noqa: BLE001
                    t = tm.group(1)
        return t or "(no title)"

    m = re.search(r'<link rel="canonical" href="([^"]+)"', html)
    v = re.search(r"watch\?v=([\w-]{11})", m.group(1) if m else "")
    if v:
        # /live 会把「待播的预约直播」也返回出来，且页面里 isLive:true，必须用 isLiveNow 判定真正开播
        if '"isLiveNow":true' not in html:
            return {"live": False}
        return {"live": True, "video_id": v.group(1), "title": _title(),
                "url": "https://www.youtube.com/watch?v=%s" % v.group(1)}

    # canonical 缺失：YouTube 反爬拦截页（LOGIN_REQUIRED）。
    # 实测拦截页上开播时存在 liveIndicatorText + 覆盖层视频信息；未开播则两者皆无。
    upcoming = ('"upcomingEventData"' in html or '"scheduledStartTime"' in html
                or '"startTimestamp"' in html)
    if ('"liveIndicatorText"' in html and '"playerOverlayVideoDetailsRenderer"' in html
            and not upcoming):
        # 真实直播 id 在 currentVideoEndpoint 里；页面首个 videoId 是推荐位会轮换，
        # 直接取会把同一场直播当成新直播重复推送（12-20 Speed 三连推就是这个原因）。
        vid = re.search(r'"currentVideoEndpoint":.{0,600}?"videoId":"([\w-]{11})"', html, re.S)
        if vid:
            return {"live": True, "video_id": vid.group(1), "title": _title(),
                    "url": "https://www.youtube.com/watch?v=%s" % vid.group(1)}
        # 拿不到真实 id 时按标题合成稳定 id 去重，链接回退到频道 /live 页
        t2 = _title()
        return {"live": True, "video_id": "blocked:" + t2, "title": t2,
                "url": "https://www.youtube.com/%s/live" % handle}
    return {"live": False}


_tw = [None]


def ttwid():
    if _tw[0]:
        return _tw[0]
    try:
        p = {"region": "cn", "aid": 1768, "needFid": False, "service": "www.ixigua.com",
             "migrate_info": {"ticket": "", "source": "node"},
             "cbUrlProtocol": "https", "union": True}
        req = urllib.request.Request(
            "https://ttwid.bytedance.com/ttwid/union/register/",
            data=json.dumps(p).encode(),
            headers={"Content-Type": "application/json", "User-Agent": UA})
        with op("dy").open(req, timeout=15) as r:
            for c in (r.headers.get_all("Set-Cookie") or []):
                if c.startswith("ttwid="):
                    _tw[0] = c.split(";")[0]
                    break
    except Exception as e:  # noqa: BLE001
        log("ttwid 失败: %s" % e)
    return _tw[0] or ""


def detect_dy(sec_uid):
    q = urllib.parse.urlencode({
        "sec_user_id": sec_uid, "publish_video_strategy_type": "2",
        "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
        "version_code": "190500", "version_name": "19.5.0", "cookie_enabled": "true"})
    raw = fetch("https://www.douyin.com/aweme/v1/web/user/profile/other/?" + q, "dy",
                {"Accept": "application/json", "Referer": "https://www.douyin.com/",
                 "Cookie": ttwid()})
    user = json.loads(raw).get("user") or {}
    if not user:
        raise RuntimeError("抖音没返回 user（可能被风控）")
    nick = user.get("nickname") or sec_uid[:10]
    room = str(user.get("room_id_str") or user.get("room_id") or "0")
    if str(user.get("live_status") or "0") in ("0", "") or room in ("0", ""):
        return {"live": False, "name": nick}
    return {"live": True, "name": nick, "video_id": room,
            "title": "%s 在抖音直播" % nick, "url": "https://live.douyin.com/%s" % room}


def _channel():
    """优先用「开播微信通道」这个独立绑定；没有就退回 Antigravity 的绑定。"""
    live_c = os.path.join(HERE, "wechat_live.json")
    live_s = os.path.join(HERE, "wechat_live_state.json")
    try:
        with open(live_c, encoding="utf-8") as f:
            c = json.load(f)
        if c.get("bot_token"):
            return c, live_s
    except Exception:  # noqa: BLE001
        pass
    with open(os.path.join(APP, "wechat.json"), encoding="utf-8") as f:
        wx = json.load(f)
    return wx, os.path.join(APP, "wechat-state.json")


def push(text):
    """发一条微信消息。优先走本机 8896 通道服务（自带会话续命和重试）。"""
    if os.path.exists(os.path.join(HERE, "wechat_live.json")):
        tok = ""
        try:
            with open(os.path.join(HERE, "gw_token.txt"), encoding="utf-8") as f:
                tok = f.read().strip()
        except Exception:  # noqa: BLE001
            pass
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:8896/push",
                data=json.dumps({"text": text}, ensure_ascii=False).encode(),
                headers={"Content-Type": "application/json; charset=utf-8",
                         "X-Push-Token": tok})
            with urllib.request.urlopen(req, timeout=90) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
            if j.get("ok"):
                return True, j.get("raw", "")
            log("8896 通道返回失败，改走直连：%s" % j)
        except (TimeoutError, socket.timeout) as e:
            log("8896 超时（请求可能已送达），不再直连重发：%s" % e)
            return True, "timeout-assumed-sent"
        except Exception as e:  # noqa: BLE001
            log("8896 通道异常，改走直连：%s" % e)
    wx, state_path = _channel()
    try:
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:  # noqa: BLE001
        st = {}
    uid = st.get("last_user_id") or wx.get("owner_user_id")
    ctx = (st.get("context_tokens") or {}).get(uid, "")
    if not ctx:
        return False, "没有 context_token（先在微信里给 bot 发条消息）"
    cid = "live_" + base64.b16encode(os.urandom(8)).decode().lower()
    body = json.dumps({"msg": {"from_user_id": "", "to_user_id": uid, "client_id": cid,
                               "message_type": 2, "message_state": 2, "context_token": ctx,
                               "item_list": [{"type": 1, "text_item": {"text": text}}]},
                       "base_info": {"channel_version": "1.0.0"}}, ensure_ascii=False).encode()
    # 会话握手：长时间无互动后 context 会失效（ret -2 prepare failed），
    # 先用 typing_ticket 发一次 typing 刷新会话再发送。
    try:
        _bh = {"ilink_user_id": uid, "context_token": ctx,
               "base_info": {"channel_version": "1.0.0"}}
        _uh = {"Content-Type": "application/json",
               "AuthorizationType": "ilink_bot_token",
               "Authorization": "Bearer " + wx["bot_token"],
               "X-WECHAT-UIN": base64.b64encode(str(random.randint(1, 4000000000)).encode()).decode()}
        _base = wx.get("base_url", "https://ilinkai.weixin.qq.com/").rstrip("/")
        _req = urllib.request.Request(_base + "/ilink/bot/getconfig",
                                      data=json.dumps(_bh, ensure_ascii=False).encode(), headers=_uh)
        with op("dy").open(_req, timeout=15) as _r:
            _cfg = json.loads(_r.read().decode("utf-8", "replace"))
        _tk = (_cfg or {}).get("typing_ticket") or ""
        if _tk:
            _th = dict(_bh)
            _th["typing_ticket"] = _tk
            _th["is_typing"] = 1
            _req2 = urllib.request.Request(_base + "/ilink/bot/sendtyping",
                                           data=json.dumps(_th, ensure_ascii=False).encode(), headers=_uh)
            with op("dy").open(_req2, timeout=15) as _r2:
                _r2.read()
    except Exception as e:  # noqa: BLE001
        log("typing 握手失败（仍尝试发送）: %s" % e)

    uin = base64.b64encode(str(random.randint(1, 4000000000)).encode()).decode()
    req = urllib.request.Request(
        wx.get("base_url", "https://ilinkai.weixin.qq.com/").rstrip("/") + "/ilink/bot/sendmessage",
        data=body,
        headers={"Content-Type": "application/json",
                 "AuthorizationType": "ilink_bot_token",
                 "Authorization": "Bearer " + wx["bot_token"],
                 "X-WECHAT-UIN": uin})
    try:
        with op("dy").open(req, timeout=20) as r:
            B=r.read().decode("utf-8","replace");return (str((__import__("json").loads(B) or {}).get("ret",0)) in ("0","None","")),B
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_state(s):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def check(target, state, dry):
    kind, ident = target.split(":", 1)
    if kind == "dy":
        info = detect_dy(ident)
        key = "douyin:" + ident
        name = info.get("name") or "抖音主播"
    else:
        info = detect_yt(ident)
        key = ident
        name = "%s (YouTube)" % ident

    prev = (state.get(key) or {}).get("video_id")
    if not info.get("live"):
        if prev:
            log("%s 已下播" % name)
            state[key] = {"live": False, "video_id": None}
            save_state(state)
        else:
            log("%s 未开播" % name)
        return

    log("%s 正在直播: %s | %s" % (name, info.get("video_id"), info.get("title", "")))
    if info["video_id"] == prev:
        log("  这场已推送过，跳过")
        return
    if dry:
        log("  [dry] 不推送")
        return

    ok, detail = push("🔴 %s 开播了\n\n%s\n%s" % (name, info.get("title", ""), info.get("url", "")))
    if ok:
        log("  ✓ 微信已推送")
        state[key] = {"live": True, "video_id": info["video_id"],
                      "notified_at": datetime.now(TZ).isoformat(timespec="seconds")}
        save_state(state)
    else:
        log("  ✗ 推送失败: %s" % detail)


def main():
    args = sys.argv[1:]
    if "--test" in args:
        log(str(push("测试：飞牛 NAS 开播监控已就绪 ✅")))
        return 0
    while True:
        state = load_state()
        for t in TARGETS:
            try:
                check(t, state, "--dry" in args)
            except Exception as e:  # noqa: BLE001
                log("%s 出错: %s" % (t, e))
        if "--loop" not in args:
            return 0
        time.sleep(INTERVAL)


if __name__ == "__main__":
    sys.exit(main())