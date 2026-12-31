"""A client certificate from a System Map secret, for mutual TLS (story M-06).

The certificate and its key are a PEM secret on the map, held in memory. Python's ssl module
loads a certificate only from a file, so it is written to a private temporary file for as long
as the context is built, and removed at once.
"""

import os
import ssl
import tempfile
from functools import lru_cache


class ClientCertificateError(ValueError):
    """The PEM isn't a certificate with its private key."""


@lru_cache(maxsize=16)
def client_context(pem: str) -> ssl.SSLContext:
    """An SSL context that verifies the server as usual and presents this certificate."""
    context = ssl.create_default_context()
    handle, path = tempfile.mkstemp(suffix=".pem")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(pem)
        try:
            context.load_cert_chain(path)
        except (ssl.SSLError, ValueError) as exc:
            raise ClientCertificateError(
                "The client certificate must be a PEM certificate followed by its private key"
            ) from exc
    finally:
        os.remove(path)
    return context
