#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""F1 微信提醒（NAS 版）
正赛 / 排位赛 / 冲刺赛 / 冲刺排位赛，开赛前 30 分钟、5 分钟各推一条到独立微信通道。

数据源：OpenF1 公开接口 https://api.openf1.org/v1 （无需 API Key）
推送目标：本机 http://127.0.0.1:8896/push （开播微信通道）
状态：f1_nas_state.json，记录哪一场的哪档提醒已发过

用法：
  python3 f1_nas.py --once     # 检查一次（cron 每 5 分钟）
  python3 f1_nas.py --list     # 列接下来 5 个环节
  python3 f1_nas.py --test     # 发一条测试微信
  python3 f1_nas.py --once --dry
"""
import gzip
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "f1_nas_state.json")
API = "https://api.openf1.org/v1"
TZ = timezone(timedelta(hours=8))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
PUSH_URL = os.getenv("PUSH_URL", "http://127.0.0.1:8896/push")


def _token():
    v = os.getenv("PUSH_TOKEN", "").strip()
    if v:
        return v
    try:
        with open(os.path.join(HERE, "gw_token.txt"), encoding="utf-8") as f:
            return f.read().strip()
    except Exception:  # noqa: BLE001
        return ""


TOKEN = _token()

SESSIONS = {
    "Race": ("正赛", "🏁"),
    "Qualifying": ("排位赛", "⏱️"),
    "Sprint": ("冲刺赛", "💨"),
    "Sprint Qualifying": ("冲刺排位赛", "🎯"),
    "Sprint Shootout": ("冲刺排位赛", "🎯"),
}
# (提前分钟, 允许窗口分钟)
REMINDERS = ((30, 6.0), (5, 6.0))


def log(msg):
    line = datetime.now(TZ).strftime("%m-%d %H:%M:%S") + " " + str(msg)
    # cron 已把 stdout 追加到 f1.log，这里不再自己写文件，否则每行会记两遍
    print(line, flush=True)


def push(text):
    body = json.dumps({"text": text}, ensure_ascii=False).encode()
    req = urllib.request.Request(
        PUSH_URL, data=body,
        headers={"Content-Type": "application/json; charset=utf-8",
                 "X-Push-Token": TOKEN})
    with urllib.request.urlopen(req, timeout=90) as r:
        raw = r.read().decode("utf-8", "replace")
    # 8896 通道推送失败时也是 HTTP 200，只有 ok 字段能说明是否真的发出去
    try:
        ok = json.loads(raw).get("ok")
    except Exception:  # noqa: BLE001
        ok = None
    if ok is not True:
        raise RuntimeError("通道未送达: %s" % raw[:200])
    return raw


def api_get(path, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(API + path, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                if "gzip" in (r.headers.get("Content-Encoding") or "").lower():
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            last = e
            if i < retries - 1:
                time.sleep(2 * (i + 1))
    raise last


def load_calendar():
    now = datetime.now(timezone.utc)
    items = []
    for year in (now.year, now.year + 1):
        try:
            meetings = {m.get("meeting_key"): m for m in api_get("/meetings?year=%d" % year)}
            sessions = api_get("/sessions?year=%d" % year)
        except Exception as e:  # noqa: BLE001
            log("拉取 %d 赛历失败: %s" % (year, e))
            continue
        for s in sessions:
            name = s.get("session_name") or ""
            if name not in SESSIONS or not s.get("date_start"):
                continue
            try:
                start = datetime.fromisoformat(s["date_start"].replace("Z", "+00:00"))
            except Exception:  # noqa: BLE001
                continue
            m = meetings.get(s.get("meeting_key"), {})
            label, icon = SESSIONS[name]
            items.append({
                "key": "%d-%s" % (year, s.get("session_key")),
                "name": m.get("meeting_name") or "F1",
                "label": label, "icon": icon,
                "country": m.get("country_name") or "",
                "location": m.get("location") or s.get("location") or "",
                "start": start,
            })
    items.sort(key=lambda r: r["start"])
    return items


def describe(it):
    bj = it["start"].astimezone(TZ)
    return "%s %s（%s）北京时间 %s" % (it["name"], it["label"],
                                     it["country"] or it["location"], bj.strftime("%Y-%m-%d %H:%M"))


def build_text(it, minutes):
    bj = it["start"].astimezone(TZ)
    label = it.get("label") or "正赛"
    circuit = it.get("country") or it.get("location") or ""
    if minutes > 5:
        countdown = "%d 分钟后开赛" % minutes
        snack = "🍿 建议带上：零食 🥤 饮料 😎 好心情"
        gear = "🚦 一起等五盏红灯熄灭，听引擎轰鸣！🏎️💨🔥"
    else:
        countdown = "仅剩 %d 分钟，随时开赛！" % minutes
        snack = "🍿 零食饮料就位，手机别放远 🙌"
        gear = "🚦 五盏红灯就快熄了，屏住呼吸！🏎️💨🔥"
    lines = [
        "┏━━━━━━━━━━━━━┓",
        "      🏁 F1 观赛邀请函 🏎️",
        "┗━━━━━━━━━━━━━┛",
        "",
        "🎫 赛事：%s · %s" % (it["name"], label),
        "⏰ 时间：%s（北京时间）" % bj.strftime("%Y-%m-%d %H:%M"),
        "⏳ 倒计时：%s" % countdown,
    ]
    if circuit:
        lines.append("🏟 赛道：%s" % circuit)
    lines += [
        "📍 地点：你的舒适观赛位 🪑",
        "📺 方式：打开直播源，准备就位 👀",
        "",
        snack,
        gear,
    ]
    return "\n".join(lines)


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def main():
    args = sys.argv[1:]
    dry = "--dry" in args

    if "--test" in args:
        fake = {"name": "测试大奖赛", "label": "正赛", "icon": "🏎️",
                "country": "测试国", "location": "测试赛道",
                "start": datetime.now(timezone.utc)}
        try:
            log("测试推送: " + push(build_text(fake, 30)))
        except Exception as e:  # noqa: BLE001
            log("测试推送失败: %s" % e)
        return 0

    items = load_calendar()
    if not items:
        log("没拿到赛历")
        return 0
    now = datetime.now(timezone.utc)

    if "--list" in args:
        for r in [r for r in items if r["start"] > now][:5]:
            log(describe(r))
        return 0

    upcoming = [r for r in items if (r["start"] - now).total_seconds() > -3600]
    if not upcoming:
        log("赛历里没有即将到来的环节")
        return 0
    nxt = upcoming[0]
    mins = (nxt["start"] - now).total_seconds() / 60
    log("下一个：%s（还有 %.1f 小时）" % (describe(nxt), mins / 60))

    st = load_state()
    for lead, window in REMINDERS:
        flag = "t%d" % lead
        if (st.get(nxt["key"]) or {}).get(flag):
            continue
        if not (lead < mins <= lead + window):
            continue
        text = build_text(nxt, lead)
        if dry:
            log("[dry] 会推: %s" % text.replace("\n", " | ")[:80])
            continue
        try:
            log("✓ T-%d 已推送 %s" % (lead, push(text)))
            rec = st.setdefault(nxt["key"], {})
            rec[flag] = datetime.now(TZ).isoformat(timespec="seconds")
            rec["name"] = "%s %s" % (nxt["name"], nxt["label"])
            save_state(st)
        except Exception as e:  # noqa: BLE001
            log("✗ T-%d 推送失败: %s" % (lead, e))
    return 0


if __name__ == "__main__":
    sys.exit(main())