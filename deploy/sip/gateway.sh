#!/bin/sh
set -eu
umask 0077
cd /etc/asterisk
secret=/run/secrets/vodafone.json
# Never interpolate a raw password into the Asterisk configuration.
jq -e '.line | type=="string" and test("^\\+39[0-9]{6,12}$")' "$secret" >/dev/null
jq -e '.password | type=="string" and length>0' "$secret" >/dev/null
line=$(jq -r '.line' "$secret")
realm=ims.vodafone.it
auth="$line@$realm"
digest=$({ printf '%s:%s:' "$auth" "$realm"; jq -jr '.password' "$secret"; } | md5sum | cut -d' ' -f1)
printf '[options]\nverbose=0\ndebug=0\n' >asterisk.conf
cat >pjsip.conf <<EOF
[global]
type=global
endpoint_identifier_order=ip

[udp]
type=transport
protocol=udp
bind=0.0.0.0:5060

[provider-auth]
type=auth
auth_type=md5
username=$auth
realm=$realm
md5_cred=$digest

[provider-registration]
type=registration
transport=udp
outbound_auth=provider-auth
server_uri=sip:$realm
client_uri=sip:$line@$realm
outbound_proxy=sip:voip1.fixed.vodafone.it\;lr
contact_user=secretary
expiration=900
retry_interval=30
forbidden_retry_interval=300
fatal_retry_interval=300
max_retries=10000

[provider]
type=endpoint
context=incoming
identify_by=ip
disallow=all
allow=alaw,ulaw
direct_media=no
force_rport=yes
rewrite_contact=yes
rtp_symmetric=yes
allow_transfer=no

[secretary-out]
type=endpoint
transport=udp
outbound_auth=provider-auth
outbound_proxy=sip:voip1.fixed.vodafone.it\;lr
from_user=$line
from_domain=$realm
disallow=all
allow=alaw,ulaw
direct_media=no
allow_transfer=no

[provider-source]
type=identify
endpoint=provider
match=sipproxy1.voip1.fixed.vodafone.it,sipproxy2.voip1.fixed.vodafone.it
EOF

cat >extensions.conf <<'EOF'
[incoming]
exten => secretary,1,Set(TIMEOUT(absolute)=600)
 same => n,GotoIf($["${TRYLOCK(secretary_line)}"!="1"]?busy)
 same => n,Set(MEDIA_ID=${UUID()})
 same => n,GotoIf($["${CALLERID(num-pres):0:5}"!="allow"]?answer)
 same => n,AGI(agi://127.0.0.1:9092/${MEDIA_ID}/${FILTER(0-9+,${CALLERID(num)})})
 same => n(answer),Answer()
 same => n,AudioSocket(${MEDIA_ID},127.0.0.1:9092)
 same => n,Hangup()
 same => n(busy),Busy(1)

[secretary-dial]
exten => _+X.,1,Set(TIMEOUT(absolute)=600)
 same => n,GotoIf($["${TRYLOCK(secretary_line)}"!="1"]?busy)
 same => n,Dial(PJSIP/secretary-out/sip:${EXTEN}@ims.vodafone.it,30,i)
 same => n(busy),Hangup()

[secretary-connected]
exten => s,1,Set(TIMEOUT(absolute)=600)
 same => n,AudioSocket(${MEDIA_ID},127.0.0.1:9093)
 same => n,Hangup()
EOF

cat >modules.conf <<'EOF'
[modules]
autoload=no
load=pbx_config.so
load=pbx_spool.so
load=bridge_simple.so
load=app_dial.so
load=res_pjproject.so
load=res_sorcery_config.so
load=res_sorcery_memory.so
load=res_sorcery_astdb.so
load=res_pjsip.so
load=res_pjsip_pubsub.so
load=res_pjsip_authenticator_digest.so
load=res_pjsip_outbound_authenticator_digest.so
load=res_pjsip_endpoint_identifier_ip.so
load=res_pjsip_outbound_registration.so
load=res_pjsip_session.so
load=res_pjsip_sdp_rtp.so
load=res_rtp_asterisk.so
load=res_pjsip_nat.so
load=res_pjsip_caller_id.so
require=chan_pjsip.so
load=codec_alaw.so
load=codec_ulaw.so
load=func_timeout.so
require=func_lock.so
load=func_uuid.so
load=func_callerid.so
load=func_strings.so
load=res_speech.so
load=res_agi.so
load=res_resolver_unbound.so
load=res_audiosocket.so
load=app_audiosocket.so
EOF
printf '[general]\nenable=no\n' >cdr.conf
printf '[general]\nenable=no\n' >cel.conf
printf '[logfiles]\n' >logger.conf
socat TCP4-LISTEN:9092,bind=127.0.0.1,reuseaddr,fork UNIX-CONNECT:/run/call-secretary-media/agent.sock &
if [ "${ENABLE_OUTBOUND:-0}" = 1 ]; then
    mkdir -p /var/spool/asterisk/outgoing
    socat TCP4-LISTEN:9093,bind=127.0.0.1,reuseaddr,fork UNIX-CONNECT:/run/secretary-out/media.sock &
    (umask 007; exec socat UNIX-LISTEN:/run/secretary-out/dial.sock,unlink-early,fork,mode=0660 EXEC:"/bin/sh /opt/dial.sh") &
fi
exec asterisk -f -q

