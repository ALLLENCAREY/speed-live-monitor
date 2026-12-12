#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Speed 开播监控（YouTube）
=========================
零第三方依赖，只用 Python 标准库。

原理：请求 https://www.youtube.com/<handle>/live
  - 正在直播时，页面 <link rel="canonical"> 指向 watch?v=XXXXXXXXXXX
  - 没有直播时，canonical 指向 channel/UCxxxx
据此判断开播 / 下播，并在"从没播到开播"的那一刻推送通知。

用法：
  python speed_monitor.py --once          # 检查一次（适合 cron / GitHub Actions）
  python speed_monitor.py --loop          # 常驻轮询（适合 VPS / Docker）
  python speed_monitor.py --test-notify   # 测试邮箱和微信通道是否配好
  python speed_monitor.py --once --dry-run  # 只看结果不发通知

环境变量（都可以不配，不配对应通道就自动跳过）：
  CHANNEL_HANDLE=@IShowSpeed
  POLL_INTERVAL=120                # 常驻模式轮询间隔（秒）
  STATE_FILE=state.json

  邮箱：
  SMTP_HOST=smtp.qq.com
  SMTP_PORT=465
  SMTP_USER=xxx@qq.com
  SMTP_PASS=授权码
  MAIL_TO=a@b.com,c@d.com

  微信（三选一或全配）：
  WECOM_WEBHOOK=https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx
  SERVERCHAN_KEY=SCTxxxxx
  PUSHPLUS_TOKEN=xxxxx
"""

import argparse
import gzip
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr

TZ = timezone(timedelta(hours=8))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_HANDLE = "@IShowSpeed"


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def log(msg):
    print(f"[{datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def env(key, default=None):
    v = os.getenv(key)
    return v.strip() if isinstance(v, str) and v.strip() else default


def _build_opener(insecure=False):
    """构建 opener：自动识别代理（环境变量 / Windows 系统代理）+ 宽松的 SSL 上下文。"""
    handlers = []

    proxy = env("HTTPS_PROXY") or env("https_proxy") or env("PROXY")
    if not proxy and os.name == "nt":
        # 读取 Windows 系统代理（Clash / V2Ray 等），本机直连被墙时必需
        try:
            import winreg

            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            )
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
            if enabled and server:
                server = server.split(";")[0]
                if "=" in server:
                    server = server.split("=", 1)[1]
                proxy = server if "://" in server else f"http://{server}"
        except Exception:  # noqa: BLE001
            pass

    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        log(f"使用代理 {proxy}")
    else:
        handlers.append(urllib.request.ProxyHandler({}))

    ctx = ssl.create_default_context()
    try:  # 优先用 certifi 证书，某些精简版 Python 自带证书库不全
        import certifi  # noqa: F401

        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        pass
    if insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    handlers.append(urllib.request.HTTPSHandler(context=ctx))
    return urllib.request.build_opener(*handlers)


_OPENER = None


def _opener():
    global _OPENER
    if _OPENER is None:
        _OPENER = _build_opener()
    return _OPENER


def http_get(url, timeout=25, retries=3):
    """带重试和 gzip 解码的 GET，返回 (html, final_url)。"""
    last_err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": UA,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
                    "Cache-Control": "no-cache",
                },
            )
            with _opener().open(req, timeout=timeout) as resp:
                raw = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").lower()
                if "gzip" in enc:
                    raw = gzip.decompress(raw)
                elif "deflate" in enc:
                    try:
                        raw = zlib.decompress(raw)
                    except zlib.error:
                        raw = zlib.decompress(raw, -zlib.MAX_WBITS)
                return raw.decode("utf-8", "replace"), resp.geturl()
        except Exception as e:  # noqa: BLE001
            last_err = e
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                log("证书校验失败，切换到不校验证书模式重试（仅本机证书库缺失时会触发）")
                global _OPENER
                _OPENER = _build_opener(insecure=True)
                continue
            if i < retries - 1:
                time.sleep(2 * (i + 1))
    raise last_err


def http_post_json(url, payload, timeout=20, retries=3):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": UA},
                method="POST",
            )
            with _opener().open(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last_err = e
            if i < retries - 1:
                time.sleep(2 * (i + 1))
    raise last_err


# --------------------------------------------------------------------------
# 核心：检测是否开播
# --------------------------------------------------------------------------
def detect(handle):
    """返回 {'live': bool, 'video_id': str|None, 'title': str, 'url': str}"""
    url = f"https://www.youtube.com/{handle}/live"
    html, final_url = http_get(url)

    m = re.search(r'<link rel="canonical" href="([^"]+)"', html)
    canonical = m.group(1) if m else final_url

    vm = re.search(r"watch\?v=([\w-]{11})", canonical)
    if not vm:
        return {"live": False, "video_id": None, "title": "", "url": ""}

    video_id = vm.group(1)
    title = ""
    tm = re.search(r'"videoDetails":\{.{0,6000}?"title":"((?:[^"\\]|\\.){0,300})"', html, re.S)
    if tm:
        try:
            title = json.loads(f'"{tm.group(1)}"')
        except Exception:  # noqa: BLE001
            title = tm.group(1)

    return {
        "live": True,
        "video_id": video_id,
        "title": title or "（未取到标题）",
        "url": f"https://www.youtube.com/watch?v={video_id}",
    }


# --------------------------------------------------------------------------
# 通知：邮箱
# --------------------------------------------------------------------------
def send_email(subject, html_body, text_body):
    host = env("SMTP_HOST")
    user = env("SMTP_USER")
    pwd = env("SMTP_PASS")
    to_raw = env("MAIL_TO")
    if not (host and user and pwd and to_raw):
        return False, "邮箱未配置（缺 SMTP_HOST/SMTP_USER/SMTP_PASS/MAIL_TO）"

    port = int(env("SMTP_PORT", "465"))
    to_list = [x.strip() for x in to_raw.replace(";", ",").split(",") if x.strip()]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr(("Speed 开播监控", user))
    msg["To"] = ", ".join(to_list)
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        if port == 465:
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, timeout=30, context=ctx) as s:
                s.login(user, pwd)
                s.sendmail(user, to_list, msg.as_string())
        else:
            with smtplib.SMTP(host, port, timeout=30) as s:
                s.ehlo()
                s.starttls(context=ssl.create_default_context())
                s.login(user, pwd)
                s.sendmail(user, to_list, msg.as_string())
        return True, f"已发送至 {', '.join(to_list)}"
    except Exception as e:  # noqa: BLE001
        return False, f"发送失败: {e}"


# --------------------------------------------------------------------------
# 通知：微信
# --------------------------------------------------------------------------
def send_wecom(markdown):
    hook = env("WECOM_WEBHOOK")
    if not hook:
        return False, "未配置企业微信机器人"
    try:
        resp = http_post_json(hook, {"msgtype": "markdown", "markdown": {"content": markdown}})
        data = json.loads(resp)
        ok = data.get("errcode") == 0
        return ok, resp[:200]
    except Exception as e:  # noqa: BLE001
        return False, f"发送失败: {e}"


def send_serverchan(title, desp):
    key = env("SERVERCHAN_KEY")
    if not key:
        return False, "未配置 Server酱"
    try:
        resp = http_post_json(f"https://sctapi.ftqq.com/{key}.send", {"title": title, "desp": desp})
        data = json.loads(resp)
        ok = data.get("code") == 0
        return ok, resp[:200]
    except Exception as e:  # noqa: BLE001
        return False, f"发送失败: {e}"


def send_pushplus(title, html):
    token = env("PUSHPLUS_TOKEN")
    if not token:
        return False, "未配置 PushPlus"
    try:
        resp = http_post_json(
            "https://www.pushplus.plus/send",
            {"token": token, "title": title, "content": html, "template": "html"},
        )
        data = json.loads(resp)
        ok = data.get("code") == 200
        return ok, resp[:200]
    except Exception as e:  # noqa: BLE001
        return False, f"发送失败: {e}"


def notify_all(subject, info):
    """三通道广播，任一成功即算成功。返回明细列表。"""
    thumb = f"https://i.ytimg.com/vi/{info['video_id']}/maxresdefault.jpg"
    text_body = (
        f"Speed 开播了！\n\n"
        f"标题：{info['title']}\n"
        f"时间：{datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')} (北京时间)\n"
        f"链接：{info['url']}\n"
    )
    html_body = f"""\
<div style="font-family:-apple-system,'PingFang SC',sans-serif;max-width:560px">
  <h2 style="margin:0 0 8px">🔴 Speed 开播了</h2>
  <p style="margin:0 0 12px;color:#666">{datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')} 北京时间</p>
  <a href="{info['url']}" style="text-decoration:none">
    <img src="{thumb}" style="width:100%;border-radius:10px;display:block" alt="live">
  </a>
  <p style="font-size:17px;margin:14px 0 6px"><b>{info['title']}</b></p>
  <p style="margin:0 0 14px">
    <a href="{info['url']}" style="background:#ff0033;color:#fff;padding:10px 20px;
       border-radius:6px;text-decoration:none;display:inline-block">进入直播间</a>
  </p>
</div>"""

    md = (
        f"## 🔴 Speed 开播了\n"
        f"> **{info['title']}**\n\n"
        f"时间：{datetime.now(TZ).strftime('%Y-%m-%d %H:%M')}\n\n"
        f"[点此进入直播间]({info['url']})"
    )

    results = []
    results.append(("邮箱", *send_email(subject, html_body, text_body)))
    results.append(("企业微信", *send_wecom(md)))
    results.append(("Server酱", *send_serverchan(subject, text_body)))
    results.append(("PushPlus", *send_pushplus(subject, html_body)))
    return results


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------
def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return {}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def check_once(handle, state_path, dry_run=False):
    """检查单个主播。状态按 handle 分开存，支持同时监控多个主播。"""
    info = detect(handle)
    state = load_state(state_path)
    prev = state.get(handle) or {}
    prev_id = prev.get("video_id")
    name = handle if handle.startswith("@") else handle

    if not info["live"]:
        if prev_id:
            log(f"{name} 已下播（上次直播 {prev_id}）")
            state[handle] = {"live": False, "video_id": None}
            save_state(state_path, state)
        else:
            log(f"{name} 未开播")
        return False

    log(f"{name} 正在直播：{info['video_id']} | {info['title']}")

    if info["video_id"] == prev_id:
        log(f"{name} 这场的开播通知已经发过了，不重复推送")
        return False

    if dry_run:
        log("[dry-run] 跳过实际发送")
    else:
        results = notify_all(f"🔴 {name} 开播了！", info)
        any_ok = False
        for ch, ok, detail in results:
            if ok:
                any_ok = True
                log(f"  ✓ {ch}: {detail}")
            elif "未配置" in detail:
                log(f"  - {ch}: 跳过（未配置）")
            else:
                log(f"  ✗ {ch}: {detail}")
        if not any_ok:
            log("所有通道均未发送成功，保留状态以便下次重试")
            return False

    state[handle] = {
        "live": True,
        "video_id": info["video_id"],
        "title": info["title"],
        "notified_at": datetime.now(TZ).isoformat(timespec="seconds"),
    }
    save_state(state_path, state)
    return True


def main():
    ap = argparse.ArgumentParser(description="Speed 开播监控")
    ap.add_argument("--once", action="store_true", help="检查一次就退出（默认）")
    ap.add_argument("--loop", action="store_true", help="常驻轮询")
    ap.add_argument("--interval", type=int, default=int(env("POLL_INTERVAL", "120")), help="轮询间隔秒")
    ap.add_argument("--handle", default=env("CHANNEL_HANDLE", DEFAULT_HANDLE),
                    help="YouTube 频道 handle 或 channel id，多个用英文逗号分隔")
    ap.add_argument("--state", default=env("STATE_FILE", "state.json"), help="状态文件路径")
    ap.add_argument("--dry-run", action="store_true", help="只检测不发送")
    ap.add_argument("--test-notify", action="store_true", help="发送一条测试通知")
    args = ap.parse_args()

    handles = [h.strip() for h in args.handle.replace("，", ",").split(",") if h.strip()]

    if args.test_notify:
        fake = {
            "video_id": "xTBW50s9SxM",
            "title": "这是一条测试通知（Speed 开播监控）",
            "url": "https://www.youtube.com/@IShowSpeed/live",
        }
        for name, ok, detail in notify_all("【测试】Speed 开播监控", fake):
            log(f"{'✓' if ok else ('-' if '未配置' in detail else '✗')} {name}: {detail}")
        return 0

    if args.loop:
        log(f"常驻模式启动，监控 {', '.join(handles)}，每 {args.interval}s 检查一次")
        while True:
            for h in handles:
                try:
                    check_once(h, args.state, args.dry_run)
                except Exception as e:  # noqa: BLE001
                    log(f"{h} 检查出错（已忽略，继续轮询）: {e}")
            time.sleep(args.interval)

    for h in handles:
        try:
            check_once(h, args.state, args.dry_run)
        except Exception as e:  # noqa: BLE001
            log(f"{h} 检查出错: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())