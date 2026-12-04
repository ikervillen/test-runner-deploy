#!/bin/sh
# The owner writes this marker atomically only while holding its worker lock.
set -eu
read -r pid last state < "${FENIX_GOLD_HEARTBEAT:?}"
case "$pid" in ''|*[!0-9]*) exit 1 ;; esac
case "$last" in ''|*[!0-9]*) exit 1 ;; esac
case "$state" in WORKING|READY) ;; *) exit 1 ;; esac
[ "$pid" -gt 1 ] || exit 1
kill -0 "$pid" || exit 1
now=$(date +%s)
age=$((now - last))
[ "$age" -ge 0 ] && [ "$age" -le "${FENIX_GOLD_HEALTH_MAX_AGE:-1200}" ]
