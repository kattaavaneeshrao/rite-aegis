#!/usr/bin/env python3
"""kubectl's and helm's sign-in to k3s: a GitHub Actions OIDC token, fetched fresh.

A kubeconfig "exec" credential plugin (client.authentication.k8s.io/v1). It asks GitHub for this
job's identity token (audience aegis-k3s) and hands it to kubectl with its expiry, so kubectl asks
again when it runs out, however long a Helm wait takes. Only a job with `permissions: id-token:
write` has ACTIONS_ID_TOKEN_REQUEST_URL and _TOKEN; k3s accepts the token only for this
repository's (and aegisrite-service's) jobs in the dev and sit environments
(aegisrite-service: .github/deploy/k3s/authentication-config.yaml). The same file as there.
Standard library only; never prints the token anywhere but stdout, for kubectl.
"""

import base64
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone

AUDIENCE = os.environ.get("K8S_OIDC_AUDIENCE", "aegis-k3s")


def fail(message):
    sys.stderr.write("github-oidc-token: " + message + "\n")
    sys.exit(1)


def main():
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    bearer = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not bearer:
        fail("no GitHub OIDC request URL: the job needs `permissions: id-token: write`")
    # The runner sets the URL; HTTPS only, so the bearer token is never sent anywhere else and
    # urllib never opens a file:// or other scheme.
    if urllib.parse.urlsplit(url).scheme != "https":
        fail("the GitHub OIDC request URL is not https")
    sep = "&" if "?" in url else "?"
    request = urllib.request.Request(
        url + sep + "audience=" + urllib.parse.quote(AUDIENCE, safe=""),
        headers={"Authorization": "Bearer " + bearer, "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            token = json.load(response)["value"]
    except Exception as exc:  # the reason, never the token
        fail("GitHub gave no token: " + type(exc).__name__)
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    # a minute early, so kubectl never sends one that is about to run out
    expires = datetime.fromtimestamp(int(claims["exp"]) - 60, tz=timezone.utc)
    json.dump(
        {
            "apiVersion": "client.authentication.k8s.io/v1",
            "kind": "ExecCredential",
            "status": {"token": token, "expirationTimestamp": expires.strftime("%Y-%m-%dT%H:%M:%SZ")},
        },
        sys.stdout,
    )


if __name__ == "__main__":
    main()
