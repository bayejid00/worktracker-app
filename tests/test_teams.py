import datetime as dt, http.server, json, os, sys, tempfile, threading, unittest, urllib.parse
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ["WT_HOME"] = TMP
os.environ["HOME"] = TMP
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import core  # noqa: E402

DAY, NOW = dt.date(2026, 12, 14), dt.datetime(2026, 12, 14, 17, 30)
KC = {}
core._kc_set = lambda svc, val: KC.__setitem__(svc, val)
core._kc_get = lambda svc: KC.get(svc)


def utc(hm):
    h, m = hm.split(":")
    return dt.datetime(2026, 12, 14, int(h), int(m)).astimezone().astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.0000000")


def isoz(hm):
    return utc(hm)[:19] + "Z"


class FakeMS(http.server.BaseHTTPRequestHandler):
    polls = 0
    def log_message(self, *a): pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b)

    def do_POST(self):
        body = urllib.parse.parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if self.path.endswith("/devicecode"):
            return self._send(200, {"device_code": "DC", "user_code": "ABCD-1234", "verification_uri": "https://microsoft.com/devicelogin",
                                    "interval": 0, "expires_in": 60})
        grant = body["grant_type"][0]
        if grant.endswith("device_code"):
            FakeMS.polls += 1
            if FakeMS.polls < 2:
                return self._send(400, {"error": "authorization_pending"})
            return self._send(200, {"access_token": "AT", "refresh_token": "RT1"})
        if body["refresh_token"][0] in ("RT1", "RT2"):
            return self._send(200, {"access_token": "AT2", "refresh_token": "RT2"})
        return self._send(400, {"error": "invalid_grant", "error_description": "AADSTS65001: consent required"})

    def do_GET(self):
        assert self.headers["Authorization"] == "Bearer AT2", self.headers["Authorization"]
        path = urllib.parse.urlparse(self.path).path
        if path == "/v1.0/me":
            return self._send(200, {"id": "ME", "displayName": "Bayejid"})
        if path == "/v1.0/me/calendarView":
            return self._send(200, {"value": [
                {"id": "e1", "subject": "Daily standup", "isCancelled": False, "isOnlineMeeting": True, "isOrganizer": False,
                 "responseStatus": {"response": "accepted"}, "attendees": [{}],
                 "start": {"dateTime": utc("15:00")}, "end": {"dateTime": utc("15:15")}},
                {"id": "e2", "subject": "Design review", "isCancelled": False, "isOnlineMeeting": True, "isOrganizer": False,
                 "responseStatus": {"response": "accepted"}, "attendees": [{}],
                 "start": {"dateTime": utc("11:00")}, "end": {"dateTime": utc("11:30")}},
                {"id": "e3", "subject": "Declined thing", "isCancelled": False, "isOnlineMeeting": True,
                 "responseStatus": {"response": "declined"}, "attendees": [{}],
                 "start": {"dateTime": utc("12:00")}, "end": {"dateTime": utc("12:30")}}]})
        if path == "/v1.0/me/chats":
            return self._send(200, {"value": [
                {"id": "c1", "chatType": "oneOnOne", "topic": None, "lastMessagePreview": {"createdDateTime": isoz("16:00")},
                 "members": [{"userId": "ME", "displayName": "Bayejid"}, {"userId": "U2", "displayName": "Rafi Khan"}]},
                {"id": "c2", "chatType": "group", "topic": "WP Support", "lastMessagePreview": {"createdDateTime": isoz("10:00")}, "members": []},
                {"id": "c3", "chatType": "oneOnOne", "lastMessagePreview": {"createdDateTime": isoz("06:00")}, "members": []}]})
        if path == "/v1.0/me/chats/c1/messages":
            return self._send(200, {"value": [
                {"id": "m1", "messageType": "message", "createdDateTime": isoz("16:00"), "from": {"user": {"id": "ME"}}, "body": {"content": "<p>Sent the <b>zip</b>, token=abc123</p>"}},
                {"id": "m2", "messageType": "message", "createdDateTime": isoz("15:50"), "from": {"user": {"id": "U2"}}, "body": {"content": "thanks"}},
                {"id": "m3", "messageType": "message", "createdDateTime": isoz("14:00"), "from": {"user": {"id": "ME"}}, "body": {"content": "second msg"}},
                {"id": "m0", "messageType": "message", "createdDateTime": isoz("06:00"), "from": {"user": {"id": "ME"}}, "body": {"content": "before window"}}]})
        if path == "/v1.0/me/chats/c2/messages":
            return self._send(200, {"value": [
                {"id": "m4", "messageType": "message", "createdDateTime": isoz("10:00"), "from": {"user": {"id": "ME"}}, "body": {"content": "on it"}},
                {"id": "sys", "messageType": "systemEventMessage", "createdDateTime": isoz("09:00"), "from": None, "body": {"content": ""}}]})
        self._send(404, {})


class TeamsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        core.WL.mkdir(parents=True, exist_ok=True)
        cls.srv = http.server.HTTPServer(("127.0.0.1", 0), FakeMS)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:{}".format(cls.srv.server_port)
        os.environ["WT_MS_LOGIN_BASE"] = base + "/login"
        os.environ["WT_MS_GRAPH_BASE"] = base + "/v1.0"

    def test_1_signin_and_poll_and_report(self):
        s = core.load_settings()
        s["teams_graph"] = True          # Graph sign-in is off by default
        self.assertFalse(core.ms_signed_in())
        dev = core.ms_device_start(s)
        self.assertEqual(dev["user_code"], "ABCD-1234")
        core.ms_device_finish(s, dev)
        self.assertEqual(KC["worklog-msgraph"], "RT1")
        self.assertTrue(core.ms_signed_in())

        n = core.poll_teams(s, now=NOW)
        self.assertEqual(KC["worklog-msgraph"], "RT2")                 # refresh token rotated + stored
        self.assertEqual(n, 5)    # 2 meetings (declined skipped) + 3 own messages (not others', not old, not system)
        self.assertEqual(core.poll_teams(s, now=NOW), 0)                # dedupe

        ev = core.read_teams(DAY, *core.window_for(DAY, s, NOW))
        msgs = [e for e in ev if e["kind"] == "message"]
        self.assertEqual({e["chat"] for e in msgs}, {"Rafi Khan", "WP Support"})
        # a detected Teams call that overlaps the 15:00 standup only
        core.p_activity(DAY).parent.mkdir(parents=True, exist_ok=True)
        core.p_activity(DAY).write_text("\n".join("15:{:02d}\tMSTeams\tDaily standup meeting | Microsoft Teams".format(m) for m in range(0, 14)) + "\n")
        data = core.build_entries(DAY, s, NOW)
        report = core.format_report(DAY, data)
        print("\n" + report)
        self.assertIn("Attended Daily standup (14 min)", report)
        self.assertNotIn("Design review", report)                       # on calendar, not attended -> only a confirm note
        self.assertTrue(any("Design review" in c for c in data["confirm"]))
        self.assertIn("Messaged Rafi Khan (2 messages)", report)
        self.assertIn("Messaged WP Support (1 message)", report)
        digest = core.extras_digest(DAY, data, s)
        self.assertIn("Sent the zip", digest)
        self.assertNotIn("abc123", digest)                              # secret in own message is masked

    def test_2_consent_error_message(self):
        os.environ["WT_MS_REFRESH"] = "BAD"
        try:
            with self.assertRaises(core.GraphError) as cm:
                core.ms_access_token(core.load_settings())
            self.assertIn("admin must approve", str(cm.exception))
        finally:
            del os.environ["WT_MS_REFRESH"]


if __name__ == "__main__":
    unittest.main(verbosity=2)
