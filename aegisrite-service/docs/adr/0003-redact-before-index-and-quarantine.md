# ADR 0003: Redact before anything is stored; quarantine fails closed

Status: accepted (2026-10-11) · Relates to: TRD P2, P7, §8.2, §10.4, BR-AI-08

## Decision
1. Redaction runs **after parsing and before chunking, embedding and indexing**. Titles, URLs, record payloads, error
   messages and the caller's similar-incident error text are redacted too. A test captures every string handed to the
   embedder and asserts no secret is among them.
2. Invisible and bidi characters are stripped first, so `pass​word=...` cannot evade a pattern.
3. Findings have severities. `critical` (private key block) and many `high` findings (default 5) **quarantine** the
   document: nothing is indexed, anything indexed before is removed, nothing from it is shown, and the raw file is
   not archived. A document with no ACL is quarantined too (it would be visible to nobody anyway).
4. A reviewed document can be released for that exact content hash (`:release`, admin). It is then indexed *redacted*.
   Private key material can never be released.
5. Front matter and uploads cannot widen access: the ACL comes from the connector or the source default.
6. Redaction is part of the pipeline fingerprint: changing a pattern re-indexes unchanged documents.

## Consequences
* False positives are possible in prose ("token: expired" is left alone; short values are skipped). Placeholders such
  as `${DB_PASSWORD}` are kept. The test suite includes a corpus of log noise that must not be redacted.
* Raw files are archived (content-addressed) per TRD §8.2 *after* redaction passes; quarantined documents are not archived.
  Encrypt and lifecycle-manage the bucket (open point for Compliance).
* Operator-supplied regexes (per-product patterns) are length-limited and screened for nested quantifiers, and run in a
  worker thread, but Python's `re` has no timeout: review product patterns like code.
