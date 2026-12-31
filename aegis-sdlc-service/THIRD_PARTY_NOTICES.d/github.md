# Third-party notices: GitHub App adapter (story 08b)

`integrations/code_hosts/github_api.py`, `integrations/code_hosts/github.py`, `integrations/code_hosts/ci.py`, `integrations/code_hosts/sync.py`, `integrations/code_hosts/webhooks.py`, `integrations/code_hosts/token_sandbox.py`, `api/v1/github.py` and
the push in `sandbox/service.py` are written for this service. No source from another project was copied, so no licence header is
carried. They follow GitHub's public documentation (GitHub Apps authentication with a JWT and installation access tokens, the REST
API for pull requests, check runs and commit statuses, and webhook validation with `X-Hub-Signature-256`). The RS256 JWT is built with
the `cryptography` package, already a dependency; no JWT library was added.
