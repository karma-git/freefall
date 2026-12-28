"""capture/gate.py ChangeGate: the local capture loop's change check (CLI and
local sessions). A small change the thumbnail's mean averages away still
counts, a caret blink does not; an identical frame costs no thumbnail and
never moves the baseline; each frame says where it changed."""

import importlib.util
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from freefall.capture import gate as gate_mod
from freefall.capture.gate import ChangeGate

W, H = 1280, 800


def window(text="Jev", label="3 items", checked=False, caret_x=None, line=False):
    im = Image.new("RGB", (W, H), (246, 246, 246))
    d = ImageDraw.Draw(im)
    d.rectangle((0, 0, 240, H), fill=(238, 238, 242))
    d.rectangle((280, 80, 900, 112), fill=(255, 255, 255), outline=(180, 180, 180))
    d.text((290, 90), text, fill=(0, 0, 0))
    d.text((280, 130), label, fill=(80, 80, 80))
    d.rectangle((250, 214, 264, 228), outline=(60, 60, 60))
    if checked:
        d.line((252, 221, 257, 226, 263, 216), fill=(20, 120, 255), width=2)
    for i in range(10):
        d.text((292, 174 + 44 * i), f"Message {i + 1}: quarterly report", fill=(40, 40, 40))
    if caret_x is not None:  # a text caret in the search field, 2 x 17 px
        d.rectangle((caret_x, 88, caret_x + 1, 104), fill=(0, 0, 0))
    if line:  # a 2 px wide splitter, taller than any caret
        d.rectangle((1000, 300, 1001, 420), fill=(90, 90, 90))
    return im


def changed_after(before, after) -> tuple[bool, float]:
    g = ChangeGate()
    assert g.check(before, 0.0)[:2] == (True, True)  # the first frame is always kept
    keep, changed, score = g.check(after, 0.25)
    assert keep == changed  # no heartbeat this soon
    return changed, score


def test_small_changes_count_though_the_thumbnail_mean_misses_them():
    for after in (window("Jevx"), window(label="4 items"), window(checked=True)):
        changed, score = changed_after(window(), after)
        assert score < 1.5  # what the thumbnail alone would call unchanged
        assert changed


def test_the_same_frame_is_unchanged_and_kept_only_on_the_heartbeat():
    g = ChangeGate(heartbeat_s=2.0)
    g.check(window(), 0.0)
    assert g.check(window(), 0.5) == (False, False, 0.0)
    assert g.check(window(), 2.0)[:2] == (True, False)  # heartbeat


def test_an_identical_frame_computes_no_thumbnail(monkeypatch):
    g = ChangeGate()
    a = window()
    g.check(a, 0.0)
    calls = []
    real = Image.Image.resize
    monkeypatch.setattr(Image.Image, "resize", lambda self, *a, **k: calls.append(1) or real(self, *a, **k))
    assert g.check(a.copy(), 0.5) == (False, False, 0.0)
    assert calls == []


def test_a_heartbeat_of_the_same_frame_keeps_the_baseline_for_a_later_small_change():
    g = ChangeGate(heartbeat_s=1.0)
    g.check(window(), 0.0)
    g.check(window(), 1.0)  # kept by the heartbeat, same pixels
    assert g.check(window("Jevx"), 1.2)[1]


def test_a_reported_change_becomes_the_baseline():
    g = ChangeGate(heartbeat_s=10.0)
    g.check(window(), 0.0)
    assert g.check(window("Jevx"), 0.25)[1]
    assert not g.check(window("Jevx"), 0.5)[1]


def test_threshold_zero_still_keeps_every_frame():
    g = ChangeGate(threshold=0.0)
    g.check(window(), 0.0)
    assert g.check(window(), 0.5)[:2] == (True, True)


def test_a_higher_threshold_also_raises_the_local_check():
    small = (window(), window(checked=True))
    assert changed_after(*small)[0]
    g = ChangeGate(threshold=100.0)
    g.check(small[0], 0.0)
    assert not g.check(small[1], 0.5)[1]
    assert gate_mod.LOCAL_PER_THRESHOLD * 100.0 > 255  # no cell can move that much


def test_broad_changes_and_size_changes_still_count():
    g = ChangeGate()
    g.check(window(), 0.0)
    keep, changed, score = g.check(Image.new("RGB", (W, H), "black"), 0.25)
    assert keep and changed and score > 100
    assert g.check(Image.new("RGB", (W // 2, H // 2), "white"), 0.5)[1]
    assert g.rect == [0, 0, W // 2, H // 2]  # a new size: the whole frame


@pytest.mark.parametrize(
    "before, after",
    [((1280, 800), (640, 400)), ((100, 200), (200, 100))],  # a smaller frame; the same bytes, transposed
)
def test_a_uniform_resize_counts_and_the_next_small_edit_is_local(before, after):
    g = ChangeGate(heartbeat_s=60.0)
    g.check(Image.new("RGB", before, "white"), 0.0)
    resized = Image.new("RGB", after, "white")
    assert g.check(resized, 0.25)[:2] == (True, True)  # the thumbnails match, the size does not
    assert g.rect == [0, 0, *after]
    edited = resized.copy()
    ImageDraw.Draw(edited).rectangle((20, 20, 32, 32), fill=(0, 0, 0))
    assert g.check(edited, 0.5)[:2] == (True, True)
    assert g.rect == [20, 20, 13, 13]  # the edit itself, measured at the new size


def test_a_resized_window_counts_and_keeps_the_local_check():
    g = ChangeGate(heartbeat_s=60.0)
    g.check(window(), 0.0)
    half = window().resize((W // 2, H // 2), Image.Resampling.BILINEAR)
    keep, changed, score = g.check(half, 0.25)
    assert score < 1.5 and keep and changed  # the thumbnail alone sees no change
    assert g.rect == [0, 0, W // 2, H // 2]
    ticked = window(checked=True).resize((W // 2, H // 2), Image.Resampling.BILINEAR)
    assert g.check(ticked, 0.5)[1]
    x, y, w, h = g.rect
    assert (x, y) >= (124, 106) and x + w <= 133 and y + h <= 115  # the tick, at half size


def test_after_a_resize_the_same_frame_is_unchanged():
    g = ChangeGate(heartbeat_s=60.0)
    g.check(Image.new("RGB", (100, 200), "white"), 0.0)
    g.check(Image.new("RGB", (200, 100), "white"), 0.25)
    assert g.check(Image.new("RGB", (200, 100), "white"), 0.5) == (False, False, 0.0)
    assert g.rect == []


def test_a_caret_blink_is_no_change_but_typing_next_to_it_is():
    for before, after in ((window(), window(caret_x=308)), (window(caret_x=308), window())):
        g = ChangeGate()
        g.check(before, 0.0)
        keep, changed, _ = g.check(after, 0.25)
        assert not keep and not changed and g.rect == []  # the caret appearing, then going
    g = ChangeGate()
    g.check(window("Jev", caret_x=308), 0.0)
    assert g.check(window("Jevx", caret_x=314), 0.25)[1]
    x, y, w, h = g.rect
    assert w > gate_mod.CARET_W and x <= 308 and x + w >= 316 and 85 <= y <= 92  # the character and both carets


def test_the_changed_area_is_where_the_pixels_moved():
    g = ChangeGate()
    g.check(window(), 0.0)
    assert g.rect == [0, 0, W, H]  # the first frame
    g.check(window(checked=True), 0.25)
    assert g.rect == [252, 216, 12, 12]  # the tick inside the checkbox
    g.check(window(checked=True), 0.5)
    assert g.rect == []  # the same frame again
    g.check(window(checked=True), 5.0)
    assert g.rect == []  # kept by the heartbeat, still no change


class _Backend:
    name = "test"

    def __init__(self, img):
        self.img = img

    def grab(self, display, max_edge):
        return self.img


def test_local_frames_carry_their_area_and_the_settle_checks_read_it():
    from freefall.brain import settle
    from freefall.capture.capturer import Capturer
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock

    clock, ring, be = SessionClock(), FrameRing(8), _Backend(window())
    cap = Capturer(be, None, clock, ring, gate=ChangeGate(heartbeat_s=60.0))
    first = cap.capture_once()
    assert first.meta["changed_rect"] == [0, 0, W, H]
    changes = ring.changes

    be.img = window(caret_x=308)  # a caret blink: not kept, not counted as a change
    assert cap.capture_once() is None and ring.changes == changes

    be.img = window(line=True)  # a thin change: kept, and settle's caret filter sees its area
    thin = cap.capture_once()
    assert thin.changed and thin.meta["changed_rect"] == [1000, 300, 2, 121]
    be.img = window("Jevx", line=True)  # typing: a real change
    typed = cap.capture_once()
    assert typed.changed and typed.meta["changed_rect"][2] > settle.CARET_PX
    view = settle.View(since=first.t, now=clock.now(), frames=ring.latest(8))
    assert settle.real_changes(view) == [typed]


BENCH = Path(__file__).resolve().parents[1] / "scripts" / "bench_gate.py"


@pytest.mark.skipif(not BENCH.exists(), reason="needs scripts/bench_gate.py")
def test_the_gate_benchmark_scores_every_labeled_pair_right():
    spec = importlib.util.spec_from_file_location("bench_gate", BENCH)
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)
    pairs = bench.frames()
    v = bench.verdicts(pairs)
    assert v["scored"] == 8 and v["wrong"] == 0, v
    assert set(bench.check_ms(pairs)) == {"idle", "small change", "broad change"}
