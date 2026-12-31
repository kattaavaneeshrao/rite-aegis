# aegis-redaction

Aegis's one redaction library (decision G3). It masks secrets, credentials, checksum-validated identifiers and personal data in free text.

| Used by | Where it redacts |
|---|---|
| aegis-kb | Before a document is chunked, embedded or indexed, and on similar-incident queries |
| The signals service | In the Loki connector, before a log line reaches Kafka |
| The LLM gateway | Before anything is sent to a model |

The rules moved here from `aegis-kb` unchanged. The redaction version that kb stamps on documents (`r1-<fingerprint>`) therefore still holds, and nothing needs re-indexing.

```python
from aegis_redaction import Redactor

r = Redactor()
r.redact_text("password=hunter2")   # "password=[REDACTED:SECRET]"
result = r.redact("...")       # result.text, result.findings, result.high, result.critical
r.version                      # stamp it on whatever you redacted (TRD 8.1 redaction_version)
```

**Changing a rule's meaning:** bump `REDACTION_LABEL` in `redactor.py`. The fingerprint already changes whenever a pattern's source changes.

## Development

```bash
pip install -e ".[dev]"
pytest && ruff check . && mypy
```

The zero-leak corpus in `tests/test_corpus.py` must stay green: no secret in it may survive redaction. Add a line there whenever a new leak is found.
