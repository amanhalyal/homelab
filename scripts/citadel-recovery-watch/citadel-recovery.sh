#!/bin/bash
# Citadel recovery watchdog, every 5 minutes from root's crontab on Legion.
# Silent while down; records ONE digest event when Citadel returns from a real
# outage (10+ minutes down). Short blips (Wi-Fi bounces, Tailscale flaps) never
# alert. Pings the LAN address on purpose, so a tailnet problem alone does not
# count as Citadel being down. State file: "1 <epoch>" = up, "0 <epoch>" = down-since.
. /opt/homelab/scripts/homelab-events/lib/producer_event.sh

CITADEL_ADDR="${CITADEL_ADDR:-citadel.lan}"   # Citadel's LAN address or name
STATE=/tmp/citadel-recovery.state
DOWN_MIN=600   # only alert on recovery if down for >= 10 minutes
now=$(date +%s)

if ping -c 1 -W 2 "$CITADEL_ADDR" >/dev/null 2>&1; then
  st=""; ts=""
  [ -f "$STATE" ] && read -r st ts < "$STATE"
  if [ "$st" != "1" ]; then
    # coming back: alert only if the down period was a real outage
    if [ "$st" = "0" ] && [ -n "$ts" ] && [ $((now - ts)) -ge "$DOWN_MIN" ]; then
      down_mins=$(( (now - ts) / 60 ))
      emit_event_local citadel-recovery-watch legion citadel-recovery citadel recovery_without_prior_critical resolved info digest "Citadel recovered after ${down_mins} minutes; inspect its services."
    fi
    echo "1 $now" > "$STATE"
  fi
else
  st=""; ts=""
  [ -f "$STATE" ] && read -r st ts < "$STATE"
  if [ "$st" = "1" ]; then
    echo "0 $now" > "$STATE"   # record the moment it went down
  fi
  # if already "0", keep the ORIGINAL down timestamp
fi
