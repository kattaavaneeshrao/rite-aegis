# SDLC Service: public API

The public contract of the **SDLC Service**, and a small reference client for calling it.

The SDLC Service turns a code fix that a person approved in a product (Aegis is the first) into a tested GitHub pull request. It plans
the change, writes a test that fails on today's code, writes the fix, runs the tests in a sealed sandbox, scans and reviews the change,
opens the pull request and waits for CI. **A person merges. The service never merges.**

## What is here

| Path | What it is |
|---|---|
| [`contracts/sdlc-service.v1.yaml`](contracts/sdlc-service.v1.yaml) | The OpenAPI 3.1 contract. Both directions: what a client sends the service, the signed events the service sends the client, and the three endpoints the service calls on the client. |
| [`docs/calling-the-service.md`](docs/calling-the-service.md) | The contract in plain words: how to sign requests, submit a fix, follow it, receive events. |
| [`examples/python/`](examples/python) | A reference client (`sdlc_client.py`) that signs requests and verifies events, and its tests. |
| [`scripts/validate_contract.py`](scripts/validate_contract.py) | Checks that the contract is valid OpenAPI. CI runs it. |

## In one minute

1. Every call carries `Authorization: Bearer <token>`: a compact JWS signed with **Ed25519**, with claims `iss`, `aud` (`public-api`:
   clients call the gateway), `iat`, `exp` (at most 60 s), a single-use `jti`, `bh` (SHA-256 of the exact body bytes), and `htm`,
   `htu` (the request's method and path).
2. `POST /v1/work-items` with an `Idempotency-Key` submits an approved fix.
3. Follow it with `GET /v1/work-items/{id}` or signed events sent to your webhook.
4. If the service asks a question (`NEEDS_INFO`) you answer it; if you want changes to the pull request you ask for them.

```python
from pathlib import Path
from sdlc_client import SdlcClient

client = SdlcClient("https://public-api.example.com", client_id="aegis", key_pem=Path("client-key.pem"), key_id="key-1")
item = client.submit({...}, idempotency_key="inc-1042-appr-9")   # fields: see docs/calling-the-service.md
print(client.get(item["id"])["status"])
```

## Run the checks

```bash
pip install pyyaml openapi-spec-validator cryptography pytest
python scripts/validate_contract.py
python -m pytest -q examples/python
```

## Gateway

The [`gateway/`](gateway) folder holds the public API gateway. It is the only link between Aegis and the SDLC service. It checks each caller's token, runs the Step 1 checks on new work items, and forwards the request. See [`gateway/README.md`](gateway/README.md) for the routes, the settings and how to run it.

## Related

- [SDLC-Service](https://github.com/RiteProductsPlatform/SDLC-Service): the service itself. It keeps a copy of the contract that its own
  tests use; this repository is where the contract is published. CI checks the two are identical (the `contract-in-sync` job reads
  SDLC-Service with the `SDLC_SERVICE_READ_TOKEN` secret, from its branch of the same name when there is one, else `main`).
- The Aegis side (approval check, work context, model gateway, the console's Code tab) is in `aegisrite-service` and `aegisrite-web`.
