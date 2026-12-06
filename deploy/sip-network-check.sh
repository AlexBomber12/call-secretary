#!/bin/sh
set -efu

# Query a specific resolver directly so the packets can be matched on LAN and PPPoE.
records=$(nslookup -type=SRV "_sip._udp.${SIP_PROXY%.}." "$SIP_DNS")
printf '%s\n' "$records"
targets=$(printf '%s\n' "$records" | awk '$2 == "service" && $3 == "=" && $7 != "." {print $7}' | sort -u)
if [ -z "$targets" ]; then
    echo "No usable SIP SRV target" >&2
    exit 1
fi

for host in $targets; do
    addresses=$(nslookup -type=A "${host%.}." "$SIP_DNS")
    printf '%s\n' "$addresses"
    # BusyBox also prints an Address line for the DNS server, before Name.
    if ! printf '%s\n' "$addresses" | awk '
        /^Name:/ { answer = 1 }
        answer && /^Address:/ && $2 ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ { found = 1 }
        END { exit !found }
    '; then
        echo "No IPv4 answer for $host" >&2
        exit 1
    fi
done
