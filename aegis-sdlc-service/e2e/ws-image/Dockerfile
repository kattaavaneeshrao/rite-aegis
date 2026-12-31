# The real workspace image plus the e2e mock-GitHub CA, so git in the sandbox trusts "github.com" (the mock, on the e2e network).
ARG BASE=sdlc-e2e-workspace-base:e2e
FROM ${BASE}
USER root
COPY github.crt /usr/local/share/ca-certificates/e2e-github.crt
RUN cat /usr/local/share/ca-certificates/e2e-github.crt >> /etc/ssl/certs/ca-certificates.crt
USER 10001:10001
