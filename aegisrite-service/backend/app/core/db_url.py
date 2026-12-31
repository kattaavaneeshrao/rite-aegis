"""How the backend reaches PostgreSQL: the URL, and the TLS settings for an external server.

The built-in `database` container needs neither TLS nor anything beyond the URL. A PostgreSQL
server run by someone else (docs/external-database.md) is reached with POSTGRES_SSLMODE:

- ``disable``      no TLS (the built-in container, and the default);
- ``require``      TLS, encrypted but the server's certificate is not checked;
- ``verify-full``  TLS, the certificate must chain to POSTGRES_SSLROOTCERT (or the system's
                   certificate authorities) and be issued for POSTGRES_HOST.

POSTGRES_SCHEMA puts Aegis's tables in their own schema rather than ``public``: every connection
sets ``search_path`` to that schema alone, and the migrations create it when it is missing. One
database can then hold several environments (``aegis_dev``, ``aegis_sit``) side by side.
"""

import re
import ssl
from typing import Any, Literal
from urllib.parse import quote

SslMode = Literal["disable", "require", "verify-full"]

# A plain PostgreSQL identifier: no quoting needed, and nothing that could alter the statement.
_SCHEMA_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def check_schema_name(name: str) -> str:
    """The schema name, or ValueError: lower-case letters, digits and _, at most 63, not pg_*."""
    if not _SCHEMA_NAME.match(name) or name.startswith("pg_"):
        raise ValueError(
            f"POSTGRES_SCHEMA {name!r} must be lower-case letters, digits and _ (at most 63, "
            "starting with a letter or _, not pg_)"
        )
    return name


def build_database_url(*, user: str, password: str, host: str, port: int, database: str) -> str:
    """The asyncpg URL. User and password are percent-encoded, so one holding @ : / or # works."""
    return (
        f"postgresql+asyncpg://{quote(user, safe='')}:{quote(password, safe='')}@"
        f"{host}:{port}/{quote(database, safe='')}"
    )


def build_ssl_context(mode: SslMode, rootcert: str | None = None) -> ssl.SSLContext | None:
    """The TLS context asyncpg connects with, or None for no TLS."""
    if mode == "disable":
        return None
    if mode == "require":
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    return ssl.create_default_context(cafile=rootcert or None)


def build_connect_args(
    mode: SslMode, rootcert: str | None = None, schema: str | None = None
) -> dict[str, Any]:
    """The `connect_args` for every SQLAlchemy engine on the Aegis database: the TLS context,
    and the schema as the session's search_path (both left out when not used)."""
    args: dict[str, Any] = {}
    context = build_ssl_context(mode, rootcert)
    if context is not None:
        args["ssl"] = context
    if schema:
        args["server_settings"] = {"search_path": check_schema_name(schema)}
    return args
