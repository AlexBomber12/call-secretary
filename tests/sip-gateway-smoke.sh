#!/usr/bin/env bash
# The gateway has no network access; all account data here is synthetic.
set -euo pipefail
tmp=$(mktemp -d)
container=""
cleanup() {
  if [[ -n $container ]]; then docker rm -f "$container" >/dev/null; fi
  rm -f "$tmp/account.json"
  rmdir "$tmp"
}
trap cleanup EXIT
printf '%s\n' '{"line":"+390000000","password":"fixture"}' >"$tmp/account.json"
docker build -q -t call-secretary-gateway-ci -f deploy/sip/gateway.Dockerfile deploy/sip
container=$(docker run -d --network none --read-only --cap-drop ALL \
  --add-host sipproxy1.voip1.fixed.vodafone.it:192.0.2.1 \
  --add-host sipproxy2.voip1.fixed.vodafone.it:192.0.2.2 \
  --add-host voip1.fixed.vodafone.it:192.0.2.1 \
  --tmpfs /etc/asterisk --tmpfs /run/asterisk --tmpfs /var/lib/asterisk \
  --tmpfs /var/log/asterisk --tmpfs /var/spool/asterisk --tmpfs /tmp \
  -v "$tmp/account.json:/run/secrets/vodafone.json:ro" call-secretary-gateway-ci)
for _ in {1..30}; do
  if grep -q Running <<<"$(docker exec "$container" asterisk -rx 'module show like app_audiosocket.so' 2>/dev/null)"; then break; fi
  sleep 1
done
cli() { docker exec "$container" asterisk -rx "$1"; }
grep -q 'provider-registration' <<<"$(cli 'pjsip show registrations')"
grep -q 'incoming' <<<"$(cli 'pjsip show endpoint provider')"
grep -q 'AudioSocket' <<<"$(cli 'dialplan show secretary@incoming')"
grep -q 'Running' <<<"$(cli 'module show like app_audiosocket.so')"
grep -q 'Running' <<<"$(cli 'module show like func_uuid.so')"

grep -q 'Running' <<<"$(cli 'module show like res_agi.so')"
