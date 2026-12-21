#!/bin/bash
# TeslaUSB Server: SSH forced-command wrapper for Option B container.
#
# Supports:
#   - rsync --server ... (validates target & --partial-dir paths stay within TESLACAM_DIR / PARTIAL_DIR)
#   - teslausb-mark <label>
#   - teslausb-plan push
#   - teslausb-wifi push
#   - teslausb-chime info | get | ack <sha256>
#
# Rejects interactive shells and unknown commands.

set -u

# Load container environment if sshd cleared env (preserve caller overrides for tests).
if [ -f /etc/teslausb-server.env ]; then
  while IFS='=' read -r k v; do
    [ -z "$k" ] && continue
    case "$k" in \#*) continue ;; esac
    if [ -z "${!k+x}" ]; then
      export "$k=$v"
    fi
  done < /etc/teslausb-server.env
fi

STATE_DIR="${STATE_DIR:-/data/state}"
TESLACAM_DIR="${TESLACAM_DIR:-/data/teslacam}"
PARTIAL_DIR="${PARTIAL_DIR:-/data/partial}"
CHIME_STATE_DIR="${CHIME_STATE_DIR:-$STATE_DIR/chime}"

EV="$STATE_DIR/events.tsv"
RLDIR="$STATE_DIR/rsynclogs"
CMD="${SSH_ORIGINAL_COMMAND-}"
SRC="${SSH_CONNECTION%% *}"
[ -z "$SRC" ] && SRC="unknown"

ms() {
  local v
  v=$(date +%s%3N 2>/dev/null)
  case "$v" in
    *N*|"") echo $(( $(date +%s) * 1000 )) ;;
    *) echo "$v" ;;
  esac
}

T0MS=$(ms)
T0=$((T0MS / 1000))
ID="$T0-$$"

if [ -z "$CMD" ]; then
  echo "error: interactive login is disabled" >&2
  exit 1
fi

# Reject shell metacharacters so SSH_ORIGINAL_COMMAND cannot chain commands.
case "$CMD" in
  *';'*|*'&'*|*'|'*|*'\`'*) echo 'error: disallowed characters in command' >&2; exit 1 ;;
  *'$('*|*'>'*|*'<'*|$'\n'*) echo 'error: disallowed characters in command' >&2; exit 1 ;;
esac

mkdir -p "$RLDIR" "$STATE_DIR/plans" "$CHIME_STATE_DIR" 2>/dev/null

# ---- 1. teslausb-mark ----
case "$CMD" in
  "teslausb-mark "*)
    LABEL=$(printf '%s' "${CMD#teslausb-mark }" | tr -cd 'a-zA-Z0-9_-' | cut -c1-24)
    [ -z "$LABEL" ] && LABEL="mark"
    printf 'S\t%s\t%s\t%s\tmark:%s\t%s\t%s\n' "$ID" "$T0" "$SRC" "$LABEL" "$LABEL" "$T0MS" 2>/dev/null >> "$EV"
    printf 'E\t%s\t%s\t0\t0\t0\t0\t%s\t0\n' "$ID" "$T0" "$T0MS" 2>/dev/null >> "$EV"
    exit 0
    ;;
esac

# ---- 2. teslausb-chime ----
case "$CMD" in
  "teslausb-chime "*)
    CH="$CHIME_STATE_DIR"
    set -f
    # shellcheck disable=SC2086
    set -- ${CMD#teslausb-chime }
    SUB="${1-}"
    printf 'S\t%s\t%s\t%s\tchime:%s\t%s\t%s\n' "$ID" "$T0" "$SRC" "$(printf '%s' "$SUB" | tr -cd 'a-z' | cut -c1-12)" "teslausb-chime" "$T0MS" 2>/dev/null >> "$EV"
    RC=0
    case "$SUB" in
      info) if [ -f "$CH/active.info" ] && [ -f "$CH/active.wav" ]; then cat "$CH/active.info"; else echo none; fi ;;
      get)  if [ -f "$CH/active.wav" ]; then cat "$CH/active.wav"; else RC=1; fi ;;
      ack)
        SHA="${2-}"
        case "$SHA" in
          *[!0-9a-f]*|"") RC=2 ;;
          *)
            if [ "${#SHA}" -eq 64 ]; then
              printf '%s\t%s\t%s\n' "$T0" "$SHA" "$SRC" 2>/dev/null >> "$CH/installed.tsv" || RC=3
            else
              RC=2
            fi
            ;;
        esac
        ;;
      *) RC=2 ;;
    esac
    T1MS=$(ms)
    printf 'E\t%s\t%s\t%s\t0\t0\t0\t%s\t%s\n' "$ID" "$((T1MS / 1000))" "$RC" "$T1MS" "$((T1MS - T0MS))" 2>/dev/null >> "$EV"
    exit $RC
    ;;
esac

# ---- 3. teslausb-wifi push ----
case "$CMD" in
  "teslausb-wifi "*)
    set -f
    # shellcheck disable=SC2086
    set -- ${CMD#teslausb-wifi }
    SUB="${1-}"
    printf 'S\t%s\t%s\t%s\twifi:%s\t%s\t%s\n' "$ID" "$T0" "$SRC" "$(printf '%s' "$SUB" | tr -cd 'a-z' | cut -c1-12)" "teslausb-wifi" "$T0MS" 2>/dev/null >> "$EV"
    RC=0
    if [ "$SUB" = "push" ]; then
      WF="$STATE_DIR/wifi.tsv"
      IN=$(mktemp "$STATE_DIR/.wifi-in.XXXXXX" 2>/dev/null) || IN=""
      if [ -n "$IN" ]; then
        head -c 524289 > "$IN" 2>/dev/null
        SZ=$(python3 -c 'import os,sys; print(os.path.getsize(sys.argv[1]))' "$IN" 2>/dev/null || echo 0)
        if [ "$SZ" -gt 524288 ]; then
          echo "error: push larger than 512 KB"; RC=2
        else
          WIFI_IN="$IN" WIFI_OUT="$WF" python3 - <<'PY' || RC=$?
import fcntl, os, re
LINE = re.compile(
    r"^(\d{4}-(0\d|1[0-2])-([0-2]\d|3[01]) ([01]\d|2[0-3]):[0-5]\d:[0-5]\d)\t(CHANGE|beat)\t([^\t\x00-\x1f\x7f]{1,64})"
    r"\tsig=(-\d{1,3}|-)\tfreq=(\d{1,5}|-)\trate=(\d{1,4}(\.\d{1,2})?|-)\tnas=(up|down)\t(rsync|idle)$"
)
src, dst = os.environ["WIFI_IN"], os.environ["WIFI_OUT"]
with open(dst + ".lock", "a+") as lf:
    fcntl.flock(lf, fcntl.LOCK_EX)
    seen = set()
    try:
        with open(dst, encoding="utf-8", errors="replace") as f:
            for l in f: seen.add(l.rstrip("\n"))
    except OSError: pass
    acc = dup = rej = 0
    new = []
    with open(src, "rb") as f:
        for raw in f.read().split(b"\n"):
            if raw.endswith(b"\r"): raw = raw[:-1]
            if not raw.strip(): continue
            try: line = raw.decode("utf-8")
            except UnicodeDecodeError: rej += 1; continue
            if not LINE.match(line): rej += 1; continue
            if line in seen: dup += 1; continue
            seen.add(line); new.append(line); acc += 1
    if new:
        with open(dst, "a", encoding="utf-8") as f:
            f.write("".join(l + "\n" for l in new))
print("ok accepted=%d duplicate=%d rejected=%d" % (acc, dup, rej))
PY
        fi
        rm -f "$IN"
      else
        RC=4
      fi
    else
      RC=2
    fi
    T1MS=$(ms)
    printf 'E\t%s\t%s\t%s\t0\t0\t0\t%s\t%s\n' "$ID" "$((T1MS / 1000))" "$RC" "$T1MS" "$((T1MS - T0MS))" 2>/dev/null >> "$EV"
    exit $RC
    ;;
esac

# ---- 4. teslausb-plan push ----
case "$CMD" in
  "teslausb-plan "*)
    set -f
    # shellcheck disable=SC2086
    set -- ${CMD#teslausb-plan }
    SUB="${1-}"
    printf 'S\t%s\t%s\t%s\tplan:%s\t%s\t%s\n' "$ID" "$T0" "$SRC" "$(printf '%s' "$SUB" | tr -cd 'a-z' | cut -c1-12)" "teslausb-plan" "$T0MS" 2>/dev/null >> "$EV"
    RC=0
    if [ "$SUB" = "push" ]; then
      PD="$STATE_DIR/plans"
      mkdir -p "$PD" 2>/dev/null
      IN=$(mktemp "$STATE_DIR/.plan-in.XXXXXX" 2>/dev/null) || IN=""
      if [ -n "$IN" ]; then
        head -c 524289 > "$IN" 2>/dev/null
        SZ=$(python3 -c 'import os,sys; print(os.path.getsize(sys.argv[1]))' "$IN" 2>/dev/null || echo 0)
        if [ "$SZ" -gt 524288 ]; then
          echo "error: manifest larger than 512 KB"; RC=2
        else
          PLAN_IN="$IN" PLAN_DIR="$PD" PLAN_ID="$ID" PLAN_RECV="$T0" python3 - <<'PY' || RC=$?
import json, os, re, sys
src, outdir, pid, recv = os.environ["PLAN_IN"], os.environ["PLAN_DIR"], os.environ["PLAN_ID"], int(os.environ["PLAN_RECV"])
try:
    with open(src, "rb") as f: d = json.loads(f.read().decode("utf-8"))
except Exception:
    print("error: not valid JSON"); sys.exit(2)
if not isinstance(d, dict) or d.get("v") != 1 or not isinstance(d.get("files"), list) or len(d["files"]) > 20000:
    print("error: bad manifest"); sys.exit(2)
SEG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9 _.+()@,=-]{0,200}$")
files, rej = [], 0
for e in d["files"]:
    ok = (isinstance(e, list) and len(e) == 3 and isinstance(e[0], str) and isinstance(e[1], int) and not isinstance(e[1], bool)
          and 0 <= e[1] < 2**42 and e[2] in ("N", "U", "T") and len(e[0]) <= 400)
    if ok:
        ok = all(SEG.match(s) and s not in (".", "..") for s in e[0].split("/"))
    if ok: files.append([e[0], e[1], e[2]])
    else: rej += 1
created = d.get("created")
if not isinstance(created, int) or isinstance(created, bool) or abs(created - recv) > 86400: created = recv
out = {"v": 1, "id": pid, "received": recv, "created": created, "files": files, "rejected": rej}
tmp = os.path.join(outdir, "." + pid + ".tmp"); final = os.path.join(outdir, pid + ".json")
with open(tmp, "w", encoding="utf-8") as f: json.dump(out, f, ensure_ascii=True, separators=(",", ":"))
os.rename(tmp, final)
print("ok id=%s files=%d rejected=%d" % (pid, len(files), rej))
PY
        fi
        rm -f "$IN"
      else
        RC=4
      fi
    else
      RC=2
    fi
    T1MS=$(ms)
    printf 'E\t%s\t%s\t%s\t0\t0\t0\t%s\t%s\n' "$ID" "$((T1MS / 1000))" "$RC" "$T1MS" "$((T1MS - T0MS))" 2>/dev/null >> "$EV"
    exit $RC
    ;;
esac

# ---- 5. rsync --server (strictly scoped to TESLACAM_DIR & PARTIAL_DIR) ----
case "$CMD" in
  "rsync --server "*) ;;
  *) echo "error: command not permitted" >&2; exit 1 ;;
esac

VAL_OUT=$(TESLACAM_DIR="$TESLACAM_DIR" PARTIAL_DIR="$PARTIAL_DIR" RSYNC_CMD="$CMD" python3 - <<'PY'
import os, shlex, sys
cam_root = os.path.realpath(os.environ["TESLACAM_DIR"])
part_root = os.path.realpath(os.environ["PARTIAL_DIR"])
cmd = os.environ["RSYNC_CMD"]
try: argv = shlex.split(cmd)
except ValueError as e:
    print("error: invalid rsync command: %s" % e, file=sys.stderr); sys.exit(1)
if len(argv) < 4 or argv[0] != "rsync" or argv[1] != "--server":
    print("error: only rsync --server is allowed", file=sys.stderr); sys.exit(1)
def allowed(path):
    if not path or path == ".": return True
    real = os.path.realpath(path)
    for root in (cam_root, part_root):
        if real == root or real.startswith(root + os.sep): return True
    return False
sender = "--sender" in argv[2:]
dry = False
paths = []
i = 2
while i < len(argv):
    a = argv[i]
    if a in ("-n", "--dry-run"): dry = True
    elif a.startswith("-") and not a.startswith("--"):
        if "n" in a[1:].split("e.", 1)[0]: dry = True
    if a.startswith("--partial-dir="):
        if not allowed(a.split("=", 1)[1]):
            print("error: partial-dir outside allowed roots", file=sys.stderr); sys.exit(1)
    elif a == "--partial-dir":
        if i + 1 >= len(argv) or not allowed(argv[i + 1]):
            print("error: partial-dir outside allowed roots", file=sys.stderr); sys.exit(1)
        i += 1
    elif a.startswith("--log-file") or a.startswith("--rsh") or a == "-e":
        print("error: forbidden rsync option: %s" % a, file=sys.stderr); sys.exit(1)
    elif not a.startswith("-"):
        paths.append(a)
    i += 1
if not paths:
    print("error: missing rsync destination path", file=sys.stderr); sys.exit(1)
for p in paths:
    if not allowed(p):
        print("error: path outside allowed roots: %s" % p, file=sys.stderr); sys.exit(1)
print("rsync-down" if sender else ("rsync-plan" if dry else "rsync"))
PY
) || exit 1

KIND="$VAL_OUT"
LOG=""
[ "$KIND" = "rsync" ] && LOG="$RLDIR/$ID.log"

CMDSHORT=$(printf '%s' "$CMD" | tr '\t\r\n' '   ' | cut -c1-160)
printf 'S\t%s\t%s\t%s\t%s\t%s\t%s\n' "$ID" "$T0" "$SRC" "$KIND" "$CMDSHORT" "$T0MS" 2>/dev/null >> "$EV"

trap : HUP TERM PIPE INT

if [ "${RSYNC_WRAP_DRY_VALIDATE_ONLY:-0}" = "1" ]; then
  echo "validated kind=$KIND"
  RC=0
else
  # NOTE: feed the Python via -c, NOT a heredoc: a heredoc would replace stdin,
  # which carries the rsync protocol stream from the SSH client.
  RSYNC_CMD="$CMD" RSYNC_LOG="$LOG" python3 -c '
import os, shlex, subprocess, sys
argv = shlex.split(os.environ["RSYNC_CMD"])
log = os.environ.get("RSYNC_LOG", "")
if log:
    argv = [argv[0], argv[1], "--log-file=" + log, "--log-file-format=%i|%l|%n"] + argv[2:]
sys.exit(subprocess.call(argv))
'
  RC=$?
fi

T1=$(date +%s)
BYTES=0
FILES=0
PARTIAL=0
if [ -n "$LOG" ] && [ -f "$LOG" ]; then
  BYTES=$(awk '/ sent [0-9,]+ bytes +received [0-9,]+ bytes/ { for(i=1;i<=NF;i++) if($i=="received"){v=$(i+1); gsub(",","",v); b=v; found=1} } END{ if(found) print b+0; else print "NA" }' "$LOG" 2>/dev/null)
  FILES=$(awk '/\] >f/ {n++} END{print n+0}' "$LOG" 2>/dev/null)
  if [ "$BYTES" = "NA" ]; then
    PARTIAL=1
    BYTES=$(awk -F'|' '/\] >f/ {s+=$2} END{print s+0}' "$LOG" 2>/dev/null)
  fi
fi
T1MS=$(ms)
printf 'E\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$ID" "$T1" "$RC" "${BYTES:-0}" "${FILES:-0}" "$PARTIAL" "$T1MS" "$((T1MS - T0MS))" 2>/dev/null >> "$EV"
exit $RC
