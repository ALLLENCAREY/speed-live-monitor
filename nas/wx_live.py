#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""开播微信通道（独立 ClawBot 绑定 + 推送服务）

功能：
  1. 网页显示二维码，用任意微信号扫码即可绑定一个独立的 ClawBot
  2. 绑定后后台常驻长轮询，自动维护 context_token
  3. 提供 /push 接口，任何程序调用即可推送到这个微信号

启动：
  PUSH_TOKEN=密钥 nohup python3 wx_live.py > live.log 2>&1 &

页面：  http://192.168.100.225:8896/
推送：  curl -X POST http://192.168.100.225:8896/push -H "X-Push-Token: 密钥" \
             -H "Content-Type: application/json" -d '{"text":"开播了"}'
"""

import base64
import json
import os
import random
import ssl
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
CREDS = os.path.join(HERE, "wechat_live.json")
STATE = os.path.join(HERE, "wechat_live_state.json")
PORT = int(os.getenv("PORT", "8896"))
BASE = os.getenv("ILINK_BASE", "https://ilinkai.weixin.qq.com/").rstrip("/") + "/"
TZ = timezone(timedelta(hours=8))

TOKEN = os.getenv("PUSH_TOKEN", "")
if not TOKEN:
    p = os.path.join(HERE, "gw_token.txt")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            TOKEN = f.read().strip()

CTX = ssl.create_default_context()
OP = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                 urllib.request.HTTPSHandler(context=CTX))
LOCK = threading.Lock()
LISTENER_STARTED = [False]
KEEPALIVE = [0]


def uin():
    return base64.b64encode(str(random.randint(1, 4000000000)).encode()).decode()


def api(path, body=None, token=None, method="POST", timeout=30, extra=None):
    url = BASE + path
    data = None
    headers = {"User-Agent": "Mozilla/5.0"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["AuthorizationType"] = "ilink_bot_token"
        headers["Authorization"] = "Bearer " + token
        headers["X-WECHAT-UIN"] = uin()
    if extra:
        headers.update(extra)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with OP.open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default if default is not None else {}


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def bound():
    c = load(CREDS)
    return c if c.get("bot_token") else None


def getconfig(c=None):
    """用当前会话调一次 getconfig，相当于给会话续命。"""
    c = c or bound()
    if not c:
        return {}
    st = load(STATE)
    owner = c.get("owner_user_id") or st.get("last_user_id")
    ctx = (st.get("context_tokens") or {}).get(owner, "")
    if not owner:
        return {}
    raw = api("ilink/bot/getconfig",
              {"ilink_user_id": owner, "context_token": ctx,
               "base_info": {"channel_version": "1.0.0"}},
              token=c["bot_token"], timeout=15)
    return json.loads(raw)


def handshake(c=None):
    """先用 typing_ticket 发一次「正在输入」，强制刷新与用户的会话上下文。

    实测：长时间无互动后直接 sendmessage 会返回 ret -2 prepare failed，
    而 getconfig 拿到新的 typing_ticket 并发一次 sendtyping 后，
    同一个 context_token 立刻就能正常发送。
    """
    c = c or bound()
    if not c:
        return False
    st = load(STATE)
    owner = c.get("owner_user_id") or st.get("last_user_id")
    ctx = (st.get("context_tokens") or {}).get(owner, "")
    if not owner or not ctx:
        return False
    _cfg = getconfig(c)
    ticket = (_cfg or {}).get("typing_ticket") or ""
    if not ticket:
        return False
    api("ilink/bot/sendtyping",
        {"ilink_user_id": owner, "context_token": ctx, "typing_ticket": ticket,
         "is_typing": 1, "base_info": {"channel_version": "1.0.0"}},
        token=c["bot_token"], timeout=15)
    return True


def push(text):
    c = bound()
    if not c:
        return {"ok": False, "error": "还没绑定微信，先打开页面扫码"}
    st = load(STATE)
    owner = c.get("owner_user_id") or st.get("last_user_id")
    ctx = (st.get("context_tokens") or {}).get(owner, "")
    if not ctx:
        return {"ok": False, "error": "还没有 context_token：请在微信里给这个机器人发一句话"}

    def _send():
        cid = "wx_live_" + base64.b16encode(os.urandom(8)).decode().lower()
        body = {"msg": {"from_user_id": "", "to_user_id": owner, "client_id": cid,
                        "message_type": 2, "message_state": 2, "context_token": ctx,
                        "item_list": [{"type": 1, "text_item": {"text": text}}]},
                "base_info": {"channel_version": "1.0.0"}}
        raw = api("ilink/bot/sendmessage", body, token=c["bot_token"], timeout=25)
        try:
            r = json.loads(raw)
        except Exception:  # noqa: BLE001
            r = {}
        ok = ("message_id" in r) and not r.get("ret")
        return ok, raw, r

    try:
        for _attempt in range(3):
            try:
                handshake(c)
            except Exception:  # noqa: BLE001
                pass
            ok, raw, r = _send()
            if ok:
                break
            time.sleep(1)
        return {"ok": ok, "to": owner, "raw": raw}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def listener():
    """长轮询收消息，只为刷新 context_token。"""
    while True:
        c = bound()
        if not c:
            time.sleep(5)
            continue
        st = load(STATE)
        buf = st.get("get_updates_buf", "")
        try:
            raw = api("ilink/bot/getupdates",
                      {"get_updates_buf": buf, "base_info": {"channel_version": "1.0.0"}},
                      token=c["bot_token"], timeout=40)
            resp = json.loads(raw)
        except Exception:  # noqa: BLE001
            time.sleep(3)
            continue
        changed = False
        st = load(STATE)
        ctxs = st.setdefault("context_tokens", {})
        for m in (resp.get("msgs") or []):
            uid = m.get("from_user_id") or m.get("to_user_id")
            tok = m.get("context_token")
            if uid and tok:
                ctxs[uid] = tok
                st["last_user_id"] = uid
                changed = True
            if m.get("get_updates_buf"):
                st["get_updates_buf"] = m["get_updates_buf"]
        if resp.get("get_updates_buf"):
            st["get_updates_buf"] = resp["get_updates_buf"]
            changed = True
        if changed:
            st["updated_at"] = datetime.now(TZ).isoformat(timespec="seconds")
            save(STATE, st)
        if resp.get("errcode") == -14:
            st["get_updates_buf"] = ""
            save(STATE, st)
            time.sleep(2)
        # 每条 getupdates 回来都算一次心跳；再定期 getconfig 给会话续命，
        # 否则长时间没人给 bot 发消息，context_token 会过期，推送返回 prepare failed
        KEEPALIVE[0] += 1
        if KEEPALIVE[0] % 6 == 0:
            try:
                getconfig(c)
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.5)


def ensure_listener():
    with LOCK:
        if LISTENER_STARTED[0]:
            return
        LISTENER_STARTED[0] = True
        t = threading.Thread(target=listener, daemon=True)
        t.start()


PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>开播微信通道</title>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#0f1115;color:#e6e8ee;font:15px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.card{width:min(520px,92vw);background:#171a21;border:1px solid #23262f;border-radius:18px;padding:28px}
h1{font-size:19px;margin:0 0 4px}p.sub{color:#8b93a7;margin:0 0 20px;font-size:13px}
#qr{background:#fff;border-radius:14px;padding:14px;width:260px;height:260px;margin:0 auto 16px;display:flex;
align-items:center;justify-content:center}
#qrimg{width:100%;height:100%;object-fit:contain}
.state{text-align:center;font-size:13px;color:#8b93a7;min-height:22px}
.ok{color:#4ade80}.warn{color:#fbbf24}.err{color:#f87171}
.btn{display:block;width:100%;margin-top:16px;padding:11px;border-radius:11px;border:0;cursor:pointer;
background:#3b4ef8;color:#fff;font-size:14px;font-weight:600}
.btn.ghost{background:#20242e;color:#c7ccda}
.row{display:flex;gap:10px}.row .btn{margin-top:16px}
code{background:#11141a;padding:2px 6px;border-radius:5px;font-size:12px;color:#9aa3b8}
</style></head><body><div class="card">
<h1>开播微信通道</h1>
<p class="sub">用一个微信扫下面的二维码，绑定后这个号专门接收开播提醒</p>
<div id="qr"><div id="qrbox"></div></div>
<div class="state" id="st">正在获取二维码…</div>
<div class="row"><button class="btn ghost" onclick="refresh()">换一张</button>
<button class="btn" id="testbtn" onclick="test()" style="display:none">发条测试消息</button></div>
<p class="sub" style="margin-top:18px">绑定后请在微信里给这个机器人随便发一句话（例如「你好」），
否则它无法主动给你发消息。</p>
</div>
<script src="https://cdn.jsdelivr.net/npm/qrcodejs@1.0.0/qrcode.min.js"></script>
<script>
let cur=null, timer=null;
const st=document.getElementById('st');
function setcls(c,t){st.className='state '+c;st.textContent=t;}
async function refresh(){
  setcls('','正在获取二维码…');
  document.getElementById('qrbox').innerHTML='';
  try{
    const r=await (await fetch('/qr')).json();
    if(!r.url){setcls('err',r.message||'获取失败');return;}
    cur=r.qrcode;
    document.getElementById('qrbox').innerHTML='';
    if(window.QRCode){new QRCode(document.getElementById('qrbox'),{text:r.url,width:230,height:230});}
    else{const i=document.createElement('div');i.style.wordBreak='break-all';i.style.fontSize='11px';
      i.innerHTML='二维码库未加载，用手机浏览器打开：<br>'+r.url;document.getElementById('qrbox').appendChild(i);}
    setcls('warn','等待扫码…');
    clearInterval(timer); timer=setInterval(poll,2000);
  }catch(e){setcls('err','获取失败：'+e);}
}
async function poll(){
  if(!cur)return;
  try{
    const r=await (await fetch('/status?qrcode='+encodeURIComponent(cur))).json();
    if(r.status==='scaned') setcls('warn','已扫码，请在手机上确认…');
    else if(r.status==='expired'){clearInterval(timer);setcls('err','二维码过期，点「换一张」');}
    else if(r.status==='confirmed'){
      clearInterval(timer);cur=null;
      st.className='state ok';
      st.textContent='✅ 绑定成功，现在去微信给机器人发一句话激活';
      document.getElementById('testbtn').style.display='block';
    }
  }catch(e){}
}
async function test(){
  const r=await (await fetch('/push?text='+encodeURIComponent('开播微信通道测试 ✅')+'&token=__TOKEN__')).json();
  if(r.ok) setcls('ok','测试消息已发出，看看微信');
  else setcls('err','发送失败：'+(r.error||''));
}
refresh();
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    server_version = "wx-live/1.0"

    def _send(self, code, obj, ctype="application/json; charset=utf-8"):
        data = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _auth(self, q):
        if not TOKEN:
            return True
        return (self.headers.get("X-Push-Token") or (q.get("token") or [""])[0]) == TOKEN

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/":
            return self._send(200, PAGE.replace("__TOKEN__", TOKEN).encode(), "text/html; charset=utf-8")
        if u.path == "/qr":
            try:
                raw = api("ilink/bot/get_bot_qrcode?bot_type=3", None, method="GET", timeout=20)
                r = json.loads(raw)
                return self._send(200, {"qrcode": r.get("qrcode"), "url": r.get("qrcode_img_content")})
            except Exception as e:  # noqa: BLE001
                return self._send(500, {"message": "获取二维码失败：%s" % e})
        if u.path == "/status":
            qr = (q.get("qrcode") or [""])[0]
            if not qr:
                return self._send(400, {"status": "error", "message": "missing qrcode"})
            try:
                raw = api("ilink/bot/get_qrcode_status?qrcode=" + urllib.parse.quote(qr), None,
                          method="GET", timeout=40, extra={"iLink-App-ClientVersion": "1"})
                r = json.loads(raw)
            except Exception:  # noqa: BLE001
                return self._send(200, {"status": "wait"})
            if r.get("status") == "confirmed":
                creds = {"enabled": True,
                         "bot_token": r.get("bot_token"),
                         "account_id": r.get("ilink_bot_id"),
                         "base_url": r.get("baseurl") or BASE,
                         "owner_user_id": r.get("ilink_user_id"),
                         "connected_at": datetime.now(TZ).isoformat(timespec="seconds")}
                save(CREDS, creds)
                if not os.path.exists(STATE):
                    save(STATE, {"get_updates_buf": "", "context_tokens": {}})
                ensure_listener()
                return self._send(200, {"status": "confirmed", "owner": r.get("ilink_user_id")})
            return self._send(200, {"status": r.get("status") or "wait"})
        if u.path == "/health":
            c = load(CREDS)
            st = load(STATE)
            owner = c.get("owner_user_id")
            return self._send(200, {"ok": True, "bound": bool(c.get("bot_token")),
                                    "owner": owner,
                                    "has_context": bool((st.get("context_tokens") or {}).get(owner))})
        if u.path == "/push":
            if not self._auth(q):
                return self._send(401, {"ok": False, "error": "bad token"})
            text = (q.get("text") or [""])[0]
            if not text:
                return self._send(400, {"ok": False, "error": "missing text"})
            return self._send(200, push(text))
        return self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/unbind":
            for f in (CREDS, STATE):
                try:
                    os.remove(f)
                except Exception:  # noqa: BLE001
                    pass
            return self._send(200, {"ok": True})
        if u.path != "/push":
            return self._send(404, {"ok": False, "error": "not found"})
        if not self._auth(q):
            return self._send(401, {"ok": False, "error": "bad token"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n).decode() or "{}") if n else {}
        except Exception as e:  # noqa: BLE001
            return self._send(400, {"ok": False, "error": "bad json %s" % e})
        text = (data.get("text") or data.get("msg") or "").strip()
        if not text:
            return self._send(400, {"ok": False, "error": "missing text"})
        return self._send(200, push(text))

    def log_message(self, fmt, *a):
        print("[%s] %s" % (datetime.now(TZ).strftime("%H:%M:%S"), fmt % a), flush=True)


if __name__ == "__main__":
    print("wx-live on 0.0.0.0:%d, token=%s" % (PORT, "set" if TOKEN else "none"), flush=True)
    if bound():
        ensure_listener()
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()