"""The node: one config for the machine, its agents loaded through entry points."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

import pytest
from ahp_protocol.ext.fonts import MAX_FONT_BYTES

from ahp_host.node.config import ConfigError, load
from ahp_host.node.runner import create_agents


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _args(config: Path, **overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "config": config,
        "root": None,
        "port": None,
        "bind": None,
        "token_file": None,
        "state_dir": None,
        "log_file": None,
        "verbose": None,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _write(tmp_path: Path, body: str) -> Path:
    (tmp_path / "work").mkdir(exist_ok=True)
    config = tmp_path / "node.toml"
    config.write_text(f"root = '{tmp_path / 'work'}'\nstate_dir = '{tmp_path / 'state'}'\n{body}")
    return config


def test_agents_are_read_in_order_with_their_own_options(tmp_path: Path) -> None:
    settings = load(
        _args(
            _write(
                tmp_path,
                """
[[agents]]
type = "claude"
[[agents]]
type = "acp"
provider_id = "opencode"
command = ["opencode", "acp"]
""",
            )
        )
    )
    assert [a.type for a in settings.agents] == ["claude", "acp"]
    assert settings.agents[1].options == {"provider_id": "opencode", "command": ["opencode", "acp"]}


def test_a_node_needs_an_agent(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no agents"):
        load(_args(_write(tmp_path, "")))


def test_two_agents_may_not_share_a_provider_id(tmp_path: Path) -> None:
    body = '[[agents]]\ntype = "echo"\n[[agents]]\ntype = "echo"\n'
    with pytest.raises(ConfigError, match="share the provider_id"):
        load(_args(_write(tmp_path, body)))


def test_unknown_settings_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="unknown setting"):
        load(_args(_write(tmp_path, 'agent_name = "x"\n[[agents]]\ntype = "echo"\n')))


@pytest.mark.anyio
async def test_agents_are_built_by_their_packages(tmp_path: Path) -> None:
    body = """
[[agents]]
type = "echo"
provider_id = "claude"
agent_name = "Claude"
[[agents]]
type = "echo"
provider_id = "goose"
"""
    providers = await create_agents(load(_args(_write(tmp_path, body))))
    assert [p.agent.provider for p in providers] == ["claude", "goose"]
    assert providers[0].agent.display_name == "Claude"
    assert (tmp_path / "state" / "agents" / "goose").is_dir()


@pytest.mark.anyio
async def test_an_agent_type_no_package_provides_is_named(tmp_path: Path) -> None:
    settings = load(_args(_write(tmp_path, '[[agents]]\ntype = "nonesuch"\n')))
    with pytest.raises(ConfigError, match="nonesuch"):
        await create_agents(settings)


def test_log_file_and_tunnel_are_read(tmp_path: Path) -> None:
    body = """log_file = '~/node.log'
tunnel = ["ssh", "-N", "-R", "127.0.0.1:4402:127.0.0.1:4321", "ahp-tunnel@gateway"]
[[agents]]
type = "echo"
"""
    settings = load(_args(_write(tmp_path, body)))
    assert settings.log_file == Path("~/node.log").expanduser()
    assert settings.tunnel[:2] == ("ssh", "-N")


def test_a_tunnel_must_be_a_list_of_strings(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="tunnel"):
        load(_args(_write(tmp_path, 'tunnel = "ssh -N"\n[[agents]]\ntype = "echo"\n')))


# ─── [[fonts]] ───────────────────────────────────────────────────────────────


def _font(path: Path, magic: bytes = b"\x00\x01\x00\x00", pad: int = 60) -> Path:
    """A file with a font-like magic so only the size checks care about bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(magic + b"\x00" * pad)
    return path


def _fonts_config(tmp_path: Path, body: str, root_name: str = "lib") -> Path:
    """A config with the root plus the font body; a node always needs an agent."""
    (tmp_path / "work").mkdir(exist_ok=True)
    config = tmp_path / "node.toml"
    config.write_text(
        f"state_dir = '{tmp_path / 'state'}'\n[roots]\n{root_name} = '{tmp_path / 'work'}'\n"
        f"[[agents]]\ntype = 'echo'\n{body}"
    )
    return config


def test_fonts_are_sized_hashed_and_read_in_order(tmp_path: Path) -> None:
    _font(tmp_path / "work" / "test.otf")
    _font(tmp_path / "work" / "test.ttf", pad=120)
    settings = load(
        _args(
            _fonts_config(
                tmp_path,
                """
[[fonts]]
family = "test"
uri = "file:///lib/test.otf"
ranges = ["U+F1900-U+F19BF", "U+231A"]
[[fonts]]
family = "plain"
uri = "file:///lib/test.ttf"
""",
            )
        )
    )
    assert [f.family for f in settings.fonts] == ["test", "plain"]
    first, second = settings.fonts
    assert first.content_type == "font/otf"
    assert first.size == 64
    assert first.sha256 == hashlib.sha256((tmp_path / "work" / "test.otf").read_bytes()).hexdigest()
    assert first.ranges == ((0xF1900, 0xF19BF), (0x231A, 0x231A))
    assert first.wire()["ranges"] == ["U+F1900-U+F19BF", "U+231A"]
    assert second.content_type == "font/ttf"
    assert second.ranges == ()
    second_wire = second.wire()
    assert second_wire["contentType"] == "font/ttf"
    assert second_wire["size"] == 124
    assert "ranges" not in second_wire


def test_a_font_wire_carries_size_hash_and_only_declared_ranges(tmp_path: Path) -> None:
    _font(tmp_path / "work" / "test.otf")
    settings = load(
        _args(
            _fonts_config(
                tmp_path,
                """
[[fonts]]
family = "test"
uri = "file:///lib/test.otf"
""",
            )
        )
    )
    assert settings.fonts[0].wire() == {
        "family": "test",
        "uri": "file:///lib/test.otf",
        "contentType": "font/otf",
        "size": 64,
        "sha256": settings.fonts[0].sha256,
    }


def test_a_font_must_be_a_file_under_a_served_root(tmp_path: Path) -> None:
    _font(tmp_path / "work" / "test.otf")
    with pytest.raises(ConfigError, match="not a file under a served root"):
        load(
            _args(
                _fonts_config(
                    tmp_path,
                    """
[[fonts]]
family = "test"
uri = "file:///lib/absent.otf"
""",
                )
            )
        )
    _font(tmp_path / "elsewhere" / "other.otf")
    with pytest.raises(ConfigError, match="not a file under a served root"):
        load(
            _args(
                _fonts_config(
                    tmp_path,
                    f"""
[[fonts]]
family = "test"
uri = '{(tmp_path / "elsewhere" / "other.otf").as_uri()}'
""",
                )
            )
        )


def test_a_font_suffix_decides_the_content_type_and_strangers_are_refused(tmp_path: Path) -> None:
    _font(tmp_path / "work" / "story.woff2")
    with pytest.raises(ConfigError, match="woff2"):
        load(
            _args(
                _fonts_config(
                    tmp_path,
                    """
[[fonts]]
family = "test"
uri = "file:///lib/story.woff2"
""",
                )
            )
        )
    _font(tmp_path / "work" / "text.txt")
    with pytest.raises(ConfigError, match=r"\.txt"):
        load(
            _args(
                _fonts_config(
                    tmp_path,
                    """
[[fonts]]
family = "test"
uri = "file:///lib/text.txt"
""",
                )
            )
        )


def test_a_font_over_the_size_cap_is_refused(tmp_path: Path) -> None:
    _font(tmp_path / "work" / "big.otf", pad=MAX_FONT_BYTES)
    with pytest.raises(ConfigError, match="over the"):
        load(
            _args(
                _fonts_config(
                    tmp_path,
                    """
[[fonts]]
family = "big"
uri = "file:///lib/big.otf"
""",
                )
            )
        )


def test_a_fonts_declared_hash_is_checked_against_the_file(tmp_path: Path) -> None:
    path = _font(tmp_path / "work" / "test.otf")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    wrong = f"""
[[fonts]]
family = "test"
uri = "file:///lib/test.otf"
sha256 = '{digest[::-1]}'
"""
    with pytest.raises(ConfigError, match="not what the config says"):
        load(_args(_fonts_config(tmp_path, wrong)))
    right = f"""
[[fonts]]
family = "test"
uri = "file:///lib/test.otf"
sha256 = '{digest}'
"""
    settings = load(_args(_fonts_config(tmp_path, right)))
    assert settings.fonts[0].sha256 == digest


def test_font_ranges_must_parse(tmp_path: Path) -> None:
    _font(tmp_path / "work" / "test.otf")
    with pytest.raises(ConfigError, match="ranges"):
        load(
            _args(
                _fonts_config(
                    tmp_path,
                    """
[[fonts]]
family = "test"
uri = "file:///lib/test.otf"
ranges = ["F1900"]
""",
                )
            )
        )


def test_a_fonts_table_unknown_key_is_refused(tmp_path: Path) -> None:
    _font(tmp_path / "work" / "test.otf")
    with pytest.raises(ConfigError, match="unknown setting"):
        load(
            _args(
                _fonts_config(
                    tmp_path,
                    """
[[fonts]]
family = "test"
uri = "file:///lib/test.otf"
weight = "bold"
""",
                )
            )
        )
