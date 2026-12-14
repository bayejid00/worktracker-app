#!/usr/bin/env python3
"""
WorkTracker - menu-bar app for macOS.

  ○ = off    ● = tracking

Turn it on and it records, into ~/worklog (the same place `wl` uses):
  - app + window/tab titles (Chrome, Safari, MS Teams, Terminal, Warp, VS Code ...)
  - terminal commands (via the zsh hook - install it once from Settings)
  - your Asana activity (via the Asana API - set a token once from Settings)
  - meetings (Teams / Zoom / Google Meet, detected from window titles)
  - git commits and changed files (read from your repos when the EOD is built)

Then "Generate EOD" writes a draft in your eod-report skill's format, and
"Polish with Claude" runs the draft through the Claude Code CLI with that skill.
"""
import datetime as dt
import os
import subprocess
import sys
import threading

import rumps

import core
import version


def notify(title, message):
    try:
        rumps.notification(title, "", message)
    except Exception:
        # Not running inside an app bundle: fall back to osascript.
        msg = message.replace('"', "'")
        subprocess.run(["osascript", "-e", 'display notification "{}" with title "{}"'.format(msg, title)],
                       capture_output=True)


def launcher_args():
    """Command that relaunches this app at login: `open -a WorkTracker.app` when packaged, else python + script."""
    exe = os.path.realpath(sys.executable)
    marker = ".app/Contents/MacOS/"
    if marker in exe:
        return ["/usr/bin/open", "-a", exe.split(marker)[0] + ".app"]
    return [sys.executable, os.path.abspath(__file__)]


class WorkTrackerApp(rumps.App):
    def __init__(self):
        super().__init__("WorkTracker", title="○", quit_button=None)
        self.settings = core.load_settings()
        self.busy = {"eod": False, "claude": False, "asana": False, "sample": False, "teams": False, "ms": False}
        self.asana_error = None
        self.teams_error = None

        self.toggle_item = rumps.MenuItem("Start tracking", callback=self.on_toggle)
        self.status_item = rumps.MenuItem("Not tracking")
        self.status_item.set_callback(None)

        settings_menu = rumps.MenuItem("Settings")
        self.hook_item = rumps.MenuItem("Install terminal hook", callback=self.on_hook)
        self.login_item = rumps.MenuItem("Launch at login", callback=self.on_login)
        self.login_item.state = 1 if core.login_item_enabled() else 0
        for item in (
            rumps.MenuItem("Set Asana token…", callback=self.on_asana_token),
            rumps.MenuItem("Test Asana connection", callback=self.on_asana_test),
            *([None,
               rumps.MenuItem("Sign in to Microsoft Teams…", callback=self.on_ms_signin),
               rumps.MenuItem("Test Teams connection", callback=self.on_ms_test)]
              if self.settings.get("teams_graph") else []),
            None,
            self.hook_item,
            None,
            rumps.MenuItem("EOD auto-draft time…", callback=self.on_eod_time),
            self.login_item,
        ):
            settings_menu.add(item) if item is not None else settings_menu.add(rumps.separator)

        self.menu = [
            self.toggle_item,
            self.status_item,
            None,
            rumps.MenuItem("Add note…", callback=self.on_note),
            rumps.MenuItem("Generate EOD (draft)", callback=self.on_eod),
            rumps.MenuItem("Polish EOD with Claude (eod-report skill)", callback=self.on_claude),
            rumps.MenuItem("Copy last EOD", callback=self.on_copy),
            rumps.MenuItem("Open worklog folder", callback=self.on_open_folder),
            None,
            settings_menu,
            None,
            rumps.MenuItem("WorkTracker v{}".format(version.__version__)),
            rumps.MenuItem("Quit WorkTracker", callback=self.on_quit),
        ]
        self.refresh_hook_item()

        self.sample_timer = rumps.Timer(self.on_sample_tick, self.settings["sample_interval_sec"])
        self.asana_timer = rumps.Timer(self.on_asana_tick, self.settings["asana_poll_sec"])
        self.teams_timer = rumps.Timer(self.on_teams_tick, self.settings["teams_poll_sec"])
        self.tick_timer = rumps.Timer(self.on_tick, 30)   # status text + scheduled EOD
        self.tick_timer.start()

        # A flag left over from a crash would make the zsh hook log while the app thinks it is off.
        if core.is_tracking():
            core.set_tracking(False)

        if self.settings.get("auto_start"):
            # Open at login once by default; unticking "Launch at login" is remembered.
            if not self.settings.get("login_item_set") and not core.login_item_enabled():
                try:
                    core.set_login_item(True, launcher_args())
                    self.login_item.state = 1
                except Exception:
                    pass
            if not self.settings.get("login_item_set"):
                self.settings["login_item_set"] = True
                core.set_setting("login_item_set", True)
            self.start_tracking(announce=False)

    # ---- helpers ---------------------------------------------------------------------------

    def run_bg(self, key, fn, done=None):
        if self.busy.get(key):
            return
        self.busy[key] = True

        def worker():
            try:
                res = fn()
                if done:
                    done(res, None)
            except Exception as exc:       # noqa: BLE001 - surface any failure to the user
                if done:
                    done(None, exc)
            finally:
                self.busy[key] = False

        threading.Thread(target=worker, daemon=True).start()

    def refresh_hook_item(self):
        self.hook_item.title = "Remove terminal hook" if core.hook_installed() else "Install terminal hook"

    def refresh_status(self):
        self.title = "●" if core.is_tracking() else "○"
        self.toggle_item.title = "Stop tracking" if core.is_tracking() else "Start tracking"
        text = core.status_summary()
        if self.asana_error and core.is_tracking():
            text += " · Asana: " + self.asana_error
        if self.teams_error and core.is_tracking():
            text += " · Teams: " + self.teams_error[:60]
        self.status_item.title = text

    # ---- tracking toggle -------------------------------------------------------------------

    def on_toggle(self, _):
        if core.is_tracking():
            core.set_tracking(False)
            self.sample_timer.stop()
            self.asana_timer.stop()
            self.teams_timer.stop()
            self.refresh_status()
            notify("WorkTracker", "Tracking stopped.")
            return
        self.start_tracking()

    def start_tracking(self, announce=True):
        core.set_tracking(True)
        self.settings = core.load_settings()
        self.sample_timer.start()
        if core.get_asana_token():
            self.asana_timer.start()
            self.on_asana_tick(None)
        if self.settings.get("teams_graph") and core.ms_signed_in():
            self.teams_timer.start()
            self.on_teams_tick(None)
        self.on_sample_tick(None)     # first sample now, so macOS shows its permission prompts immediately
        self.refresh_status()
        extras = []
        if not core.hook_installed():
            extras.append("terminal hook not installed")
        if not core.get_asana_token():
            extras.append("Asana token not set")
        if self.settings.get("teams_graph") and not core.ms_signed_in():
            extras.append("not signed in to Teams")
        if announce or extras:
            notify("WorkTracker", "Tracking started." + (" (" + ", ".join(extras) + ")" if extras else ""))

    def on_sample_tick(self, _):
        if not core.is_tracking():
            return
        if core.existing_sampler_running():
            return    # your `wl start` sampler is already writing the same file; avoid duplicate lines
        self.run_bg("sample", lambda: core.take_app_sample(self.settings))

    def on_asana_tick(self, _):
        if not core.is_tracking():
            return

        def done(count, exc):
            self.asana_error = str(exc) if exc else None

        self.run_bg("asana", lambda: core.poll_asana(self.settings), done)

    def on_teams_tick(self, _):
        if not core.is_tracking():
            return

        def done(count, exc):
            self.teams_error = str(exc) if exc else None

        self.run_bg("teams", lambda: core.poll_teams(self.settings), done)

    def on_tick(self, _):
        self.refresh_status()
        if not core.is_tracking():
            return
        now = dt.datetime.now()
        hh, mm = (int(x) for x in self.settings["eod_time"].split(":"))
        auto_flag = core.WL / "eod" / ".auto-{}".format(now.date().isoformat())
        if (now.hour, now.minute) >= (hh, mm) and not auto_flag.exists():
            auto_flag.parent.mkdir(parents=True, exist_ok=True)
            auto_flag.write_text("done", encoding="utf-8")
            self.on_eod(None, auto=True)

    # ---- EOD -------------------------------------------------------------------------------

    def on_eod(self, _, auto=False):
        def done(path, exc):
            if exc:
                notify("WorkTracker", "EOD failed: {}".format(exc))
                return
            core.copy_to_clipboard(core.report_only(path))
            notify("WorkTracker", "EOD draft {}saved and copied.".format("auto-" if auto else ""))
            if not auto:
                subprocess.run(["open", str(path)])

        self.run_bg("eod", lambda: core.write_eod(), done)

    def on_claude(self, _):
        if self.busy["claude"]:
            return
        notify("WorkTracker", "Asking Claude to write the EOD from your tracked data… (up to a few minutes)")

        def done(path, exc):
            if exc:
                notify("WorkTracker", "Claude polish failed: {}".format(exc))
                return
            core.copy_to_clipboard(path.read_text(encoding="utf-8"))
            notify("WorkTracker", "Claude's EOD saved and copied.")
            subprocess.run(["open", str(path)])

        self.run_bg("claude", lambda: core.polish_with_claude(), done)

    def on_copy(self, _):
        today = core.eod_dir() / "EOD-{}-claude.md".format(dt.date.today().isoformat())
        plain = core.eod_dir() / "EOD-{}.md".format(dt.date.today().isoformat())
        if today.exists():
            core.copy_to_clipboard(today.read_text(encoding="utf-8"))
            notify("WorkTracker", "Copied Claude's EOD.")
        elif plain.exists():
            core.copy_to_clipboard(core.report_only(plain))
            notify("WorkTracker", "Copied the EOD draft.")
        else:
            notify("WorkTracker", "No EOD yet today. Use Generate EOD first.")

    def on_note(self, _):
        w = rumps.Window("What did you do? (also appears in the EOD)", "Add note", "", ok="Save", cancel="Cancel",
                         dimensions=(360, 80))
        r = w.run()
        if r.clicked and r.text.strip():
            core.add_note(r.text)
            notify("WorkTracker", "Note saved.")

    def on_open_folder(self, _):
        subprocess.run(["open", str(core.WL)])

    # ---- settings --------------------------------------------------------------------------

    def on_asana_token(self, _):
        w = rumps.Window("Paste your Asana Personal Access Token.\n"
                         "(Asana > profile photo > My Settings > Apps > Manage Developer Apps > New access token)\n"
                         "It is stored in your macOS Keychain.", "Asana token", "", ok="Save", cancel="Cancel",
                         dimensions=(360, 24))
        r = w.run()
        if not (r.clicked and r.text.strip()):
            return
        try:
            core.set_asana_token(r.text)
        except core.AsanaError as exc:
            notify("WorkTracker", str(exc))
            return
        notify("WorkTracker", "Asana token saved.")
        if core.is_tracking():
            self.asana_timer.start()
            self.on_asana_tick(None)

    def on_asana_test(self, _):
        token = core.get_asana_token()
        if not token:
            notify("WorkTracker", "No Asana token yet. Use Set Asana token first.")
            return

        def done(me, exc):
            notify("WorkTracker", "Asana: " + (str(exc) if exc else "connected as {}".format(me["name"])))

        self.run_bg("asana", lambda: core.Asana(token).me(), done)

    def on_ms_signin(self, _):
        """Device-code sign-in: a code is copied to the clipboard and the Microsoft sign-in page opens."""
        if self.busy["ms"]:
            return
        self.settings = core.load_settings()

        def work():
            dev = core.ms_device_start(self.settings)
            core.copy_to_clipboard(dev["user_code"])
            subprocess.run(["open", dev.get("verification_uri", "https://microsoft.com/devicelogin")])
            notify("Microsoft sign-in", "Code {} copied. Paste it on the page that opened, then approve.".format(dev["user_code"]))
            core.ms_device_finish(self.settings, dev)
            return core.poll_teams(self.settings) if core.is_tracking() else 0

        def done(count, exc):
            if exc:
                notify("WorkTracker", "Teams sign-in failed: {}".format(exc))
                return
            self.teams_error = None
            if core.is_tracking():
                self.teams_timer.start()
            notify("WorkTracker", "Signed in to Microsoft Teams.")

        self.run_bg("ms", work, done)

    def on_ms_test(self, _):
        def work():
            token = core.ms_access_token(self.settings)
            me = core._graph_get(token, "/me", {"$select": "displayName,mail"})
            return me.get("displayName") or me.get("mail")

        def done(name, exc):
            notify("WorkTracker", "Teams: " + (str(exc) if exc else "connected as {}".format(name)))

        self.run_bg("teams", work, done)

    def on_hook(self, _):
        msg = core.remove_hook() if core.hook_installed() else core.install_hook()
        self.refresh_hook_item()
        notify("WorkTracker", msg)

    def on_eod_time(self, _):
        w = rumps.Window("Auto-write the EOD draft at (24h HH:MM), while tracking is on:", "EOD time",
                         self.settings["eod_time"], ok="Save", cancel="Cancel", dimensions=(120, 24))
        r = w.run()
        if not r.clicked:
            return
        try:
            hh, mm = (int(x) for x in r.text.strip().split(":"))
            assert 0 <= hh < 24 and 0 <= mm < 60
        except Exception:      # noqa: BLE001
            notify("WorkTracker", "Use HH:MM, for example 18:00.")
            return
        self.settings["eod_time"] = "{:02d}:{:02d}".format(hh, mm)
        core.save_settings(self.settings)
        notify("WorkTracker", "EOD draft time set to " + self.settings["eod_time"])

    def on_login(self, sender):
        if core.login_item_enabled():
            core.set_login_item(False)
            sender.state = 0
        else:
            core.set_login_item(True, launcher_args())
            sender.state = 1

    def on_quit(self, _):
        if core.is_tracking():
            core.set_tracking(False)
        rumps.quit_application()


if __name__ == "__main__":
    WorkTrackerApp().run()
