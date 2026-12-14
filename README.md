# WorkTracker (macOS menu-bar app)

A menu-bar toggle (**○** off, **●** tracking) that records your workday into `~/worklog` and writes an
end-of-day (EOD) report in the format of your `eod-report` skill.

## Install

1. Download the latest `WorkTracker-<version>-arm64.dmg` from **Releases**.
2. Open it and drag **WorkTracker** into **Applications**, then open it.
3. If macOS blocks it (the app is not notarized): **System Settings > Privacy & Security > Open Anyway**.
4. Tracking starts by itself when the app opens, and the app adds itself to **Launch at login** the first time
   (untick it under Settings to stop that; set `"auto_start": false` in `~/worklog/tracker.json` to turn both off).
   Under **● > Settings** set up:
   - **Install terminal hook** (adds a 2-line block to `~/.zshrc`; open a new terminal tab afterwards)
   - **Set Asana token…** (Asana > My Settings > Apps > Manage Developer Apps > New access token)
5. For window titles allow **Accessibility** for WorkTracker (System Settings > Privacy & Security > Accessibility).
   macOS also asks once to let WorkTracker control System Events and your browser (Automation): click Allow.

Apple Silicon only (the release is built on an arm64 runner). To remove it, drag the app to the Trash; use
**Settings > Remove terminal hook** first if you installed the hook. Your data in `~/worklog` is kept.

## What it tracks (only while ● is on)

| Source | How |
|---|---|
| Apps, window titles, browser tabs (Chrome, Safari, Edge, Brave, Arc) | every 60 s, same TSV format as the `wl` sampler (URL query strings removed). If `wl start` is already running, the app skips this to avoid duplicates. |
| Terminal commands (Terminal, Warp, iTerm, VS Code/Cursor) | zsh hook logs time, exit code, duration, folder, command. Start a command with a space to keep it out. Secrets are masked when reports are built. |
| Asana | polls the Asana API every 5 min: your comments, completions, due-date changes, moves on tasks **assigned to you**. |
| Teams / Zoom / Meet meetings and chat time | from window titles (no sign-in needed). |
| Git commits and changed files | read from your repos when the EOD is built. |

## EOD report

- **Generate EOD (draft)** writes `~/worklog/eod/EOD-YYYY-MM-DD.md` and copies the report. It follows the `eod-report` skill:
  bold dated heading, numbered entries with 2-5 past-tense bullets, window 09:00 local to now, your notes always included,
  `plan:` notes become **Next Day Plan**, and it ends with the Collaboration line. Anything uncertain goes under
  "Draft notes" below a divider.
- **Polish EOD with Claude** runs the draft + evidence + your `SKILL.md` through the Claude Code CLI (`claude -p`).
- The draft is also written automatically at 18:00 (change under Settings) while tracking is on.

## Teams sign-in (off by default)

Microsoft Graph sign-in is hidden unless `"teams_graph": true` is set in `~/worklog/tracker.json`. It uses Microsoft's public "Graph Command Line Tools" app with read-only scopes (Calendars.Read, Chat.Read, User.Read).
If your company needs admin approval the menu says "admin must approve": ask IT, or register your own Azure app
(public client, device-code flow, same scopes) and set `ms_client_id` in `~/worklog/tracker.json`.
Channel posts and 1:1 call history need admin-only permissions and are not read.

## Settings file

`~/worklog/tracker.json` (all optional): `window_start`, `eod_time`, `eod_style` (`default`/`short`), `sample_interval_sec`,
`idle_limit_sec`, `asana_poll_sec`, `teams_poll_sec`, `teams_message_snippets`, `calendar`, `ms_client_id`, `ms_tenant`,
`teams_views`, `meeting_regex`, `min_meeting_minutes`.

## Build and release

- Push a tag like `mac-v1.0.0` -> GitHub Actions (`.github/workflows/build-mac.yml`) runs the tests, builds
  `WorkTracker.app` with py2app on `macos-14`, ad-hoc signs it, makes the DMG and publishes a GitHub Release.
- Run it by hand from the Actions tab (workflow_dispatch) to get the DMG as a build artifact.
- Locally on a Mac: `pip install py2app rumps && bash scripts/make_icns.sh && python setup.py py2app && bash scripts/make_dmg.sh 1.0.0`
- Run from source: `bash scripts/dev-run.sh`
- Tests: `python tests/test_core.py`, `python tests/test_teams.py`, `python tests/smoke_app.py` (fake data, stubbed menu bar).

## Limits

- Asana's API only lists tasks assigned to you. Meetings and Teams chats are partly inferred from window titles.
- Product names are guessed from repo folder names; release status is inferred from your terminal commands.
- Data never leaves your Mac except the Asana and Microsoft Graph API calls and, if you use it, the Claude polish step.
