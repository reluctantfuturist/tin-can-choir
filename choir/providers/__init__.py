"""Provider adapters. Each runs one turn through a CLI the user already has.

``get_provider(name)`` returns an adapter; it never substitutes another one.
``openrouter``, ``vercel`` and ``gateway`` are remote and metered; they run
only for agents assigned to them and are never a fallback. ``local`` uses the
same transport for the user's own model server.
Some adapters also offer ``capacity()`` (allowance as the provider reports
it, or ``None``); call it deliberately, since it may contact the service.
"""

from __future__ import annotations

from .antigravity import AntigravityProvider
from .base import (Failure, Provider, ProviderStatus, TurnRequest, TurnResult,  # noqa: F401
                   build_prompt, bus_command, format_message, parse_messages)
from .claude import ClaudeProvider
from .codex import CodexProvider
from .gateway import FLAVORS as _GATEWAYS
from .gateway import GatewayProvider
from .muse import MuseProvider
from .offline import OfflineProvider

# Local lanes take no settings; remote gateways need the agent's crew.toml table.
_FACTORIES = {
    "offline": lambda cfg: OfflineProvider(),
    "claude": lambda cfg: ClaudeProvider(),
    "codex": lambda cfg: CodexProvider(),
    "muse": lambda cfg: MuseProvider(),
    "antigravity": lambda cfg: AntigravityProvider(),
    **{name: (lambda cfg, _n=name: GatewayProvider(_n, cfg)) for name in _GATEWAYS},
}

PROVIDER_NAMES = tuple(_FACTORIES)
LOCAL_PROVIDERS = ("offline", "claude", "codex", "muse", "antigravity")
METERED_PROVIDERS = tuple(n for n in _GATEWAYS if n != "local")


class UnknownProvider(ValueError):
    pass


def get_provider(name: str, config: dict | None = None) -> Provider:
    """The adapter for ``name``. ``config`` is the agent's crew.toml table
    (model, base_url, api_key_env...; never a key). Unknown names raise."""
    try:
        factory = _FACTORIES[name]
    except KeyError:
        raise UnknownProvider(
            f"unknown provider {name!r}; known: {', '.join(PROVIDER_NAMES)}") from None
    return factory(config or {})


def capacity(provider: Provider) -> dict | None:
    """Reported allowance if the adapter can read it without a model turn."""
    fn = getattr(provider, "capacity", None)
    return fn() if callable(fn) else None
