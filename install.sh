#!/usr/bin/env bash
# Conductor installer: CPU/memory protection for Omarchy.
#
# Idempotent: running it again updates the installed copy and changes nothing
# that is already in place. Files it edits but does not own (shell.json, the
# Omarchy menu extension) are backed up first, next to the original, as
# <file>.bak.conductor.<epoch>.
#
#   ./install.sh             install or update, then enable and start the daemon
#   ./install.sh --dry-run   print every step without changing anything
#   ./install.sh --no-start  install but leave the daemon alone
#
# Layout (SPEC section 9):
#   ~/.local/share/conductor/app/conductor/          Python package (copied)
#   ~/.local/bin/conductor                           launcher
#   ~/.config/systemd/user/conductor.service         user unit
#   ~/.config/omarchy/plugins/artmins96.conductor/   shell plugin (copied, no symlinks)
#   ~/.config/omarchy/extensions/omarchy-menu.jsonc  menu entries (marked block)
#   ~/.config/conductor/config.toml                  default config (only if absent)
set -euo pipefail

PLUGIN_ID="artmins96.conductor"
PY=/usr/bin/python3

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; }

DRY_RUN=0
START=1
while (($#)); do
  case "$1" in
    --dry-run | -n) DRY_RUN=1 ;;
    --no-start) START=0 ;;
    -h | --help) usage; exit 0 ;;
    *) echo "install.sh: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

REPO_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
: "${HOME:?HOME is not set}"

APP_DIR="$HOME/.local/share/conductor/app"
BIN_DIR="$HOME/.local/bin"
BIN="$BIN_DIR/conductor"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="$UNIT_DIR/conductor.service"
PLUGINS_DIR="$HOME/.config/omarchy/plugins"
PLUGIN_SRC="$REPO_DIR/plugin/$PLUGIN_ID"
PLUGIN_DST="$PLUGINS_DIR/$PLUGIN_ID"
MENU_SRC="$REPO_DIR/menu/omarchy-menu-conductor.jsonc"
MENU_DST="$HOME/.config/omarchy/extensions/omarchy-menu.jsonc"
SHELL_JSON="$HOME/.config/omarchy/shell.json"
UNIT_SRC="$REPO_DIR/systemd/conductor.service"
PKG_SRC="$REPO_DIR/conductor"
STAMP=$(date +%s)

say() { printf '==> %s\n' "$*"; }
warn() { printf 'install.sh: warning: %s\n' "$*" >&2; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# Run a command, or only print it in --dry-run mode.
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

# Python helpers for the JSON(C) edits, run isolated (-I) from stdin so no
# repo or user module can shadow the stdlib.
pyhelper() {
  "$PY" -I - "$@" <<'PY'
import json, os, re, sys, tempfile

BEGIN = "// >>> artmins96.conductor"
END = "// <<< artmins96.conductor"


def strip_jsonc(raw):
    # Mirrors Omarchy's MenuModel.stripJsonc: whole-line comments, trailing commas.
    raw = re.sub(r"^\s*//[^\n]*(\n|$)", "", raw, flags=re.M)
    return re.sub(r",(\s*[}\]])", r"\1", raw)


def parse_menu(raw):
    stripped = strip_jsonc(raw)
    if not stripped.strip():
        return {}
    obj = json.loads(stripped)
    if not isinstance(obj, dict):
        raise ValueError("menu file is not a JSON object")
    if isinstance(obj.get("items"), dict):
        raise ValueError('menu files using an "items" wrapper are not supported')
    return obj


def remove_block(raw):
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
        raise ValueError("unterminated Conductor block in the menu file")
    return "".join(out), found


def insert_block(raw, entries):
    pos, idx = 0, -1
    for line in raw.splitlines(keepends=True):
        if not line.lstrip().startswith("//"):
            j = line.find("{")
            if j != -1:
                idx = pos + j
                break
        pos += len(line)
    if idx < 0:
        raise ValueError("the menu file has no top-level object")
    head, tail = raw[: idx + 1], raw[idx + 1 :]
    more = not strip_jsonc(tail).lstrip().startswith("}")
    items = ["  %s: %s" % (json.dumps(k), json.dumps(v, ensure_ascii=False)) for k, v in entries.items()]
    block = (
        "\n  " + BEGIN + " (managed by Conductor install.sh; uninstall.sh removes it)\n"
        + ",\n".join(items) + ("," if more else "") + "\n  " + END + "\n"
    )
    return head + block + (tail[1:] if tail.startswith("\n") else tail)


def atomic_write(path, text, mode):
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".conductor-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def file_mode(path, default):
    try:
        return os.stat(path).st_mode & 0o777
    except FileNotFoundError:
        return default


def menu_merge(src, dst, dry):
    with open(src, encoding="utf-8") as f:
        entries = parse_menu(f.read())
    try:
        with open(dst, encoding="utf-8") as f:
            original = f.read()
    except FileNotFoundError:
        original = "{\n}\n"
    base, _ = remove_block(original)
    existing = parse_menu(base)
    clash = sorted(k for k in entries if k in existing)
    if clash:
        raise ValueError("the menu already defines %s outside the Conductor block; leaving it alone" % ", ".join(clash))
    merged = insert_block(base, entries)
    result = parse_menu(merged)
    for k, v in existing.items():
        if result.get(k) != v:
            raise ValueError("the merge would change existing entry %r; aborting" % k)
    for k, v in entries.items():
        if result.get(k) != v:
            raise ValueError("the merge lost entry %r; aborting" % k)
    if merged == original:
        print("unchanged")
    elif dry:
        print("would-change")
    else:
        atomic_write(dst, merged, file_mode(dst, 0o644))
        print("changed")


def has_id(node, pid):
    if isinstance(node, dict):
        return node.get("id") == pid or any(has_id(v, pid) for v in node.values())
    if isinstance(node, list):
        return any(has_id(v, pid) for v in node)
    return False


def load_shell(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("shell.json is not a JSON object")
    return data


def shell_has(path, pid):
    try:
        data = load_shell(path)
    except FileNotFoundError:
        return False
    return has_id((data.get("bar") or {}).get("layout"), pid)


def shell_add(path, pid, section, dry):
    data = load_shell(path)
    if has_id((data.get("bar") or {}).get("layout"), pid):
        print("unchanged")
        return
    entries = data.setdefault("bar", {}).setdefault("layout", {}).setdefault(section, [])
    if not isinstance(entries, list):
        raise ValueError("bar.layout.%s is not a list" % section)
    entries.append({"id": pid})
    if dry:
        print("would-change")
        return
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", file_mode(path, 0o644))
    print("changed")


cmd, args = sys.argv[1], sys.argv[2:]
try:
    if cmd == "menu-merge":
        menu_merge(args[0], args[1], args[2] == "1")
    elif cmd == "shell-has":
        sys.exit(0 if shell_has(args[0], args[1]) else 1)
    elif cmd == "shell-add":
        shell_add(args[0], args[1], args[2], args[3] == "1")
    else:
        raise SystemExit("unknown helper command: " + cmd)
except (ValueError, OSError) as e:
    print("error: %s" % e, file=sys.stderr)
    sys.exit(3)
PY
}

# Copy a directory into place through a staging copy, so a failed copy never
# leaves half a tree behind. Bytecode caches are not copied.
install_tree() {
  local src=$1 dst=$2 stage_dir=${3:-}
  # The shell watches the plugins dir and tries to load any new directory there, so
  # the plugin is staged elsewhere (same filesystem: $HOME) when stage_dir is given.
  local stage="${stage_dir:+$stage_dir/.$(basename -- "$dst")}"
  stage="${stage:-$dst}.new.$$"
  if [[ -n $stage_dir ]]; then run mkdir -p -m 700 -- "$stage_dir"; fi
  run mkdir -p -- "$(dirname -- "$dst")"
  run rm -rf -- "$stage"
  run cp -R -- "$src" "$stage"
  if ((DRY_RUN)); then
    printf '   [dry-run] remove __pycache__ under %q\n' "$stage"
  else
    find "$stage" -name __pycache__ -type d -prune -exec rm -rf {} +
  fi
  run rm -rf -- "$dst"
  run mv -- "$stage" "$dst"
}

trees_differ() {
  [[ -d $2 ]] || return 0
  ! diff -rq -x __pycache__ -- "$1" "$2" >/dev/null 2>&1
}

# ---------------------------------------------------------------- preflight

((EUID != 0)) || die "run as your user, not root: Conductor is a per-user service"
[[ -x $PY ]] || die "$PY not found"
[[ -f $PLUGIN_SRC/manifest.json ]] || die "plugin source missing: $PLUGIN_SRC"
[[ -f $MENU_SRC ]] || die "menu source missing: $MENU_SRC"
for need in "$PKG_SRC/cli.py" "$UNIT_SRC"; do
  if [[ ! -f $need ]]; then
    ((DRY_RUN)) || die "missing: $need"
    warn "missing: $need (dry run continues)"
  fi
done
for dir in "$PKG_SRC" "$PLUGIN_SRC"; do
  if [[ -d $dir && -n $(find "$dir" -type l -print -quit) ]]; then
    die "symlinks are not allowed in $dir"
  fi
done
if ((DRY_RUN)); then say "Dry run: nothing will be changed"; fi

APP_CHANGED=0
UNIT_CHANGED=0

# ---------------------------------------------------------------- 1. package

say "Python package -> $APP_DIR/conductor"
if [[ -d $PKG_SRC ]] && trees_differ "$PKG_SRC" "$APP_DIR/conductor"; then
  # Never swap the package under a running daemon: it imports modules lazily and
  # would mix old and new code (or mark features unavailable). Step 6 starts it again.
  if ((START)) && have systemctl && systemctl --user is-active --quiet conductor.service 2>/dev/null; then
    say "  stopping conductor.service while the package is replaced"
    run systemctl --user stop conductor.service
  fi
  run mkdir -p -m 700 -- "$APP_DIR"
  install_tree "$PKG_SRC" "$APP_DIR/conductor"
  run "$PY" -I -m compileall -q -- "$APP_DIR/conductor"
  APP_CHANGED=1
else
  say "  up to date"
fi

# ---------------------------------------------------------------- 2. launcher

LAUNCHER='#!/bin/sh
# Conductor launcher, written by install.sh. Runs the package copied to
# ~/.local/share/conductor/app under an isolated interpreter (-I: no user
# site-packages, no PYTHON* variables, no current directory on sys.path).
exec /usr/bin/python3 -I -c '"'"'import os, sys; sys.argv[0] = "conductor"; sys.path.insert(0, os.path.expanduser("~/.local/share/conductor/app")); from conductor.cli import main; sys.exit(main())'"'"' "$@"'
say "Launcher -> $BIN"
if [[ -f $BIN && $(cat -- "$BIN") == "$LAUNCHER" ]]; then
  say "  up to date"
elif ((DRY_RUN)); then
  printf '   [dry-run] write %q (mode 755)\n' "$BIN"
else
  mkdir -p -- "$BIN_DIR"
  tmp=$(mktemp "$BIN_DIR/.conductor.XXXXXX")
  printf '%s\n' "$LAUNCHER" >"$tmp"
  chmod 755 "$tmp"
  mv -f -- "$tmp" "$BIN"
fi

# ---------------------------------------------------------------- 2b. default config

# Written only when absent (an existing config is never touched): the package's
# own DEFAULTS, serialized by its own writer, so the file always validates.
CONFIG_FILE="$HOME/.config/conductor/config.toml"
say "Config -> $CONFIG_FILE"
if [[ -e $CONFIG_FILE ]]; then
  say "  exists, left alone"
elif ((DRY_RUN)); then
  printf '   [dry-run] write default config %q (mode 600)\n' "$CONFIG_FILE"
else
  mkdir -p -m 700 -- "$(dirname -- "$CONFIG_FILE")"
  tmp=$(mktemp "$(dirname -- "$CONFIG_FILE")/.config.XXXXXX")   # mktemp creates it 0600
  if CONDUCTOR_APP="$APP_DIR" "$PY" -I -c 'import os, sys; sys.path.insert(0, os.environ["CONDUCTOR_APP"]); from conductor.core import config as c; sys.stdout.write(c.dumps(c.validate({})))' >"$tmp"; then
    mv -f -- "$tmp" "$CONFIG_FILE"
  else
    rm -f -- "$tmp"
    die "could not write the default config"
  fi
fi

# ---------------------------------------------------------------- 3. systemd unit

say "User unit -> $UNIT"
if [[ -f $UNIT_SRC ]] && ! cmp -s -- "$UNIT_SRC" "$UNIT"; then
  run mkdir -p -- "$UNIT_DIR"
  run install -m 644 -- "$UNIT_SRC" "$UNIT"
  UNIT_CHANGED=1
else
  say "  up to date"
fi

# ---------------------------------------------------------------- 4. plugin

say "Shell plugin -> $PLUGIN_DST"
if have omarchy; then
  omarchy plugin validate "$PLUGIN_SRC" || die "plugin failed validation: $PLUGIN_SRC"
else
  warn "omarchy not found; skipping plugin validation"
fi
[[ ! -L $PLUGIN_DST ]] || die "$PLUGIN_DST is a symlink; remove it first (plugins are installed as copies)"
if trees_differ "$PLUGIN_SRC" "$PLUGIN_DST"; then
  install_tree "$PLUGIN_SRC" "$PLUGIN_DST" "$HOME/.local/share/conductor"
  if ((!DRY_RUN)) && have omarchy; then
    omarchy plugin validate "$PLUGIN_DST" || die "installed plugin failed validation: $PLUGIN_DST"
  fi
else
  say "  up to date"
fi

# The widget goes on the bar's right section unless it is already placed. The
# running shell does that over IPC; with no shell running, shell.json is
# edited directly (the shell hot-reloads it).
say "Bar widget $PLUGIN_ID (right section)"
if pyhelper shell-has "$SHELL_JSON" "$PLUGIN_ID"; then
  say "  already on the bar"
else
  backup "$SHELL_JSON"
  placed=0
  if ((DRY_RUN)); then
    printf '   [dry-run] omarchy-shell shell rescanPlugins && omarchy-shell shell putBarWidget %s %q\n' "$PLUGIN_ID" '{"section":"right"}'
    placed=1
  elif have omarchy-shell && omarchy-shell shell rescanPlugins >/dev/null 2>&1; then
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      result=$(omarchy-shell shell putBarWidget "$PLUGIN_ID" '{"section":"right"}' 2>/dev/null || true)
      if [[ $result == ok ]]; then placed=1; break; fi
      [[ $result == "not ready" || $result == unknown ]] || break
      sleep 1
    done
  fi
  if ((!placed)); then
    if [[ -f $SHELL_JSON ]]; then
      pyhelper shell-add "$SHELL_JSON" "$PLUGIN_ID" right 0 >/dev/null || die "could not add the widget to $SHELL_JSON"
    else
      warn "no running shell and no $SHELL_JSON; later run: omarchy plugin enable $PLUGIN_ID --section right"
    fi
  fi
fi

# ---------------------------------------------------------------- 5. menu

say "Menu entries -> $MENU_DST"
if menu_state=$(pyhelper menu-merge "$MENU_SRC" "$MENU_DST" 1); then
  if [[ $menu_state == unchanged ]]; then
    say "  up to date"
  elif ((DRY_RUN)); then
    backup "$MENU_DST"
    printf '   [dry-run] merge the Conductor block into %q\n' "$MENU_DST"
  else
    backup "$MENU_DST"
    pyhelper menu-merge "$MENU_SRC" "$MENU_DST" 0 >/dev/null || die "menu merge failed"
  fi
else
  warn "menu not updated (see the error above)"
fi

# ---------------------------------------------------------------- 6. daemon

if ((!START)); then
  say "Daemon: left alone (--no-start)"
elif ! have systemctl; then
  warn "systemctl not found; start the daemon yourself: $BIN daemon"
elif [[ ! -f $UNIT && $DRY_RUN -eq 0 ]]; then
  warn "no unit installed; daemon not started"
else
  say "Daemon: conductor.service"
  if ((UNIT_CHANGED)); then run systemctl --user daemon-reload; fi
  run systemctl --user enable conductor.service
  if systemctl --user is-active --quiet conductor.service 2>/dev/null; then
    if ((APP_CHANGED || UNIT_CHANGED)); then
      run systemctl --user restart conductor.service
    else
      say "  already running"
    fi
  else
    run systemctl --user start conductor.service
  fi
fi

say "Done. Click the Conductor icon on the bar, or run: conductor status"
