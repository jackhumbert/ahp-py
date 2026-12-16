"""ahp-py extensions ahead of the AHP spec, carried in namespaced `_meta` keys and host-internal
tools so a stock peer ignores them; each has an upstream request, except `sharing`, which upstream
has nothing for (`research/ahp-session-sharing.md`). The exception to the exception is
`model_responses`: it is not ahp-py's at all but upstream's own repo-hosted extension
(`docs/specification/extensions.md`), ported here because host, client and gateway share it."""

from typing import Final

__all__ = ["RESERVED_META_PREFIXES", "is_reserved_meta_key"]

#: `_meta` key prefixes this stack writes itself (`ahp-py/` by the host and extensions,
#: `ahp-gateway/` by the gateway). A client or an agent never gets to set them: every screen
#: that drops a party's `_meta` keys drops these. `x-*` and vscode keys are other parties'
#: namespaces, not ours, and are left alone.
RESERVED_META_PREFIXES: Final = ("ahp-py/", "ahp-gateway/")


def is_reserved_meta_key(key: object) -> bool:
    """True for a `_meta` key in one of the `RESERVED_META_PREFIXES` namespaces."""
    return isinstance(key, str) and key.startswith(RESERVED_META_PREFIXES)
