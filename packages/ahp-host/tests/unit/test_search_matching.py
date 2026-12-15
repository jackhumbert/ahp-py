"""The pure half of the search channel: globs, ignore files and matching."""

from __future__ import annotations

from typing import Any

import pytest
from ahp_protocol.errors import AhpError

from ahp_host.core.search import (
    CompiledQuery,
    glob_regex,
    match_name,
    parse_gitignore,
    parse_query,
)

KINDS = ["fileNames", "fileText", "sessions", "chatMessages"]


def query(text: str, **extra: Any) -> CompiledQuery:
    return parse_query({"text": text, "targets": [{"kind": "sessions"}], **extra}, KINDS)


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("**/*.py", "a.py", True),
        ("**/*.py", "a/b/c.py", True),
        ("**/*.py", "a/b/c.pyc", False),
        ("*.py", "a/b.py", False),
        ("src/**", "src", True),
        ("src/**", "src/a/b", True),
        ("src/**", "srcs/a", False),
        ("**/dist/**", "dist", True),
        ("**/dist/**", "a/dist/x.js", True),
        ("a?c", "abc", True),
        ("a?c", "a/c", False),
        ("[ab].txt", "a.txt", True),
        ("[!ab].txt", "a.txt", False),
        ("*.{js,ts}", "x.ts", True),
        ("*.{js,ts}", "x.py", False),
        ("a.b", "axb", False),
        ("**", "anything/at/all", True),
    ],
)
def test_glob_regex(pattern: str, path: str, expected: bool) -> None:
    assert bool(glob_regex(pattern).match(path)) is expected


def _ignored(rules_text: str, path: str, *, directory: bool = False) -> bool:
    result = False
    for rule in parse_gitignore(rules_text):
        if rule.directory_only and not directory:
            continue
        if rule.regex.match(path):
            result = not rule.negated
    return result


@pytest.mark.parametrize(
    ("rules", "path", "directory", "expected"),
    [
        ("*.log", "a.log", False, True),
        ("*.log", "x/y/a.log", False, True),
        ("*.log", "a.logs", False, False),
        ("build/", "build", True, True),
        ("build/", "build", False, False),
        ("build/", "x/build", True, True),
        ("/build", "build", True, True),
        ("/build", "x/build", True, False),
        ("doc/frotz", "doc/frotz", False, True),
        ("doc/frotz", "x/doc/frotz", False, False),
        ("*.txt\n!keep.txt", "keep.txt", False, False),
        ("*.txt\n!keep.txt", "other.txt", False, True),
        ("# a comment\n\n", "# a comment", False, False),
        ("\\#hash", "#hash", False, True),
        ("\\!bang", "!bang", False, True),
        ("a/**/z", "a/z", False, True),
        ("a/**/z", "a/b/c/z", False, True),
        ("**/tmp", "x/y/tmp", True, True),
        ("tmp/**", "tmp/x", False, True),
        ("name  ", "name", False, True),
        ("f?o", "foo", False, True),
        ("[ab]c", "bc", False, True),
    ],
)
def test_gitignore(rules: str, path: str, directory: bool, expected: bool) -> None:
    assert _ignored(rules, path, directory=directory) is expected


def test_a_pattern_that_will_not_compile_is_skipped_not_fatal() -> None:
    assert parse_gitignore("[\n*.ok") != ()


def test_name_matching_prefers_the_file_name_and_highlights_the_match() -> None:
    q = query("alp", matchCase=False)
    hit = match_name(q, "src/alpha.py")
    assert hit is not None
    score, spans = hit
    assert spans == [(4, 7)]
    scattered = match_name(q, "a/l/p/readme")
    assert scattered is not None
    assert scattered[0] < score
    assert match_name(q, "src/beta.py") is None
    assert match_name(query(""), "x") is None


def test_name_matching_case_options() -> None:
    assert match_name(query("ALPHA"), "src/alpha.py") is not None
    assert match_name(query("ALPHA", matchCase=True), "src/alpha.py") is None


def test_name_regex_searches_the_path_and_ignores_whole_word() -> None:
    q = query(r"\.py$", isRegex=True, wholeWord=True)
    assert match_name(q, "a/b.py") is not None
    assert match_name(q, "a/b.pyc") is None


@pytest.mark.parametrize(
    "bad",
    [
        None,
        {"targets": []},
        {"text": "x", "targets": "no"},
        {"text": "x", "targets": [{"kind": "fileText", "roots": "file:///a"}]},
        {"text": "x", "targets": [{"kind": "fileText", "roots": ["file:///a"], "includes": [1]}]},
        {"text": "x", "isRegex": True, "targets": [{"kind": "sessions"}], "maxResults": "5"},
    ],
)
def test_malformed_queries_are_invalid_params(bad: Any) -> None:
    with pytest.raises(AhpError) as caught:
        parse_query(bad, KINDS)
    assert caught.value.code == -32602


def test_a_target_kind_the_host_does_not_serve_is_invalid_params() -> None:
    with pytest.raises(AhpError):
        parse_query(
            {"text": "x", "targets": [{"kind": "fileText", "roots": ["file:///a"]}]},
            ["sessions", "chatMessages"],
        )
