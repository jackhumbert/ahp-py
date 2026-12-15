"""ahp-py extensions ahead of the AHP spec, carried in namespaced `_meta` keys and host-internal
tools so a stock peer ignores them; each has an upstream request, except `sharing`, which upstream
has nothing for (`research/ahp-session-sharing.md`). The exception to the exception is
`model_responses`: it is not ahp-py's at all but upstream's own repo-hosted extension
(`docs/specification/extensions.md`), ported here because host, client and gateway share it."""
