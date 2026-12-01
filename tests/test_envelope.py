"""Tests for clip envelope input checks.

A bad step must be rejected before the existing automation is cleared, and
non-finite numbers (nan, inf) must not reach Live, where min(max, nan) would
quietly turn into a maximum-value step.
"""
import types

import pytest
from click.testing import CliRunner

from ableton_cli import main
from test_volume import _load

MCP = _load().AbletonMCP


class FakeEnvelope:
    def __init__(self):
        self.steps = []

    def insert_step(self, start, duration, value):
        self.steps.append((start, duration, value))

    def value_at_time(self, t):
        for s, d, v in self.steps:
            if s <= t < s + d:
                return v
        return 0.0


class FakeClip:
    name = "auto"

    def __init__(self):
        self.cleared = False
        self.env = FakeEnvelope()

    def clear_envelope(self, target):
        self.cleared = True

    def automation_envelope(self, target):
        return self.env


def _surface():
    clip = FakeClip()
    target = types.SimpleNamespace(name="Dry/Wet", min=0.0, max=1.0,
                                   str_for_value=lambda v: "%.2f" % v)
    device = types.SimpleNamespace(name="Vocoder")
    track = types.SimpleNamespace(
        name="vocal", clip_slots=[types.SimpleNamespace(has_clip=True, clip=clip)])
    surface = types.SimpleNamespace(log_message=lambda msg: None)
    surface._track_at = lambda i: track
    surface._resolve_device = lambda t, d: (track, device)
    surface._find_parameter = lambda dev, p: target
    return surface, clip


def test_bad_step_leaves_existing_automation_alone():
    surface, clip = _surface()
    with pytest.raises(Exception):
        MCP._set_clip_envelope(surface, 0, 0, 0, "Dry/Wet", [[0, 4, 0.5], [4, 4, "bad"]])
    assert not clip.cleared and clip.env.steps == []


@pytest.mark.parametrize("step", [[0, 4, float("nan")], [0, float("inf"), 0.5], [0, 0, 0.5]])
def test_nonfinite_or_empty_step_is_rejected_remotely(step):
    surface, clip = _surface()
    with pytest.raises(Exception):
        MCP._set_clip_envelope(surface, 0, 0, 0, "Dry/Wet", [step])
    assert not clip.cleared


def test_good_steps_are_written_and_clamped():
    surface, clip = _surface()
    r = MCP._set_clip_envelope(surface, 0, 0, 0, "Dry/Wet", [[0, 4, 0.5], [4, 4, 2.0]])
    assert clip.cleared and clip.env.steps == [(0.0, 4.0, 0.5), (4.0, 4.0, 1.0)]
    assert [x["value"] for x in r["readback"]] == [0.5, 1.0]


@pytest.mark.parametrize("step", ["0:4:nan", "0:nan:0.5", "inf:4:0.5"])
def test_cli_rejects_nonfinite_step(step):
    r = CliRunner().invoke(main.cli, ["clip", "envelope", "0", "0", "0", "Dry/Wet", "--step", step])
    assert r.exit_code != 0 and "finite" in r.output
