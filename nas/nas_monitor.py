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
import fcntl
import gzip
import json
import os
import random
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import socket
import smtplib
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state.json")
NOTIFY_CONFIG = os.path.join(HERE, "notify_config.json")
ALERT_STATE_FILE = os.path.join(HERE, "alert_state.json")
LOCK_FILE = os.path.join(HERE, ".nas_monitor.lock")
APP = os.getenv("APP_DIR", "/vol1/@appdata/antigravity-cli")
OFFLINE_THRESHOLD = max(1, int(os.getenv("OFFLINE_THRESHOLD", "2")))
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


def fetch(url, kind, headers=None, timeout=25, retries=1):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    last_err = None
    for attempt in range(retries + 1):
        for insecure in (False, True):
            try:
                req = urllib.request.Request(url, headers=h)
                with op(kind, insecure).open(req, timeout=timeout) as r:
                    raw = r.read()
                    if "gzip" in (r.headers.get("Content-Encoding") or "").lower():
                        raw = gzip.decompress(raw)
                    return raw.decode("utf-8", "replace")
            except Exception as e:  # noqa: BLE001
                last_err = e
                msg = str(e)
                if "CERTIFICATE_VERIFY" in msg and not insecure:
                    log("TLS 证书校验失败，降级跳过校验重试: %s" % url)
                    continue
                if attempt < retries and any(
                    k in msg for k in (
                        "EOF",
                        "handshake operation timed out",
                        "RemoteDisconnected",
                        "Connection reset",
                        "timed out",
                    )
                ):
                    break
                raise
        if attempt < retries:
            time.sleep(1.5)
    raise last_err or RuntimeError("fetch failed")


_WAITING_RE = re.compile(
    r"(待機|予定|待ち|waiting|scheduled|premiere|premieres|等待|即将|预约)",
    re.I,
)
_VID_RE = re.compile(r"^[\w-]{11}$")


def _extract_json_var(html, var_name):
    """用 JSONDecoder.raw_decode 从 HTML 中安全提取 ytInitial* JS 对象。"""
    esc = re.escape(var_name)
    m = re.search(r"(?:var\s+%s|window\[['\"]%s['\"]\])\s*=\s*" % (esc, esc), html)
    if not m:
        return None
    idx = html.find("{", m.end())
    if idx < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(html, idx)
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        return None


def _text_of(node):
    """兼容 YouTube simpleText 与 runs 数组文本。"""
    if not isinstance(node, dict):
        return ""
    if isinstance(node.get("simpleText"), str):
        return node["simpleText"].strip()
    runs = node.get("runs")
    if isinstance(runs, list):
        return "".join(str(r.get("text", "")) for r in runs if isinstance(r, dict)).strip()
    return ""


def parse_yt_live(html, handle):
    """解析 YouTube /@handle/live 页面，返回 {live, video_id?, title?, url?}。

    优先读取结构化 ytInitialPlayerResponse；若遇 LOGIN_REQUIRED 反爬拦截页，
    再退回到结构化 ytInitialData 的当前视频节点判定，避免全文子串误判。
    """
    pr = _extract_json_var(html, "ytInitialPlayerResponse") or {}
    data = _extract_json_var(html, "ytInitialData") or {}

    ps = pr.get("playabilityStatus") if isinstance(pr.get("playabilityStatus"), dict) else {}
    ps_status = str(ps.get("status") or "")
    vd = pr.get("videoDetails") if isinstance(pr.get("videoDetails"), dict) else {}
    mf = (
        (pr.get("microformat") or {}).get("playerMicroformatRenderer")
        if isinstance(pr.get("microformat"), dict)
        else None
    ) or {}
    lbd = mf.get("liveBroadcastDetails") if isinstance(mf.get("liveBroadcastDetails"), dict) else {}

    po = (
        (data.get("playerOverlays") or {}).get("playerOverlayRenderer")
        if isinstance(data.get("playerOverlays"), dict)
        else None
    ) or {}
    overlay_vd = (
        (po.get("videoDetails") or {}).get("playerOverlayVideoDetailsRenderer")
        if isinstance(po.get("videoDetails"), dict)
        else None
    ) or {}

    def _title():
        # 优先覆盖层标题，其次 playerResponse.videoDetails.title
        t = _text_of(overlay_vd.get("title"))
        if not t and isinstance(vd.get("title"), str):
            t = vd["title"].strip()
        return t or "(no title)"

    # 1) 结构化明确下播或预约待播
    if ps_status == "LIVE_STREAM_OFFLINE" or vd.get("isUpcoming") is True:
        return {"live": False}
    if lbd.get("isLiveNow") is False:
        return {"live": False}

    # 2) canonical 或 ytInitialPlayerResponse 正常页判定
    cm = re.search(r'<link rel="canonical" href="([^"]+)"', html)
    cv = re.search(r"watch\?v=([\w-]{11})", cm.group(1) if cm else "")
    pr_vid = vd.get("videoId") if isinstance(vd.get("videoId"), str) else ""
    normal_vid = pr_vid if _VID_RE.match(pr_vid) else (cv.group(1) if cv else "")

    if lbd.get("isLiveNow") is True and normal_vid:
        return {
            "live": True,
            "video_id": normal_vid,
            "title": _title(),
            "url": "https://www.youtube.com/watch?v=%s" % normal_vid,
        }
    if ps_status == "OK" and normal_vid:
        if vd.get("isLive") is True and not vd.get("isUpcoming"):
            return {
                "live": True,
                "video_id": normal_vid,
                "title": _title(),
                "url": "https://www.youtube.com/watch?v=%s" % normal_vid,
            }
        # 兜底：若 microformat 缺失但 canonical 正常，仅在不含 isUpcoming 且明确 isLiveNow 时判开播
        return {"live": False}

    # 3) 反爬拦截页（LOGIN_REQUIRED / canonical="undefined"）：仅检查 ytInitialData 当前视频节点
    if not data:
        # 结构化 JSON 缺失时保守返回未开播，避免全文误匹配
        return {"live": False}

    if not po.get("liveIndicatorText") or not overlay_vd:
        return {"live": False}

    # 检查主视频节点是否有待播/预约标记（不再对整页 HTML 做子串扫描）
    subtitle = _text_of(overlay_vd.get("subtitle"))
    if subtitle and _WAITING_RE.search(subtitle):
        return {"live": False}

    two_col = (data.get("contents") or {}).get("twoColumnWatchNextResults") or {}
    contents = (
        ((two_col.get("results") or {}).get("results") or {}).get("contents")
        if isinstance(two_col, dict)
        else None
    ) or []
    primary = {}
    for item in contents:
        if isinstance(item, dict) and isinstance(item.get("videoPrimaryInfoRenderer"), dict):
            primary = item["videoPrimaryInfoRenderer"]
            break
    if primary:
        if primary.get("upcomingEventData") or primary.get("scheduledStartTime"):
            return {"live": False}
        vc = ((primary.get("viewCount") or {}).get("videoViewCountRenderer")) or {}
        if vc.get("isLive") is False:
            return {"live": False}
        date_text = _text_of(primary.get("dateText"))
        if date_text and _WAITING_RE.search(date_text):
            return {"live": False}

    cve_vid = (((data.get("currentVideoEndpoint") or {}).get("watchEndpoint")) or {}).get("videoId")
    if isinstance(cve_vid, str) and _VID_RE.match(cve_vid):
        return {
            "live": True,
            "video_id": cve_vid,
            "title": _title(),
            "url": "https://www.youtube.com/watch?v=%s" % cve_vid,
        }

    # 兜底：拿不到真实 id 时按标题合成稳定 id，并在 check() 中结合标题防重
    t2 = _title()
    return {
        "live": True,
        "video_id": "blocked:" + t2,
        "title": t2,
        "url": "https://www.youtube.com/%s/live" % handle,
    }


def detect_yt(handle):
    html = fetch("https://www.youtube.com/%s/live" % handle, "yt")
    return parse_yt_live(html, handle)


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
        _tw[0] = None  # 风控/失效时清掉 ttwid 缓存，便于 --loop 模式下一轮刷新
        raise RuntimeError("抖音没返回 user（可能被风控）")
    nick = user.get("nickname") or sec_uid[:10]
    room = str(user.get("room_id_str") or user.get("room_id") or "0")
    if str(user.get("live_status") or "0") in ("0", "") or room in ("0", ""):
        return {"live": False, "name": nick}
    return {"live": True, "name": nick, "video_id": room,
            "title": "%s 在抖音直播" % nick, "url": "https://live.douyin.com/%s" % room}


def parse_wx_reply(raw):
    """解析微信 sendmessage 返回体，与 wx_live.py 保持一致：必须有 message_id 且无 ret/errcode 报错。"""
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return False
    if not isinstance(obj, dict):
        return False
    if obj.get("ret") not in (None, 0, "0", ""):
        return False
    if obj.get("errcode") not in (None, 0, "0", ""):
        return False
    return bool(obj.get("message_id"))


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
            # 显式使用 op("dy")（禁用代理）访问本机 8896，避免环境变量代理劫持 localhost
            with op("dy").open(req, timeout=90) as r:
                j = json.loads(r.read().decode("utf-8", "replace"))
            if isinstance(j, dict) and j.get("ok"):
                return True, j.get("raw", "")
            log("8896 通道返回失败，改走直连：%s" % j)
        except urllib.error.URLError as e:
            # URLError（含连接/握手超时）通常发生在请求被 8896 完整处理前，可安全改走直连
            log("8896 通道连接异常，改走直连：%s" % e)
        except (TimeoutError, socket.timeout) as e:
            # 读取响应超时说明 8896 已收到请求，不再直连重发以防重复推送
            log("8896 响应超时（请求可能已送达），不再直连重发：%s" % e)
            return True, "timeout-assumed-sent"
        except Exception as e:  # noqa: BLE001
            log("8896 通道异常，改走直连：%s" % e)
    last_err = "无可用微信通道"
    for wx, state_path in _channels():
        ok, detail = _push_direct(wx, state_path, text)
        if ok:
            return True, detail
        last_err = detail
        log("直连候选 %s 失败: %s" % (os.path.basename(state_path), detail))
    return False, last_err


def _channels():
    """直连候选机器人（按优先级）：反重力(APP) → wx_live 独立机器人(HERE)。"""
    cands = []
    pairs = ((os.path.join(APP, "wechat.json"), os.path.join(APP, "wechat-state.json")),
             (os.path.join(HERE, "wechat_live.json"), os.path.join(HERE, "wechat_live_state.json")))
    for cred, st_path in pairs:
        try:
            with open(cred, encoding="utf-8") as f:
                wx = json.load(f)
            if wx.get("bot_token"):
                cands.append((wx, st_path))
        except Exception:  # noqa: BLE001
            pass
    return cands


def _push_direct(wx, state_path, text):
    """用指定机器人凭证直连 ilink 发一条消息，返回 (是否成功, 原始返回)。"""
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
            body_raw = r.read().decode("utf-8", "replace")
            return parse_wx_reply(body_raw), body_raw
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def load_state():
    if not os.path.exists(STATE):
        return {}
    try:
        with open(STATE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("state.json 根节点不是 dict")
        return data
    except Exception as e:  # noqa: BLE001
        # 不再静默返回 {}，避免 state.json 损坏时把所有开播主播全部重推一遍
        log("读取 state.json 失败，本轮跳过以免误重推: %s" % e)
        return None


def save_state(s):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)



def send_alert_email(subject, body):
    """用 notify_config.json 里的 SMTP 配置发告警邮件；任何失败只记日志不抛出。"""
    try:
        with open(NOTIFY_CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
        smtp = cfg.get("smtp") or {}
        if not (smtp.get("host") and smtp.get("user") and smtp.get("pass") and smtp.get("to")):
            log("邮件告警未配置，跳过")
            return False
        msg = EmailMessage()
        msg["From"] = smtp["user"]
        msg["To"] = smtp["to"]
        msg["Subject"] = subject
        msg.set_content(body)
        with smtplib.SMTP_SSL(smtp["host"], int(smtp.get("port", 465)), timeout=30) as s:
            s.login(smtp["user"], smtp["pass"])
            s.send_message(msg)
        log("已发送告警邮件到 %s" % smtp["to"])
        return True
    except Exception as e:  # noqa: BLE001
        log("告警邮件发送失败: %s" % e)
        return False


def alert_push_failure(detail):
    """推送通道故障时发一次邮件告警；恢复前不重复发。返回本轮是否真发了邮件。"""
    if os.path.exists(ALERT_STATE_FILE):
        log("推送故障此前已告警，暂不重复发邮件")
        return False
    body = ("开播监控的微信推送通道失效了，开播通知发不出来。\n\n"
            "错误信息：%s\n"
            "时间：%s\n\n"
            "处理方法：手机浏览器打开 http://192.168.100.225:8896/ 重新扫码绑定，"
            "然后在微信里给机器人随便发一句话激活。恢复后开播通知会自动继续，"
            "本邮件同一故障只发一次。\n"
            % (detail, datetime.now(TZ).isoformat(timespec="seconds")))
    if not send_alert_email("【开播监控】微信推送失效，请重新扫码", body):
        return False
    try:
        with open(ALERT_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"alerted_at": datetime.now(TZ).isoformat(timespec="seconds"),
                       "detail": str(detail)[:500]}, f, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        log("告警状态写入失败: %s" % e)
    return True


def clear_push_alert():
    """推送恢复成功后调用：清除故障告警标记，下次故障可重新告警。"""
    try:
        os.remove(ALERT_STATE_FILE)
        log("推送已恢复，清除故障告警标记")
    except FileNotFoundError:
        pass
    except Exception as e:  # noqa: BLE001
        log("清除告警标记失败: %s" % e)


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

    entry = state.get(key) if isinstance(state.get(key), dict) else {}
    prev = entry.get("video_id")
    if not info.get("live"):
        if prev:
            streak = int(entry.get("offline_streak") or 0) + 1
            if streak < OFFLINE_THRESHOLD:
                log("%s 疑似下播（%d/%d），暂不清空状态" % (name, streak, OFFLINE_THRESHOLD))
                new_entry = dict(entry)
                new_entry["offline_streak"] = streak
                state[key] = new_entry
                if not dry:
                    save_state(state)
            else:
                log("%s 已下播" % name)
                state[key] = {"live": False, "video_id": None}
                if not dry:
                    save_state(state)
        else:
            log("%s 未开播" % name)
        return

    title = info.get("title", "")
    log("%s 正在直播: %s | %s" % (name, info.get("video_id"), title))
    # 同一场直播去重；若任一方退化为 blocked: 兜底 ID 且标题相同，也视为同一场防重复推送
    same_stream = (info["video_id"] == prev) or (
        bool(prev)
        and (info["video_id"].startswith("blocked:") or str(prev).startswith("blocked:"))
        and bool(title)
        and entry.get("title") == title
    )
    if same_stream:
        need_save = bool(entry.get("offline_streak")) or (
            str(prev).startswith("blocked:") and not info["video_id"].startswith("blocked:")
        ) or (bool(title) and not entry.get("title"))
        if need_save:
            new_entry = dict(entry)
            new_entry["offline_streak"] = 0
            # 若从 blocked: 恢复拿到真实 11 位 ID，顺便升级存储的 video_id
            if str(prev).startswith("blocked:") and not info["video_id"].startswith("blocked:"):
                new_entry["video_id"] = info["video_id"]
            if title:
                new_entry["title"] = title
            state[key] = new_entry
            if not dry:
                save_state(state)
        log("  这场已推送过，跳过")
        return
    if dry:
        log("  [dry] 不推送")
        return

    ok, detail = push("🔴 %s 开播了\n\n%s\n%s" % (name, title, info.get("url", "")))
    if ok:
        clear_push_alert()
        log("  ✓ 微信已推送")
        state[key] = {"live": True, "video_id": info["video_id"], "title": title,
                      "offline_streak": 0,
                      "notified_at": datetime.now(TZ).isoformat(timespec="seconds")}
        save_state(state)
    else:
        log("  ✗ 推送失败: %s" % detail)
        alert_push_failure(detail)


def main():
    args = sys.argv[1:]
    if "--test" in args:
        log(str(push("测试：飞牛 NAS 开播监控已就绪 ✅")))
        return 0
    lock_fh = open(LOCK_FILE, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("上一轮仍在运行，跳过本次")
        lock_fh.close()
        return 0
    try:
        while True:
            state = load_state()
            if state is not None:
                for t in TARGETS:
                    try:
                        check(t, state, "--dry" in args)
                    except Exception as e:  # noqa: BLE001
                        log("%s 出错: %s" % (t, e))
            if "--loop" not in args:
                return 0
            time.sleep(INTERVAL)
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()


if __name__ == "__main__":
    sys.exit(main())