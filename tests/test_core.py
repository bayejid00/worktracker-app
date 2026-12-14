import datetime as dt
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

TMP = tempfile.mkdtemp()
os.environ["WT_HOME"] = TMP
os.environ["HOME"] = TMP   # isolate global git config too
os.environ["ASANA_TOKEN"] = "test-token"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import core  # noqa: E402

DAY = dt.date(2026, 12, 14)
NOW = dt.datetime(2026, 12, 14, 17, 30)


def utc(local_hm):
    h, m = local_hm.split(":")
    return dt.datetime(2026, 12, 14, int(h), int(m)).astimezone().astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakeAsana(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        assert self.headers["Authorization"] == "Bearer test-token"
        path = self.path.split("?")[0]
        data = {"data": []}
        if path == "/users/me":
            data = {"data": {"gid": "111", "name": "Bayejid", "workspaces": [{"gid": "w1", "name": "Techearty"}]}}
        elif path == "/tasks":
            data = {"data": [
                {"gid": "t1", "name": "Fix gallery lightbox", "completed": True, "completed_at": utc("14:00"),
                 "permalink_url": "https://app.asana.com/0/1/t1", "projects": [{"name": "Reno Gallery"}]},
                {"gid": "t2", "name": "Update readme notice", "completed": False, "projects": []},
            ]}
        elif path == "/tasks/t1/stories":
            data = {"data": [
                {"gid": "s1", "created_at": utc("13:50"), "created_by": {"gid": "111"}, "resource_subtype": "comment_added", "text": "Fixed, testing now"},
                {"gid": "s2", "created_at": utc("14:00"), "created_by": {"gid": "111"}, "resource_subtype": "marked_complete"},
                {"gid": "s3", "created_at": utc("14:05"), "created_by": {"gid": "999"}, "resource_subtype": "comment_added", "text": "someone else"},
                {"gid": "s0", "created_at": utc("07:00"), "created_by": {"gid": "111"}, "resource_subtype": "comment_added", "text": "before window"},
            ]}
        elif path == "/tasks/t2/stories":
            data = {"data": [{"gid": "s4", "created_at": utc("15:10"), "created_by": {"gid": "111"}, "resource_subtype": "due_date_changed"}]}
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)


def sh(*a, cwd=None, env=None):
    subprocess.run(a, cwd=cwd, check=True, capture_output=True, env=env)


class CoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        core.WL.mkdir(parents=True, exist_ok=True)
        cls.srv = http.server.HTTPServer(("127.0.0.1", 0), FakeAsana)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["WT_ASANA_BASE"] = "http://127.0.0.1:{}".format(cls.srv.server_port)

    def test_redact(self):
        self.assertNotIn("abc123", core.redact("curl -H 'Authorization: Bearer abc123' x"))
        self.assertNotIn("hunter2", core.redact("mysql --password hunter2 db"))
        self.assertNotIn("hunter2", core.redact("API_TOKEN=hunter2 npm run build"))
        self.assertNotIn("p4ss", core.redact("git clone https://me:p4ss@github.com/x/y.git"))
        self.assertIn("npm run build", core.redact("API_TOKEN=hunter2 npm run build"))

    def test_past_tense(self):
        self.assertEqual(core.past_tense("fix: video not playing in editor"), "Fixed video not playing in editor")
        self.assertEqual(core.past_tense("Fix YouTube videos not playing"), "Fixed YouTube videos not playing")
        self.assertEqual(core.past_tense("add lightbox option (#12)"), "Added lightbox option")

    def test_asana_poll_and_dedupe(self):
        s = core.load_settings()
        n = core.poll_asana(s, now=NOW)
        # comment s1, complete s2, due date s4  (other user's + pre-window story ignored)
        self.assertEqual(n, 3)
        self.assertEqual(core.poll_asana(s, now=NOW), 0)          # second poll adds nothing
        ev = core.read_asana(DAY, *core.window_for(DAY, s, NOW))
        self.assertEqual(sorted(e["kind"] for e in ev), ["comment_added", "due_date_changed", "marked_complete"])

    def test_terminal_and_meetings_and_report(self):
        s = core.load_settings()
        # terminal log as the zsh hook writes it
        repo = Path(TMP) / "Sites" / "reno-gallery"
        repo.mkdir(parents=True)
        env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@x.io", GIT_COMMITTER_NAME="T", GIT_COMMITTER_EMAIL="t@x.io")
        sh("git", "init", "-q", cwd=repo, env=env)
        sh("git", "config", "user.email", "t@x.io", cwd=repo)
        sh("git", "config", "user.name", "T", cwd=repo)
        subprocess.run(["git", "config", "--global", "user.email", "t@x.io"], check=True)
        for i, msg in enumerate(["fix: lightbox not closing on mobile", "Add caption option", "Bump version to 2.4.1"]):
            (repo / "f{}.php".format(i)).write_text("x")
            sh("git", "add", ".", cwd=repo, env=env)
            d = "2026-12-14T1{}:00:00".format(i + 1)
            sh("git", "commit", "-q", "-m", msg, "--date", d, cwd=repo, env=dict(env, GIT_COMMITTER_DATE=d))
        sh("git", "tag", "-a", "2.4.1", "-m", "r", cwd=repo, env=dict(env, GIT_COMMITTER_DATE="2026-12-14T13:30:00"))
        # git_activity skips repos whose .git files are older than the window start (09:00);
        # pin their mtimes to NOW so the test does not depend on the real time of day.
        for p in ("logs/HEAD", "index"):
            os.utime(repo / ".git" / p, (NOW.timestamp(), NOW.timestamp()))
        (core.WL / ".repos.json").write_text(json.dumps([str(repo)]))

        core.p_terminal(DAY).parent.mkdir(parents=True, exist_ok=True)
        core.p_terminal(DAY).write_text(
            "09:10\t0\t1\t{r}\tls\n"
            "10:15\t0\t12\t{r}\tvendor/bin/phpcs --standard=WordPress .\n"
            "13:40\t0\t3\t{r}\tsvn ci -m 'Release 2.4.1' --password hunter2\n"
            "07:30\t0\t1\t{r}\tgit push\n".format(r=repo))   # before 09:00 -> must be excluded
        # activity samples incl. a Teams call
        core.p_activity(DAY).parent.mkdir(parents=True, exist_ok=True)
        lines = ["10:00\tMSTeams\tChat | Rafi | Techearty"]
        lines += ["15:{:02d}\tMSTeams\tDaily standup meeting | Microsoft Teams".format(m) for m in range(0, 12)]
        lines += ["16:00\tGoogle Chrome\tAttendence Sheet | https://docs.google.com/spreadsheets/d/1/edit"]
        core.p_activity(DAY).write_text("\n".join(lines) + "\n")
        core.add_note("Reviewed Asana ticket #42 with Rafi", now=dt.datetime(2026, 12, 14, 12, 0))
        core.add_note("plan: start pro plugin QC", now=dt.datetime(2026, 12, 14, 12, 5))
        core.poll_asana(s, now=NOW)

        data = core.build_entries(DAY, s, NOW)
        report = core.format_report(DAY, data)
        print("\n" + report)
        self.assertTrue(report.startswith("**End of Day (EOD) Report – Monday, Dec 14, 2026**"))
        self.assertIn("1. **Reno Gallery (2.4.1)**", report)
        self.assertIn("Released 2.4.1 to WordPress.org (trunk + tag)", report)
        self.assertIn("Fixed lightbox not closing on mobile", report)
        self.assertIn("Added caption option", report)
        self.assertNotIn("Bumped", report)
        self.assertIn("Ran code checks (", report)
        self.assertIn("phpcs", report)
        self.assertIn("Asana tasks", report)
        self.assertIn("Completed \"Fix gallery lightbox\"", report)
        self.assertIn("Attended Daily standup meeting (12 min)", report)
        self.assertIn("Reviewed Asana ticket #42 with Rafi", report)
        self.assertIn("**Next Day Plan**", report)
        self.assertIn("- start pro plugin QC", report)
        self.assertIn("**Collaboration:** worked with team members as expected.", report)
        self.assertNotIn("hunter2", core.extras_digest(DAY, data, s))
        self.assertNotIn("git push", core.extras_digest(DAY, data, s))      # 07:30 is outside the window
        path = core.write_eod(DAY, NOW)
        self.assertIn("Draft notes", path.read_text())
        self.assertNotIn("Draft notes", core.report_only(path))

    def test_hook_install_remove(self):
        core.ZSHRC.write_text("export A=1\n")
        core.install_hook()
        self.assertTrue(core.hook_installed())
        core.install_hook()
        self.assertEqual(core.ZSHRC.read_text().count(core.HOOK_BEGIN), 1)
        core.remove_hook()
        self.assertFalse(core.hook_installed())
        self.assertEqual(core.ZSHRC.read_text().strip(), "export A=1")

    def test_tracking_flag(self):
        core.set_tracking(True)
        self.assertTrue(core.is_tracking())
        core.set_tracking(False)
        self.assertFalse(core.is_tracking())


if __name__ == "__main__":
    unittest.main(verbosity=2)
