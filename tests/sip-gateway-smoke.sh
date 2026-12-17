#!/usr/bin/env bash
# The gateway has no network access; all account data here is synthetic.
set -euo pipefail
tmp=$(mktemp -d)
container=""
cleanup() {
  if [[ -n $container ]]; then docker rm -f "$container" >/dev/null; fi
  rm -f "$tmp/account.json" "$tmp/media/agent.sock"
  rmdir "$tmp/media"
  rmdir "$tmp"
}
trap cleanup EXIT
mkdir "$tmp/media"
printf '%s\n' '{"line":"+390000000","password":"fixture"}' >"$tmp/account.json"
docker build -q -t call-secretary-gateway-ci -f deploy/sip/gateway.Dockerfile deploy/sip
container=$(docker run -d --network none --hostname localhost --dns 127.0.0.1 --read-only --cap-drop ALL \
  --add-host sipproxy1.voip1.fixed.vodafone.it:127.0.0.2 \
  --add-host sipproxy2.voip1.fixed.vodafone.it:192.0.2.2 \
  --add-host voip1.fixed.vodafone.it:192.0.2.1 \
  -e ENABLE_OUTBOUND=1 --tmpfs /run/secretary-out --tmpfs /etc/asterisk --tmpfs /run/asterisk --tmpfs /var/lib/asterisk \
  --tmpfs /var/log/asterisk --tmpfs /var/spool/asterisk --tmpfs /tmp \
  -v "$tmp/media:/run/call-secretary-media:ro" \
  -v "$tmp/account.json:/run/secrets/vodafone.json:ro" call-secretary-gateway-ci)
for _ in {1..120}; do
  if grep -Eq '^PJSIP[[:space:]]' <<<"$(docker exec "$container" asterisk -rx 'core show channeltypes' 2>/dev/null)"; then break; fi
  sleep 1
done
cli() { docker exec "$container" asterisk -rx "$1"; }
if ! grep -Eq '^PJSIP[[:space:]]' <<<"$(cli 'core show channeltypes')"; then
  docker inspect -f 'Gateway state={{.State.Status}} exit={{.State.ExitCode}}' "$container"
  cli 'module show like res_pjsip_pubsub.so' || true
  cli 'module show like chan_pjsip.so' || true
  docker logs "$container" 2>&1 | grep -Ei 'required module|failed to load|declined to load|missing dependenc' || true
  exit 1
fi
echo 'Synthetic gateway channel driver ready'
grep -q 'provider-registration' <<<"$(cli 'pjsip show registrations')"
echo "Checking inbound endpoint and dialplan"
grep -q 'incoming' <<<"$(cli 'pjsip show endpoint provider')"
grep -q 'AudioSocket' <<<"$(cli 'dialplan show secretary@incoming')"
grep -Eq '^PJSIP[[:space:]]' <<<"$(cli 'core show channeltypes')"
for module in app_audiosocket func_uuid res_agi pbx_spool app_dial bridge_simple; do
  echo "Checking module $module"
  grep -Eq '[[:space:]][0-9]+[[:space:]]+Running[[:space:]]' <<<"$(cli "module show like $module.so")"
done
pid=$(docker inspect -f '{{.State.Pid}}' "$container")
sudo nsenter -t "$pid" -n python3 tests/sip_inbound_smoke.py "$tmp/media/agent.sock"

echo "Checking isolated outbound control socket and route"
docker exec "$container" test -S /run/secretary-out/dial.sock
grep -q 'secretary-out' <<<"$(cli 'pjsip show endpoint secretary-out')"
grep -q 'PJSIP/secretary-out' <<<"$(cli 'dialplan show secretary-dial')"
grep -q 'AudioSocket' <<<"$(cli 'dialplan show secretary-connected')"
