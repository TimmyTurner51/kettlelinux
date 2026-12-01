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


def main():
    if not SRC.exists():
        print(f"selftest: cannot find {SRC}", file=sys.stderr)
        return 2
    test_layout_store()
    test_placement()
    print()
    if FAILURES:
        print(f"selftest: FAILED {len(FAILURES)}: {FAILURES}")
        return 1
    print("selftest: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
