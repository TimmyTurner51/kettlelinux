#!/usr/bin/env python3
"""Offline checks for the on-screen pad's layout store and placement maths.

Why this exists: the saved layout is the only part of the pad that persists and that a user can
damage by hand, and the placement clamp is the only thing stopping a control from being dragged
half off the panel -- where it cannot be reached to drag back. Both are pure logic, so both are
checked here without a screen, a device, or a working /dev/uinput.

Qt and evdev are stubbed: QWidget has to be a real class because the pad subclasses it, and
everything else only needs to be permissive. The real module is imported unmodified, so the code
under test is exactly what ships.

Usage:
  onscreen-pad-selftest.py
"""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "device/nx729j/overlay/usr/lib/kettle/onscreen-pad"

# the internal panel, used for the real-world geometry checks
PADEL_W, PANEL_H = 2480, 1116

FAILURES = []


def check(label, cond, detail=""):
    if cond:
        print(f"  PASS  {label}")
    else:
        print(f"  FAIL  {label} {detail}")
        FAILURES.append(label)


class FakeWidget:
    """A stand-in base for QWidget: a real class, because a Mock cannot be a class base."""

    def __init__(self, *a, **k):
        pass

    def __getattr__(self, name):
        return lambda *a, **k: None


class AnyModule(types.ModuleType):
    """A module whose unknown attributes are permissive mocks."""

    def __getattr__(self, name):
        v = MagicMock(name=name)
        setattr(self, name, v)
        return v


def stub_qt():
    widgets = AnyModule("PySide6.QtWidgets")
    widgets.QWidget = FakeWidget
    widgets.QApplication = FakeWidget
    for name in ("PySide6", "PySide6.QtCore", "PySide6.QtGui", "evdev"):
        sys.modules[name] = AnyModule(name)
    sys.modules["PySide6.QtWidgets"] = widgets
    # the pad does `from evdev import ecodes as e`
    sys.modules["evdev"].ecodes = sys.modules["evdev"]


def load_module(home):
    """Import the real pad script with its config directory pointed at a scratch home."""
    os.environ["HOME"] = home
    os.environ.pop("XDG_CONFIG_HOME", None)
    sys.modules.pop("padmod", None)
    stub_qt()
    loader = importlib.machinery.SourceFileLoader("padmod", str(SRC))
    spec = importlib.util.spec_from_loader("padmod", loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


def write_config(home, payload):
    d = Path(home) / ".config" / "kettle"
    d.mkdir(parents=True, exist_ok=True)
    (d / "onscreen-pad.json").write_text(payload)


class FakeSurface:
    """The slice of PadSurface that place() depends on."""

    def __init__(self, mode="compact"):
        self.mode = mode
        self.rebuilds = 0

    def width(self):
        return PADEL_W

    def height(self):
        return PANEL_H

    def build(self):
        self.rebuilds += 1


def extents(f):
    """A control's pixel box, on the real panel, from its stored fractions."""
    mm = min(PADEL_W, PANEL_H)
    px, py = f["x"] * PADEL_W, f["y"] * PANEL_H
    hw, hh = f["w"] * mm / 2, f["h"] * mm / 2
    return px - hw, py - hh, px + hw, py + hh


def test_layout_store():
    print("== layout store ==")
    home = tempfile.mkdtemp()
    try:
        m = load_module(home)
        d = m.default_layout("compact")
        check("11 controls", len(d) == 11, str(sorted(d)))
        check("all values are sane fractions",
              all(0.0 <= v <= 1.0 for c in d.values() for v in c.values()))
        check("every control fully described",
              all(set(c) == {"x", "y", "w", "h"} for c in d.values()))
        check("only the guide button is on the mid-line",
              all(c["x"] != 0.5 for n, c in d.items() if n != "guide"))
        check("first run has no saved values", m.STORE == {})
        check("resolved equals default", m.resolved_layout("compact")["dpad"] == d["dpad"])

        # a partial file: what an older version, or a hand edit, would leave behind
        write_config(home, json.dumps({"compact": {"dpad": {"x": 0.25}}}))
        m = load_module(home)
        r = m.resolved_layout("compact")
        check("a saved property is used", abs(r["dpad"]["x"] - 0.25) < 1e-9, str(r["dpad"]))
        check("a missing property keeps the default", r["dpad"]["y"] == d["dpad"]["y"])
        check("an unknown control is ignored", "bogus" not in r)

        # a corrupt file must not stop the pad from starting
        write_config(home, "{not json")
        m = load_module(home)
        check("a corrupt file still imports", True)
        check("a corrupt file falls back to defaults",
              m.resolved_layout("compact")["dpad"] == d["dpad"])

        write_config(home, json.dumps([1, 2, 3]))
        m = load_module(home)
        check("a list payload is ignored", m.STORE == {})

        # round trip, written atomically
        m.STORE.setdefault("compact", {})["dpad"] = dict(x=0.111, y=0.222, w=0.333, h=0.444)
        m.save_layout(m.STORE)
        raw = Path(m.LAYOUT_PATH).read_text()
        check("the file is written", Path(m.LAYOUT_PATH).exists())
        check("no temp file is left behind", not Path(m.LAYOUT_PATH + ".tmp").exists())
        check("valid json with a trailing newline", raw.endswith("\n") and json.loads(raw))
        m2 = load_module(home)
        r2 = m2.resolved_layout("compact")["dpad"]
        check("saved values survive a reload",
              all(abs(r2[k] - v) < 1e-9
                  for k, v in dict(x=0.111, y=0.222, w=0.333, h=0.444).items()), str(r2))
        check("other controls are untouched", m2.resolved_layout("compact")["face"] == d["face"])
        check("the two layouts are independent",
              m2.resolved_layout("full")["dpad"] == m2.default_layout("full")["dpad"])
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_placement():
    print("== placement ==")
    home = tempfile.mkdtemp()
    try:
        m = load_module(home)
        # nudge() delegates to self.place(), so the stand-in needs the real one bound
        FakeSurface.place = m.PadSurface.place
        place = m.PadSurface.place

        s = FakeSurface()
        place(s, "dpad", x=-5.0, y=-5.0)
        box = extents(m.resolved_layout("compact")["dpad"])
        check("cannot be pushed off the left/top",
              box[0] >= -0.5 and box[1] >= -0.5, f"({box[0]:.1f},{box[1]:.1f})")

        place(s, "dpad", x=5.0, y=5.0)
        box = extents(m.resolved_layout("compact")["dpad"])
        check("cannot be pushed off the right/bottom",
              box[2] <= PADEL_W + 0.5 and box[3] <= PANEL_H + 0.5,
              f"({box[2]:.1f},{box[3]:.1f})")

        # the whole control must stay reachable, not just its centre
        for name in m.default_layout("compact"):
            ok = True
            for tx, ty in ((-9, -9), (9, 9), (0.5, 0.5)):
                place(s, name, tx, ty)
                x0, y0, x1, y1 = extents(m.resolved_layout("compact")[name])
                if not (x0 >= -0.6 and y0 >= -0.6 and x1 <= PADEL_W + 0.6 and y1 <= PANEL_H + 0.6):
                    ok = False
                    break
            check(f"{name} stays fully on-panel", ok)

        place(s, "face", dw=0.5)
        f = m.resolved_layout("compact")["face"]
        check("resizing stays circular", abs(f["w"] - f["h"]) < 1e-9, str(f))
        place(s, "face", dw=-5.0)
        f = m.resolved_layout("compact")["face"]
        check("resizing has a floor", f["w"] >= 0.05 - 1e-9, str(f["w"]))
        check("shrinking keeps it on-panel", all(v >= 0 for v in extents(f)))

        before = m.resolved_layout("compact")["start"]["x"]
        m.PadSurface.nudge(s, "start", dx=0.005)
        after = m.resolved_layout("compact")["start"]["x"]
        check("a nudge moves by exactly one step", abs((after - before) - 0.005) < 1e-6,
              f"{before} -> {after}")

        check("the change is recorded", "start" in m.STORE.get("compact", {}))
        check("the pad rebuilds after a change", s.rebuilds >= 1, str(s.rebuilds))

        s2 = FakeSurface(mode="full")
        place(s2, "dpad", x=0.2, y=0.2)
        check("the docked layout is recorded separately", "dpad" in m.STORE.get("full", {}))
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_prefs():
    print("== prefs ==")
    home = tempfile.mkdtemp()
    try:
        m = load_module(home)
        check("defaults when the file is absent",
              m.PREFS == {"enabled": "1", "rotation": "normal"}, str(m.PREFS))

        d = Path(home) / ".config" / "kettle"
        d.mkdir(parents=True, exist_ok=True)
        (d / "onscreen-pad.conf").write_text("enabled=0\nrotation=flipped\n")
        m = load_module(home)
        check("values are read", m.PREFS["enabled"] == "0" and m.PREFS["rotation"] == "flipped",
              str(m.PREFS))

        # garbage must not disable the pad or leave it in a state nobody chose
        (d / "onscreen-pad.conf").write_text("rotation=sideways\nenabled=maybe\n# comment\n")
        m = load_module(home)
        check("an unknown rotation falls back to normal", m.PREFS["rotation"] == "normal",
              m.PREFS["rotation"])
        check("an unknown enabled falls back to on", m.PREFS["enabled"] == "1",
              m.PREFS["enabled"])
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_rotation_math():
    print("== rotation ==")
    home = tempfile.mkdtemp()
    try:
        m = load_module(home)

        class Vec:
            """The little of QPointF that to_pad() and the layout need."""

            def __init__(self, x=0.0, y=0.0):
                if hasattr(x, "x"):
                    self._x, self._y = float(x.x()), float(x.y())
                else:
                    self._x, self._y = float(x), float(y)

            def x(self):
                return self._x

            def y(self):
                return self._y

        # to_pad() builds QPointF from the module globals, so substituting the stub is enough
        m.QPointF = Vec

        class Surf:
            rotated = False

            def width(self):
                return 2480

            def height(self):
                return 1116

        s = Surf()
        p = Vec(100.0, 200.0)

        # unrotated: identity
        s.rotated = False
        got = m.PadSurface.to_pad(s, p)
        check("no rotation leaves the point alone", got is p)

        # rotated: mirrored through the centre
        s.rotated = True
        got = m.PadSurface.to_pad(s, p)
        check("rotation mirrors x", abs(got.x() - 2380.0) < 1e-9, str((got.x(), got.y())))
        check("rotation mirrors y", abs(got.y() - 916.0) < 1e-9, str((got.x(), got.y())))

        # its own inverse, or a rotated touch would land somewhere other than it looks
        back = m.PadSurface.to_pad(s, got)
        check("rotation is its own inverse",
              abs(back.x() - 100.0) < 1e-9 and abs(back.y() - 200.0) < 1e-9,
              str((back.x(), back.y())))

        # the four corners map onto each other and stay on the panel
        ok = True
        for cx, cy in ((0.0, 0.0), (2480.0, 0.0), (0.0, 1116.0), (2480.0, 1116.0)):
            r = m.PadSurface.to_pad(s, Vec(cx, cy))
            if not (0.0 <= r.x() <= 2480.0 and 0.0 <= r.y() <= 1116.0):
                ok = False
        check("every corner stays on the panel when rotated", ok)
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_detection():
    print("== what may hide the pad ==")
    home = tempfile.mkdtemp()
    try:
        m = load_module(home)
        e = m.e
        e.EV_KEY = 1
        e.BTN_SOUTH = 304
        e.BTN_A = 304

        class FakeDev:
            def __init__(self, path, name, phys, keys=(304,)):
                self.path = path
                self.name = name
                self.phys = phys
                self._keys = list(keys)

            def capabilities(self, verbose=False, absinfo=False):
                return {1: self._keys}

            def close(self):
                pass

        devs = [
            # a cable-connected controller: the case that should hide the pad
            FakeDev("/dev/input/event1", "Xbox Wireless Controller",
                    "usb-0000:01:00.0-1/input0"),
            # a Bluetooth pad: phys is its address
            FakeDev("/dev/input/event2", "8BitDo Pro 2", "11:22:33:44:55:66"),
            # Steam's own virtual pad -- appears the moment a game uses Steam Input
            FakeDev("/dev/input/event3", "Steam Virtual Gamepad",
                    "Steam Virtual Gamepad (uinput)"),
            # our own device
            FakeDev("/dev/input/event4", "Microsoft X-Box 360 pad",
                    "Kettle On-Screen Pad (uinput)"),
            # a synthetic leftover with no phys at all
            FakeDev("/dev/input/event5", "Microsoft X-Box 360 pad 0", ""),
            # not a pad at all
            FakeDev("/dev/input/event6", "gpio-keys", "gpio-keys/input0", keys=[116]),
        ]
        by_path = {d.path: d for d in devs}
        m.evdev.list_devices = lambda: list(by_path)
        m.evdev.InputDevice = lambda path: by_path[path]

        found = m.real_gamepads("/dev/input/event4")
        names = sorted(d.name for d in found)
        check("a wired controller counts", "Xbox Wireless Controller" in names, str(names))
        check("a Bluetooth controller counts", "8BitDo Pro 2" in names, str(names))
        check("Steam's virtual pad does NOT count", "Steam Virtual Gamepad" not in names, str(names))
        check("our own device does NOT count",
              "Microsoft X-Box 360 pad" not in names, str(names))
        check("a synthetic leftover does NOT count",
              "Microsoft X-Box 360 pad 0" not in names, str(names))
        check("a keyboard does NOT count", "gpio-keys" not in names, str(names))
        check("exactly the two physical pads", len(found) == 2, str(names))
    finally:
        shutil.rmtree(home, ignore_errors=True)


def test_touch_release():
    """The reported bug: both sticks at once, rotated, released -> the left one dead and drawn off-centre.

    Cause: the knob only springs home while !held, and a control whose touch_id was still set was
    skipped when a new finger arrived. One missed release therefore pinned the knob out AND made
    the control refuse every later touch. These checks pin the behaviour that fixes it.
    """
    print("== touch release ==")
    home = tempfile.mkdtemp()
    try:
        m = load_module(home)

        def surface():
            s = object.__new__(m.PadSurface)
            s.active = {}
            s.pad = MagicMock()
            s.update = lambda: None
            s._anim = MagicMock()
            s._anim.isActive = lambda: False
            left = m.Control("lstick", "L", "button", 100.0, 100.0, 200.0, 200.0, circle=True)
            right = m.Control("rstick", "R", "button", 800.0, 100.0, 200.0, 200.0, circle=True)
            left.name, right.name = "start", "select"   # names BTN knows, so _press/_release are simple
            s.controls = [left, right]
            return s, left, right

        # ---- two fingers down, then one of them vanishes from the live point set
        s, left, right = surface()
        s._claim(left, 10, None)
        s._claim(right, 11, None)
        check("both controls are held", left.touch_id == 10 and right.touch_id == 11)
        left.kx, left.ky = 1.0, -0.5

        live = {11}   # id 10 is simply not in the event any more: a release that never arrived
        s._forget([tid for tid in list(s.active) if tid not in live])
        check("a point missing from the event releases its control", left.touch_id is None,
              str(left.touch_id))
        check("its knob is centred, not left deflected", left.kx == 0.0 and left.ky == 0.0,
              f"{left.kx},{left.ky}")
        check("it is no longer held", left.held is False)
        check("the other control is untouched", right.touch_id == 11)

        # ---- a control stuck from a previous interrupted gesture is taken over, not refused
        s, left, right = surface()
        left.touch_id = 99          # stale: nothing in this or any previous live set
        left.held = True
        left.kx = 0.8
        s._claim(left, 12, None)
        check("a stuck control accepts a new finger", left.touch_id == 12, str(left.touch_id))
        check("taking it over is recorded once", len(s.active) == 1, str(s.active))
        check("the stale mapping is dropped", 99 not in s.active)

        # ---- a release listing both points ends both
        s, left, right = surface()
        s._claim(left, 20, None)
        s._claim(right, 21, None)
        s._forget({20, 21})
        check("a two-point release ends both",
              left.touch_id is None and right.touch_id is None and not s.active)

        # ---- per-control animation state must not keep anything lit either
        s, left, right = surface()
        s._claim(left, 30, None)
        left.hot = {"left"}
        left.kx = 0.9
        s._forget([30])
        check("the release clears the per-button highlight", left.hot == set(), str(left.hot))
    finally:
        shutil.rmtree(home, ignore_errors=True)


def main():
    if not SRC.exists():
        print(f"selftest: cannot find {SRC}", file=sys.stderr)
        return 2
    test_layout_store()
    test_placement()
    test_prefs()
    test_touch_release()
    test_rotation_math()
    test_detection()
    print()
    if FAILURES:
        print(f"selftest: FAILED {len(FAILURES)}: {FAILURES}")
        return 1
    print("selftest: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
