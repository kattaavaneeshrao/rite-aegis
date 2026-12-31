"""Pluggable parts of the pipeline: which embedder, reranker, vector store, object store and metadata
repository run is chosen by name from the environment. See :mod:`aegis_kb.providers.registry`."""

from aegis_kb.providers import builtin as _builtin  # noqa: F401 - registers the built-in providers
from aegis_kb.providers.registry import (
    KINDS,
    SELECTOR,
    BuildContext,
    Kind,
    Provider,
    build,
    entry_point_group,
    get,
    load_plugins,
    names,
    provider,
    providers,
    register,
)

__all__ = [
    "KINDS",
    "SELECTOR",
    "BuildContext",
    "Kind",
    "Provider",
    "build",
    "entry_point_group",
    "get",
    "load_plugins",
    "names",
    "provider",
    "providers",
    "register",
]
