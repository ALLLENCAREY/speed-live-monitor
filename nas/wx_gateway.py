#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信推送网关（WeChat Claw / iLink 转发接口）

任何程序只要 POST 一下，就能把消息发到已绑定的微信。
凭证实时读 Antigravity 的 wechat.json / wechat-state.json，不用重启。

启动：
  PUSH_TOKEN=你的密钥 nohup python3 wx_gateway.py > gw.log 2>&1 &
  # 端口默认 8899，可用 PORT 环境变量改

调用：
  curl -X POST http://192.168.100.225:8899/push \
       -H "X-Push-Token: 你的密钥" \
       -H "Content-Type: application/json" \
       -d '{"text":"开播了"}'

  # 也可以 GET 快速测试
  curl "http://192.168.100.225:8899/push?text=hello&token=你的密钥"

  curl http://192.168.100.225:8899/health
"""

import base64
import json
import os
import random
import ssl
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = os.getenv("APP_DIR", "/vol1/@appdata/antigravity-cli")
PORT = int(os.getenv("PORT", "8899"))
TOKEN = os.getenv("PUSH_TOKEN", "") or ""
if not TOKEN:
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gw_token.txt")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            TOKEN = f.read().strip()

CTX = ssl.create_default_context()
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                 urllib.request.HTTPSHandler(context=CTX))


def load_wx():
    with open(os.path.join(APP, "wechat.json"), encoding="utf-8") as f:
        wx = json.load(f)
    with open(os.path.join(APP, "wechat-state.json"), encoding="utf-8") as f:
        st = json.load(f)
    return wx, st


def targets(wx, st):
    """返回 [(user_id, context_token)]，默认只有绑定人。"""
    convs = st.get("conversations") or {}
    ctxs = st.get("context_tokens") or {}
    owner = wx.get("owner_user_id") or st.get("last_user_id")
    out = []
    if owner and ctxs.get(owner):
        out.append((owner, ctxs[owner]))
    for uid, tok in ctxs.items():
        if uid != owner and uid in convs and tok:
            out.append((uid, tok))
    return out


def send(uid, ctx_token, text, wx):
    body = json.dumps({"msg": {"to_user_id": uid, "context_token": ctx_token,
                               "item_list": [{"type": 1, "text_item": {"text": text}}]},
                       "base_info": {"channel_version": "1.0.0"}}).encode()
    uin = base64.b64encode(str(random.randint(1, 4000000000)).encode()).decode()
    req = urllib.request.Request(
        (wx.get("base_url") or "https://ilinkai.weixin.qq.com/").rstrip("/") + "/ilink/bot/sendmessage",
        data=body,
        headers={"Content-Type": "application/json",
                 "AuthorizationType": "ilink_bot_token",
                 "Authorization": "Bearer " + wx["bot_token"],
                 "X-WECHAT-UIN": uin})
    with OP.open(req, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def push(text):
    wx, st = load_wx()
    tg = targets(wx, st)
    if not tg:
        return {"ok": False, "error": "没有可用的 context_token（先在微信里给 bot 发条消息）"}
    res = []
    for uid, tok in tg:
        try:
            res.append({"to": uid, "raw": send(uid, tok, text, wx)})
        except Exception as e:  # noqa: BLE001
            res.append({"to": uid, "error": str(e)})
    return {"ok": any("raw" in r for r in res), "results": res}


class H(BaseHTTPRequestHandler):
    server_version = "wx-gateway/1.0"

    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth(self, q):
        if not TOKEN:
            return True
        got = self.headers.get("X-Push-Token") or (q.get("token") or [""])[0]
        return got == TOKEN

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/health":
            try:
                wx, st = load_wx()
                return self._json(200, {"ok": True, "targets": len(targets(wx, st)),
                                        "owner": wx.get("owner_user_id")})
            except Exception as e:  # noqa: BLE001
                return self._json(500, {"ok": False, "error": str(e)})
        if u.path == "/push":
            if not self._auth(q):
                return self._json(401, {"ok": False, "error": "bad token"})
            text = (q.get("text") or [""])[0]
            if not text:
                return self._json(400, {"ok": False, "error": "missing text"})
            return self._json(200, push(text))
        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path != "/push":
            return self._json(404, {"ok": False, "error": "not found"})
        if not self._auth(q):
            return self._json(401, {"ok": False, "error": "bad token"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode("utf-8", "replace") if n else "{}"
            data = json.loads(raw)
        except Exception as e:  # noqa: BLE001
            return self._json(400, {"ok": False, "error": "bad json: %s" % e})
        text = (data.get("text") or data.get("msg") or "").strip()
        if not text:
            return self._json(400, {"ok": False, "error": "missing text"})
        return self._json(200, push(text))

    def log_message(self, fmt, *args):
        print("[%s] %s" % (self.address_string(), fmt % args), flush=True)


if __name__ == "__main__":
    print("wx-gateway listening on 0.0.0.0:%d, token=%s" % (PORT, "set" if TOKEN else "none"), flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()