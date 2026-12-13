#!/bin/bash
# teslausb-monitor: Wi-Fi signal / disconnect logger. Lives in /mutable/teslausb-monitor/wifilog.sh
# Samples every 15s; writes a line on any SSID/NAS-reachability change, and a heartbeat every 5 min.
# Log: /mutable/teslausb-monitor/wifi.log (tab separated, rotated at 2 MB, one old copy kept).
export LC_ALL=C
LOG=/mutable/teslausb-monitor/wifi.log
NAS=${NAS_IP:-@NAS_IP@}   # sed-render @NAS_IP@ or set NAS_IP= in the service Environment
last=""; lastbeat=0
while true; do
  now=$(date +%s)
  link=$(iw dev wlan0 link 2>/dev/null)
  ssid=$(sed -n 's/^\s*SSID: //p' <<< "$link"); [ -z "$ssid" ] && ssid="-"
  sig=$(sed -n 's/^\s*signal: \(-\?[0-9]*\).*/\1/p' <<< "$link"); [ -z "$sig" ] && sig="-"
  freq=$(sed -n 's/^\s*freq: \([0-9]*\).*/\1/p' <<< "$link"); [ -z "$freq" ] && freq="-"
  rate=$(sed -n 's/^\s*tx bitrate: \([0-9.]*\).*/\1/p' <<< "$link"); [ -z "$rate" ] && rate="-"
  if ping -c1 -W3 "$NAS" >/dev/null 2>&1; then nas=up; else nas=down; fi
  rs=$(pgrep -x rsync >/dev/null && echo rsync || echo idle)
  state="$ssid|$nas"
  if [ "$state" != "$last" ]; then ev=CHANGE; elif [ $((now-lastbeat)) -ge 300 ]; then ev=beat; else ev=""; fi
  if [ -n "$ev" ]; then
    printf '%s\t%s\t%s\tsig=%s\tfreq=%s\trate=%s\tnas=%s\t%s\n' "$(date '+%F %T')" "$ev" "$ssid" "$sig" "$freq" "$rate" "$nas" "$rs" >> "$LOG"
    last="$state"; lastbeat=$now
  fi
  if [ "$(stat -c %s "$LOG" 2>/dev/null || echo 0)" -gt 2097152 ]; then mv -f "$LOG" "$LOG.1"; fi
  sleep 15
done
