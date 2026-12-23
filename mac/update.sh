#!/bin/zsh
# Updates CHANNEL on this Mac. The app's Update page runs the two halves itself,
# so nothing opens in Terminal:
#
#   update.sh --build                 pull the latest code, build and check it while the app stays open
#   update.sh --finish <pid> <app>    wait until the app has quit, swap in the new version, reopen it
#
# Lines that start with "@step" move the steps on the Update page.
# From a terminal, ./mac/update.sh does everything in one go.
set -euo pipefail

ROOT=${0:A:h:h}
NEW="$ROOT/build.noindex/CHANNEL.app"
BUNDLE_ID=studio.oxoy.arena-archive
cd "$ROOT"

build() {
  echo "@step 0"
  if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
    echo "This Mac has uncommitted changes in $ROOT."
    echo "Commit and push them (or stash them), then run the update again."
    exit 1
  fi
  xcrun --find swiftc >/dev/null 2>&1 || { echo "The Command Line Tools are missing. Install them once with: xcode-select --install"; exit 1; }
  git pull --ff-only
  echo "@step 1"
  ./mac/build.sh
  echo "@step 2"
  codesign --verify --strict "$NEW"
  [[ "$(plutil -extract CHANNELCommit raw "$NEW/Contents/Info.plist")" == "$(git rev-parse --short HEAD)" ]] || { echo "The new build doesn't match the latest commit."; exit 1; }
  for file in server.py museums.py style.css arena_archive.py publish.py r2.py; do
    cmp "$ROOT/$file" "$NEW/Contents/Resources/$file"
  done
  echo "Checked build $(git rev-parse --short HEAD)."
}

# Keeps the old app until the new one is in place.
swap() {
  local app=$1 fresh="$1.new" old="$1.old"
  rm -rf "$fresh" "$old"
  ditto "$NEW" "$fresh" || { rm -rf "$fresh"; return 1; }
  [[ ! -e "$app" ]] || mv "$app" "$old" || { rm -rf "$fresh"; return 1; }
  if mv "$fresh" "$app"; then rm -rf "$old"; return 0; fi
  [[ ! -e "$old" ]] || mv "$old" "$app"
  rm -rf "$fresh"
  return 1
}

is_running() {
  [[ "$(osascript -e "application id \"$BUNDLE_ID\" is running")" == "true" ]]
}

case "${1:-}" in
--build) build ;;
--finish)
  pid=$2 app=$3
  # Quitting writes the archive back to iCloud, which can take a while.
  for _ in {1..480}; do kill -0 "$pid" 2>/dev/null || break; sleep 0.25; done
  if kill -0 "$pid" 2>/dev/null; then echo "CHANNEL did not quit, so nothing was replaced."; exit 1; fi
  if swap "$app"; then echo "Installed $app"; open -n "$app" --args --updated; exit 0; fi
  echo "The new version could not be put in place. The old one is back."
  open -n "$app" --args --update-failed
  exit 1
  ;;
"")
  build
  # Quit normally, so the app writes the archive back to iCloud and releases its lock.
  if is_running; then
    echo "Quitting CHANNEL…"
    osascript -e "tell application id \"$BUNDLE_ID\" to quit" >/dev/null 2>&1 || true
    for _ in {1..40}; do is_running || break; sleep 0.5; done
    if is_running; then
      echo "CHANNEL didn't quit, probably because a dialog is open. Close it, quit CHANNEL, then run the update again."
      exit 1
    fi
  fi
  mkdir -p "$HOME/Applications"
  swap "$HOME/Applications/CHANNEL.app"
  open "$HOME/Applications/CHANNEL.app"
  echo "CHANNEL is up to date ($(git rev-parse --short HEAD))."
  ;;
*) echo "Usage: update.sh [--build | --finish <pid> <app>]"; exit 2 ;;
esac
