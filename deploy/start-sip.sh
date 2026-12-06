#!/usr/bin/env bash
# Start the dedicated line using the existing persisted family budget and owner chat.
set -euo pipefail
umask 077
[[ $(id -u) == 0 && $# == 2 ]] || { echo "Usage (root): start-sip.sh DISPLAY_NAME INSTALLED_PYTHON"; exit 2; }
name=$1
python=$2
root=$(cd "$(dirname "$0")/.." && pwd)
private=/etc/call-secretary
target=$private/sip-family.yaml
state=/var/lib/call-secretary
[[ -s $private/sip/vodafone.json && -s $private/secretary.env && -s $private/family.yaml ]]
for unit in call-secretary-phone call-secretary-worker; do
  if systemctl is-active --quiet "$unit"; then
    echo "Existing service is active: $unit"; exit 1
  fi
done
export SECRETARY_UID SECRETARY_GID
SECRETARY_UID=$(id -u call-secretary)
SECRETARY_GID=$(id -g call-secretary)
compose=(docker compose -f "$root/deploy/compose.sip.yaml")
"${compose[@]}" config --quiet
[[ $(docker network inspect -f '{{.Driver}}' "$SIP_DOCKER_NETWORK") == macvlan ]]
stage=$(mktemp "$private/.sip-family.XXXXXXXX")
trap 'rm -f -- "$stage"' EXIT
# Build the private overlay without putting its contents in arguments or logs.
sudo -u call-secretary "$python" - "$name" >"$stage" <<'PY'
import sys
from pathlib import Path
import yaml
from call_secretary.config import Settings, chat_id
from call_secretary.storage import Store
from call_secretary.telegram import Enrollment

root = Path("/etc/call-secretary")
source = root / "family.yaml"
cfg = Settings.load(source, root / "secretary.env")
cfg.validate_live()
if cfg.state_dir != Path("/var/lib/call-secretary"):
    raise SystemExit("Expected the existing SERVER state directory.")
owner = chat_id(cfg.env.get("OWNER_TELEGRAM_CHAT_ID"), "Report owner")
if not owner:
    raise SystemExit("Configure the verified private owner chat.")
name = sys.argv[1]
if not name.strip() or len(name) > 80:
    raise SystemExit("Invalid display name.")
data = yaml.safe_load(source.read_text())
pid = "sip_recipient"
if any(p["id"] == pid for p in data["profiles"]) or any(
    r["ingress_id"] == "vodafone-sip" for r in data.get("ingress_routes", [])
):
    raise SystemExit("Existing dedicated route requires manual reconciliation.")
db = cfg.state_dir / "secretary.sqlite3"
if db.exists():
    with Store(cfg.state_dir, mode="live") as store:
        with store.transaction() as con:
            for table in ("summary_jobs", "outbox"):
                if con.execute(
                    f"SELECT 1 FROM {table} JOIN calls ON calls.id={table}.call_id "
                    f"WHERE {table}.state!='complete' AND calls.ingress_id!='vodafone-sip' LIMIT 1"
                ).fetchone():
                    raise SystemExit("Existing unrelated reports require operator review.")
data["profiles"].append(dict(
    id=pid, owner_name=name, recipient_aliases=[name],
    greeting=f"Pronto, sono l’assistente di {name}. Che messaggio posso lasciarle?",
    instructions=f"Chiedi chi chiama e cosa desidera comunicare a {name}. Non assumere impegni.",
    report_language="ru", enabled=True, telegram_chat_id=owner,
))
data.setdefault("ingress_routes", []).append(dict(
    ingress_id="vodafone-sip", profile_id=pid, validated=True,
))
sys.stdout.write(yaml.safe_dump(data, allow_unicode=True))
PY
chgrp call-secretary "$stage"
chmod 0640 "$stage"
sudo -u call-secretary "$python" -m call_secretary --profiles "$stage" \
  --env-file "$private/secretary.env" check-config --live --worker --expect-state-dir "$state"
if [[ -e $target ]]; then
  cmp -s "$target" "$stage" || { echo "Existing SIP configuration differs; review before replacement."; exit 1; }
else
  ln -- "$stage" "$target"
fi
install -d -m 0770 -o call-secretary -g call-secretary /var/lib/call-secretary-sip/media
"${compose[@]}" up -d --build --wait --wait-timeout 180
echo "SIP gateway registered. Place a direct call to the landline."

