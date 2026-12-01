# The Controllers tab: the on-screen gamepad, on or off, and which way up. Only where the image
# has onscreen-pad (device/nx729j/overlay/usr/lib/kettle/onscreen-pad).
#
# Every action goes through onscreen-pad-ctl, the same command a shell or a keybinding uses, so
# there is one implementation of the state and this tab cannot disagree with it. The pad reads its
# preference file while it runs, so turning it on, off or round takes effect within a tick and
# never restarts it: a restart is a flicker, and a window that can be lost mid-game.
import os
import subprocess

import decky

CTL = "/usr/lib/kettle/onscreen-pad-ctl"
PAD = "/usr/lib/kettle/onscreen-pad"
TIMEOUT = 20


def _session_env() -> dict:
    # Decky starts this backend as the user but without the session's environment (as system.py
    # notes): without these, systemctl --user in the helper cannot reach the user manager.
    run = f"/run/user/{os.getuid()}"
    return {**os.environ, "HOME": decky.DECKY_USER_HOME, "XDG_RUNTIME_DIR": run,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={run}/bus"}


def available() -> bool:
    return os.access(CTL, os.X_OK) and os.access(PAD, os.X_OK)


def _run(*args: str) -> str:
    r = subprocess.run([CTL, *args], env=_session_env(), capture_output=True, text=True, timeout=TIMEOUT)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"onscreen-pad-ctl {args[0]} failed")
    return r.stdout


def get() -> dict:
    """The pad's state, as onscreen-pad-ctl reports it (key=value lines)."""
    if not available():
        return {"available": False, "enabled": False, "rotation": "normal", "running": False,
                "session": "none"}
    try:
        out = _run("status")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
        decky.logger.warning("onscreen pad: %s", e)
        return {"available": True, "enabled": False, "rotation": "normal", "running": False,
                "session": "none"}
    kv = {}
    for line in out.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            kv[key.strip()] = value.strip()
    return {
        "available": True,
        "enabled": kv.get("enabled") == "1",
        "rotation": kv.get("rotation") if kv.get("rotation") in ("normal", "flipped") else "normal",
        "running": kv.get("running") == "1",
        "session": kv.get("session") or "none",
    }


def set_enabled(on: bool) -> dict:
    _run("on" if on else "off")
    decky.logger.info("onscreen pad: %s", "on" if on else "off")
    return get()


def set_rotation(rotation: str) -> dict:
    if rotation not in ("normal", "flipped"):
        raise ValueError(f"unknown rotation {rotation!r}")
    _run("rotate", rotation)
    decky.logger.info("onscreen pad: %s", rotation)
    return get()
