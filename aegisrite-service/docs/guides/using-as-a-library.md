# Using the pipeline in another application

The knowledge pipeline is not tied to the application it was written for. It knows about *products* (tenants), *sources*
(where documents come from), *documents* and who may see them. It does not know what Aegis is.

## Two ways to use it

| | As a service | As a library |
|---|---|---|
| How | run `aegis-kb serve` and `aegis-kb worker`; call the REST API with a JWT | `from aegis_kb.services import build_services` |
| Use when | the application is not Python, or should not hold the models and stores | the application is Python and wants the pipeline in its own process |
| Contract | `schemas/openapi/kb.json` (generated, drift-checked in CI) | `examples/library_quickstart.py` (executed by a test) |

Both read the same environment, so the choice of parts (see [choosing-providers.md](choosing-providers.md)) works the same.

## As a library

```python
from aegis_kb.config import get_settings
from aegis_kb.services import build_services

svc = await build_services(get_settings())      # builds every part named in the environment; creates what is missing
try:
    await svc.pipeline.ingest(source, raw_document)         # parse, redact, chunk, embed, index
    answer = await svc.retriever.search(caller, request)    # hybrid search under the caller's product and groups
finally:
    await svc.aclose()                                      # closes connections, also after a failed start
```

A complete, runnable version is [`services/kb/examples/library_quickstart.py`](../../services/kb/examples/library_quickstart.py):
it ingests a runbook, searches it, and shows an outsider getting nothing. It runs with no containers and no model server
(`AEGIS_KB_*_BACKEND=memory`, `AEGIS_KB_EMBED_BACKEND=fake`). Change only the environment to run it for real.

What you bring:

* **A product id** per tenant (any UUID). Every read is scoped to the products a caller holds, and the filter is applied
  before ranking. There is deliberately no unfiltered search.
* **ACL groups** on the source or the document, and the caller's groups on every search. Passages the caller may not see
  are never returned, never counted and never used to decide "enough evidence".
* **Sources.** Filesystem and git are pulled by the sync worker; anything else you push as a `RawDocument` (a page
  from your CMS, a ticket, a fix record) through `pipeline.ingest` or `POST /documents`.

What you get without writing it: redaction of secrets and personal data before anything is stored, heading-aware chunking,
unchanged content skipped, ACL-only changes without re-embedding, tombstones for vanished documents, an honest
"insufficient evidence" instead of a guess, and evaluation of the retrieval against a golden question set.

## Under your own variable names

The service reads `AEGIS_KB_*`. If your application already has a naming scheme, set the prefix once, in the real
environment, before the first import:

```bash
KB_ENV_PREFIX=MYAPP_KB_          # now MYAPP_KB_VECTOR_BACKEND, MYAPP_KB_EMBED_MODEL, ...
```

Error messages then name your variables. (`.env` files are read for the settings but not for the prefix itself.)

## As a service next to your application

`docker/kb/docker-compose.yml` runs the API, the sync worker, PostgreSQL (with pgvector) and, by profile, Qdrant and the
TEI model server:

```bash
cp docker/kb/.env.example docker/kb/.env      # choose the parts, set the secrets
make kb-up                                    # then: docker compose ... exec api aegis-kb doctor
```

The API authenticates with a JWT signed with `AEGIS_KB_JWT_SECRET` (or an RS256 key pair) and takes the caller's
`product_ids`, `groups`, `max_sensitivity` and `scopes` from its claims. Your application is the issuer: mint a token per
request or per user with the caller's real access.
