"""
WorkTracker core: collectors + EOD report builder.

Everything is stored under ~/worklog (the same folder your `wl` tool uses), so
`wl report` and the eod-report skill keep working. New streams added here:

  ~/worklog/activity/DATE.tsv      app/window samples      (same format as wl's sampler)
  ~/worklog/terminal/DATE.tsv      terminal commands       (written by the zsh hook)
  ~/worklog/asana/DATE.jsonl       your Asana activity     (Asana API poller)
  ~/worklog/notes/DATE.md          manual notes            (same format as `wl "text"`)
  ~/worklog/eod/EOD-DATE.md        generated EOD drafts
  ~/worklog/tracker.json           settings
  ~/worklog/.tracking-on           flag file: present only while tracking is ON

Python 3.9+ (macOS system python is fine). Standard library only.
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HOME = Path(os.environ.get("WT_HOME", str(Path.home())))
WL = Path(os.environ.get("WT_WORKLOG", str(HOME / "worklog")))
FLAG = WL / ".tracking-on"
SESSIONS = WL / "tracking-sessions.tsv"
SETTINGS_FILE = WL / "tracker.json"
HOOK_FILE = WL / "terminal-hook.zsh"
ZSHRC = HOME / ".zshrc"
HOOK_BEGIN = "# >>> worklog terminal hook >>>"
HOOK_END = "# <<< worklog terminal hook <<<"
EXISTING_SAMPLER_LABEL = "local.worklog.sampler"
APP_LOGIN_LABEL = "local.worklog.tracker-app"
KEYCHAIN_SERVICE = "worklog-asana"
SKILL_PATHS = [
    HOME / "claude-skills" / "skills" / "eod-report" / "SKILL.md",
    HOME / ".claude" / "skills" / "eod-report" / "SKILL.md",
]

DEFAULTS = {
    "window_start": "09:00",          # report covers 09:00 local -> now
    "auto_start": True,               # start tracking when the app opens, and open the app at login
    "eod_time": "18:00",              # when the app auto-writes the draft (only while tracking)
    "eod_style": "default",           # "default" (numbered list) or "short" (plain lines)
    "sample_interval_sec": 60,
    "idle_limit_sec": 300,
    "asana_poll_sec": 300,
    "calendar": False,                # also read today's events from Calendar.app at EOD
    "teams_views": ["Chat", "Teams and Channels", "Teams", "Calendar", "Activity", "Files", "Calls",
                    "Apps", "Meet", "Community", "Viva Engage", "Copilot", "Microsoft Teams", "Loading",
                    "Sign in", "Settings"],
    "meeting_regex": r"(?i)\b(meeting|call with|in a call|standup|stand-up|huddle)\b",
    "min_meeting_minutes": 5,
    "teams_graph": False,             # Microsoft Graph sign-in (chats + calendar); off: meetings come from window titles only
    "ms_client_id": "14d82eec-204b-4c2f-b7e8-296a70dab67e",   # Microsoft Graph Command Line Tools (public client)
    "ms_tenant": "organizations",                             # or your tenant id / domain
    "teams_poll_sec": 600,
    "teams_message_snippets": True,                           # store a short snippet of YOUR own messages
}

CHROMIUM = {"Google Chrome", "Brave Browser", "Microsoft Edge", "Arc", "Vivaldi", "Chromium"}
TEAMS_APPS = {"MSTeams", "Microsoft Teams", "Microsoft Teams (work or school)", "Teams"}
BORING_CMD = re.compile(r"^(cd|ls|ll|la|pwd|clear|exit|history|cat|echo|open|which|man|code|cursor|true|source)(\s|$)")
QC_CMD = re.compile(
    r"\b(phpcs|phpcbf|phpunit|phpstan|psalm|eslint|stylelint|npm (run )?(test|lint|build)|yarn (test|lint|build)|"
    r"composer (run )?(test|lint|phpcs)|wp plugin check|wp theme-check|pa11y|playwright|cypress)\b")
RELEASE_SVN = re.compile(r"^svn (ci|commit)\b")
RELEASE_PUSH = re.compile(r"^git push\b")
RELEASE_TAG = re.compile(r"^(git tag|gh release)\b")
RELEASE_ZIP = re.compile(r"^zip\b")


# --------------------------------------------------------------------------- settings / state

def load_settings() -> dict:
    s = dict(DEFAULTS)
    try:
        s.update(json.loads(SETTINGS_FILE.read_text(encoding="utf-8", errors="replace")))
    except (OSError, ValueError):
        pass
    return s


def set_setting(key: str, value) -> None:
    """Store one setting without copying every default into tracker.json."""
    try:
        s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        s = {}
    s[key] = value
    save_settings(s)


def save_settings(s: dict) -> None:
    WL.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(s, indent=2), encoding="utf-8")


def is_tracking() -> bool:
    return FLAG.exists()


def _log_session(kind: str) -> None:
    WL.mkdir(parents=True, exist_ok=True)
    with open(SESSIONS, "a", encoding="utf-8") as f:
        f.write("{}\t{}\n".format(int(time.time()), kind))


def set_tracking(on: bool) -> None:
    WL.mkdir(parents=True, exist_ok=True)
    if on:
        FLAG.write_text(str(int(time.time())), encoding="utf-8")
        _log_session("start")
    else:
        try:
            FLAG.unlink()
        except FileNotFoundError:
            pass
        _log_session("stop")


def tracking_started_at() -> dt.datetime | None:
    try:
        return dt.datetime.fromtimestamp(int(FLAG.read_text(encoding="utf-8", errors="replace").strip()))
    except (OSError, ValueError):
        return None


def p_activity(day): return WL / "activity" / "{}.tsv".format(day.isoformat())
def p_terminal(day): return WL / "terminal" / "{}.tsv".format(day.isoformat())
def p_asana(day): return WL / "asana" / "{}.jsonl".format(day.isoformat())
def p_teams(day): return WL / "teams" / "{}.jsonl".format(day.isoformat())
def p_notes(day): return WL / "notes" / "{}.md".format(day.isoformat())


def window_for(day: dt.date, settings: dict, now: dt.datetime | None = None):
    hh, mm = (int(x) for x in settings["window_start"].split(":"))
    start = dt.datetime.combine(day, dt.time(hh, mm))
    now = now or dt.datetime.now()
    end = now if day == now.date() else dt.datetime.combine(day, dt.time.max)
    return start, end


# --------------------------------------------------------------------------- app / window sampler (wl-compatible)

def _osa(script: str, timeout: int = 5) -> str | None:
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except Exception:
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def idle_seconds() -> float:
    try:
        out = subprocess.run(["ioreg", "-c", "IOHIDSystem"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5).stdout
        for line in out.splitlines():
            if "HIDIdleTime" in line:
                return int(line.split("=")[-1].strip()) / 1e9
    except Exception:
        pass
    return 0.0


def existing_sampler_running() -> bool:
    try:
        r = subprocess.run(["launchctl", "print", "gui/{}/{}".format(os.getuid(), EXISTING_SAMPLER_LABEL)],
                           capture_output=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


def _clean_url_title(text: str) -> str:
    text = text.replace("\n", " ")
    return re.sub(r"#[^ ]*$", "", re.sub(r"\?[^ ]*$", "", text))   # drop query/fragment (may hold tokens)


def take_app_sample(settings: dict, now: dt.datetime | None = None) -> str | None:
    """Append one line to today's activity TSV (same format as wl's sample.sh). Returns the line or None."""
    if idle_seconds() > settings["idle_limit_sec"]:
        return None
    app = _osa('tell application "System Events" to get name of first application process whose frontmost is true')
    if not app:
        return None
    title = _osa('tell application "System Events" to tell (first application process whose frontmost is true) '
                 'to get name of front window') or ""
    if app in CHROMIUM:
        t = _osa('tell application "{0}" to get (title of active tab of front window) & " | " & '
                 '(URL of active tab of front window)'.format(app))
        title = t or title
    elif app == "Safari":
        t = _osa('tell application "Safari" to get (name of current tab of front window) & " | " & '
                 '(URL of current tab of front window)')
        title = t or title
    return append_app_sample(app, title, now)


def append_app_sample(app: str, title: str, now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now()
    line = "{}\t{}\t{}".format(now.strftime("%H:%M"), app, _clean_url_title(title))
    f = p_activity(now.date())
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return line


def read_activity(day: dt.date, start: dt.datetime, end: dt.datetime) -> list:
    out = []
    f = p_activity(day)
    if not f.exists():
        return out
    with open(f, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 2:
                continue
            try:
                hh, mm = parts[0].split(":")
                t = dt.datetime.combine(day, dt.time(int(hh), int(mm)))
            except ValueError:
                continue
            if start <= t <= end:
                out.append((t, parts[1], parts[2] if len(parts) > 2 else ""))
    return out


# --------------------------------------------------------------------------- Teams / meetings

def _meeting_label(app: str, title: str, settings: dict) -> str | None:
    """Return a meeting name if this window looks like a call/meeting, else None."""
    low = title.lower()
    if app in TEAMS_APPS:
        first = title.split("|")[0].strip()
        if not first or first in settings["teams_views"]:
            return None
        # Only titles that look like a call/meeting count, unless "teams_any_other_window_is_meeting" is on.
        if re.search(settings["meeting_regex"], title) or settings.get("teams_any_other_window_is_meeting"):
            return re.sub(r"\s*\|\s*Microsoft Teams\s*$", "", title).strip()[:80]
    elif app == "zoom.us":
        if "zoom meeting" in low or "zoom webinar" in low:
            return "Zoom meeting"
    elif app in CHROMIUM or app == "Safari":
        if "meet.google.com/" in low and re.search(r"meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}", low):
            return "Google Meet"
        if "teams.microsoft.com/l/meetup-join" in low or "teams.live.com/meet" in low:
            return "Teams meeting (browser)"
    return None


def teams_and_meetings(samples: list, settings: dict) -> dict:
    iv = settings["sample_interval_sec"] / 60.0
    per_view, per_chat = collections.Counter(), collections.Counter()
    blocks = []   # [label, start, end, minutes]
    for t, app, title in samples:
        label = _meeting_label(app, title, settings)
        if label:
            last = blocks[-1] if blocks else None
            if last and last[0] == label and (t - last[2]).total_seconds() <= 4 * settings["sample_interval_sec"]:
                last[2] = t
                last[3] += iv
            else:
                blocks.append([label, t, t, iv])
        if app in TEAMS_APPS and not label:
            parts = [x.strip() for x in title.split("|")]
            per_view[parts[0] or "(no title)"] += iv
            if parts[0] in ("Chat", "Teams and Channels", "Teams") and len(parts) > 1:
                per_chat[" | ".join(parts[1:3])] += iv
    meetings = [b for b in blocks if b[3] >= settings["min_meeting_minutes"]]
    return {"per_view": per_view, "per_chat": per_chat, "meetings": meetings,
            "teams_minutes": sum(per_view.values()) + sum(b[3] for b in blocks if b[0] not in ("Google Meet", "Zoom meeting"))}


def calendar_events(day: dt.date) -> list:
    """Best effort: today's events from Calendar.app (only sees accounts synced to macOS Calendar)."""
    script = '''
    set d0 to current date
    set year of d0 to {y}
    set month of d0 to {m}
    set day of d0 to {d}
    set time of d0 to 0
    set d1 to d0 + (1 * days)
    set out to ""
    tell application "Calendar"
      repeat with c in calendars
        try
          set evs to (every event of c whose start date >= d0 and start date < d1)
          repeat with e in evs
            set out to out & (time string of (start date of e)) & " | " & (summary of e) & linefeed
          end repeat
        end try
      end repeat
    end tell
    return out'''.format(y=day.year, m=day.month, d=day.day)
    res = _osa(script, timeout=30)
    return [l.strip() for l in (res or "").splitlines() if l.strip()]


# --------------------------------------------------------------------------- terminal

_REDACTIONS = [
    (re.compile(r"(?i)(--?(?:token|password|passwd|secret|api[-_]?key|auth)(?:=|\s+))\S+"), r"\1***"),
    (re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY)[A-Z0-9_]*)=\S+"), r"\1=***"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+"), r"\1***"),
    (re.compile(r"(://[^:/\s]+:)[^@\s]+@"), r"\1***@"),
    (re.compile(r"\b[0-9]/[0-9]{8,}[:/][A-Za-z0-9]{16,}"), "***"),                 # Asana PAT
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "***"),                           # GitHub tokens
]


def redact(cmd: str) -> str:
    for rx, rep in _REDACTIONS:
        cmd = rx.sub(rep, cmd)
    return cmd


def read_terminal(day: dt.date, start: dt.datetime, end: dt.datetime) -> list:
    out = []
    f = p_terminal(day)
    if not f.exists():
        return out
    with open(f, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parts = line.rstrip("\n").split("\t", 4)
            if len(parts) < 5:
                continue
            try:
                hh, mm = parts[0].split(":")
                t = dt.datetime.combine(day, dt.time(int(hh), int(mm)))
                rc, secs = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if start <= t <= end:
                out.append({"time": t, "rc": rc, "secs": secs, "cwd": parts[3], "cmd": redact(parts[4].strip())})
    return out


def meaningful_commands(cmds: list) -> list:
    return [c for c in cmds if c["cmd"] and not BORING_CMD.match(c["cmd"])]


HOOK_SCRIPT = r'''# WorkTracker terminal hook (managed by WorkTracker - do not edit).
# Logs each command (time, exit code, duration, folder, command) ONLY while tracking is ON.
# Start a command with a space to keep it out of the log. Works in Terminal, Warp, iTerm, VS Code, Cursor.
[[ -o interactive ]] || return 0
[[ -n "$WT_HOOK_LOADED" ]] && return 0
typeset -g WT_HOOK_LOADED=1
zmodload zsh/datetime 2>/dev/null || return 0
autoload -Uz add-zsh-hook
typeset -g _WT_CMD="" _WT_T0=0
_wt_preexec() { _WT_CMD="$1"; _WT_T0=$EPOCHSECONDS }
_wt_precmd() {
  local rc=$?
  local cmd="$_WT_CMD"
  _WT_CMD=""
  [[ -n "$cmd" && -f "$HOME/worklog/.tracking-on" ]] || return 0
  [[ "$cmd" == " "* ]] && return 0
  cmd="${cmd//$'\t'/ }"
  cmd="${cmd//$'\n'/ }"
  local now=$EPOCHSECONDS hm day
  strftime -s hm '%H:%M' $now
  strftime -s day '%Y-%m-%d' $now
  local dir="$HOME/worklog/terminal"
  [[ -d "$dir" ]] || mkdir -p "$dir"
  print -r -- "${hm}"$'\t'"${rc}"$'\t'"$(( now - _WT_T0 ))"$'\t'"${PWD}"$'\t'"${cmd}" >> "$dir/${day}.tsv"
}
add-zsh-hook preexec _wt_preexec
add-zsh-hook precmd _wt_precmd
'''


def hook_installed() -> bool:
    try:
        return HOOK_BEGIN in ZSHRC.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return False


def install_hook() -> str:
    WL.mkdir(parents=True, exist_ok=True)
    (WL / "terminal").mkdir(mode=0o700, exist_ok=True)
    HOOK_FILE.write_text(HOOK_SCRIPT, encoding="utf-8")
    text = ZSHRC.read_text(encoding="utf-8", errors="surrogateescape") if ZSHRC.exists() else ""
    if HOOK_BEGIN in text:
        return "Terminal hook already installed. Open a new terminal tab to use it."
    backup = HOME / ".zshrc.worklog.bak"
    if ZSHRC.exists() and not backup.exists():
        shutil.copy2(ZSHRC, backup)
    block = "\n{}\n[[ -f \"$HOME/worklog/terminal-hook.zsh\" ]] && source \"$HOME/worklog/terminal-hook.zsh\"\n{}\n".format(
        HOOK_BEGIN, HOOK_END)
    ZSHRC.write_text(text + block, encoding="utf-8", errors="surrogateescape")
    return "Terminal hook added to ~/.zshrc (backup: ~/.zshrc.worklog.bak). Open a new terminal tab to use it."


def remove_hook() -> str:
    try:
        text = ZSHRC.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError:
        return "Nothing to remove."
    new = re.sub(r"\n?{}.*?{}\n?".format(re.escape(HOOK_BEGIN), re.escape(HOOK_END)), "\n", text, flags=re.S)
    if new != text:
        ZSHRC.write_text(new, encoding="utf-8", errors="surrogateescape")
    return "Terminal hook removed from ~/.zshrc. Existing logs were kept."


# --------------------------------------------------------------------------- Asana

class AsanaError(Exception):
    pass


def get_asana_token() -> str | None:
    tok = os.environ.get("ASANA_TOKEN")
    if tok:
        return tok
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return None


def set_asana_token(token: str) -> None:
    user = os.environ.get("USER", "user")
    r = subprocess.run(["security", "add-generic-password", "-a", user, "-s", KEYCHAIN_SERVICE, "-w", token.strip(), "-U"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
    if r.returncode != 0:
        raise AsanaError("Could not save to Keychain: " + r.stderr.strip())


class Asana:
    def __init__(self, token: str, base: str | None = None):
        self.token = token
        self.base = (base or os.environ.get("WT_ASANA_BASE") or "https://app.asana.com/api/1.0").rstrip("/")

    def get(self, path: str, params: dict | None = None) -> dict:
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        for attempt in range(3):
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + self.token,
                                                       "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 2:
                    time.sleep(min(int(e.headers.get("Retry-After", "5")), 30))
                    continue
                if e.code == 401:
                    raise AsanaError("Asana rejected the token (401). Set it again from the menu.")
                raise AsanaError("Asana API error {} on {}".format(e.code, path))
            except urllib.error.URLError as e:
                raise AsanaError("Network error: {}".format(e.reason))
        raise AsanaError("Asana rate limit")

    def pages(self, path: str, params: dict):
        params = dict(params, limit=100)
        while True:
            data = self.get(path, params)
            for item in data.get("data", []):
                yield item
            nxt = (data.get("next_page") or {}).get("offset")
            if not nxt:
                return
            params["offset"] = nxt

    def me(self) -> dict:
        return self.get("/users/me", {"opt_fields": "name,email,workspaces.name"})["data"]


_STORY_VERB = {
    "comment_added": "commented on",
    "marked_complete": "completed",
    "marked_incomplete": "re-opened",
    "assigned": "was assigned",
    "unassigned": "unassigned",
    "due_date_changed": "changed the due date of",
    "section_changed": "moved",
    "added_to_project": "added to a project:",
    "removed_from_project": "removed from a project:",
    "name_changed": "renamed",
    "notes_changed": "edited the description of",
    "attachment_added": "attached a file to",
    "subtasks_changed": "changed subtasks of",
    "added_to_tag": "tagged",
    "dependency_added": "added a dependency to",
    "approval_status_changed": "changed approval on",
}


def poll_asana(settings: dict, now: dt.datetime | None = None, client: Asana | None = None) -> int:
    """Fetch your Asana activity since the window start and append new events. Returns count of new events.

    Covers tasks ASSIGNED TO YOU that changed since the window start: your comments, completions,
    moves, due-date changes etc. (Asana's API does not list tasks you only commented on.)
    """
    token = get_asana_token()
    if client is None:
        if not token:
            raise AsanaError("No Asana token set.")
        client = Asana(token)
    now = now or dt.datetime.now()
    start, _ = window_for(now.date(), settings, now)
    since_utc = start.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    me = client.me()
    me_gid = me["gid"]
    f = p_asana(now.date())
    f.parent.mkdir(parents=True, exist_ok=True)
    seen = set()
    if f.exists():
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                seen.add(json.loads(line)["id"])
            except (ValueError, KeyError):
                pass
    new = []
    fields = "name,completed,completed_at,modified_at,permalink_url,projects.name,parent.name"
    budget = 40   # max tasks whose stories we read per poll (rate-limit friendly)
    for ws in me.get("workspaces", []):
        for task in client.pages("/tasks", {"assignee": "me", "workspace": ws["gid"],
                                            "modified_since": since_utc, "opt_fields": fields}):
            if budget <= 0:
                break
            budget -= 1
            tname = task.get("name") or "(untitled)"
            project = ", ".join(p["name"] for p in task.get("projects", []) if p.get("name")) or \
                      ((task.get("parent") or {}).get("name") or "")
            got_complete = False
            for st in client.pages("/tasks/{}/stories".format(task["gid"]),
                                   {"opt_fields": "created_at,created_by.gid,resource_subtype,text,type"}):
                if (st.get("created_by") or {}).get("gid") != me_gid:
                    continue
                created = _parse_iso(st.get("created_at"))
                if not created or created < start.astimezone():
                    continue
                sub = st.get("resource_subtype", "")
                if sub == "marked_complete":
                    got_complete = True
                ev = {"id": "story-" + st["gid"], "ts": created.astimezone().isoformat(timespec="seconds"),
                      "task_gid": task["gid"], "task": tname, "project": project,
                      "action": _STORY_VERB.get(sub, sub.replace("_", " ") or "updated"),
                      "kind": sub, "text": (st.get("text") or "")[:160] if sub == "comment_added" else "",
                      "url": task.get("permalink_url", "")}
                if ev["id"] not in seen:
                    new.append(ev)
                    seen.add(ev["id"])
            ca = _parse_iso(task.get("completed_at"))
            if task.get("completed") and ca and ca >= start.astimezone() and not got_complete:
                ev = {"id": "done-{}-{}".format(task["gid"], task["completed_at"]),
                      "ts": ca.astimezone().isoformat(timespec="seconds"), "task_gid": task["gid"], "task": tname,
                      "project": project, "action": "completed", "kind": "marked_complete", "text": "",
                      "url": task.get("permalink_url", "")}
                if ev["id"] not in seen:
                    new.append(ev)
                    seen.add(ev["id"])
    if new:
        with open(f, "a", encoding="utf-8") as fh:
            for ev in new:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
    return len(new)


def _parse_iso(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def read_asana(day: dt.date, start: dt.datetime, end: dt.datetime) -> list:
    out = []
    f = p_asana(day)
    if not f.exists():
        return out
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
            t = dt.datetime.fromisoformat(ev["ts"]).astimezone().replace(tzinfo=None)
        except (ValueError, KeyError):
            continue
        if start <= t <= end:
            ev["time"] = t
            out.append(ev)
    return sorted(out, key=lambda e: e["time"])


# --------------------------------------------------------------------------- git + files

def _git(repo: str, *args: str) -> str:
    try:
        return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def load_repos() -> list:
    cache = WL / ".repos.json"
    try:
        return json.loads(cache.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        pass
    roots = [str(HOME / "Sites"), str(HOME / "Projects"), "/Applications/MAMP/htdocs"]
    try:
        roots = json.loads((WL / "config.json").read_text(encoding="utf-8", errors="replace")).get("repo_roots", roots)
    except (OSError, ValueError):
        pass
    repos = []
    skip = {".git", "node_modules", "vendor", "wp-admin", "wp-includes", "uploads", "cache", ".svn"}
    for root in roots:
        if not os.path.isdir(root):
            continue
        base = root.rstrip("/").count("/")
        for cur, dirs, _ in os.walk(root):
            if ".git" in dirs:
                repos.append(cur)
            dirs[:] = [] if cur.count("/") - base >= 5 else [d for d in dirs if d not in skip and not d.startswith(".")]
    try:
        cache.write_text(json.dumps(repos), encoding="utf-8")
    except OSError:
        pass
    return repos


def git_activity(start: dt.datetime, end: dt.datetime, today: bool) -> list:
    email = subprocess.run(["git", "config", "--global", "user.email"], capture_output=True, text=True, encoding="utf-8", errors="replace").stdout.strip()
    out = []
    since, until = start.strftime("%Y-%m-%d %H:%M"), end.strftime("%Y-%m-%d %H:%M")
    for repo in load_repos():
        gd = os.path.join(repo, ".git")
        probes = [os.path.join(gd, p) for p in ("logs/HEAD", "index", "FETCH_HEAD", "ORIG_HEAD")]
        if not any(os.path.exists(p) and os.path.getmtime(p) >= start.timestamp() for p in probes):
            continue
        args = ["log", "--all", "--since=" + since, "--until=" + until, "--format=%h%x09%ad%x09%s", "--date=format:%H:%M"]
        if email:
            args.append("--author=" + email)
        commits = []
        for line in _git(repo, *args).splitlines():
            h, _, rest = line.partition("\t")
            when, _, subj = rest.partition("\t")
            if h:
                commits.append({"hash": h, "time": when, "subject": subj})
        files = set()
        if commits:
            nargs = ["log", "--all", "--since=" + since, "--until=" + until, "--name-only", "--format="]
            if email:
                nargs.append("--author=" + email)
            files.update(l for l in _git(repo, *nargs).splitlines() if l)
        tags = []
        for line in _git(repo, "for-each-ref", "refs/tags",
                         "--format=%(refname:short)|%(creatordate:iso8601-strict)").splitlines():
            name, _, when = line.partition("|")
            d = _parse_iso(when)
            if d and start.astimezone() <= d <= end.astimezone() + dt.timedelta(minutes=1):
                tags.append(name)
        dirty = []
        if today:
            for line in _git(repo, "status", "--porcelain").splitlines():
                path = line[3:].strip().strip('"')
                full = os.path.join(repo, path.split(" -> ")[-1])
                if os.path.exists(full) and os.path.getmtime(full) >= start.timestamp():
                    dirty.append(path)
        if commits or tags or dirty:
            out.append({"repo": repo, "branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
                        "commits": commits, "tags": tags, "files": sorted(files), "dirty": dirty})
    return out


# --------------------------------------------------------------------------- notes

def add_note(text: str, now: dt.datetime | None = None) -> None:
    now = now or dt.datetime.now()
    f = p_notes(now.date())
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f, "a", encoding="utf-8") as fh:
        fh.write("- {} {}\n".format(now.strftime("%H:%M"), text.strip()))


def read_notes(day: dt.date) -> list:
    f = p_notes(day)
    if not f.exists():
        return []
    notes = []
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^-\s+(\d{1,2}:\d{2})\s+(.*)$", line.strip())
        notes.append((m.group(1), m.group(2)) if m else ("", line.strip().lstrip("- ").strip()))
    return [n for n in notes if n[1]]


# --------------------------------------------------------------------------- EOD builder (eod-report skill format)

_VERBS = {"fix": "Fixed", "fixes": "Fixed", "fixed": "Fixed", "add": "Added", "adds": "Added", "added": "Added",
          "update": "Updated", "updated": "Updated", "improve": "Improved", "remove": "Removed",
          "refactor": "Refactored", "change": "Changed", "implement": "Implemented", "resolve": "Resolved",
          "handle": "Handled", "support": "Added support for", "make": "Made", "prevent": "Prevented",
          "enable": "Enabled", "disable": "Disabled", "replace": "Replaced", "rename": "Renamed",
          "clean": "Cleaned up", "tweak": "Tweaked", "correct": "Corrected", "patch": "Patched",
          "upgrade": "Upgraded", "optimize": "Optimized", "move": "Moved", "show": "Showed", "hide": "Hid"}
_PREFIX_VERB = {"fix": "Fixed", "feat": "Added", "feature": "Added", "perf": "Improved performance of",
                "refactor": "Refactored", "docs": "Updated docs:", "style": "Styled", "test": "Added tests for",
                "build": "Updated build:", "ci": "Updated CI:"}
_SKIP_COMMIT = re.compile(r"(?i)^(merge\b|wip\b|tmp\b|\.+$|revert \"?merge)")
_VERSION_RE = re.compile(r"\bv?(\d+\.\d+(?:\.\d+)+)\b")


def past_tense(subject: str) -> str:
    s = subject.strip()
    lead = ""
    m = re.match(r"^(\w+)(\([^)]*\))?!?:\s*(.+)$", s)                 # conventional-commit prefix
    if m:
        lead = _PREFIX_VERB.get(m.group(1).lower(), "")
        s = m.group(3)
    s = re.sub(r"\s*\(#\d+\)\s*$", "", s)
    if not s:
        return subject.strip()
    first, _, rest = s.partition(" ")
    verb = _VERBS.get(first.lower())
    if verb:                                                          # "fix: fix x" -> "Fixed x"
        out = verb + (" " + rest if rest else "")
    elif lead:
        out = lead + " " + s[0].lower() + s[1:]
    else:
        out = s[0].upper() + s[1:]
    return out.rstrip(".")


def product_name(repo: str) -> str:
    base = os.path.basename(repo.rstrip("/"))
    return " ".join(w.capitalize() if w.islower() else w for w in re.split(r"[-_]+", base))


def _under(cwd: str, repo: str) -> bool:
    return cwd == repo or cwd.startswith(repo.rstrip("/") + "/")


def build_entries(day: dt.date, settings: dict, now: dt.datetime | None = None) -> dict:
    """Collect everything and shape it into EOD entries + 'needs confirmation' notes."""
    now = now or dt.datetime.now()
    start, end = window_for(day, settings, now)
    today = day == now.date()
    confirm = []
    entries = []

    cmds = read_terminal(day, start, end)
    meaningful = meaningful_commands(cmds)
    repos = git_activity(start, end, today)

    for r in repos:
        repo = r["repo"]
        name = product_name(repo)
        rcmds = [c for c in meaningful if _under(c["cwd"], repo)]
        version = r["tags"][-1] if r["tags"] else None
        if not version:
            for c in r["commits"]:
                if re.search(r"(?i)\b(bump|release|version)\b", c["subject"]):
                    m = _VERSION_RE.search(c["subject"])
                    if m:
                        version = m.group(1)
                        break
        bullets = []
        qc = sorted({m.group(1).split()[0] for c in rcmds for m in [QC_CMD.search(c["cmd"])] if m})
        if qc:
            bullets.append("Ran code checks ({})".format(", ".join(qc)))
        seen = set()
        fixes = []
        for c in reversed(r["commits"]):        # oldest first
            if _SKIP_COMMIT.match(c["subject"]) or re.match(r"(?i)^(bump|release|prepare)\b.*\d+\.\d+", c["subject"]):
                continue
            b = past_tense(c["subject"])
            if b.lower() not in seen:
                seen.add(b.lower())
                fixes.append(b)
        room = 4 - len(bullets) if version else 5 - len(bullets)
        if len(fixes) > room:
            extra = len(fixes) - (room - 1)
            fixes = fixes[:room - 1] + ["Made {} other small changes".format(extra)]
        bullets += fixes
        ran_svn = any(RELEASE_SVN.match(c["cmd"]) for c in rcmds)
        ran_push = any(RELEASE_PUSH.match(c["cmd"]) for c in rcmds)
        ran_zip = any(RELEASE_ZIP.match(c["cmd"]) for c in rcmds)
        if version and r["tags"]:
            if ran_svn:
                bullets.append("Released {} to WordPress.org (trunk + tag)".format(version))
                confirm.append("{}: assumed the WordPress.org release because `svn ci` ran in this folder - confirm.".format(name))
            elif ran_push:
                bullets.append("Tagged {} and pushed to git".format(version))
            elif ran_zip:
                bullets.append("Prepared the {} release zip".format(version))
                confirm.append("{}: a zip was built but I can't tell if it was sent - confirm.".format(name))
            else:
                bullets.append("Tagged {} (not deployed)".format(version))
        elif r["commits"] and ran_push:
            bullets.append("Pushed to git")
        elif r["commits"] and not r["tags"]:
            confirm.append("{}: commits found but no push/release detected - add how it was delivered if needed.".format(name))
        if r["dirty"] and not r["commits"]:
            confirm.append("{} has {} uncommitted file(s) changed today and no commits, so it's left out of the report. "
                           "Add it if it was real work.".format(name, len(r["dirty"])))
            continue
        if r["dirty"]:
            confirm.append("{}: {} uncommitted file(s) not counted as done.".format(name, len(r["dirty"])))
        if not bullets:
            continue
        entries.append({"title": name + (" ({})".format(version) if version else ""), "bullets": bullets[:5],
                        "files": r["files"], "repo": repo})
        confirm.append("Product name \"{}\" is guessed from the folder name - confirm the public name.".format(name))

    # Asana
    ev = read_asana(day, start, end)
    if ev:
        by_task = collections.OrderedDict()
        for e in ev:
            by_task.setdefault(e["task"], []).append(e)
        bullets = []
        for task, evs in by_task.items():
            kinds = {e["kind"] for e in evs}
            if "marked_complete" in kinds:
                bullets.append("Completed \"{}\"".format(task))
            elif "comment_added" in kinds:
                bullets.append("Updated \"{}\" with a comment".format(task))
            else:
                bullets.append("Worked on \"{}\"".format(task))
        if len(bullets) > 5:
            bullets = bullets[:4] + ["Plus {} more Asana tasks".format(len(bullets) - 4)]
        entries.append({"title": "Asana tasks", "bullets": bullets, "files": [], "repo": None})
    elif not get_asana_token():
        confirm.append("Asana isn't connected (no token) - Asana work isn't included.")

    # Meetings + Teams chats (Microsoft Graph when signed in, plus meetings detected from window titles)
    samples = read_activity(day, start, end)
    tm = teams_and_meetings(samples, settings)
    tev = read_teams(day, start, end) if settings.get("teams_graph") else []
    g_meetings = [e for e in tev if e["kind"] == "meeting"]
    g_msgs = [e for e in tev if e["kind"] == "message"]
    detected = list(tm["meetings"])
    bullets = []
    used = set()
    for g in g_meetings:
        if g["end_dt"] > end:
            continue
        match = None
        for i, d in enumerate(detected):
            if d[1] < g["end_dt"] and d[2] >= g["time"] - dt.timedelta(minutes=10):
                match = i
                break
        if match is not None:
            used.add(match)
            mins = max(int(round(detected[match][3])), 1)
            bullets.append("Attended {} ({} min)".format(g["title"], mins))
        elif g.get("response") in ("organizer", "accepted") or g.get("online"):
            confirm.append("Calendar shows \"{}\" at {} but I didn't see you in it - add it if you joined.".format(
                g["title"], g["time"].strftime("%H:%M")))
    for i, d in enumerate(detected):
        if i not in used:
            bullets.append("Attended {} ({} min)".format(d[0], int(round(d[3]))))
    if bullets:
        entries.append({"title": "Meetings", "bullets": bullets[:5], "files": [], "repo": None})
        if detected:
            confirm.append("Meetings are partly detected from window titles - check names and durations.")
    if g_msgs:
        per_chat = collections.OrderedDict()
        for m in g_msgs:
            per_chat[m["chat"]] = per_chat.get(m["chat"], 0) + 1
        mb = ["Messaged {} ({} message{})".format(c, n, "" if n == 1 else "s") for c, n in per_chat.items()]
        if len(mb) > 5:
            mb = mb[:4] + ["Plus {} more Teams chats".format(len(mb) - 4)]
        entries.append({"title": "Microsoft Teams chats", "bullets": mb, "files": [], "repo": None})
    if not settings.get("teams_graph"):
        pass
    elif not ms_signed_in():
        confirm.append("Microsoft Teams isn't signed in - chats and calendar meetings aren't included "
                       "(menu > Settings > Sign in to Microsoft Teams).")
    else:
        confirm.append("Teams channel posts and 1:1 call history aren't available to your account through Graph - add them by hand if needed.")
    cal = calendar_events(day) if settings.get("calendar") else []
    if cal:
        confirm.append("Calendar.app events today (not added automatically): " + "; ".join(cal[:8]))

    # Manual notes (the skill says always include them), except plan lines
    notes = read_notes(day)
    plan = [n[1] for n in notes if re.match(r"(?i)^(plan|tomorrow|next)\s*:", n[1])]
    other = [n for n in notes if not re.match(r"(?i)^(plan|tomorrow|next)\s*:", n[1])]
    if other:
        entries.append({"title": "Other work (from your notes)", "bullets": [n[1] for n in other][:5],
                        "files": [], "repo": None})
    plan = [re.sub(r"(?i)^(plan|tomorrow|next)\s*:\s*", "", p) for p in plan]

    if not hook_installed():
        confirm.append("Terminal hook isn't installed - commands/QC runs weren't tracked.")
    seen_c = set()
    confirm = [c for c in confirm if not (c in seen_c or seen_c.add(c))]
    return {"entries": entries, "plan": plan, "confirm": confirm, "start": start, "end": end,
            "terminal": meaningful, "asana": ev, "teams": tm, "teams_graph": tev, "samples": samples, "repos": repos, "calendar": cal}


def format_report(day: dt.date, data: dict, style: str = "default") -> str:
    head = "**End of Day (EOD) Report – {}**".format(day.strftime("%A, %b %d, %Y").replace(" 0", " "))
    entries = data["entries"]
    lines = [head, ""]
    if style == "short":
        for e in entries:
            for b in e["bullets"]:
                lines.append("{}.".format(b.rstrip(".") + (" ({})".format(e["title"]) if e["title"] != "Other work (from your notes)" else "")))
        lines.append("And collaborate with members works as expected.")
    else:
        for i, e in enumerate(entries, 1):
            lines.append("{}. **{}**".format(i, e["title"]))
            lines += ["   - " + b for b in e["bullets"]]
            lines.append("")
        lines.append("{}. **Collaboration:** worked with team members as expected.".format(len(entries) + 1))
    if data["plan"]:
        lines += ["", "**Next Day Plan**", ""] + ["- " + p for p in data["plan"]]
    return "\n".join(lines).rstrip() + "\n"


def extras_digest(day: dt.date, data: dict, settings: dict) -> str:
    """Plain-text evidence for the optional Claude polish step."""
    L = ["Window: {} to {}".format(data["start"].strftime("%H:%M"), data["end"].strftime("%H:%M"))]
    L.append("\n## Git")
    for r in data["repos"]:
        L.append("- {} ({}): {} commits, tags {}, {} uncommitted".format(
            r["repo"].replace(str(HOME), "~"), r["branch"], len(r["commits"]), r["tags"] or "none", len(r["dirty"])))
        L += ["    {} {}".format(c["time"], c["subject"]) for c in r["commits"][:15]]
        if r["files"]:
            L.append("    files: " + ", ".join(r["files"][:12]) + (" ..." if len(r["files"]) > 12 else ""))
    L.append("\n## Terminal (meaningful commands)")
    for c in data["terminal"][-60:]:
        L.append("- {} rc={} {} $ {}".format(c["time"].strftime("%H:%M"), c["rc"], c["cwd"].replace(str(HOME), "~"), c["cmd"][:160]))
    L.append("\n## Asana (your activity)")
    for e in data["asana"]:
        L.append("- {} {} \"{}\" {}{}".format(e["time"].strftime("%H:%M"), e["action"], e["task"],
                                             ("[" + e["project"] + "]") if e["project"] else "",
                                             (" - " + e["text"]) if e["text"] else ""))
    L.append("\n## Teams / meetings")
    for m in data["teams"]["meetings"]:
        L.append("- {}-{} {} (~{} min)".format(m[1].strftime("%H:%M"), m[2].strftime("%H:%M"), m[0], int(round(m[3]))))
    for k, v in data["teams"]["per_view"].most_common(6):
        L.append("- Teams view '{}' ~{} min".format(k, int(round(v))))
    for k, v in data["teams"]["per_chat"].most_common(8):
        L.append("- Teams chat/channel '{}' ~{} min".format(k, int(round(v))))
    L.append("\n## Microsoft Teams (Graph: your calendar + your own messages)")
    for e in data.get("teams_graph", []):
        if e["kind"] == "meeting":
            L.append("- {}-{} meeting: {} ({})".format(e["time"].strftime("%H:%M"), e["end_dt"].strftime("%H:%M"),
                                                         e["title"], e.get("response", "")))
        else:
            L.append("- {} you wrote in '{}'{}".format(e["time"].strftime("%H:%M"), e["chat"],
                                                      (": " + redact(e["text"])) if e.get("text") else ""))
    if data.get("calendar"):
        L.append("\n## Calendar.app\n" + "\n".join("- " + c for c in data["calendar"]))
    return "\n".join(L)


def eod_dir() -> Path:
    d = WL / "eod"
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_eod(day: dt.date | None = None, now: dt.datetime | None = None) -> Path:
    """Build the draft and save ~/worklog/eod/EOD-DATE.md (report first, then draft-only notes)."""
    now = now or dt.datetime.now()
    day = day or now.date()
    settings = load_settings()
    data = build_entries(day, settings, now)
    report = format_report(day, data, settings.get("eod_style", "default"))
    body = report
    if data["confirm"]:
        body += "\n---\nDraft notes - check these, then delete this section before sending:\n\n" + \
                "\n".join("- " + c for c in data["confirm"]) + "\n"
    path = eod_dir() / "EOD-{}.md".format(day.isoformat())
    path.write_text(body, encoding="utf-8")
    (eod_dir() / ".last-evidence-{}.txt".format(day.isoformat())).write_text(
        extras_digest(day, data, settings), encoding="utf-8")
    return path


def report_only(path: Path) -> str:
    """The pasteable part of an EOD file (everything before the draft-notes divider)."""
    return path.read_text(encoding="utf-8").split("\n---\nDraft notes")[0].rstrip() + "\n"


def find_claude() -> str | None:
    for c in (HOME / ".local/bin/claude", Path("/opt/homebrew/bin/claude"), Path("/usr/local/bin/claude"),
              HOME / ".claude/local/claude", HOME / ".npm-global/bin/claude"):
        if c.exists():
            return str(c)
    return shutil.which("claude")


def find_skill() -> str | None:
    for p in SKILL_PATHS:
        if p.exists():
            return p.read_text(encoding="utf-8")
    return None


def wl_report(day: dt.date) -> str:
    wl = HOME / "bin" / "wl"
    if not wl.exists():
        return ""
    try:
        return subprocess.run([str(wl), "report", day.isoformat()], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120).stdout
    except Exception:
        return ""


def polish_with_claude(day: dt.date | None = None) -> Path:
    """Run the draft + evidence + your eod-report skill through the Claude Code CLI (`claude -p`)."""
    day = day or dt.date.today()
    claude = find_claude()
    if not claude:
        raise RuntimeError("Claude Code CLI not found. Install it, or use the plain draft.")
    skill = find_skill()
    if not skill:
        raise RuntimeError("eod-report skill not found at ~/claude-skills/skills/eod-report/SKILL.md")
    draft_path = write_eod(day)
    evidence = (eod_dir() / ".last-evidence-{}.txt".format(day.isoformat())).read_text(encoding="utf-8")
    prompt = (
        "Follow this skill exactly to write my End of Day report.\n\n=== SKILL ===\n{skill}\n=== END SKILL ===\n\n"
        "Today is {date}. Use ONLY the evidence below (it already covers {start} local to now). Do not invent work. "
        "Output the report in the skill's format, then a short 'Needs confirmation' list for anything unclear.\n\n"
        "=== TRACKER DRAFT ===\n{draft}\n\n=== EXTRA EVIDENCE (Asana, terminal, Teams, files) ===\n{evidence}\n\n"
        "=== WORKLOG DIGEST (wl report) ===\n{wl}\n"
    ).format(skill=skill, date=day.strftime("%A, %b %d, %Y"), start=load_settings()["window_start"], draft=draft_path.read_text(encoding="utf-8"),
             evidence=evidence, wl=wl_report(day)[:30000])
    r = subprocess.run([claude, "-p"], input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=420, cwd=str(HOME))
    if r.returncode != 0 or not r.stdout.strip():
        raise RuntimeError("Claude CLI failed: " + (r.stderr.strip()[:300] or "no output"))
    out = eod_dir() / "EOD-{}-claude.md".format(day.isoformat())
    out.write_text(r.stdout.strip() + "\n", encoding="utf-8")
    return out


# --------------------------------------------------------------------------- misc app helpers

def copy_to_clipboard(text: str) -> None:
    try:
        subprocess.run(["pbcopy"], input=text, text=True, encoding="utf-8", errors="replace", timeout=5)
    except Exception:
        pass


def login_plist_path() -> Path:
    return HOME / "Library" / "LaunchAgents" / "{}.plist".format(APP_LOGIN_LABEL)


def login_item_enabled() -> bool:
    return login_plist_path().exists()


def set_login_item(on: bool, launcher: list | None = None) -> None:
    import plistlib
    p = login_plist_path()
    uid = os.getuid()
    if on:
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as f:
            plistlib.dump({"Label": APP_LOGIN_LABEL, "ProgramArguments": launcher, "RunAtLoad": True,
                           "ProcessType": "Interactive"}, f)
        subprocess.run(["launchctl", "bootout", "gui/{}/{}".format(uid, APP_LOGIN_LABEL)], capture_output=True)
        subprocess.run(["launchctl", "bootstrap", "gui/{}".format(uid), str(p)], capture_output=True)
    else:
        subprocess.run(["launchctl", "bootout", "gui/{}/{}".format(uid, APP_LOGIN_LABEL)], capture_output=True)
        if p.exists():
            p.unlink()


def status_summary(now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now()
    if not is_tracking():
        return "Not tracking"
    since = tracking_started_at()
    n_app = sum(1 for _ in open(p_activity(now.date()), encoding="utf-8", errors="replace")) if p_activity(now.date()).exists() else 0
    n_term = sum(1 for _ in open(p_terminal(now.date()), encoding="utf-8", errors="replace")) if p_terminal(now.date()).exists() else 0
    n_asana = sum(1 for _ in open(p_asana(now.date()), encoding="utf-8", errors="replace")) if p_asana(now.date()).exists() else 0
    n_teams = sum(1 for _ in open(p_teams(now.date()), encoding="utf-8", errors="replace")) if p_teams(now.date()).exists() else 0
    return "Tracking since {} · {} app samples · {} commands · {} Asana · {} Teams".format(
        since.strftime("%H:%M") if since else "?", n_app, n_term, n_asana, n_teams)


# --------------------------------------------------------------------------- Microsoft Teams via Microsoft Graph

MS_KEYCHAIN = "worklog-msgraph"
MS_SCOPES = "offline_access User.Read Calendars.Read Chat.Read"


class GraphError(Exception):
    pass


def _kc_get(service: str) -> str | None:
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None
    except Exception:
        return None


def _kc_set(service: str, value: str) -> None:
    user = os.environ.get("USER", "user")
    r = subprocess.run(["security", "add-generic-password", "-a", user, "-s", service, "-w", value, "-U"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
    if r.returncode != 0:
        raise GraphError("Could not save to Keychain: " + r.stderr.strip())


def _ms_login_base() -> str:
    return (os.environ.get("WT_MS_LOGIN_BASE") or "https://login.microsoftonline.com").rstrip("/")


def _ms_graph_base() -> str:
    return (os.environ.get("WT_MS_GRAPH_BASE") or "https://graph.microsoft.com/v1.0").rstrip("/")


def _post_form(url: str, data: dict):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except ValueError:
            return e.code, {}
    except urllib.error.URLError as e:
        raise GraphError("Network error: {}".format(e.reason))


def _friendly_ms_error(js: dict) -> str:
    desc = (js.get("error_description") or js.get("error") or "unknown error").split("\n")[0]
    if "AADSTS65001" in desc or "AADSTS90094" in desc or "AADSTS900941" in desc or "admin" in desc.lower():
        return ("Your Microsoft admin must approve read access first (" + desc[:120] +
                "). Ask IT to grant consent, or register your own app and set ms_client_id in tracker.json.")
    return desc[:200]


def ms_signed_in() -> bool:
    return bool(os.environ.get("WT_MS_REFRESH") or _kc_get(MS_KEYCHAIN))


def ms_device_start(settings: dict) -> dict:
    url = "{}/{}/oauth2/v2.0/devicecode".format(_ms_login_base(), settings["ms_tenant"])
    st, js = _post_form(url, {"client_id": settings["ms_client_id"], "scope": MS_SCOPES})
    if st != 200 or "device_code" not in js:
        raise GraphError(_friendly_ms_error(js))
    return js


def ms_device_finish(settings: dict, dev: dict) -> None:
    """Wait until the user finishes signing in on the web page, then store the refresh token in Keychain."""
    url = "{}/{}/oauth2/v2.0/token".format(_ms_login_base(), settings["ms_tenant"])
    interval = int(dev.get("interval", 5))
    deadline = time.time() + int(dev.get("expires_in", 900))
    while time.time() < deadline:
        time.sleep(interval)
        st, js = _post_form(url, {"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                  "client_id": settings["ms_client_id"], "device_code": dev["device_code"]})
        if "refresh_token" in js:
            _kc_set(MS_KEYCHAIN, js["refresh_token"])
            return
        err = js.get("error", "")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        raise GraphError(_friendly_ms_error(js))
    raise GraphError("Sign-in timed out. Try again.")


def ms_access_token(settings: dict) -> str:
    refresh = os.environ.get("WT_MS_REFRESH") or _kc_get(MS_KEYCHAIN)
    if not refresh:
        raise GraphError("Not signed in to Microsoft.")
    url = "{}/{}/oauth2/v2.0/token".format(_ms_login_base(), settings["ms_tenant"])
    st, js = _post_form(url, {"grant_type": "refresh_token", "client_id": settings["ms_client_id"],
                              "refresh_token": refresh, "scope": MS_SCOPES})
    if "access_token" not in js:
        raise GraphError(_friendly_ms_error(js) + " (sign in again from the menu)")
    if js.get("refresh_token") and not os.environ.get("WT_MS_REFRESH"):
        try:
            _kc_set(MS_KEYCHAIN, js["refresh_token"])
        except GraphError:
            pass
    return js["access_token"]


def _graph_get(token: str, path: str, params: dict | None = None) -> dict:
    url = path if path.startswith("http") else _ms_graph_base() + path
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    for attempt in range(3):
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json",
                                                   "Prefer": 'outlook.timezone="UTC"'})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < 2:
                time.sleep(min(int(e.headers.get("Retry-After", "5")), 30))
                continue
            if e.code == 401:
                raise GraphError("Microsoft rejected the sign-in (401). Sign in again from the menu.")
            if e.code == 403:
                raise GraphError("Microsoft says access is not allowed (403) for {} - admin approval may be needed.".format(
                    path.split("?")[0]))
            raise GraphError("Microsoft Graph error {} on {}".format(e.code, path.split("?")[0]))
        except urllib.error.URLError as e:
            raise GraphError("Network error: {}".format(e.reason))
    raise GraphError("Microsoft Graph rate limit")


def _graph_pages(token: str, path: str, params: dict | None = None, max_pages: int = 3):
    data = _graph_get(token, path, params)
    for _ in range(max_pages):
        for item in data.get("value", []):
            yield item
        nxt = data.get("@odata.nextLink")
        if not nxt:
            return
        data = _graph_get(token, nxt)


def _graph_dt(s: str | None):
    """Graph timestamps -> aware datetime (UTC assumed when there is no zone). Handles 7-digit fractions."""
    if not s:
        return None
    s = re.sub(r"(\.\d{6})\d+", r"\1", s.replace("Z", "+00:00"))
    try:
        d = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _strip_html(s: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", s or "").replace("&nbsp;", " ").replace("&amp;", "&").split())


def _chat_name(chat: dict, me_id: str) -> str:
    if chat.get("topic"):
        return chat["topic"]
    others = [m.get("displayName") for m in chat.get("members", []) if m.get("userId") != me_id and m.get("displayName")]
    if others:
        return ", ".join(others[:3]) + (" +{}".format(len(others) - 3) if len(others) > 3 else "")
    return {"oneOnOne": "1:1 chat", "meeting": "Meeting chat", "group": "Group chat"}.get(chat.get("chatType"), "Chat")


def poll_teams(settings: dict, now: dt.datetime | None = None) -> int:
    """Pull today's (window start -> now) calendar meetings and YOUR chat messages from Microsoft Graph."""
    now = now or dt.datetime.now()
    start, _ = window_for(now.date(), settings, now)
    token = ms_access_token(settings)
    me = _graph_get(token, "/me", {"$select": "id,displayName"})
    me_id = me["id"]
    f = p_teams(now.date())
    f.parent.mkdir(parents=True, exist_ok=True)
    seen = set()
    if f.exists():
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                seen.add(json.loads(line)["id"])
            except (ValueError, KeyError):
                pass
    new = []
    utc = dt.timezone.utc
    s_utc = start.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    e_utc = now.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # meetings from the calendar
    for ev in _graph_pages(token, "/me/calendarView", {
            "startDateTime": s_utc, "endDateTime": e_utc, "$top": 50,
            "$select": "subject,start,end,isOnlineMeeting,isCancelled,responseStatus,isOrganizer,attendees,showAs"}):
        if ev.get("isCancelled"):
            continue
        resp = (ev.get("responseStatus") or {}).get("response", "")
        if resp == "declined":
            continue
        if not (ev.get("isOnlineMeeting") or len(ev.get("attendees", [])) >= 1):
            continue
        sd, ed = _graph_dt((ev.get("start") or {}).get("dateTime")), _graph_dt((ev.get("end") or {}).get("dateTime"))
        if not sd or not ed:
            continue
        rid = "evt-" + ev.get("id", "") + "-" + sd.isoformat()
        if rid in seen:
            continue
        seen.add(rid)
        new.append({"id": rid, "kind": "meeting", "ts": sd.astimezone().isoformat(timespec="seconds"),
                    "end": ed.astimezone().isoformat(timespec="seconds"), "title": (ev.get("subject") or "(no title)")[:100],
                    "online": bool(ev.get("isOnlineMeeting")), "response": "organizer" if ev.get("isOrganizer") else resp})

    # your own chat messages
    budget = 30
    for chat in _graph_pages(token, "/me/chats", {"$expand": "members,lastMessagePreview", "$top": 50,
                                                   "$orderby": "lastMessagePreview/createdDateTime desc"}, max_pages=3):
        last = _graph_dt(((chat.get("lastMessagePreview") or {}).get("createdDateTime")))
        if last and last < start.astimezone():
            break            # chats are sorted newest-first, so nothing further is from today
        if budget <= 0:
            break
        budget -= 1
        name = _chat_name(chat, me_id)
        done = False
        for m in _graph_pages(token, "/me/chats/{}/messages".format(chat["id"]),
                              {"$top": 50, "$orderby": "createdDateTime desc"}, max_pages=2):
            created = _graph_dt(m.get("createdDateTime"))
            if not created or created < start.astimezone():
                done = True
                break
            if m.get("messageType") != "message":
                continue
            if (((m.get("from") or {}).get("user")) or {}).get("id") != me_id:
                continue
            rid = "msg-" + m["id"]
            if rid in seen:
                continue
            seen.add(rid)
            snippet = _strip_html((m.get("body") or {}).get("content", ""))[:160] if settings.get("teams_message_snippets") else ""
            new.append({"id": rid, "kind": "message", "ts": created.astimezone().isoformat(timespec="seconds"),
                        "chat": name, "chat_type": chat.get("chatType", ""), "text": snippet})
        if done:
            continue
    if new:
        with open(f, "a", encoding="utf-8") as fh:
            for ev in new:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
    return len(new)


def read_teams(day: dt.date, start: dt.datetime, end: dt.datetime) -> list:
    out = []
    f = p_teams(day)
    if not f.exists():
        return out
    for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            ev = json.loads(line)
            t0 = dt.datetime.fromisoformat(ev["ts"]).astimezone().replace(tzinfo=None)
            t1 = dt.datetime.fromisoformat(ev["end"]).astimezone().replace(tzinfo=None) if ev.get("end") else t0
        except (ValueError, KeyError):
            continue
        if start <= t0 <= end:
            ev["time"], ev["end_dt"] = t0, t1
            out.append(ev)
    return sorted(out, key=lambda e: e["time"])
