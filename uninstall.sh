#!/usr/bin/env bash
# Conductor uninstaller: reverses install.sh.
#
# Stops and disables the daemon (its ExecStopPost reverts every cgroup change,
# and the ledger is reverted once more here for safety), takes the widget off
# the bar, removes the menu block, the plugin, the launcher, the Python
# package and the user unit. shell.json and the menu file are backed up
# first, next to the original, as <file>.bak.conductor.<epoch>.
#
# Your settings (~/.config/conductor) and history (~/.local/state/conductor)
# are kept unless you pass --purge.
#
#   ./uninstall.sh            remove Conductor, keep settings and history
#   ./uninstall.sh --purge    also remove settings, history and runtime files
#   ./uninstall.sh --dry-run  print every step without changing anything
set -euo pipefail

PLUGIN_ID="artmins96.conductor"
PY=/usr/bin/python3

usage() { sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; }

DRY_RUN=0
PURGE=0
while (($#)); do
  case "$1" in
    --dry-run | -n) DRY_RUN=1 ;;
    --purge) PURGE=1 ;;
    -h | --help) usage; exit 0 ;;
    *) echo "uninstall.sh: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

: "${HOME:?HOME is not set}"
APP_ROOT="$HOME/.local/share/conductor"
BIN="$HOME/.local/bin/conductor"
UNIT="$HOME/.config/systemd/user/conductor.service"
PLUGIN_DST="$HOME/.config/omarchy/plugins/$PLUGIN_ID"
MENU_DST="$HOME/.config/omarchy/extensions/omarchy-menu.jsonc"
SHELL_JSON="$HOME/.config/omarchy/shell.json"
CONFIG_DIR="$HOME/.config/conductor"
STATE_DIR="$HOME/.local/state/conductor"
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/conductor"
STAMP=$(date +%s)

say() { printf '==> %s\n' "$*"; }
warn() { printf 'uninstall.sh: warning: %s\n' "$*" >&2; }
die() { printf 'uninstall.sh: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

run() {
  if ((DRY_RUN)); then
    printf '   [dry-run]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

backup() {
  if [[ -f $1 ]]; then run cp -p -- "$1" "$1.bak.conductor.$STAMP"; fi
}

pyhelper() {
  "$PY" -I - "$@" <<'PY'
import json, os, re, sys, tempfile

BEGIN = "// >>> artmins96.conductor"
END = "// <<< artmins96.conductor"


def strip_jsonc(raw):
    raw = re.sub(r"^\s*//[^\n]*(\n|$)", "", raw, flags=re.M)
    return re.sub(r",(\s*[}\]])", r"\1", raw)


def atomic_write(path, text, mode):
    fd, tmp = tempfile.mkstemp(prefix=".conductor-", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def menu_remove(path, dry):
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        print("unchanged")
        return
    out, inside, found = [], False, False
    for line in raw.splitlines(keepends=True):
        t = line.strip()
        if t.startswith(BEGIN):
            inside, found = True, True
            continue
        if inside and t.startswith(END):
            inside = False
            continue
        if not inside:
            out.append(line)
    if inside:
        raise ValueError("unterminated Conductor block in the menu file; edit it by hand")
    if not found:
        print("unchanged")
        return
    text = "".join(out)
    stripped = strip_jsonc(text)
    if stripped.strip():
        json.loads(stripped)  # refuse to write a menu the shell cannot read
    if dry:
        print("would-change")
        return
    atomic_write(path, text, os.stat(path).st_mode & 0o777)
    print("changed")


def prune(node, pid):
    """Drop every {"id": pid} entry from lists below node; True if any was removed."""
    changed = False
    if isinstance(node, dict):
        for v in node.values():
            changed = prune(v, pid) or changed
    elif isinstance(node, list):
        keep = [v for v in node if not (isinstance(v, dict) and v.get("id") == pid)]
        if len(keep) != len(node):
            node[:] = keep
            changed = True
        for v in node:
            changed = prune(v, pid) or changed
    return changed


def shell_remove(path, pid, dry):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        print("unchanged")
        return
    if not isinstance(data, dict):
        raise ValueError("shell.json is not a JSON object")
    changed = False
    if isinstance(data.get("bar"), dict):
        changed = prune(data["bar"].get("layout"), pid) or changed
    changed = prune(data.get("plugins"), pid) or changed
    if not changed:
        print("unchanged")
    elif dry:
        print("would-change")
    else:
        atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", os.stat(path).st_mode & 0o777)
        print("changed")


cmd, args = sys.argv[1], sys.argv[2:]
try:
    if cmd == "menu-remove":
        menu_remove(args[0], args[1] == "1")
    elif cmd == "shell-remove":
        shell_remove(args[0], args[1], args[2] == "1")
    else:
        raise SystemExit("unknown helper command: " + cmd)
except (ValueError, OSError) as e:
    print("error: %s" % e, file=sys.stderr)
    sys.exit(3)
PY
}

((EUID != 0)) || die "run as your user, not root"
[[ -x $PY ]] || die "$PY not found"
if ((DRY_RUN)); then say "Dry run: nothing will be changed"; fi

# ---------------------------------------------------------------- 1. daemon

say "Daemon: stop and disable conductor.service"
if have systemctl && [[ -f $UNIT ]]; then
  run systemctl --user disable --now conductor.service || warn "could not stop conductor.service"
else
  say "  no unit installed"
fi
# The unit's ExecStopPost already reverted the ledger; this covers a daemon
# that was started by hand or a unit that failed to stop cleanly.
if [[ -x $BIN ]]; then
  run "$BIN" revert --ledger-only || warn "ledger revert failed; run '$BIN revert --ledger-only' before removing state"
fi

# ---------------------------------------------------------------- 2. bar widget

say "Bar widget: remove $PLUGIN_ID"
if state=$(pyhelper shell-remove "$SHELL_JSON" "$PLUGIN_ID" 1); then
  if [[ $state == unchanged ]]; then
    say "  not on the bar"
  else
    backup "$SHELL_JSON"
    if ((DRY_RUN)); then
      printf '   [dry-run] omarchy-shell shell setPluginEnabled %s false; drop it from %q\n' "$PLUGIN_ID" "$SHELL_JSON"
    else
      # The running shell takes it off live; the JSON edit then makes sure no
      # entry is left behind (and does the job alone when no shell runs).
      if have omarchy-shell; then
        omarchy-shell -q shell setPluginEnabled "$PLUGIN_ID" false >/dev/null 2>&1 || true
      fi
      pyhelper shell-remove "$SHELL_JSON" "$PLUGIN_ID" 0 >/dev/null || warn "could not edit $SHELL_JSON"
    fi
  fi
else
  warn "shell.json not updated (see the error above)"
fi

# ---------------------------------------------------------------- 3. menu

say "Menu entries: remove the Conductor block from $MENU_DST"
if state=$(pyhelper menu-remove "$MENU_DST" 1); then
  if [[ $state == unchanged ]]; then
    say "  no Conductor block"
  else
    backup "$MENU_DST"
    if ((DRY_RUN)); then
      printf '   [dry-run] remove the Conductor block from %q\n' "$MENU_DST"
    else
      pyhelper menu-remove "$MENU_DST" 0 >/dev/null || warn "could not edit $MENU_DST"
    fi
  fi
else
  warn "menu not updated (see the error above)"
fi

# ---------------------------------------------------------------- 4. files

remove_path() {
  if [[ -e $1 || -L $1 ]]; then
    run rm -rf -- "$1"
  fi
}

say "Files"
remove_path "$PLUGIN_DST"
if ((!DRY_RUN)) && have omarchy-shell; then
  omarchy-shell -q shell rescanPlugins >/dev/null 2>&1 || true
fi
remove_path "$UNIT"
if have systemctl && ((!DRY_RUN)); then
  systemctl --user daemon-reload 2>/dev/null || true
fi
remove_path "$BIN"
remove_path "$APP_ROOT/app"
if [[ -d $APP_ROOT ]] && ((!DRY_RUN)); then rmdir -- "$APP_ROOT" 2>/dev/null || true; fi

if ((PURGE)); then
  say "Purge: settings, history and runtime files"
  remove_path "$CONFIG_DIR"
  remove_path "$STATE_DIR"
  remove_path "$RUNTIME_DIR"
else
  say "Kept settings ($CONFIG_DIR) and history ($STATE_DIR); --purge removes them"
fi

say "Done. Conductor is uninstalled."
