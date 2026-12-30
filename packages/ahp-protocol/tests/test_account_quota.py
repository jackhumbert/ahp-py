"""Validation of untrusted account quota snapshots."""

from __future__ import annotations

from typing import Any

import pytest

from ahp_protocol.ext.quota import parse_snapshot, vscode_snapshots


def _nested(depth: int) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for _ in range(depth):
        value = {"x": value}
    return value


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"pools": [{"poolId": "p", "meters": []}, {"poolId": "p", "meters": []}]},
        {"pools": [{"poolId": "p", "meters": [{"meterId": "m", "usedPercent": True}]}]},
        {"pools": [{"poolId": "p", "meters": [{"meterId": "m", "usedPercent": float("nan")}]}]},
        {"pools": [{"poolId": "p", "meters": [{"meterId": "m", "resetsAt": 3}]}]},
        {"pools": [], "_meta": {"x": object()}},
        {"pools": [], "_meta": {"x": float("inf")}},
        {"pools": [], "_meta": {1: "x"}},
        {"pools": [], "_meta": _nested(5000)},
    ],
)
def test_invalid_snapshots_are_refused(value: object) -> None:
    with pytest.raises(ValueError, match="quota"):
        parse_snapshot(value)


def test_empty_snapshot_and_extension_fields_are_preserved() -> None:
    value: dict[str, Any] = {"pools": [], "_meta": {"example/extra": {"values": [1]}}}
    parsed = parse_snapshot(value)
    value["_meta"]["example/extra"]["values"].append(2)
    assert parsed == {"pools": [], "_meta": {"example/extra": {"values": [1]}}}


def test_projection_preserves_colliding_windows_and_caps_percentages() -> None:
    snapshot = {
        "pools": [
            {
                "poolId": "p",
                "meters": [
                    {"meterId": "a", "window": "PT5H", "usedPercent": 120},
                    {"meterId": "b", "window": "PT5H", "usedPercent": 25},
                    {"meterId": "p:b", "usedPercent": -2},
                ],
            }
        ]
    }
    projection = vscode_snapshots(snapshot)
    assert projection["session"]["remainingPercentage"] == 0
    assert projection["p:b"]["remainingPercentage"] == 75
    assert projection["p:p:b"]["remainingPercentage"] == 100
