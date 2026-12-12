#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
F1 比赛提醒
===========
比赛开始前 30 分钟发一封、前 5 分钟再发一封。（只针对正赛 Race）

数据源：OpenF1 官方公开接口 https://api.openf1.org/v1/sessions ，无需 API Key。
状态：f1_state.json 记录"哪一场的哪个提醒已经发过"，避免重复。

用法：
  python f1_reminder.py --once            # 跑一次（GitHub Actions 用）
  python f1_reminder.py --once --dry-run  # 只看结果，不发、不写状态
  python f1_reminder.py --test-notify     # 发一封测试邮件
  python f1_reminder.py --list            # 列接下来 5 场比赛

实现要点：GitHub 的 cron 有 0-15 分钟延迟，所以不指望"准点触发"。
每次跑的时候，如果已经进入提醒窗口，就 sleep 到目标时刻（T-30 / T-5）再发，
这样即使任务晚启动十几分钟，发信时间依然精确。
"""

import argparse
import gzip
import json
import os
import time
import urllib.request
from datetime import datetime, timezone

import speed_monitor as sm

API = "https://api.openf1.org/v1"
STATE_FILE = os.getenv("F1_STATE_FILE", "f1_state.json")

# (提前分钟数, 允许的窗口宽度)：只要"距离发车还有 X 分钟"落在 (X, X+窗口] 内就干活
REMINDERS = ((30, 20), (5, 20))


def api_get(path, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(
                API + path,
                headers={"User-Agent": sm.UA, "Accept": "application/json"},
            )
            with sm._opener().open(req, timeout=30) as resp:
                raw = resp.read()
                if "gzip" in (resp.headers.get("Content-Encoding") or "").lower():
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            last = e
            if i < retries - 1:
                time.sleep(3 * (i + 1))
    raise last


def load_calendar():
    """返回按开赛时间排序的正赛列表。"""
    now = datetime.now(timezone.utc)
    races = []
    for year in (now.year, now.year + 1):
        try:
            meetings = {m.get("meeting_key"): m for m in api_get(f"/meetings?year={year}")}
            sessions = api_get(f"/sessions?year={year}")
        except Exception as e:  # noqa: BLE001
            sm.log(f"拉取 {year} 赛季赛历失败：{e}")
            continue
        for s in sessions:
            if (s.get("session_name") or "") != "Race" or not s.get("date_start"):
                continue
            try:
                start = datetime.fromisoformat(s["date_start"].replace("Z", "+00:00"))
            except Exception:  # noqa: BLE001
                continue
            m = meetings.get(s.get("meeting_key"), {})
            races.append({
                "key": f"{year}-{s.get('session_key')}",
                "name": m.get("meeting_name") or "F1 Race",
                "country": m.get("country_name") or "",
                "location": m.get("location") or s.get("location") or "",
                "start": start,
            })
    races.sort(key=lambda r: r["start"])
    return races


def describe(race):
    bj = race["start"].astimezone(sm.TZ)
    where = race["country"] or race["location"]
    return f"{race['name']}（{where}）北京时间 {bj:%Y-%m-%d %H:%M}"


def build_mail(race, minutes):
    bj = race["start"].astimezone(sm.TZ)
    where = race["country"] or race["location"]
    year = bj.year
    link = f"https://www.formula1.com/en/racing/{year}"
    if minutes >= 5:
        head = f"🏎️ {minutes} 分钟后发车"
        tip = "差不多该找地方坐下了，打开直播源等着吧。"
    else:
        head = "🏁 5 分钟后发车！"
        tip = "马上开始了，安全车都没机会了。"

    subject = f"🏎️ F1 {minutes} 分钟后开赛：{race['name']}"
    text_body = (
        f"{head}\n\n"
        f"{race['name']}（{where}）\n"
        f"发车时间（北京时间）：{bj:%Y-%m-%d %H:%M}\n\n"
        f"{tip}\n"
        f"{link}\n"
    )
    html_body = f"""\
<div style="font-family:-apple-system,'PingFang SC',sans-serif;max-width:560px">
  <h2 style="margin:0 0 10px;color:#e10600">{head}</h2>
  <p style="font-size:18px;margin:0 0 6px"><b>{race['name']}</b></p>
  <p style="margin:0 0 4px;color:#555">{where}</p>
  <p style="margin:0 0 16px;color:#555">发车（北京时间）<b>{bj:%Y-%m-%d %H:%M}</b></p>
  <p style="margin:0 0 18px">{tip}</p>
  <a href="{link}" style="background:#e10600;color:#fff;padding:10px 20px;border-radius:6px;
     text-decoration:none;display:inline-block">F1 官网赛程</a>
</div>"""
    return subject, html_body, text_body


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def main():
    ap = argparse.ArgumentParser(description="F1 比赛提醒（T-30 / T-5）")
    ap.add_argument("--once", action="store_true", help="检查一次就退出")
    ap.add_argument("--dry-run", action="store_true", help="只看结果，不发送、不写状态")
    ap.add_argument("--test-notify", action="store_true", help="发一封测试邮件")
    ap.add_argument("--list", action="store_true", help="列出接下来的比赛")
    args = ap.parse_args()

    races = load_calendar()
    if not races:
        sm.log("没拿到赛历，退出")
        return 0

    now = datetime.now(timezone.utc)

    if args.list:
        for r in [r for r in races if r["start"] > now][:5]:
            sm.log(describe(r))
        return 0

    if args.test_notify:
        fake = {"name": "测试大奖赛（Test Grand Prix）", "country": "测试国", "location": "测试赛道",
                "start": now, "key": "test"}
        subj, html, text = build_mail(fake, 30)
        ok, detail = sm.send_email("【测试】" + subj, html, text)
        sm.log(f"{'✓' if ok else '✗'} 邮箱: {detail}")
        return 0

    upcoming = [r for r in races if (r["start"] - now).total_seconds() > -3600]
    if not upcoming:
        sm.log("赛历里没有即将到来的比赛")
        return 0

    nxt = upcoming[0]
    mins = (nxt["start"] - now).total_seconds() / 60
    sm.log(f"下一场：{describe(nxt)}（还有 {mins/60:.1f} 小时）")
    for r in upcoming[1:3]:
        sm.log(f"  之后：{describe(r)}")

    state = load_state()
    did = False
    for lead, window in REMINDERS:
        flag = f"t{lead}"
        if state.get(nxt["key"], {}).get(flag):
            continue
        if not (lead < mins <= lead + window):
            continue

        wait_s = (mins - lead) * 60
        if wait_s > 0 and not args.dry_run:
            sm.log(f"等到 T-{lead}（约 {wait_s/60:.1f} 分钟后）再发")
            time.sleep(wait_s)

        subj, html, text = build_mail(nxt, lead)
        if args.dry_run:
            sm.log(f"[dry-run] 会发：{subj}")
            continue

        ok, detail = sm.send_email(subj, html, text)
        sm.log(f"{'✓' if ok else '✗'} T-{lead} 提醒 -> {detail}")
        if ok:
            rec = state.setdefault(nxt["key"], {})
            rec[flag] = datetime.now(sm.TZ).isoformat(timespec="seconds")
            rec["name"] = nxt["name"]
            save_state(state)
            did = True

    if not did:
        sm.log("当前不需要发提醒")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())