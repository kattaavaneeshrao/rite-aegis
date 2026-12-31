"""The signals service (decision G1): product logs in, candidates out.

Runs as its own container from the backend image (`python -m app.signals`): the Loki connector
per listed environment, ingest, the pre-filter and the rule-free checks. Detection plan sections
5 and 6.
"""
