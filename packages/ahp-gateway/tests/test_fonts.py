"""Display fonts through the gateway: every node's `ahp-py/fonts`, as one list.

The proof is the bytes: each declared `uri` is read back through the gateway, as
a client that registers the font would.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from pathlib import Path
from typing import Any

import pytest
from ahp_client import AhpClient
from ahp_host import Host, LoopbackSingleUserPolicy
from ahp_host.core.resources import RootedFilesystemResourceProvider
from ahp_host.provider.echo import EchoProvider
from ahp_protocol import ROOT_URI
from ahp_protocol.ext.fonts import FONTS_META_KEY, declaration

from ahp_gateway.registry import NodeRecord
from tests.fleet import DEV, Fleet, everyone_is_a_dev
from tests.test_flat_places import _Roots

pytestmark = pytest.mark.anyio

RANGES = ["U+F1900-U+F19FF"]
#: Not UTF-8, as no font file is.
ALPHA, BETA = b"OTTO\x00\xff alpha", b"OTTO\x00\xff beta"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _node(root: Path, provider: str, fonts: dict[str, bytes], *, outside: bool = False) -> Host:
    """A node declaring `fonts` (family -> file bytes), rooted at `root`.

    With `outside`, its default directory is a sibling of the fonts' folder, so
    they are spelled `ahp-file://<node>/<absolute path>`.
    """
    (root / "fonts").mkdir(parents=True)
    (root / "work").mkdir()
    declared = []
    for family, data in fonts.items():
        file = root / "fonts" / f"{family}.otf"
        file.write_bytes(data)
        declared.append(
            declaration(
                family=family,
                uri=file.resolve().as_uri(),
                content_type="font/otf",
                size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                ranges=RANGES,
            )
        )
    return Host(
        EchoProvider(provider_id=provider),
        LoopbackSingleUserPolicy(),
        resources=RootedFilesystemResourceProvider(root),
        default_directory=(root / "work" if outside else root).resolve().as_uri(),
        fonts=declared,
    )


def _fleet(hosts: dict[str, Host], **options: Any) -> Fleet:
    records = [NodeRecord(node_id, f"mem://{node_id}", DEV) for node_id in ("node-a", "node-b")]
    return Fleet(hosts, records, everyone_is_a_dev, **options)


async def _connect(fleet: Fleet) -> tuple[AhpClient, dict[str, Any]]:
    raw = AhpClient(fleet.surface_transport())
    await raw.connect()
    return raw, dict(await raw.initialize(client_id="phone", initial_subscriptions=[ROOT_URI]))


def _root_fonts(result: dict[str, Any]) -> Any:
    (root,) = [each for each in result["snapshots"] if each["resource"] == ROOT_URI]
    return root["state"]["_meta"].get(FONTS_META_KEY)


async def _read(raw: AhpClient, uri: str) -> bytes:
    got = await raw.request("resourceRead", {"uri": uri})
    return base64.b64decode(got["data"]) if got["encoding"] == "base64" else got["data"].encode()


@pytest.mark.parametrize("outside", [False, True])
async def test_each_nodes_font_is_declared_and_downloads_from_it(
    tmp_path: Path, outside: bool
) -> None:
    fleet = _fleet(
        {
            "node-a": _node(tmp_path / "a", "alpha", {"Alpha": ALPHA}, outside=outside),
            "node-b": _node(tmp_path / "b", "beta", {"Beta": BETA}, outside=outside),
        }
    )
    try:
        raw, init = await _connect(fleet)
        fonts = init["_meta"][FONTS_META_KEY]
        # Inventory order: the client's precedence.
        assert [font["family"] for font in fonts] == ["Alpha", "Beta"]
        assert all(font["uri"].startswith("ahp-file://") for font in fonts)
        assert [await _read(raw, font["uri"]) for font in fonts] == [ALPHA, BETA]
        # Only the address changes.
        assert fonts[0]["ranges"] == RANGES
        assert fonts[0]["sha256"] == hashlib.sha256(ALPHA).hexdigest()
        assert _root_fonts(init) == fonts
        await raw.shutdown()
    finally:
        await fleet.aclose()


async def test_one_node_with_a_font_is_enough(tmp_path: Path) -> None:
    fleet = _fleet(
        {
            "node-a": _node(tmp_path / "a", "alpha", {}),
            "node-b": _node(tmp_path / "b", "beta", {"Beta": BETA}),
        }
    )
    try:
        raw, init = await _connect(fleet)
        assert [font["family"] for font in init["_meta"][FONTS_META_KEY]] == ["Beta"]
        await raw.shutdown()
    finally:
        await fleet.aclose()


async def test_no_fonts_leaves_the_key_out(tmp_path: Path) -> None:
    fleet = _fleet({"node-a": _node(tmp_path / "a", "alpha", {})})
    try:
        raw, init = await _connect(fleet)
        assert FONTS_META_KEY not in init.get("_meta", {})
        assert _root_fonts(init) is None
        await raw.shutdown()
    finally:
        await fleet.aclose()


async def test_the_same_font_on_two_nodes_is_listed_once(tmp_path: Path) -> None:
    fleet = _fleet(
        {
            "node-a": _node(tmp_path / "a", "alpha", {"Same": ALPHA}),
            "node-b": _node(tmp_path / "b", "beta", {"Same": ALPHA, "Beta": BETA}),
        }
    )
    try:
        raw, init = await _connect(fleet)
        fonts = init["_meta"][FONTS_META_KEY]
        assert [font["family"] for font in fonts] == ["Same", "Beta"]
        assert fonts[0]["uri"].startswith("ahp-file:///node-a/")
        await raw.shutdown()
    finally:
        await fleet.aclose()


@pytest.mark.parametrize(
    "change",
    [
        {"uri": 7},
        # JSON can carry a lone surrogate; a URI cannot be built from one.
        {"uri": "file:///\ud800.otf"},
        # Another node's file, under this node's font.
        {"uri": "ahp-file:///node-b/fonts/Beta.otf"},
        {"uri": "https://example.com/x.otf"},
    ],
)
async def test_a_declaration_that_is_not_a_file_of_the_node_is_dropped(
    tmp_path: Path, change: dict[str, Any]
) -> None:
    node = _node(tmp_path / "a", "alpha", {"Alpha": ALPHA})
    assert node.fonts is not None
    # Past the host's own check, as another implementation's might be.
    node.fonts.insert(0, {**node.fonts[0], "family": "Broken", **change})
    fleet = _fleet({"node-a": node, "node-b": _node(tmp_path / "b", "beta", {"Beta": BETA})})
    try:
        raw, init = await _connect(fleet)
        fonts = init["_meta"][FONTS_META_KEY]
        assert [font["family"] for font in fonts] == ["Alpha", "Beta"]
        assert _root_fonts(init) == fonts
        await raw.shutdown()
    finally:
        await fleet.aclose()


@pytest.mark.parametrize("flat_places", [False, True])
async def test_a_node_without_a_root_and_a_spaced_path(tmp_path: Path, flat_places: bool) -> None:
    node = _node(tmp_path / "a b", "alpha", {"Al pha": ALPHA})
    node.default_directory = None
    fleet = _fleet({"node-a": node}, flat_places=flat_places)
    try:
        raw, init = await _connect(fleet)
        (font,) = init["_meta"][FONTS_META_KEY]
        assert await _read(raw, font["uri"]) == ALPHA
        await raw.shutdown()
    finally:
        await fleet.aclose()


async def test_the_passthrough_nodes_font_keeps_its_own_address(tmp_path: Path) -> None:
    fleet = _fleet(
        {
            "node-a": _node(tmp_path / "a", "alpha", {"Alpha": ALPHA}),
            "node-b": _node(tmp_path / "b", "beta", {"Beta": BETA}),
        },
        passthrough_node="node-a",
    )
    try:
        raw, init = await _connect(fleet)
        fonts = init["_meta"][FONTS_META_KEY]
        assert fonts[0]["uri"].startswith("file:///")
        assert fonts[1]["uri"].startswith("ahp-file:///node-b/")
        assert [await _read(raw, font["uri"]) for font in fonts] == [ALPHA, BETA]
        await raw.shutdown()
    finally:
        await fleet.aclose()


async def test_flat_places_spell_the_font_as_they_spell_its_folder() -> None:
    node = Host(
        EchoProvider(provider_id="alpha"),
        LoopbackSingleUserPolicy(),
        resources=_Roots({"fonts": {"alpha.otf": "OTTO alpha"}}),
        fonts=[
            declaration(
                family="Alpha",
                uri="file:///fonts/alpha.otf",
                content_type="font/otf",
                size=10,
                ranges=RANGES,
            )
        ],
    )
    fleet = _fleet({"node-a": node}, flat_places=True)
    try:
        raw, init = await _connect(fleet)
        (font,) = init["_meta"][FONTS_META_KEY]
        assert font["uri"] == "ahp-file:///node-a:%20fonts/alpha.otf"
        assert await _read(raw, font["uri"]) == b"OTTO alpha"
        await raw.shutdown()
    finally:
        await fleet.aclose()


async def test_a_reconnect_brings_the_fonts_of_a_node_that_was_down(tmp_path: Path) -> None:
    late = _node(tmp_path / "b", "beta", {"Beta": BETA})
    fleet = _fleet({"node-a": _node(tmp_path / "a", "alpha", {})})
    try:
        raw, init = await _connect(fleet)
        assert FONTS_META_KEY not in init.get("_meta", {})

        fleet.hosts["node-b"] = fleet.connector.hosts["node-b"] = late
        # The redial finds it and bounces the surface, which then reconnects.
        async with asyncio.timeout(5):
            while fleet.gateway.down_nodes:
                await asyncio.sleep(0.01)
        await raw.shutdown()

        again = AhpClient(fleet.surface_transport())
        await again.connect()
        result = await again.request(
            "reconnect",
            {
                "channel": ROOT_URI,
                "clientId": "phone",
                "lastSeenServerSeq": init["serverSeq"],
                "subscriptions": [ROOT_URI],
            },
        )
        (font,) = _root_fonts(result)
        assert await _read(again, font["uri"]) == BETA
        await again.shutdown()
    finally:
        await fleet.aclose()
