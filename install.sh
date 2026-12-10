#!/bin/sh
# Installs fbwatcher for the current user on macOS or Linux, then opens its settings page.
# Run it again to update.
#
#   From a downloaded copy:  sh install.sh
#   Straight from GitHub:    curl -LsSf https://raw.githubusercontent.com/dp195/fbwatcher/main/install.sh | sh
#
# Set FBWATCHER_SOURCE to install from somewhere else (a folder, a .zip URL, git+https://...),
# and FBWATCHER_NO_START=1 to skip opening the settings page at the end.
set -eu

ARCHIVE="https://github.com/dp195/fbwatcher/archive/refs/heads/main.zip"

say() { printf '\n==> %s\n' "$*"; }

# What to install: FBWATCHER_SOURCE, else the copy of fbwatcher this script sits in, else GitHub.
here=$(cd "$(dirname "$0")" 2>/dev/null && pwd) || here=""
if [ -n "${FBWATCHER_SOURCE:-}" ]; then
    source=$FBWATCHER_SOURCE
elif [ -n "$here" ] && grep -qs '^name = "fbwatcher"' "$here/pyproject.toml"; then
    source=$here
else
    source="fbwatcher @ $ARCHIVE"
fi

# uv installs Python itself, so nothing else is needed.
if ! command -v uv >/dev/null 2>&1; then
    PATH="$HOME/.local/bin:$PATH"
    if ! command -v uv >/dev/null 2>&1; then
        say "Installing uv (it brings its own Python)"
        command -v curl >/dev/null 2>&1 || { echo "Please install curl first." >&2; exit 1; }
        curl -LsSf https://astral.sh/uv/install.sh | sh
    fi
fi

say "Installing fbwatcher from $source"
uv tool install --reinstall --python '>=3.10' "$source"
uv tool update-shell >/dev/null 2>&1 || true  # puts `fbwatcher` on PATH in new terminals
bin="$(uv tool dir --bin)/fbwatcher"

# fbwatcher drives your installed Google Chrome.
case "$(uname -s)" in
    Darwin)
        if [ -d "/Applications/Google Chrome.app" ] || [ -d "$HOME/Applications/Google Chrome.app" ]; then
            chrome=yes
        else
            chrome=no
        fi
        ;;
    *)
        if command -v google-chrome >/dev/null 2>&1 || command -v google-chrome-stable >/dev/null 2>&1; then
            chrome=yes
        else
            chrome=no
        fi
        ;;
esac
if [ "$chrome" = no ]; then
    say "Google Chrome isn't installed"
    echo "fbwatcher works best with it: https://www.google.com/chrome/"
    echo "Downloading a stand-in browser (Chromium) so it works in the meantime."
    "$(uv tool dir)/fbwatcher/bin/python" -m playwright install chromium
fi

# Something to double-click next time.
case "$(uname -s)" in
    Darwin)
        launcher="$HOME/Desktop/fbwatcher.command"
        printf '#!/bin/sh\ncd "$HOME" && exec "%s" ui\n' "$bin" >"$launcher"
        chmod +x "$launcher"
        ;;
    *)
        launcher="${XDG_DATA_HOME:-$HOME/.local/share}/applications/fbwatcher.desktop"
        mkdir -p "$(dirname "$launcher")"
        printf '[Desktop Entry]\nType=Application\nName=fbwatcher\nComment=Watch Facebook groups for keywords\nExec="%s" ui\nPath=%s\nTerminal=true\nCategories=Network;\n' "$bin" "$HOME" >"$launcher"
        ;;
esac

# From here on, run from home so a config.yaml in the current folder isn't picked up instead.
cd "$HOME"
say "Done"
echo "Open fbwatcher again with $launcher, or run: fbwatcher ui"
echo "Your settings file (your Facebook login is kept next to it): $("$bin" config-path)"
if [ -z "${FBWATCHER_NO_START:-}" ]; then
    say "Opening the settings page (press Ctrl+C here to quit)"
    exec "$bin" ui
fi
