"""The local-only live console: watch the SDLC agents work and act as the operator.

No sign-in, by decision: it is opt-in (`SDLC_CONSOLE_ENABLED=true`), meant for loopback, and temporary.
To remove it, delete this package, `tests/console`, the `console` command in `cli.py`, the `console_*`
settings and the `console` service of `e2e/docker-compose.yml`.
"""
