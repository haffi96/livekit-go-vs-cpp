#!/bin/sh
# Runs a publisher behind an emulated vehicle uplink: shape.sh <command...>
#
# Only packets leaving for the SFU are shaped; the camera sockets are on another network.
# HTB does the rate and netem the delay and loss, so a rate change applies to packets that are
# already queued. netem's own 10 Gbit/s rate keeps the queue in order when the delay drops.
#
#   BASE, DIP   "<rate> <one-way delay ms> <loss %>"; BASE=none leaves the link alone
#   START_AT    unix time of the measured window; the first dip comes 5 s later
#   DIP_S PERIOD_S CYCLES   dip length, spacing and count
set -e
dev=$(ip -o route get "$SFU_IP" | sed -n 's/.* dev \([^ ]*\).*/\1/p')

link() { # add|change rate delay loss
  tc class "$1" dev "$dev" parent 1: classid 1:1 htb rate "$2" burst 4k cburst 4k
  tc qdisc "$1" dev "$dev" parent 1:1 handle 10: netem delay "$3ms" loss "$4%" rate 10gbit limit 1000
}
calc() { awk "BEGIN { printf \"%.3f\", $1 }"; }
wait_until() {
  left=$(calc "$1 - $(date +%s.%N)")
  case "$left" in -*) ;; *) sleep "$left" ;; esac
}

if [ "$BASE" != none ]; then
  tc qdisc add dev "$dev" root handle 1: htb default 1
  link add $BASE
  # Logged so the two publishers' links can be compared afterwards.
  echo "link config $(hostname): $(tc qdisc show dev "$dev" | tr '\n' ';') $(tc class show dev "$dev" | tr '\n' ';')" >&2
  if [ "${CYCLES:-0}" -gt 0 ]; then
    (
      i=0
      while [ "$i" -lt "$CYCLES" ]; do
        at=$(calc "$START_AT + 5 + $i * $PERIOD_S")
        wait_until "$at"
        link change $DIP
        echo "link dip $(date +%s.%N)" >&2
        wait_until "$(calc "$at + $DIP_S")"
        link change $BASE
        i=$((i + 1))
      done
    ) &
  fi
fi
exec "$@"
