"""Pure RF helpers."""

from custom_components.rf_ceiling_fan.rf import (
    CHUNGEAR_FREQUENCY,
    chungear_commands,
    clean_capture,
    frames_match,
    identify_preset,
    normalize,
    parse_timings,
    transmission,
)

from .conftest import custom_frame


def test_parse_and_normalize() -> None:
    assert parse_timings("412,-824, 412,") == [412, -824, 412]
    assert parse_timings("4x,1") == []
    assert normalize([-5, 412, -824, 412, -9]) == [412, -824, 412]


def test_frames_match() -> None:
    frame = custom_frame(0x1234)
    assert frames_match([v + 50 for v in frame], frame)
    assert not frames_match(frame[:-2], frame)  # length
    assert not frames_match(frame[:10], frame[:10])  # too short to trust
    flipped = [-frame[0], *frame[1:]]
    assert not frames_match(flipped, frame)  # mark vs space
    assert not frames_match([frame[0] * 3, *frame[1:]], frame)  # too far off


def test_clean_capture() -> None:
    frame = custom_frame(0x00FF)
    out = clean_capture([frame] * 5, [15000, 1, 15000])
    assert out == {"timings": frame, "gap": 15000}
    assert clean_capture([frame] * 5, [])["gap"] == 10000
    assert clean_capture([frame, frame], []) is None  # too few frames
    short = frame[:-2]
    assert clean_capture([frame, frame, short, short], []) is None  # no majority length

def test_transmission_repeats() -> None:
    template = {"timings": custom_frame(0x0001), "gap": 10000}
    frame, repeats = transmission(template, "low")
    assert frame[-1] == -10000
    assert 2 <= repeats <= 200


def test_identify_preset() -> None:
    low = chungear_commands(3)["low"]["timings"]
    assert identify_preset([low] * 3, 433.92) is None  # wrong frequency
    assert identify_preset([custom_frame(1)] * 3, CHUNGEAR_FREQUENCY) is None
    assert identify_preset([low] * 2, CHUNGEAR_FREQUENCY) is None  # too few
    assert identify_preset([low] * 3, CHUNGEAR_FREQUENCY)["dip"] == 3
