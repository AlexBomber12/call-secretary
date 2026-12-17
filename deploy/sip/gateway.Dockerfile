FROM alpine:3.23
RUN apk add --no-cache asterisk jq socat && \
    test -f /usr/lib/asterisk/modules/app_audiosocket.so && \
    test -f /usr/lib/asterisk/modules/res_pjsip_outbound_registration.so
COPY dial.sh /opt/dial.sh
COPY gateway.sh /opt/gateway.sh
ENTRYPOINT ["/bin/sh", "/opt/gateway.sh"]

