"""The provider registry: how every swappable part of the pipeline is chosen from the environment.

Five kinds of part are pluggable, each picked by one setting:

==============  ================================  ==========================================
kind            setting (prefix ``AEGIS_KB_``)    built-in names
==============  ================================  ==========================================
embedder        ``EMBED_BACKEND``                 tei, openai, ollama, cohere, gemini, bedrock, local, fake
reranker        ``RERANK_BACKEND``                tei, cohere, jina, voyage, http, bedrock, local, fake, none
vector_store    ``VECTOR_BACKEND``                qdrant, pgvector, elasticsearch, opensearch, memory
object_store    ``OBJECT_BACKEND``                local, s3, memory
metadata_repo   ``METADATA_BACKEND``              pg, memory
==============  ================================  ==========================================

A name is resolved in this order:

1. a built-in (registered in :mod:`aegis_kb.providers.builtin`);
2. a provider added by an installed package through an entry point in the group
   ``aegis_kb.<kind>s`` (``aegis_kb.embedders``, ``aegis_kb.vector_stores`` ...);
3. a provider registered by a module named in ``AEGIS_KB_PLUGINS`` (it calls :func:`register` on import);
4. a dotted path ``package.module:Name``, which needs no registration at all.

A provider is a callable ``factory(settings, ctx)`` (or a class with a ``from_settings(settings, ctx)``
class method) that returns the part, or an awaitable of it. It reads only the settings it needs and reports a
missing one with :class:`~aegis_kb.errors.ProviderError`, which names the variable to set.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import inspect
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, get_args

from aegis_kb.errors import ProviderError

if TYPE_CHECKING:
    from aegis_kb.config import Settings

log = logging.getLogger(__name__)


def _prefix() -> str:
    """The environment prefix for messages (config.ENV_PREFIX; read here because config imports this module)."""
    return os.environ.get("KB_ENV_PREFIX", "AEGIS_KB_")


Kind = Literal["embedder", "reranker", "vector_store", "object_store", "metadata_repo"]
KINDS: tuple[Kind, ...] = get_args(Kind)

# The environment variable (without the prefix) that selects each kind.
SELECTOR: dict[Kind, str] = {
    "embedder": "EMBED_BACKEND",
    "reranker": "RERANK_BACKEND",
    "vector_store": "VECTOR_BACKEND",
    "object_store": "OBJECT_BACKEND",
    "metadata_repo": "METADATA_BACKEND",
}


def entry_point_group(kind: Kind) -> str:
    return f"aegis_kb.{kind}s"


@dataclass
class BuildContext:
    """What a provider gets besides the settings.

    ``closers`` collects the cleanup functions of everything built (``Services.aclose`` runs them in reverse).
    ``shared`` lets parts built earlier hand a resource to later ones, for example the PostgreSQL engine the
    metadata repository opened, which the pgvector store reuses instead of opening a second pool.
    """

    prepare: bool = True  # create collections, tables and buckets that are missing
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    shared: dict[str, Any] = field(default_factory=dict)

    def on_close(self, fn: Callable[[], Awaitable[None]]) -> None:
        self.closers.append(fn)


Factory = Callable[["Settings", BuildContext], Any]


@dataclass(frozen=True)
class Provider:
    kind: Kind
    name: str
    target: str | Factory  # "package.module:Name", or the callable itself
    summary: str
    settings: tuple[str, ...] = ()  # the variables (no prefix) that configure it, for `aegis-kb providers`
    requires: tuple[str, ...] = ()  # importable modules the provider needs (optional dependencies)
    extra: str | None = None  # the pip extra that installs `requires`
    dev_only: bool = False  # in-memory and fake parts: refused outside local/dev
    builtin: bool = True

    def missing_modules(self) -> list[str]:
        out: list[str] = []
        for mod in self.requires:
            try:
                found = importlib.util.find_spec(mod) is not None
            except (ImportError, ValueError):
                found = False
            if not found:
                out.append(mod)
        return out

    @property
    def installed(self) -> bool:
        return not self.missing_modules()

    def load(self) -> Factory:
        """The factory callable, importing its module now (not at registration)."""
        target = self.target
        if callable(target) and not isinstance(target, str):
            return target
        if not isinstance(target, str):
            raise ProviderError(
                f"{self.kind} provider {self.name!r}: the target is neither callable nor a name"
            )
        module_name, _, attr = target.partition(":")
        if not module_name or not attr:
            raise ProviderError(
                f"{self.kind} provider {self.name!r}: {target!r} is not 'package.module:Name'"
            )
        try:
            obj: Any = importlib.import_module(module_name)
            for part in attr.split("."):
                obj = getattr(obj, part)
        except (ImportError, AttributeError) as exc:
            raise ProviderError(
                f"{self.kind} provider {self.name!r}: cannot import {target!r} ({exc})"
            ) from exc
        if inspect.isclass(obj):
            from_settings = getattr(obj, "from_settings", None)
            if from_settings is None:
                raise ProviderError(
                    f"{self.kind} provider {self.name!r}: class {target!r} needs a from_settings(settings, ctx) "
                    "class method"
                )
            return from_settings  # type: ignore[no-any-return]
        if not callable(obj):
            raise ProviderError(f"{self.kind} provider {self.name!r}: {target!r} is not callable")
        return obj  # type: ignore[no-any-return]


_builtin: dict[tuple[Kind, str], Provider] = {}
_added: dict[tuple[Kind, str], Provider] = {}  # registered at run time by plugins
_entry_points_loaded = False
_entry_points: dict[tuple[Kind, str], Provider] = {}
_plugins_loaded: set[str] = set()


def _norm(name: str) -> str:
    return name.strip().lower() if ":" not in name else name.strip()


def register(
    kind: Kind,
    name: str,
    target: str | Factory,
    *,
    summary: str,
    settings: tuple[str, ...] = (),
    requires: tuple[str, ...] = (),
    extra: str | None = None,
    dev_only: bool = False,
    builtin: bool = False,
    replace: bool = False,
) -> Provider:
    """Add a provider. Built-ins register once at import; a plugin calls this with ``builtin=False``."""
    if kind not in KINDS:
        raise ProviderError(f"unknown provider kind {kind!r}; the kinds are {', '.join(KINDS)}")
    key = (kind, _norm(name))
    table = _builtin if builtin else _added
    if not replace and (key in _builtin or key in _added):
        raise ProviderError(f"{kind} provider {name!r} is already registered")
    provider = Provider(kind, key[1], target, summary, settings, requires, extra, dev_only, builtin=builtin)
    table[key] = provider
    return provider


def provider(
    kind: Kind, name: str, *, summary: str, settings: tuple[str, ...] = (), **kw: Any
) -> Callable[[Factory], Factory]:
    """Decorator form of :func:`register` for a plugin's factory function or class."""

    def deco(obj: Factory) -> Factory:
        register(kind, name, obj, summary=summary, settings=settings, **kw)
        return obj

    return deco


def _load_entry_points() -> None:
    global _entry_points_loaded
    if _entry_points_loaded:
        return
    _entry_points_loaded = True
    for kind in KINDS:
        try:
            eps = importlib.metadata.entry_points(group=entry_point_group(kind))
        except Exception:  # pragma: no cover - a broken metadata directory must not stop the service
            log.exception("could not read entry points for %s", kind)
            continue
        for ep in eps:
            key = (kind, ep.name.lower())
            _entry_points[key] = Provider(
                kind, key[1], ep.value, f"from package {ep.dist.name if ep.dist else '?'}", builtin=False
            )


def load_plugins(modules: list[str]) -> None:
    """Import each module once; importing it is what registers its providers."""
    for mod in modules:
        mod = mod.strip()
        if not mod or mod in _plugins_loaded:
            continue
        try:
            importlib.import_module(mod)
        except ImportError as exc:
            raise ProviderError(
                f"{_prefix()}PLUGINS names {mod!r}, which cannot be imported ({exc})"
            ) from exc
        _plugins_loaded.add(mod)


def names(kind: Kind) -> list[str]:
    _load_entry_points()
    found = {n for (k, n) in (*_builtin, *_added, *_entry_points) if k == kind}
    return sorted(found)


def providers(kind: Kind) -> list[Provider]:
    return [get(kind, n) for n in names(kind)]


def get(kind: Kind, name: str) -> Provider:
    """Resolve a name from the environment to a provider, or say what the valid names are."""
    if kind not in KINDS:
        raise ProviderError(f"unknown provider kind {kind!r}")
    raw = _norm(name)
    if ":" in raw:  # a dotted path: nothing to register
        return Provider(kind, raw, raw, "custom provider (dotted path)", builtin=False)
    _load_entry_points()
    key = (kind, raw)
    for table in (_added, _builtin, _entry_points):
        if key in table:
            return table[key]
    raise ProviderError(
        f"unknown {kind.replace('_', ' ')} {name!r}: choose one of {', '.join(names(kind))}, or a dotted path "
        f"'package.module:Name'. Set {_prefix()}{SELECTOR[kind]}.",
        extra={"kind": kind, "name": name, "available": names(kind)},
    )


async def build(kind: Kind, name: str, settings: Settings, ctx: BuildContext) -> Any:
    """Create the part the environment asks for."""
    prov = get(kind, name)
    if prov.dev_only and settings.env not in ("local", "dev"):
        raise ProviderError(
            f"the {prov.name} {kind.replace('_', ' ')} is for local/dev only; {_prefix()}{SELECTOR[kind]} must name "
            f"a real backend when {_prefix()}ENV is staging or prod"
        )
    missing = prov.missing_modules()
    if missing:
        hint = f" Install it with: pip install 'aegis-kb[{prov.extra}]'" if prov.extra else ""
        raise ProviderError(
            f"{kind.replace('_', ' ')} {prov.name!r} needs the Python package(s) {', '.join(missing)}.{hint}"
        )
    result = prov.load()(settings, ctx)
    if inspect.isawaitable(result):
        result = await result
    return result
