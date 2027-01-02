#!/bin/bash
# Recover from Wi-Fi driver/firmware hangs (mwifiex on the Surface Pro 4).
#
# Runs as root every 2 minutes from /etc/cron.d (cron/immich-wifi-watchdog).
# While the internet is reachable it does nothing. Otherwise:
#   - down for RELOAD_AFTER_SEC          -> reload the Wi-Fi driver
#       router unreachable: again every RELOAD_EVERY_SEC
#       router reachable (ISP outage?): only once per outage
#   - router unreachable for REBOOT_AFTER_SEC, reload did not help
#                                        -> reboot, max MAX_REBOOTS_PER_DAY
# What was done is posted to Slack once the network is back.
#
# DRY_RUN=1 logs the actions without doing them.
set -uo pipefail

MODULE="${WIFI_MODULE:-mwifiex_pcie}"
RELOAD_AFTER_SEC="${RELOAD_AFTER_SEC:-300}"
RELOAD_EVERY_SEC="${RELOAD_EVERY_SEC:-600}"
RELOAD_TIMEOUT_SEC="${RELOAD_TIMEOUT_SEC:-60}"
REBOOT_AFTER_SEC="${REBOOT_AFTER_SEC:-1800}"
MAX_REBOOTS_PER_DAY="${MAX_REBOOTS_PER_DAY:-2}"
read -ra TARGETS <<< "${PING_TARGETS:-1.1.1.1 8.8.8.8}"
# RUN_DIR is cleared by a reboot (timers restart); STATE_DIR survives it.
RUN_DIR="${RUN_DIR:-/run/immich-wifi-watchdog}"
STATE_DIR="${STATE_DIR:-/var/lib/immich-wifi-watchdog}"
UPTIME_FILE="${UPTIME_FILE:-/proc/uptime}"
PROJECT_ROOT=$(dirname "$(dirname "$(readlink -f "$0")")")

mkdir -p "$RUN_DIR" "$STATE_DIR" || exit 1
exec 9> "$RUN_DIR/lock"
flock -n 9 || exit 0

log() { echo "[wifi-watchdog] $(date +%FT%T%:z) $*"; }
# Kept until Slack accepts it.
event() { log "$*"; echo "$(date '+%m/%d %H:%M') $*" >> "$STATE_DIR/events"; }
get() { cat "$RUN_DIR/$1" 2>/dev/null; }
put() { echo "$2" > "$RUN_DIR/$1"; }
clear_timers() { rm -f "$RUN_DIR"/{down_since,router_down_since,last_reload}; }

internet_ok() {
    local t
    for t in "${TARGETS[@]}"; do
        ping -n -q -c 3 -W 2 "$t" >/dev/null 2>&1 && return 0
    done
    return 1
}

# At least 3 of 5 replies: a hanging firmware still lets the odd packet through.
router_ok() {
    local gw got
    gw=$(ip -4 route show default | awk 'NR == 1 {print $3}')
    [[ -n "$gw" ]] || return 1
    got=$(ping -n -q -c 5 -i 0.5 -W 2 "$gw" 2>/dev/null |
          sed -n 's/.* \([0-9]*\) received.*/\1/p')
    (( ${got:-0} >= 3 ))
}

post_slack() {
    # Subshell: .env must not change this script's variables.
    (
        [[ -f "$PROJECT_ROOT/.env" ]] && source "$PROJECT_ROOT/.env"
        [[ -n "${SLACK_WEBHOOK_URL:-}" ]] || exit 1
        curl -fsS --max-time 10 -X POST -H "Content-Type: application/json" \
            --data "$(jq -n --arg t "$1" '{text:$t}')" "$SLACK_WEBHOOK_URL" >/dev/null
    )
}

reload_driver() {
    local pid i
    if pgrep -x modprobe >/dev/null; then
        log "a previous modprobe is still running; not starting another"
        return
    fi
    # In the background and without the lock: modprobe can hang for good when
    # the firmware is dead, and that must not block the reboot step.
    ( modprobe -r "$MODULE"; sleep "${RELOAD_PAUSE_SEC:-3}"; modprobe "$MODULE" ) 9>&- &
    pid=$!
    for (( i = 0; i < RELOAD_TIMEOUT_SEC; i++ )); do
        kill -0 "$pid" 2>/dev/null || break
        sleep 1
    done
    if kill -0 "$pid" 2>/dev/null; then
        log "driver reload still not finished after ${RELOAD_TIMEOUT_SEC}s"
    elif ! wait "$pid"; then
        log "driver reload failed"
    fi
}

# Uptime, not wall-clock time, so that an NTP correction cannot trigger anything.
NOW=$(cut -d. -f1 "$UPTIME_FILE")

if internet_ok; then
    since=$(get down_since)
    [[ -n "$since" ]] && log "network is back after $(( (NOW - since) / 60 )) min"
    clear_timers
    if [[ -s "$STATE_DIR/events" ]]; then
        if post_slack ":satellite_antenna: *Wi-Fi recovered* on \`$(hostname)\`
$(tail -n 20 "$STATE_DIR/events")"; then
            rm -f "$STATE_DIR/events"
        else
            log "Slack notification failed; will retry"
        fi
    fi
    exit 0
fi

# Switched off on purpose: leave it alone.
if [[ "$(nmcli radio wifi 2>/dev/null)" == disabled ]]; then
    clear_timers
    exit 0
fi

since=$(get down_since)
if [[ -z "$since" ]]; then
    since=$NOW
    put down_since "$NOW"
    log "no internet connection"
fi

if router_ok; then
    router=reachable
    router_down=0
    rm -f "$RUN_DIR/router_down_since"
else
    router=unreachable
    [[ -n "$(get router_down_since)" ]] || put router_down_since "$NOW"
    router_down=$(( NOW - $(get router_down_since) ))
fi
last_reload=$(get last_reload)

if [[ -n "$last_reload" ]] && (( router_down >= REBOOT_AFTER_SEC )); then
    touch "$STATE_DIR/reboots"
    recent=$(awk -v t="$(( $(date +%s) - 86400 ))" '$1 > t' "$STATE_DIR/reboots" | wc -l)
    if (( recent < MAX_REBOOTS_PER_DAY )); then
        event "router unreachable for $(( router_down / 60 )) min; rebooting"
        if [[ "${DRY_RUN:-0}" != 1 ]]; then
            # No record, no reboot: otherwise the daily limit would not hold.
            date +%s >> "$STATE_DIR/reboots" || exit 1
            systemctl reboot
        fi
        exit 0
    fi
fi

if (( NOW - since >= RELOAD_AFTER_SEC )); then
    if [[ -z "$last_reload" ]] ||
       { [[ "$router" == unreachable ]] && (( NOW - last_reload >= RELOAD_EVERY_SEC )); }; then
        put last_reload "$NOW"
        event "offline for $(( (NOW - since) / 60 )) min (router $router); reloading $MODULE"
        [[ "${DRY_RUN:-0}" == 1 ]] || reload_driver
    fi
fi
exit 0
