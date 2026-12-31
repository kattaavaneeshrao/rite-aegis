# syntax=docker/dockerfile:1.7
# Allow-list egress proxy (Squid). Build context: services/sdlc/images/egress
FROM alpine:3.22@sha256:2e0b81d60597f449baa56dc25d355367869d2dca4cd57e866f1e2b52af3eb55f
RUN apk add --no-cache squid
COPY allow-ws.txt allow-deps.txt squid.conf.tmpl entrypoint.sh /etc/egress/
RUN chmod 755 /etc/egress/entrypoint.sh
USER squid
EXPOSE 3128
ENTRYPOINT ["/etc/egress/entrypoint.sh"]
