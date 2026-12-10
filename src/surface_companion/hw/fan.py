"""Fan control for Surface devices via the Surface Aggregator Module (SAM).

The embedded controller (EC) drives the fan. Linux can read fan speed from hwmon
(fan1_input) but has no sysfs write path, so we talk to the EC directly through the
SSAM debug character device (/dev/surface/aggregator), the same transport the
linux-surface-power daemon uses.

Wire protocol (docs/research/11-fan-charging.md, section 3.1), one request per command:

    byte 0  target category: 5 = FAN, 3 = TMP
    byte 1  target id: 1 (SAM)
    byte 2  instance id: fan number (1-3); always 1 for state/limits
    byte 3  flags: 0 = write (no response), 1 = read (response expected)
    byte 4  command id
    bytes 5-6  payload length, u16 little endian
    bytes 7..  payload, little endian

The ioctl that carries it (ssam_cdev_request) packs a struct with tc/tid/cid/iid,
flags, status and payload/response buffers. See CdevTransport in linux-surface-power
for the reference implementation this mirrors.

Surface Pro 9 (Pro 9 family) fan channels, from the device registry:
    111  FAN 0x0C  f32   noise upper limit, SPL 0-100   (0 = no limit)
    201  FAN 0x0E  u8    fan profile 1-4                (kernel sends on platform-profile change)
    301  FAN 0x0F  u8    fan state: 1 = normal, 2 = standby (fan off)

Pro 9 has NO fan-on / ramp / max / critical temperature threshold channels (those are
Laptop 13 arm64 only, channels 302-311). So "fan off until X C" is not directly
available here: standby (0x0F = 2) stops the fan entirely and the EC throttles the
CPU instead, which is the behaviour users want for a silent profile.

Fan speed is read back from hwmon (surface_fan exposes fan1_input as RPM).
"""
from __future__ import annotations

import ctypes
import glob
import logging
import os
import struct
from typing import Optional

log = logging.getLogger(__name__)

SSAM_CDEV = "/dev/surface/aggregator"

TC_FAN = 0x05
TC_TMP = 0x03

# Command ids for the Surface Pro 9 / Pro 9 family fan channels.
CID_FAN_RPM = 0x01        # read only: u16 rpm (surface_fan already exposes this as fan1_input)
CID_NOISE_LIMIT = 0x0C    # f32 SPL upper limit, 0-100, instance = fan number
CID_FAN_PROFILE = 0x0E    # u8 profile 1-4, instance = fan number
CID_FAN_STATE = 0x0F      # u8 state: 1 normal, 2 standby (fan off), instance 1

FAN_STATE_NORMAL = 1
FAN_STATE_STANDBY = 2

# Fan profile numbers match what the linux-surface kernel sends on a platform-profile change.
FAN_PROFILES = {1: "quiet", 2: "balanced", 3: "balanced-performance", 4: "performance"}
FAN_PROFILE_IDS = {v: k for k, v in FAN_PROFILES.items()}


class _Buf(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("data", ctypes.c_uint64), ("length", ctypes.c_uint16), ("pad", ctypes.c_uint8 * 6)]


class _Req(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("tc", ctypes.c_uint8), ("tid", ctypes.c_uint8), ("cid", ctypes.c_uint8),
                ("iid", ctypes.c_uint8), ("flags", ctypes.c_uint16), ("status", ctypes.c_int16),
                ("payload", _Buf), ("response", _Buf)]


# ioctl number for ssam_cdev_request, matching linux-surface-power's CdevTransport.
_IOC_REQUEST = (3 << 30) | (ctypes.sizeof(_Req) << 16) | (0xA5 << 8) | 1


def available() -> bool:
    """True when the SSAM debug device exists and is writable (needs the surface_aggregator_cdev module)."""
    return os.path.exists(SSAM_CDEV) and os.access(SSAM_CDEV, os.W_OK)


def present() -> bool:
    """True when the SSAM debug device node exists (may still need root to write)."""
    return os.path.exists(SSAM_CDEV)


def _call(tc: int, cid: int, iid: int, payload: bytes, want_response: bool = False,
          capacity: int = 64) -> Optional[bytes]:
    """One SAM request. Returns the response bytes (b"" for a write), or None on error."""
    if not os.path.exists(SSAM_CDEV):
        return None
    try:
        fd = os.open(SSAM_CDEV, os.O_RDWR)
    except OSError as e:
        log.debug("SAM open failed: %s", e)
        return None
    try:
        out = ctypes.create_string_buffer(capacity)
        data = ctypes.create_string_buffer(bytes(payload), max(1, len(payload)))
        r = _Req(tc=tc, tid=1, cid=cid, iid=iid, flags=1 if want_response else 0)
        r.payload.data = ctypes.addressof(data)
        r.payload.length = len(payload)
        if want_response:
            r.response.data = ctypes.addressof(out)
            r.response.length = capacity
        fcntl_ioctl(fd, _IOC_REQUEST, r)
        if r.status != 0:
            log.debug("SAM status %s for tc=%#x cid=%#x", r.status, tc, cid)
            return None
        return out.raw[: r.response.length] if want_response else b""
    except OSError as e:
        log.debug("SAM call failed tc=%#x cid=%#x: %s", tc, cid, e)
        return None
    finally:
        os.close(fd)


def fcntl_ioctl(fd: int, num: int, arg):
    import fcntl
    return fcntl.ioctl(fd, num, arg)


def read_rpm() -> Optional[int]:
    """Current fan speed from hwmon (surface_fan fan1_input). None if no fan sensor."""
    for d in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        try:
            with open(os.path.join(d, "name")) as f:
                if f.read().strip() != "surface_fan":
                    continue
            with open(os.path.join(d, "fan1_input")) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            continue
    # Fall back to any hwmon with a fan1_input.
    for d in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        try:
            with open(os.path.join(d, "fan1_input")) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            continue
    return None


def set_fan_state(state: int) -> bool:
    """1 = normal (fan follows the EC curve), 2 = standby (fan off, EC throttles instead)."""
    if state not in (FAN_STATE_NORMAL, FAN_STATE_STANDBY):
        return False
    return _call(TC_FAN, CID_FAN_STATE, 1, struct.pack("<B", state)) is not None


def set_fan_profile(profile: int) -> bool:
    """Fan profile 1-4 (quiet, balanced, balanced-performance, performance)."""
    if not 1 <= profile <= 4:
        return False
    return _call(TC_FAN, CID_FAN_PROFILE, 1, struct.pack("<B", profile)) is not None


def set_noise_limit(spl: float) -> bool:
    """Upper fan noise limit in SPL (0-100). 0 means no limit; lower is quieter."""
    spl = max(0.0, min(100.0, float(spl)))
    return _call(TC_FAN, CID_NOISE_LIMIT, 1, struct.pack("<f", spl)) is not None


def apply_fan_mode(mode: str) -> dict:
    """Apply a named fan mode. Returns {"success": bool, "applied": [...], "error": str|None}."""
    applied, err = [], None
    if not present():
        return {"success": False, "applied": [], "error": "SAM device not present"}
    if mode == "off":
        if set_fan_state(FAN_STATE_STANDBY):
            applied.append("fan standby (off)")
        else:
            err = "failed to set fan standby"
    elif mode == "normal":
        if set_fan_state(FAN_STATE_NORMAL):
            applied.append("fan normal")
        else:
            err = "failed to set fan normal"
    elif mode in FAN_PROFILE_IDS:
        pid = FAN_PROFILE_IDS[mode]
        if set_fan_profile(pid):
            applied.append(f"fan profile {pid} ({mode})")
        else:
            err = "failed to set fan profile"
    elif mode == "auto":
        # Leave the fan to the EC / kernel platform-profile handling.
        applied.append("fan auto (EC controlled)")
    else:
        err = f"unknown fan mode: {mode}"
    return {"success": err is None, "applied": applied, "error": err}


def get_fan_state() -> dict:
    """Best-effort current fan state for the UI: rpm from hwmon, mode unknown (EC does not report it)."""
    return {"supported": present(), "rpm": read_rpm(), "writable": available()}
