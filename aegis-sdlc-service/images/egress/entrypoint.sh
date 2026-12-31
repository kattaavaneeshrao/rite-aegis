#!/bin/sh
# Render squid.conf from the allow-list named by EGRESS_ALLOW and run squid in the foreground.
set -eu
allow="/etc/egress/${EGRESS_ALLOW:?set EGRESS_ALLOW to allow-ws.txt or allow-deps.txt}"
# bare host names only: a typo must stop the proxy, not widen what it lets through
if grep -Ev '^(([a-z0-9-]+\.)+[a-z0-9-]+|#.*|)$' "$allow"; then
  echo "invalid line(s) in $allow" >&2
  exit 1
fi
sed -e "s#__ALLOW_FILE__#$allow#" /etc/egress/squid.conf.tmpl > /tmp/squid.conf
exec squid -N -f /tmp/squid.conf
