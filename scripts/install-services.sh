#!/usr/bin/env bash
# Install desktop services, move Telegram to a server, or install on that server.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
role_file=data/service-role
role=desktop
prepare=false
if [[ -f $role_file ]]; then role=$(cat "$role_file"); fi
if (( $# )); then
  case "$1" in
    --prepare-chat-host) role=chat-host; prepare=true ;;
    --desktop|--desktop-remote|--chat-host) role=${1#--} ;;
    *) echo "Usage: $0 [--desktop | --desktop-remote | --prepare-chat-host | --chat-host]" >&2; exit 2 ;;
  esac
fi
case "$role" in
  chat-host)
    # Fail before enabling a competing receiver or starting on an empty database.
    for tool in git openssl loginctl; do command -v "$tool" >/dev/null; done
    if [[ $(loginctl show-user "$(id -un)" -p Linger --value) != yes ]]; then
      echo 'Enable startup after reboot with: loginctl enable-linger "$USER"' >&2
      exit 1
    fi
    if [[ ! -x .venv/bin/python ]]; then python3 -m venv .venv; fi
    .venv/bin/python -m pip install -r requirements.txt -e .
    .venv/bin/hunt bot --check
    units=(jobhunter-bot.service jobhunter-sync.service jobhunter-sync.timer jobhunter-alert@.service
           jobhunter-backup.service jobhunter-backup.timer)
    ;;
  desktop|desktop-remote)
    units=()
    for f in scripts/systemd/*; do units+=("${f##*/}"); done
    ;;
  *) echo "Unknown service role in $role_file: $role" >&2; exit 2 ;;
esac
unit_dir="$HOME/.config/systemd/user"
mkdir -p "$unit_dir" data
for u in "${units[@]}"; do
  sed "s#%h/jobhunter#$REPO#g" "scripts/systemd/$u" > "$unit_dir/$u"
done
systemctl --user daemon-reload
if [[ $role == chat-host ]]; then
  systemctl --user start jobhunter-sync.service
  if "$prepare"; then
    echo "Server checks passed and radar state synced. Ready for Telegram cutover."
    exit 0
  fi
fi
printf '%s\n' "$role" > "$role_file.tmp"
mv "$role_file.tmp" "$role_file"
if [[ $role == chat-host ]]; then
  systemctl --user enable --now jobhunter-sync.timer jobhunter-backup.timer
  systemctl --user enable jobhunter-bot.service
  systemctl --user restart jobhunter-bot.service
  systemctl --user is-active jobhunter-bot.service jobhunter-sync.timer jobhunter-backup.timer
  exit
fi
systemctl --user import-environment DISPLAY WAYLAND_DISPLAY XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS 2>/dev/null || true
if systemctl --user is-enabled --quiet jobhunter-morning.timer || systemctl --user is-active --quiet jobhunter-morning.timer; then
  systemctl --user disable --now jobhunter-morning.timer
fi
if [[ $role == desktop-remote ]]; then
  systemctl --user disable --now jobhunter-bot.service
elif grep -qE '^TELEGRAM_CHAT_ID=.+' .env 2>/dev/null; then
  systemctl --user enable jobhunter-bot.service
  systemctl --user restart jobhunter-bot.service
fi
systemctl --user enable --now jobhunter-review.service jobhunter-sync.timer jobhunter-scan.timer \
  jobhunter-backup.timer jobhunter-health.timer jobhunter-weekly.timer
systemctl --user restart jobhunter-review.service
systemctl --user list-timers 'jobhunter-*' --no-pager
echo "Review Center: http://localhost:8765"
