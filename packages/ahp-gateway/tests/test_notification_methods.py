"""A spec bump that adds a server-to-client notification must not be dropped silently.

The node client forwards only the methods it models. This enumerates every
server-to-client method in the vendored upstream TypeScript and requires each to
be forwarded or explicitly listed as deliberately not forwarded.
"""

import pathlib
import re

from ahp_client.client.events import NOTIFICATION_METHODS, WINDOWED_METHODS

MESSAGES = pathlib.Path(__file__).parents[2] / "ahp-protocol/vendor/upstream/ts/messages.ts"

#: Deliberately not forwarded: the windowed-subscription messages (fragments,
#: credit, windowed snapshot, TCP byte stream). The node client never offers
#: `flowControl`, so a node cannot send them and a surface has nothing to receive.
NOT_FORWARDED = WINDOWED_METHODS


def _server_notifications() -> set[str]:
    text = MESSAGES.read_text(encoding="utf-8")
    body = re.search(r"interface ServerNotificationMap \{(.*?)\n\}", text, re.DOTALL)
    assert body is not None, "ServerNotificationMap not found in messages.ts"
    return set(re.findall(r"^\s*'([^']+)'\s*:", body.group(1), re.MULTILINE))


def test_every_server_notification_is_forwarded_or_deliberately_not() -> None:
    methods = _server_notifications()
    assert len(methods) >= 15
    unaccounted = methods - NOTIFICATION_METHODS - NOT_FORWARDED
    assert not unaccounted, f"neither forwarded nor listed as not forwarded: {sorted(unaccounted)}"


def test_the_not_forwarded_set_names_only_real_methods() -> None:
    stale = (NOT_FORWARDED | NOTIFICATION_METHODS) - _server_notifications()
    assert not stale, f"not in the upstream notification map: {sorted(stale)}"
