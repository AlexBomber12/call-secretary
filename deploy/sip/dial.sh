#!/bin/sh
# One request per local control socket. Only the validated digits and UUID reach Asterisk.
set -eu
umask 077
IFS=' ' read -r number key extra
[ -z "$extra" ]
printf '%s\n' "$number" | grep -Eq '^\+[1-9][0-9]{5,14}$'
printf '%s\n' "$key" | grep -Eq '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
cd /var/spool/asterisk
file=$(mktemp ./order.XXXXXXXX)
cat >"$file" <<EOF
Channel: Local/$number@secretary-dial/n
WaitTime: 35
MaxRetries: 0
Context: secretary-connected
Extension: s
Priority: 1
Setvar: MEDIA_ID=$key
EOF
mv "$file" "outgoing/$key.call"
