"""Smoke-test worktracker.py with a stubbed rumps (real rumps only exists on macOS)."""
import os, sys, tempfile, types, datetime as dt
TMP = tempfile.mkdtemp(); os.environ["WT_HOME"] = TMP; os.environ["HOME"] = TMP
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))

calls = []
r = types.ModuleType("rumps")
class MenuItem:
    def __init__(self, title, callback=None): self.title, self.callback, self.state, self.items = title, callback, 0, []
    def set_callback(self, cb): self.callback = cb
    def add(self, item): self.items.append(item)
class App:
    def __init__(self, name, title=None, quit_button=None): self.name, self.title, self.menu = name, title, []
    def run(self): pass
class Timer:
    def __init__(self, cb, interval): self.cb, self.interval, self.on = cb, interval, False
    def start(self): self.on = True
    def stop(self): self.on = False
class Resp:
    def __init__(self, text): self.clicked, self.text = 1, text
class Window:
    answer = ""
    def __init__(self, *a, **k): pass
    def run(self): return Resp(Window.answer)
r.MenuItem, r.App, r.Timer, r.Window, r.separator = MenuItem, App, Timer, Window, object()
r.notification = lambda *a, **k: calls.append(a)
r.quit_application = lambda: calls.append("quit")
sys.modules["rumps"] = r

import core, worktracker
core.take_app_sample = lambda s, now=None: core.append_app_sample("Code", "core.py", now)   # no osascript here
core.existing_sampler_running = lambda: False
app = worktracker.WorkTrackerApp()
assert app.title == "○"
app.on_toggle(None)
assert core.is_tracking() and app.title == "●" and app.toggle_item.title == "Stop tracking" and app.sample_timer.on
import time; time.sleep(0.3)
assert core.p_activity(dt.date.today()).exists(), "app sample not written"
Window.answer = "Checked release zip"; app.on_note(None)
assert core.read_notes(dt.date.today())[0][1] == "Checked release zip"
app.on_hook(None); assert core.hook_installed(); app.on_hook(None); assert not core.hook_installed()
app.on_eod(None); time.sleep(1.0)
assert (core.eod_dir() / "EOD-{}.md".format(dt.date.today().isoformat())).exists(), "EOD not written"
app.on_toggle(None)
assert not core.is_tracking() and app.title == "○" and not app.sample_timer.on
app.on_quit(None); assert calls[-1] == "quit"
print("smoke OK;", len(calls), "notifications")
