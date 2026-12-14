# fbwatcher

Watches Facebook groups you belong to (public or private), and personal profiles you can see, for keywords and sends matches to Telegram or Zalo.

Facebook has no API for reading group posts, so this drives your installed Google Chrome
logged in as you, reads the feed data the page loads, and matches it locally. **Automated access
breaks Facebook's Terms of Service** and can get your account checkpointed. Run it from your own
machine and home IP. The account risk comes mostly from how often and how much it reads, not
from browser fingerprints, so the defaults stay close to a person's pace: one pass over the
groups every ~20 min, in random order, with gradual scrolling and random pauses, in a visible
browser that drops the usual automation flags. The watcher stops itself and alerts you if
Facebook logs it out.

## Install

You need [Google Chrome](https://www.google.com/chrome/). The installer sets up everything else,
including Python (through [uv](https://docs.astral.sh/uv/)). It then starts the settings page, which
you open by clicking the address it prints, and leaves a shortcut for next time.

**Windows:** double-click `install.cmd` in a downloaded copy, or paste this into PowerShell:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/dp195/fbwatcher/main/install.ps1 | iex"
```

**macOS and Linux:** run `sh install.sh` in a downloaded copy, or paste this into Terminal:

```bash
curl -LsSf https://raw.githubusercontent.com/dp195/fbwatcher/main/install.sh | sh
```

The shortcut is `fbwatcher` on the Windows desktop and Start menu, `fbwatcher.command` on the
macOS desktop, and a `fbwatcher` app entry on Linux. Each starts the settings page in a terminal
window and prints its address; closing that window quits fbwatcher. New terminals also have the `fbwatcher` command.

Settings and the Facebook login are kept in your user folder: `%APPDATA%\fbwatcher` on Windows,
`~/Library/Application Support/fbwatcher` on macOS, `~/.config/fbwatcher` on Linux.
`fbwatcher config-path` prints the exact file. (A `config.yaml` in the folder you run
fbwatcher from takes precedence, as does `-c FILE`.)

### Updating

The installer selects the latest stable GitHub release. In Settings, use **App updates → Update and restart**
when a new release is available. While `fbwatcher run` (or **Start watching**) is running, it also messages you on Telegram/Zalo once
when a newer release comes out (checked daily, one message per release); turn that off with
**Message me when a new fbwatcher version is available** in Settings or `poll.notify_updates: false`. The watcher pauses while the package is replaced and resumes after
the app restarts if it was running before. Your settings and Facebook login stay in your user folder.

If the install fails, fbwatcher tries to restore the previous release. Settings shows the outcome and
the update log location. If Settings does not reopen, run the installer again. Older installations
can also rerun the installer to enable in-app updates. To install from a local folder or another source,
set `FBWATCHER_SOURCE` before running the installer.

To uninstall, run `uv tool uninstall fbwatcher`, delete the shortcut, and delete that folder if you
don't want to keep your settings.

### From source, for development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
playwright install chromium
cp src/fbwatcher/config.example.yaml config.yaml
```

## Setup

The settings page (`fbwatcher ui`) walks through all of this; here is what it involves.

1. **Telegram bot:** message [@BotFather](https://t.me/BotFather), run `/newbot`, copy the token.
   Send your new bot any message, then get your chat id from [@userinfobot](https://t.me/userinfobot).
2. Export them (or put the values straight into `config.yaml`):
   ```bash
   export TELEGRAM_BOT_TOKEN=123456:ABC...
   export TELEGRAM_CHAT_ID=123456789
   ```
   **Zalo bot (optional, instead of or alongside Telegram):** in the Zalo app, open Zalo Bot Creator
   and create a bot (its name must start with `Bot`), then copy its token. Message the bot once; in the
   UI's Zalo card, paste the token and press **Check for messages**, and pick your chat to fill in the
   chat id. (By hand: open `https://bot-api.zaloplatforms.com/bot<TOKEN>/getUpdates` in a browser and
   read `message.chat.id`. Both need the bot to have no webhook set.) Set `ZALO_BOT_TOKEN` and `ZALO_CHAT_ID` the same way and fill in the `zalo:` section
   of `config.yaml` (see the commented example there).
3. **Groups and topics:** add each group's id from its URL (`facebook.com/groups/<id>`) to
   `config.yaml`, then a topic for each thing you're looking for, with its keywords and the
   groups to look in (see [Topics and keywords](#topics-and-keywords)).
4. **Log in once.** A browser window opens; log in and finish any 2FA, then press Enter in the
   terminal. The session is saved in `data/browser-profile/` next to your config file, which is as
   sensitive as your password.
   ```bash
   fbwatcher login
   ```

## Web UI

```bash
fbwatcher ui
```

This serves `http://127.0.0.1:8765/` and prints the address; click it to open the page (use `--port`
to change it, or `--open` to have a browser tab opened for you). From there you can edit the settings, log in to Facebook, send a Telegram test message,
resend the latest match, run a dry-run scan, and start or stop watching, with the live log
underneath. Settings are
checked before saving, and saving rewrites `config.yaml` without its comments. Changes take
effect the next time you start watching. Quitting the UI (Ctrl+C) stops anything it started.

**Saved posts** (`/posts`, linked at the top of the page) lists the posts the watcher matched, newest
first, with search. Only posts matched since this was added are kept.

The UI only listens on localhost and refuses requests from other websites. Anyone else with
access to your user account on this machine could still open it.

Steps 2–4 of the setup can all be done from the UI instead.

## Usage

```bash
fbwatcher test-notify          # check Telegram and Zalo work
fbwatcher test-ai [TEXT]       # check the AI model judges a post as you expect
fbwatcher once --dry-run       # scan everything, log what would match, change nothing
fbwatcher run                  # watch until stopped
fbwatcher resend [POST_ID]     # read the latest matched post (or POST_ID) again and send it
```

The first real scan of each group records the posts already there without notifying, so you
aren't flooded. After that you get one message per new matching post, headed with the topics
it matched and the keywords found for each.

If the post has photos, they arrive as a Telegram album (up to `telegram.max_photos`, at most 10)
with the post text as the caption. Captions are limited to 1024 characters, so long posts are cut
shorter than in text-only messages. If no photo can be downloaded, you get the text message
instead. Set `telegram.send_photos: false` to always get text only. Videos aren't sent.

Each channel has an **Enabled** switch in the UI (`enabled: false` in the YAML) that turns it off while
keeping its token and chat id, so you can pause Zalo without losing the setup. At least one channel has
to be on to start watching.

With both `telegram` and `zalo` configured, every post goes to both. A post counts as delivered once
one of them accepts it, so a broken channel is logged but doesn't make the other repeat the post. Zalo
messages are plain text (a bare link opens the post). Zalo has no albums: up to `zalo.max_photos`
(default 3) photos are sent as separate messages, the first with the post text as its caption. Zalo
downloads each photo from Facebook itself; if it can't, you get the text only.

`run` exits with code 2 when the Facebook session is lost (logged out or hit a checkpoint).
Open the browser with `fbwatcher login`, sort it out by hand, then start it again.

### Log file

`run`, `once` and `resend` also write their log to `data/fbwatcher.log` (next to the database, or set
`storage.log_path`), so it survives restarts and you can look back at what happened before a failure. Each
start is marked with a `=== fbwatcher run started ===` line, a crash is recorded with its traceback, and the
file rotates at 1 MB, keeping five old ones (`fbwatcher.log.1` … `.5`). `-v` also saves the debug lines. Set
`storage.log_path: ""` to turn the file off.

### Running in the background

`headless: false` is less likely to be flagged, but it opens a window on every pass. To keep a
real, windowed Chrome without it appearing on your desktop, set `browser.virtual_display: true`
(in the UI: **Browser window → Hidden**) and install Xvfb:

```bash
sudo apt install xvfb
```

fbwatcher then starts its own invisible screen for each pass. Logging in still opens on your
real screen, since you have to type into it.

The invisible screen is 1920×1080, and Chrome fills it like a maximized window. It has no GPU of
its own, so Chrome would fall back to SwiftShader, a software GPU whose name websites can read
through WebGL and a well-known sign of a bot. When the machine has a GPU (a render node in
`/dev/dri`), fbwatcher has Chrome draw with it instead, and WebGL then names the same GPU as Chrome
on your desktop. Headless mode does the same on Linux, through Vulkan, and also reports a
1920×1080 screen instead of headless Chrome's 800×600.

Plain `xvfb-run -a fbwatcher run` is not enough on a Wayland desktop (Ubuntu's default): Chrome
prefers Wayland whenever `WAYLAND_DISPLAY` is set, so its window still shows up. The built-in
option removes that variable and forces Chrome onto X11.

As a systemd user service (`~/.config/systemd/user/fbwatcher.service`), with `virtual_display: true`
in your config:

```ini
[Unit]
Description=fbwatcher

[Service]
WorkingDirectory=%h/Documents/Code/fbwatcher
EnvironmentFile=-%h/Documents/Code/fbwatcher/.env
ExecStart=%h/Documents/Code/fbwatcher/.venv/bin/fbwatcher run
Restart=on-failure
RestartPreventExitStatus=2

[Install]
WantedBy=default.target
```

`RestartPreventExitStatus=2` keeps systemd from restarting it after a lost session. On a
machine with no desktop at all, see [Running on a server with no desktop](#running-on-a-server-with-no-desktop).

### Using the login from your everyday Chrome

Instead of logging in separately, fbwatcher can reuse the Facebook login of a profile in your
normal Google Chrome. In the UI, pick it under **Browser → Facebook login**, or set:

```yaml
browser:
  channel: chrome
  main_profile: Default   # folder under Chrome's data dir; "Profile 1" etc. for other profiles
```

Before every pass it copies that profile's cookie database into `data/browser-profile-main/`,
deletes every cookie that isn't for facebook.com, and starts Chrome with your desktop keyring so
it can read them. Your everyday Chrome can stay open, and nothing is written back to it. Log in
or out there and fbwatcher follows on the next pass. `fbwatcher login` (or **Check Facebook
login** in the UI) just checks that the profile is logged in.

Why not drive the profile directly: Chrome 136+ refuses automation on its own data folder, and
a profile is locked while Chrome has it open.

Things to know:

- It needs Google Chrome (not the bundled Chromium) and an unlocked desktop keyring. That's
  automatic on a normal desktop login, but it won't work on a server with no desktop.
- Facebook sees the same session from your Chrome and from fbwatcher's. Both run on the same
  machine and IP, so this looks like two windows, but a checkpoint now locks your everyday
  browsing too.

Chrome's data dir is found per OS (`~/.config/google-chrome` on Linux, `~/Library/Application
Support/Google/Chrome` on macOS, `%LOCALAPPDATA%\Google\Chrome\User Data` on Windows); override it
with `browser.main_user_data_dir`. The keyring step above is Linux-specific. On Windows, Chrome
encrypts cookies with a key stored outside the Cookies file, so copied cookies may not decrypt
there; if the copied login doesn't take, use `fbwatcher login` instead.

### Using a Chrome you started yourself

Instead of letting fbwatcher launch Chrome, you can attach it to a Chrome window you opened. It
works in a new tab and leaves the browser running afterwards. Chrome won't expose the debugging
port on your everyday profile, so give it a dedicated one:

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir="$HOME/.config/fbwatcher-chrome"
```

Then set `browser.cdp_url: http://127.0.0.1:9222` and log in to Facebook in that window. While
the port is open, any program on your machine can control that browser, so close it when you're
not watching.

## Running on a server with no desktop

`virtual_display` uses Xvfb and so only works on Linux; on Windows and macOS, config loading rejects
it. Use `browser.headless: true` there (in the UI: **Browser window → Headless**).

Headless Chrome normally puts `HeadlessChrome` in its user agent. fbwatcher replaces it with the
user agent the same Chrome sends with a window, and saves that in
`data/browser-profile/fbwatcher-user-agent.txt` because it has to be passed in when Chrome starts.
The first headless run, and the first run after a Chrome update, start Chrome twice to get it
right. Setting `browser.user_agent` turns this off.

Chrome still runs headed, drawing into an Xvfb virtual display instead of a screen. When you
need to see it, to log in or clear a checkpoint, you attach VNC to that display through an SSH
tunnel. Use a machine on your home connection if you can; Facebook checkpoints logins from
datacenter IPs far more often.

### 1. Install

```bash
sudo apt install -y xvfb x11vnc
```

Then either install Google Chrome:

```bash
wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
sudo apt install -y ./google-chrome-stable_current_amd64.deb
```

or use Playwright's Chromium with the system libraries it needs, and set `browser.channel: null`:

```bash
.venv/bin/playwright install --with-deps chromium
```

### 2. Keep a virtual display running

Use a fixed display number so VNC knows where to attach. `~/.config/systemd/user/xvfb.service`:

```ini
[Unit]
Description=Virtual display :99

[Service]
ExecStart=/usr/bin/Xvfb :99 -screen 0 1280x900x24 -nolisten tcp
Restart=always

[Install]
WantedBy=default.target
```

`~/.config/systemd/user/fbwatcher.service` (adjust the paths to where you cloned the repo):

```ini
[Unit]
Description=fbwatcher
Requires=xvfb.service
After=xvfb.service

[Service]
WorkingDirectory=%h/fbwatcher
EnvironmentFile=-%h/fbwatcher/.env
Environment=DISPLAY=:99
ExecStart=%h/fbwatcher/.venv/bin/fbwatcher run
Restart=on-failure
RestartPreventExitStatus=2

[Install]
WantedBy=default.target
```

`.env` holds `TELEGRAM_BOT_TOKEN=...` and `TELEGRAM_CHAT_ID=...` if your config reads them
from the environment. Enable the display now; enable the watcher after logging in (step 3).
`enable-linger` keeps user services running when you're not logged in over SSH.

```bash
systemctl --user enable --now xvfb.service
sudo loginctl enable-linger $USER
```

### 3. Log in through VNC and the web UI

From your own computer, open an SSH session that forwards the UI and VNC ports:

```bash
ssh -L 8765:127.0.0.1:8765 -L 5900:127.0.0.1:5900 you@server
```

In that session, start the UI on the virtual display:

```bash
DISPLAY=:99 .venv/bin/fbwatcher ui
```

In a second SSH session, share the display over VNC, reachable only through the tunnel. It
exits when you disconnect:

```bash
x11vnc -display :99 -localhost -rfbport 5900 -nopw -once
```

Then on your computer:

1. Open `http://localhost:8765`, fill in the settings and save.
2. Click **Log in to Facebook**.
3. Connect a VNC viewer (Remmina, TigerVNC, RealVNC) to `localhost:5900`. Log in in the Chrome
   window you see there and finish any 2FA.
4. Click **I've logged in**, then run **Scan once (dry run)** to check posts are found.
5. Quit the UI (Ctrl+C) and start the service:

   ```bash
   systemctl --user enable --now fbwatcher.service
   ```

Only one Chrome can use the profile at a time, so stop the service
(`systemctl --user stop fbwatcher`) before opening the UI again. Keep the same port number on
both ends of the tunnel (8765→8765): the UI refuses requests addressed to any other host or port.

If Telegram tells you the watcher stopped because the session was lost, repeat step 3 to see
what Facebook wants, then start the service again.

## Topics and keywords

A topic is a set of keywords and the groups to look for them in. Groups are listed once and
topics refer to them by id, so one group can serve several topics:

```yaml
groups:
  - id: "2439543696065683"
    name: DHC
  - id: "123456789012345"
    name: Đồng hồ cũ

topics:
  - name: Watches
    keywords: [seiko, casio]
    groups: ["2439543696065683", "123456789012345"]
  - name: Deals
    keywords: [giá rẻ, thanh lý]
    exclude: [cho thuê]       # only for this topic
    groups: ["123456789012345"]

exclude: [đã bán]           # for every topic
```

A post that matches several topics is sent once and lists each topic with its keywords. Groups
that no active topic lists are skipped and never opened.

### Personal profiles

A group entry with `kind: profile` watches a person's profile instead. Its `id` is the username
from `facebook.com/<username>` or a numeric id (`facebook.com/profile.php?id=<id>`); pasting the
whole address works too. In the UI, pick **Profile** in the row's **Type** column. Topics list a
profile in `groups` like any group, and it gets the same first-scan baseline, dedupe and
max-age filtering.

**Every new post is sent**, whether or not a topic matches it (tick **All posts** in the UI, or
`notify_all: true`, which is the default for profiles). A post that does match a topic still lists its
keywords. Set `notify_all: false` on a profile to send only topic matches, or `notify_all: true` on
a group to follow it the same way. Global `exclude` words don't apply to a source that sends
everything, and the AI isn't asked about its posts (no cost); only keywords are shown. A source with `notify_all` is visited even if no topic lists it, and if every source has
it you need no topics at all.

```yaml
groups:
  - id: zuck
    name: Mark
    kind: profile
```

You only see what your logged-in account can see: a friend's or public profile's posts, nothing on
a private one you aren't friends with. Profile timelines are read the same way as group feeds, so
if `No posts parsed from ...` shows for a profile you can open in Chrome, dump it as described
under [When it stops finding posts](#when-it-stops-finding-posts). Adding a topic only affects posts that appear
afterwards, since posts already seen aren't checked again.

To pause a topic without deleting it, set `active: false` on it (in the UI, untick **Active**).
A paused topic isn't matched and its groups aren't opened unless another active topic uses them.
Posts that other topics already saw while it was paused aren't checked against it afterwards.

### Keywords

| Keyword | Matches | Doesn't match |
|---|---|---|
| `gia re` | giá rẻ, gia re, GIÁ RẺ | |
| `bán` | bán, ban | bạn |
| `cho thuê` | cho thuê, cho  thuê (any whitespace) | cho thuêbao |
| `re:\d+\s*(tr\|triệu)\b` | 5tr, 12 triệu | |

Keywords match whole words, ignoring case. Write one **without diacritics** to match any
accents. Write it **with diacritics** to match that spelling or the unaccented form only.
A post containing an `exclude` entry isn't notified, for that topic or (top-level) for any.

### Describing a topic in plain language

Keywords miss posts that say the same thing differently. A topic can also have a `description`
in plain language, and an AI model decides whether each new post fits it:

```yaml
ai:
  base_url: https://generativelanguage.googleapis.com/v1beta/openai/   # Google Gemini; any OpenAI-compatible API works
  model: gemini-3.5-flash-lite
  api_key: ${GEMINI_API_KEY}   # a key from Google AI Studio

topics:
  - name: Vintage Seiko
    description: Someone selling a used Seiko watch made before 2000, not straps or parts
    keywords: [seiko]    # optional: a hit is a match whatever the model says
    groups: ["2439543696065683"]
```

- **Keywords and the model are separate.** A post matches the topic if a keyword hits *or* the
  model says it fits. Every new post in the topic's groups goes to the model, whether or not a
  keyword hits, so the model can find posts the keywords miss.
- The message shows both: "Keywords: …" for keyword hits and "🤖 …" with the model's reason.
  When a keyword hits but the model says no, the post is still sent, marked
  "🤖 Not a match: …", which shows where the two disagree.
- **Let the model veto keyword hits.** By default a keyword hit is always sent, even when the model
  disagrees. Set `ai_can_veto: true` on a topic with both keywords and a description (in the UI,
  **Don't send keyword hits the AI says aren't a match**) and a hit the model rejects is dropped
  instead of sent. The model's answer then decides every post for that topic. If the API fails, the
  post is checked again next pass, as usual.
- To keep calls down, set `ai_keyword_matches_only: true` on a topic with keywords (in the UI,
  **Only send posts that hit a keyword to the AI**). The model then sees only keyword hits, so
  it can't find posts the keywords miss; it still adds its reason or flags "Not a match".
- Each post is sent to the model once, with all the described topics for its group.
- Posts aren't sent on a group's first scan, when they're older than `max_post_age_hours`, or
  when an `exclude` entry matches. Cost follows the number of new posts, not how often it runs.
- If the API fails, the posts stay unseen and are checked on the next pass.
- Posts with no text (photos only) can't be judged and never match a description.

**Privacy:** post text from these groups, private ones included, goes to the API provider. To
keep it on your machine, run a local model with [Ollama](https://ollama.com) and set
`base_url: http://localhost:11434/v1` with no `api_key`. Small local models are less reliable on
Vietnamese, so try one first:

```bash
fbwatcher test-ai "Pass lại Seiko 5 đời 1990, máy zin, giá 2tr"
fbwatcher once --dry-run      # logs each match with the model's reason
```

`test-ai` asks about your described topics (or a sample topic) and prints each verdict. It's
also the **Test AI** button in the UI. The UI has the AI settings under **AI matching** and a
description box on each topic.

To see exactly what is sent to the model and what it replies, set `log_requests: true` under
`ai` (or tick **Show AI requests and replies in the log** in the UI). Each request's topic list
and post text, and the model's raw reply, then appear in the log of every run and of `test-ai`.
`-v` shows them too, along with all other debug output.

### Older configs

Configs written before topics existed still load: the shared `keywords` become a topic named
"General" over all groups, and a group with its own keywords gets a topic of its own. Saving
from the UI writes the new layout.

## When it stops finding posts

Facebook changes its page data every so often. If the logs say `No posts parsed from ...` for
groups you're a member of:

```bash
fbwatcher once --dry-run --group <id> --dump dumps/
```

Then look for `"post_id"` in the files under `dumps/` and adjust [src/fbwatcher/parser.py](src/fbwatcher/parser.py).

## Layout

| Module | Role |
|---|---|
| `fetcher.py` | Chrome on a persistent profile (or attached over CDP); loads each group sorted by new and scrolls |
| `parser.py` | Pulls `Story` objects (id, text, author, time) out of embedded JSON and GraphQL responses |
| `config.py` | Loads and checks `config.yaml`; upgrades configs from before topics |
| `matcher.py` | Keyword matching with Vietnamese accent folding |
| `classifier.py` | Asks an OpenAI-compatible model whether a post fits described topics |
| `store.py` | SQLite record of seen posts so each is notified once |
| `notifier.py` | Telegram messages |
| `watcher.py` | One pass over the groups: fetch, dedupe, match each group's topics, notify |
| `cli.py` | `login`, `once`, `run`, `test-notify`, `test-ai`, `resend`, `ui` |
| `ui.py`, `ui.html`, `posts.html` | Local settings page; runs the commands above as child processes |
