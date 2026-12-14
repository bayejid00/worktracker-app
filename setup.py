"""py2app build: `python setup.py py2app` -> dist/WorkTracker.app (menu-bar only, no Dock icon)."""
import importlib.util
import os
import pathlib
import re

from setuptools import setup

ROOT = pathlib.Path(__file__).parent
VERSION = re.search(r'"([^"]+)"', (ROOT / "app" / "version.py").read_text()).group(1)
BASE_VERSION = re.match(r"\d+(\.\d+){0,2}", VERSION).group(0)      # CFBundleVersion must be numeric
ICON = "assets/WorkTracker.icns"
# Stdlib extension modules newer than py2app's module graph knows about (3.15: _math_integer).
STDLIB_EXTRAS = [m for m in ("_math_integer",) if importlib.util.find_spec(m)]

OPTIONS = {
    "argv_emulation": False,
    "packages": ["rumps"],
    "includes": ["core", "version"] + STDLIB_EXTRAS,
    # Not used; python.org 3.15 ships Tcl/Tk 9 frameworks with .a stubs that codesign rejects.
    "excludes": ["tkinter", "_tkinter"],
    "plist": {
        "CFBundleName": "WorkTracker",
        "CFBundleDisplayName": "WorkTracker",
        "CFBundleIdentifier": os.environ.get("BUNDLE_ID", "io.github.bayejid00.worktracker"),
        "CFBundleVersion": BASE_VERSION,
        "CFBundleShortVersionString": VERSION,
        "LSUIElement": True,                       # menu-bar only: no Dock icon, no window
        "LSMinimumSystemVersion": "11.0",
        # Apps started from Finder get no LANG, so Python would fall back to ASCII I/O.
        "LSEnvironment": {"LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8", "PYTHONUTF8": "1"},
        "NSHumanReadableCopyright": "WorkTracker",
        "NSAppleEventsUsageDescription":
            "WorkTracker reads the frontmost app, window and browser tab titles to build your end-of-day report.",
    },
}
if (ROOT / ICON).exists():
    OPTIONS["iconfile"] = ICON

setup(
    name="WorkTracker",
    app=["app/worktracker.py"],
    options={"py2app": OPTIONS},
)
