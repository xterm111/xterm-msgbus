#!/usr/bin/env bash
# notify.sh -- client for xterm-msgbus, installed on the board as
# /usr/local/bin/msgbus-notify.
#
#   msgbus-notify [-s|--silent] SEVERITY SUBJECT [TEXT|-]
#
# SEVERITY is info, warning or critical (aliases: ok success warn error crit).
# TEXT "-" reads the text from stdin.
#
# Config, later wins: /etc/msgbus-notify/notify.conf,
# ~/.config/msgbus-notify/notify.conf, environment. Keys: NOTIFY_URL,
# NOTIFY_PASSWORD_FILE, NOTIFY_RESOLVE. Environment only: NOTIFY_PASSWORD,
# NOTIFY_STRICT=1, NOTIFY_SYSLOG=0.
#
# It never fails its caller: on any error it reports to stderr and syslog and
# exits 0 (NOTIFY_STRICT=1 exits 1 instead). No `set -e` on purpose.

PROG="msgbus-notify"

usage() { echo "usage: $PROG [-s|--silent] SEVERITY SUBJECT [TEXT|-]"; }

pw=""

# fail REASON [HTTP_CODE] [DETAIL]
fail() {
  local detail="${3:-request not sent}" msg
  detail="${detail//$'\n'/ }"
  detail="${detail//$'\r'/ }"
  if [ -n "$pw" ]; then detail="${detail//"$pw"/<redacted>}"; fi
  msg="$PROG: $1 (HTTP ${2:-000}: ${detail:0:300})"
  printf '%s\n' "$msg" >&2
  if [ "${NOTIFY_SYSLOG:-1}" != "0" ] && command -v logger >/dev/null 2>&1; then
    logger -t "$PROG" -p user.err -- "$msg" 2>/dev/null
  fi
  if [ "${NOTIFY_STRICT:-0}" = "1" ]; then exit 1; fi
  exit 0
}

url=""
password_file=""
resolve=""

# Parsed as KEY=VALUE lines, never sourced.
load_conf() {
  local line key val
  [ -f "$1" ] && [ -r "$1" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    [[ $line =~ ^[[:space:]]*(NOTIFY_URL|NOTIFY_PASSWORD_FILE|NOTIFY_RESOLVE)=(.*)$ ]] || continue
    key="${BASH_REMATCH[1]}"
    val="${BASH_REMATCH[2]}"
    val="${val%"${val##*[![:space:]]}"}"
    if [[ $val =~ ^\"(.*)\"$ || $val =~ ^\'(.*)\'$ ]]; then val="${BASH_REMATCH[1]}"; fi
    case "$key" in
      NOTIFY_URL) url="$val" ;;
      NOTIFY_PASSWORD_FILE) password_file="$val" ;;
      NOTIFY_RESOLVE) resolve="$val" ;;
    esac
  done < "$1"
}

# Pure-bash JSON string escaping (backslash first). Quoted replacements keep
# them literal on every bash version.
json_escape() {
  local s="$1" bs='\' dq='"' clean
  # The service rejects anything that is not valid UTF-8, which would lose the
  # whole message (one odd file name in a log tail is enough): drop those bytes
  # first. iconv may exit non-zero when it drops some. The "x" keeps trailing
  # newlines.
  if command -v iconv >/dev/null 2>&1; then
    clean="$(printf '%s' "$s" | iconv -f UTF-8 -t UTF-8 -c 2>/dev/null; printf x)"
    clean="${clean%x}"
    [ -z "$clean" ] || s="$clean"
  fi
  s=${s//"$bs"/"$bs$bs"}
  s=${s//"$dq"/"$bs$dq"}
  s=${s//$'\n'/"${bs}n"}
  s=${s//$'\r'/"${bs}r"}
  s=${s//$'\t'/"${bs}t"}
  printf '%s' "$s" | tr -d '\000-\010\013\014\016-\037'
}

# ---- arguments -----------------------------------------------------------

silent=false
while [ "$#" -gt 0 ]; do
  case "$1" in
    -s|--silent) silent=true; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; break ;;
    -?*) fail "unknown option $1; $(usage)" ;;
    *) break ;;
  esac
done
if [ "$#" -lt 2 ] || [ "$#" -gt 3 ]; then
  fail "wrong number of arguments; $(usage)"
fi
severity="$1"
subject="$2"
text="${3:-}"
# Read stdin before anything can fail, so the writing side of a pipe is not
# killed by SIGPIPE.
if [ "$text" = "-" ]; then text="$(cat)"; fi

# ---- config --------------------------------------------------------------

load_conf /etc/msgbus-notify/notify.conf
if [ -n "${HOME:-}" ]; then load_conf "$HOME/.config/msgbus-notify/notify.conf"; fi
if [ -n "${NOTIFY_URL+set}" ]; then url="$NOTIFY_URL"; fi
if [ -n "${NOTIFY_PASSWORD_FILE+set}" ]; then password_file="$NOTIFY_PASSWORD_FILE"; fi
if [ -n "${NOTIFY_RESOLVE+set}" ]; then resolve="$NOTIFY_RESOLVE"; fi

pw="${NOTIFY_PASSWORD:-}"
if [ -z "$pw" ] && [ -n "$password_file" ] && [ -r "$password_file" ]; then
  IFS= read -r pw < "$password_file"
  pw="${pw%$'\r'}"
fi

[ -n "$url" ] || fail "NOTIFY_URL is not set (no readable notify.conf?)"
[ -n "$pw" ] || fail "no password (set NOTIFY_PASSWORD or a readable NOTIFY_PASSWORD_FILE)"
command -v curl >/dev/null 2>&1 || fail "curl not found"

# ---- request -------------------------------------------------------------

body="{\"subject\":\"$(json_escape "$subject")\",\"severity\":\"$(json_escape "$severity")\",\"text\":\"$(json_escape "$text")\",\"silent\":$silent}"

# curl's retries cover a brief outage of the service itself; the service does
# its own retries towards Telegram.
args=(-sS --connect-timeout 5 --max-time 10 --retry 3 --retry-delay 5
      --retry-max-time 60 --retry-connrefused -w '\n%{http_code}')

if [ -n "$resolve" ]; then
  hostport="${url#*://}"
  hostport="${hostport%%/*}"
  hostport="${hostport##*@}"
  host="${hostport%%:*}"
  port=443
  [[ $url == http://* ]] && port=80
  [[ $hostport == *:* ]] && port="${hostport##*:}"
  args+=(--resolve "$host:$port:$resolve")
fi

# Header and body go in through file descriptors: the password never shows up
# in argv, and a long text cannot overflow it. No temp files.
response="$(printf '%s' "$body" | curl "${args[@]}" \
  -H @<(printf 'Authorization: Bearer %s\n' "$pw") \
  -H 'Content-Type: application/json' \
  --data-binary @- "$url" 2>&1)"
rc=$?

code="${response##*$'\n'}"
reply="${response%$'\n'*}"
if ! [[ $code =~ ^[0-9]{3}$ ]]; then code=000; reply="$response"; fi

if [ "$rc" -eq 0 ] && [ "$code" = "202" ]; then
  exit 0
fi

# The server's "error" field if there is one, else whatever came back.
detail="$(printf '%s' "$reply" | sed -n 's/.*"error"[[:space:]]*:[[:space:]]*"\(\([^"\\]\|\\.\)*\)".*/\1/p' | tail -n 1)"
[ -n "$detail" ] || detail="$reply"

if [ "$rc" -ne 0 ]; then
  fail "curl failed with exit $rc" "$code" "$detail"
fi
fail "message not accepted" "$code" "${detail:-empty response}"
