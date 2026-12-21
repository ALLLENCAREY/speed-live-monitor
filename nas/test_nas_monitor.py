import json
import os
import socket
import tempfile
import unittest
import urllib.error
from unittest import mock

import nas_monitor as nm


def _page(pr=None, data=None, canonical=None):
    parts = ["<html><head>"]
    if canonical is not None:
        parts.append('<link rel="canonical" href="%s">' % canonical)
    parts.append("</head><body>")
    if pr is not None:
        parts.append("<script>var ytInitialPlayerResponse = %s;</script>" % json.dumps(pr))
    if data is not None:
        parts.append("<script>var ytInitialData = %s;</script>" % json.dumps(data))
    parts.append("</body></html>")
    return "\n".join(parts)


class ParseYtLiveTest(unittest.TestCase):
    def test_normal_live_page(self):
        html = _page(
            canonical="https://www.youtube.com/watch?v=ol9DSmr-ipU",
            pr={
                "playabilityStatus": {"status": "OK"},
                "videoDetails": {
                    "videoId": "ol9DSmr-ipU",
                    "title": "irl stream in Japan",
                    "isLive": True,
                    "isUpcoming": False,
                },
                "microformat": {
                    "playerMicroformatRenderer": {
                        "liveBroadcastDetails": {
                            "isLiveNow": True,
                            "startTimestamp": "2026-12-20T05:40:00+00:00",
                        }
                    }
                },
            },
        )
        res = nm.parse_yt_live(html, "@IShowSpeed")
        self.assertTrue(res["live"])
        self.assertEqual(res["video_id"], "ol9DSmr-ipU")
        self.assertEqual(res["title"], "irl stream in Japan")
        self.assertEqual(res["url"], "https://www.youtube.com/watch?v=ol9DSmr-ipU")

    def test_upcoming_stream_is_not_live(self):
        html = _page(
            canonical="https://www.youtube.com/watch?v=VnK2QEnDGjw",
            pr={
                "playabilityStatus": {"status": "LIVE_STREAM_OFFLINE"},
                "videoDetails": {
                    "videoId": "VnK2QEnDGjw",
                    "title": "TOKYO stream",
                    "isUpcoming": True,
                },
                "microformat": {
                    "playerMicroformatRenderer": {
                        "liveBroadcastDetails": {
                            "isLiveNow": False,
                            "startTimestamp": "2026-12-20T23:30:00+00:00",
                        }
                    }
                },
            },
            data={
                "currentVideoEndpoint": {"watchEndpoint": {"videoId": "VnK2QEnDGjw"}},
                "playerOverlays": {
                    "playerOverlayRenderer": {
                        "liveIndicatorText": {"simpleText": "ライブ"},
                        "videoDetails": {
                            "playerOverlayVideoDetailsRenderer": {
                                "title": {"simpleText": "TOKYO stream"},
                                "subtitle": {
                                    "runs": [
                                        {"text": "IShowSpeed"},
                                        {"text": "14,885 人が待機しています"},
                                    ]
                                },
                            }
                        },
                    }
                },
            },
        )
        self.assertEqual(nm.parse_yt_live(html, "@IShowSpeed"), {"live": False})

    def test_blocked_live_ignores_sidebar_upcoming_keywords(self):
        html = _page(
            canonical="undefined",
            pr={"playabilityStatus": {"status": "LOGIN_REQUIRED"}},
            data={
                "currentVideoEndpoint": {"watchEndpoint": {"videoId": "ol9DSmr-ipU"}},
                "contents": {
                    "twoColumnWatchNextResults": {
                        "results": {
                            "results": {
                                "contents": [
                                    {
                                        "videoPrimaryInfoRenderer": {
                                            "viewCount": {
                                                "videoViewCountRenderer": {"isLive": True}
                                            },
                                            "dateText": {"simpleText": "Started streaming 1 hour ago"},
                                        }
                                    }
                                ]
                            }
                        },
                        "secondaryResults": {
                            "recommended": {
                                "upcomingEventData": {"startTime": "1799999999"},
                                "scheduledStartTime": "1799999999",
                                "startTimestamp": "2026-12-21T00:00:00+00:00",
                            }
                        },
                    }
                },
                "playerOverlays": {
                    "playerOverlayRenderer": {
                        "liveIndicatorText": {"simpleText": "ライブ"},
                        "videoDetails": {
                            "playerOverlayVideoDetailsRenderer": {
                                "title": {"simpleText": "MORIOKA LIVE"},
                                "subtitle": {
                                    "runs": [
                                        {"text": "IShowSpeed"},
                                        {"text": "57,075 人が視聴中"},
                                    ]
                                },
                            }
                        },
                    }
                },
            },
        )
        res = nm.parse_yt_live(html, "@IShowSpeed")
        self.assertTrue(res["live"])
        self.assertEqual(res["video_id"], "ol9DSmr-ipU")
        self.assertEqual(res["title"], "MORIOKA LIVE")

    def test_blocked_waiting_subtitle_is_not_live(self):
        html = _page(
            canonical="undefined",
            pr={"playabilityStatus": {"status": "LOGIN_REQUIRED"}},
            data={
                "currentVideoEndpoint": {"watchEndpoint": {"videoId": "VnK2QEnDGjw"}},
                "playerOverlays": {
                    "playerOverlayRenderer": {
                        "liveIndicatorText": {"simpleText": "ライブ"},
                        "videoDetails": {
                            "playerOverlayVideoDetailsRenderer": {
                                "title": {"simpleText": "TOKYO"},
                                "subtitle": {"runs": [{"text": "14,885 人が待機しています"}]},
                            }
                        },
                    }
                },
            },
        )
        self.assertEqual(nm.parse_yt_live(html, "@IShowSpeed"), {"live": False})

    def test_blocked_fallback_id_when_no_current_endpoint(self):
        html = _page(
            canonical="undefined",
            pr={"playabilityStatus": {"status": "LOGIN_REQUIRED"}},
            data={
                "playerOverlays": {
                    "playerOverlayRenderer": {
                        "liveIndicatorText": {"simpleText": "LIVE"},
                        "videoDetails": {
                            "playerOverlayVideoDetailsRenderer": {
                                "title": {"simpleText": "SPEED LIVE"},
                                "subtitle": {"runs": [{"text": "10,000 watching now"}]},
                            }
                        },
                    }
                }
            },
        )
        res = nm.parse_yt_live(html, "@IShowSpeed")
        self.assertTrue(res["live"])
        self.assertEqual(res["video_id"], "blocked:SPEED LIVE")
        self.assertEqual(res["url"], "https://www.youtube.com/@IShowSpeed/live")

    def test_blocked_without_overlay_is_not_live(self):
        # 仅在字符串列表中出现名称、不在 playerOverlays 下时应判未开播
        html = _page(
            canonical="undefined",
            pr={"playabilityStatus": {"status": "LOGIN_REQUIRED"}},
            data={"frameworkUpdates": {"names": ["playerOverlayVideoDetailsRenderer"]}},
        )
        self.assertEqual(nm.parse_yt_live(html, "@IShowSpeed"), {"live": False})

    def test_normal_page_with_live_flag_missing_returns_false(self):
        html = _page(
            canonical="https://www.youtube.com/watch?v=abcDEF12345",
            pr={
                "playabilityStatus": {"status": "OK"},
                "videoDetails": {"videoId": "abcDEF12345", "title": "Old VOD", "isLive": False},
            },
        )
        self.assertEqual(nm.parse_yt_live(html, "@IShowSpeed"), {"live": False})


class ParseWxReplyTest(unittest.TestCase):
    def test_valid_message_id_ok(self):
        self.assertTrue(nm.parse_wx_reply('{"message_id": 12345}'))
        self.assertTrue(nm.parse_wx_reply('{"ret": 0, "message_id": "abc"}'))

    def test_missing_ret_and_message_id_is_failure(self):
        self.assertFalse(nm.parse_wx_reply('{"foo": "bar"}'))
        self.assertFalse(nm.parse_wx_reply("{}"))
        self.assertFalse(nm.parse_wx_reply('{"errcode": -1, "errmsg": "boom"}'))

    def test_nonzero_ret_or_bad_json_is_failure(self):
        self.assertFalse(nm.parse_wx_reply('{"ret": -2, "errmsg": "prepare failed"}'))
        self.assertFalse(nm.parse_wx_reply('{"ret": -2, "message_id": 1}'))
        self.assertFalse(nm.parse_wx_reply("<html>502</html>"))


class StateAndCheckTest(unittest.TestCase):
    def test_load_state_corrupt_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "state.json")
            with open(p, "w", encoding="utf-8") as f:
                f.write("{broken json")
            with mock.patch.object(nm, "STATE", p):
                self.assertIsNone(nm.load_state())

    def test_load_state_missing_returns_empty_dict(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "missing.json")
            with mock.patch.object(nm, "STATE", p):
                self.assertEqual(nm.load_state(), {})

    def test_offline_debounce_prevents_duplicate_push(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "state.json")
            pushed = []
            state = {
                "@IShowSpeed": {
                    "live": True,
                    "video_id": "ol9DSmr-ipU",
                    "title": "MORIOKA",
                    "offline_streak": 0,
                }
            }
            with (
                mock.patch.object(nm, "STATE", p),
                mock.patch.object(nm, "OFFLINE_THRESHOLD", 2),
                mock.patch.object(nm, "push", side_effect=lambda t: (pushed.append(t) or True, "ok")),
            ):
                # 第 1 次短暂离线：不清空
                with mock.patch.object(nm, "detect_yt", return_value={"live": False}):
                    nm.check("yt:@IShowSpeed", state, dry=False)
                self.assertEqual(state["@IShowSpeed"]["video_id"], "ol9DSmr-ipU")
                self.assertEqual(state["@IShowSpeed"]["offline_streak"], 1)

                # 恢复直播：跳过推送并清零 streak
                with mock.patch.object(
                    nm,
                    "detect_yt",
                    return_value={
                        "live": True,
                        "video_id": "ol9DSmr-ipU",
                        "title": "MORIOKA",
                        "url": "https://www.youtube.com/watch?v=ol9DSmr-ipU",
                    },
                ):
                    nm.check("yt:@IShowSpeed", state, dry=False)
                self.assertEqual(pushed, [])
                self.assertEqual(state["@IShowSpeed"]["offline_streak"], 0)

                # 连续 2 次离线：正式下播清空
                with mock.patch.object(nm, "detect_yt", return_value={"live": False}):
                    nm.check("yt:@IShowSpeed", state, dry=False)
                    nm.check("yt:@IShowSpeed", state, dry=False)
                self.assertFalse(state["@IShowSpeed"]["live"])
                self.assertIsNone(state["@IShowSpeed"]["video_id"])

    def test_blocked_id_dedupes_and_upgrades_to_real_id(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "state.json")
            pushed = []
            state = {
                "@IShowSpeed": {
                    "live": True,
                    "video_id": "blocked:MORIOKA",
                    "title": "MORIOKA",
                    "offline_streak": 0,
                }
            }
            with (
                mock.patch.object(nm, "STATE", p),
                mock.patch.object(nm, "push", side_effect=lambda t: (pushed.append(t) or True, "ok")),
                mock.patch.object(
                    nm,
                    "detect_yt",
                    return_value={
                        "live": True,
                        "video_id": "ol9DSmr-ipU",
                        "title": "MORIOKA",
                        "url": "https://www.youtube.com/watch?v=ol9DSmr-ipU",
                    },
                ),
            ):
                nm.check("yt:@IShowSpeed", state, dry=False)
            self.assertEqual(pushed, [])
            self.assertEqual(state["@IShowSpeed"]["video_id"], "ol9DSmr-ipU")

    def test_push_urlerror_falls_back_while_read_timeout_assumes_sent(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "wechat_live.json"), "w", encoding="utf-8") as f:
                json.dump({"bot_token": "x", "owner_user_id": "u"}, f)
            with open(os.path.join(td, "wechat_live_state.json"), "w", encoding="utf-8") as f:
                json.dump({"last_user_id": "u", "context_tokens": {"u": "ctx"}}, f)

            class _Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    pass

                def read(self):
                    return b'{"message_id": "m1"}'

            calls = []

            def fake_open_urlerr(req, timeout=20):
                calls.append(req.full_url)
                if "127.0.0.1:8896" in req.full_url:
                    raise urllib.error.URLError(socket.timeout("connect timed out"))
                return _Resp()

            class _Op:
                def __init__(self, fn):
                    self._fn = fn

                def open(self, req, timeout=20):
                    return self._fn(req, timeout=timeout)

            with (
                mock.patch.object(nm, "HERE", td),
                mock.patch.object(nm, "op", return_value=_Op(fake_open_urlerr)),
            ):
                ok, _ = nm.push("hello")
            self.assertTrue(ok)
            self.assertTrue(any("127.0.0.1:8896" in u for u in calls))
            self.assertTrue(any("sendmessage" in u for u in calls))

            calls2 = []

            def fake_open_read_to(req, timeout=20):
                calls2.append(req.full_url)
                raise socket.timeout("read timed out")

            with (
                mock.patch.object(nm, "HERE", td),
                mock.patch.object(nm, "op", return_value=_Op(fake_open_read_to)),
            ):
                ok2, detail2 = nm.push("hello")
            self.assertTrue(ok2)
            self.assertEqual(detail2, "timeout-assumed-sent")
            self.assertEqual(len(calls2), 1)


if __name__ == "__main__":
    unittest.main()


class PushFailAlertTest(unittest.TestCase):
    def _cfg(self, td):
        cfg = os.path.join(td, "notify_config.json")
        with open(cfg, "w", encoding="utf-8") as f:
            json.dump({"smtp": {"host": "smtp.example.com", "port": 465,
                                "user": "u@example.com", "pass": "pw",
                                "to": "to@example.com"}}, f)
        return cfg

    def test_failure_sends_email_once_until_success(self):
        with tempfile.TemporaryDirectory() as td:
            alert = os.path.join(td, "alert_state.json")
            cfg = self._cfg(td)
            sent = []

            class FakeSMTP:
                def __init__(self, host, port, timeout=30):
                    sent.append(("connect", host, port))

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    pass

                def login(self, u, p):
                    sent.append(("login", u, p))

                def send_message(self, msg):
                    sent.append(("send", msg["From"], msg["To"], msg["Subject"]))

            with (mock.patch.object(nm, "ALERT_STATE_FILE", alert),
                  mock.patch.object(nm, "NOTIFY_CONFIG", cfg),
                  mock.patch.object(nm.smtplib, "SMTP_SSL", FakeSMTP)):
                nm.alert_push_failure("errcode -14")
                nm.alert_push_failure("errcode -14")
            sends = [s for s in sent if s[0] == "send"]
            self.assertEqual(len(sends), 1, "同一故障未恢复前只应告警一次")
            self.assertEqual(sends[0][2], "to@example.com")
            # 推送恢复（清除标记）后再次失败，应重新告警
            with mock.patch.object(nm, "ALERT_STATE_FILE", alert):
                nm.clear_push_alert()
            with (mock.patch.object(nm, "ALERT_STATE_FILE", alert),
                  mock.patch.object(nm, "NOTIFY_CONFIG", cfg),
                  mock.patch.object(nm.smtplib, "SMTP_SSL", FakeSMTP)):
                nm.alert_push_failure("errcode -14")
            sends = [s for s in sent if s[0] == "send"]
            self.assertEqual(len(sends), 2, "恢复后再次故障应重新告警")

    def test_no_config_no_crash_no_send(self):
        with tempfile.TemporaryDirectory() as td:
            alert = os.path.join(td, "alert_state.json")
            with (mock.patch.object(nm, "ALERT_STATE_FILE", alert),
                  mock.patch.object(nm, "NOTIFY_CONFIG", os.path.join(td, "missing.json"))):
                self.assertFalse(nm.alert_push_failure("boom"))
            self.assertFalse(os.path.exists(alert), "没发出去就不应标记已告警")

    def test_smtp_error_does_not_mark_alerted(self):
        with tempfile.TemporaryDirectory() as td:
            alert = os.path.join(td, "alert_state.json")
            cfg = self._cfg(td)

            def boom(host, port, timeout=30):
                raise OSError("smtp down")

            with (mock.patch.object(nm, "ALERT_STATE_FILE", alert),
                  mock.patch.object(nm, "NOTIFY_CONFIG", cfg),
                  mock.patch.object(nm.smtplib, "SMTP_SSL", boom)):
                self.assertFalse(nm.alert_push_failure("errcode -14"))
            self.assertFalse(os.path.exists(alert), "邮件没发出去就不应标记已告警")

    def test_check_failure_alerts_and_success_clears(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "state.json")
            alert = os.path.join(td, "alert_state.json")
            calls = []
            state = {}
            live = {"live": True, "video_id": "v1", "title": "T", "url": "u"}
            with (mock.patch.object(nm, "STATE", p),
                  mock.patch.object(nm, "ALERT_STATE_FILE", alert),
                  mock.patch.object(nm, "detect_yt", return_value=live),
                  mock.patch.object(nm, "alert_push_failure",
                                    side_effect=lambda d: calls.append(("alert", d)) or True),
                  mock.patch.object(nm, "clear_push_alert",
                                    side_effect=lambda: calls.append(("clear",))),
                  mock.patch.object(nm, "push", return_value=(False, "errcode -14"))):
                nm.check("yt:@IShowSpeed", state, dry=False)
            self.assertIn(("alert", "errcode -14"), calls)
            with (mock.patch.object(nm, "STATE", p),
                  mock.patch.object(nm, "ALERT_STATE_FILE", alert),
                  mock.patch.object(nm, "detect_yt", return_value=live),
                  mock.patch.object(nm, "alert_push_failure",
                                    side_effect=lambda d: calls.append(("alert", d)) or True),
                  mock.patch.object(nm, "clear_push_alert",
                                    side_effect=lambda: calls.append(("clear",))),
                  mock.patch.object(nm, "push", return_value=(True, "ok"))):
                nm.check("yt:@IShowSpeed", state, dry=False)
            self.assertIn(("clear",), calls)
            self.assertEqual(state["@IShowSpeed"]["video_id"], "v1")

class ChannelFallbackTest(unittest.TestCase):
    def _mk(self, td):
        app = os.path.join(td, "app")
        os.makedirs(app)
        with open(os.path.join(app, "wechat.json"), "w", encoding="utf-8") as f:
            json.dump({"bot_token": "agy-token", "owner_user_id": "u"}, f)
        with open(os.path.join(app, "wechat-state.json"), "w", encoding="utf-8") as f:
            json.dump({"last_user_id": "u", "context_tokens": {"u": "ctx-agy"}}, f)
        with open(os.path.join(td, "wechat_live.json"), "w", encoding="utf-8") as f:
            json.dump({"bot_token": "live-token", "owner_user_id": "u"}, f)
        with open(os.path.join(td, "wechat_live_state.json"), "w", encoding="utf-8") as f:
            json.dump({"last_user_id": "u", "context_tokens": {"u": "ctx-live"}}, f)
        return app

    def _fake_op(self, send_results):
        calls = []

        class _Resp:
            def __init__(self, payload):
                self._p = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def read(self):
                return self._p

        def fake_open(req, timeout=20):
            url = req.full_url
            calls.append(url)
            if "127.0.0.1:8896" in url:
                raise urllib.error.URLError(socket.timeout("connect timed out"))
            if "getconfig" in url:
                return _Resp(b'{"typing_ticket": "t1"}')
            if "sendtyping" in url:
                return _Resp(b"{}")
            if "sendmessage" in url:
                auth = req.get_header("Authorization") or ""
                calls.append("AUTH=" + auth)
                for token_part, payload in send_results:
                    if token_part in auth:
                        return _Resp(payload)
                return _Resp(b'{"errcode": -14, "errmsg": "session timeout"}')
            raise AssertionError("unexpected url " + url)

        class _Op:
            def open(self, req, timeout=20):
                return fake_open(req, timeout=timeout)

        return _Op(), calls

    def test_8896_down_prefers_antigravity_direct(self):
        with tempfile.TemporaryDirectory() as td:
            app = self._mk(td)
            opx, calls = self._fake_op([("agy-token", b'{"message_id": "m1"}')])
            with (mock.patch.object(nm, "HERE", td),
                  mock.patch.object(nm, "APP", app),
                  mock.patch.object(nm, "op", return_value=opx)):
                ok, _ = nm.push("hello")
            self.assertTrue(ok)
            auths = [c for c in calls if c.startswith("AUTH=")]
            self.assertEqual(auths, ["AUTH=Bearer agy-token"],
                             "8896 挂后应优先用反重力凭证直连")

    def test_agy_dead_falls_through_to_wx_live(self):
        with tempfile.TemporaryDirectory() as td:
            app = self._mk(td)
            opx, calls = self._fake_op([("agy-token", b'{"errcode": -14, "errmsg": "session timeout"}'),
                                        ("live-token", b'{"message_id": "m2"}')])
            with (mock.patch.object(nm, "HERE", td),
                  mock.patch.object(nm, "APP", app),
                  mock.patch.object(nm, "op", return_value=opx)):
                ok, _ = nm.push("hello")
            self.assertTrue(ok)
            auths = [c for c in calls if c.startswith("AUTH=")]
            self.assertEqual(auths, ["AUTH=Bearer agy-token", "AUTH=Bearer live-token"],
                             "反重力挂后应继续尝试 wx_live 凭证")

    def test_all_channels_dead_returns_false(self):
        with tempfile.TemporaryDirectory() as td:
            app = self._mk(td)
            opx, calls = self._fake_op([])
            with (mock.patch.object(nm, "HERE", td),
                  mock.patch.object(nm, "APP", app),
                  mock.patch.object(nm, "op", return_value=opx)):
                ok, detail = nm.push("hello")
            self.assertFalse(ok)
            self.assertTrue(detail)