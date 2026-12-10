"""Intel iGPU frequency control via i915 RPS sysfs.

The i915 driver exposes RPS (Render Power Savings) frequency clamps under
/sys/class/drm/card*/gt/gt0/. Verified working on Surface Pro 9 (Alder Lake
GT2, i5-1245U, card1):

    rps_min_freq_mhz  writable, range starts at 100
    rps_max_freq_mhz  writable, up to the GPU max (1200 on ADL-UP3 GT2)
    rc6_enable        read-only (RC6 deep sleep is always on)

Clamping rps_max_freq_mhz caps how fast the iGPU can go, which limits its
power draw on battery. Verified live: writing 550 then restoring 1200 works.
"""
from __future__ import annotations

import glob
import logging
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

GT_GLOBS = ["/sys/class/drm/card*/gt/gt0"]


def _find_gt() -> Optional[Path]:
    """Find the i915 GT sysfs directory. Returns None if not present."""
    for pattern in GT_GLOBS:
        matches = sorted(glob.glob(pattern))
        for m in matches:
            gt = Path(m)
            if (gt / "rps_max_freq_mhz").exists():
                return gt
    return None


def get_gpu_info() -> dict:
    """Read current GPU frequency state."""
    info = {"supported": False, "cur_mhz": None, "min_mhz": None,
            "max_mhz": None, "boost_mhz": None, "rc6": None,
            "throttle": {}}
    gt = _find_gt()
    if gt is None:
        return info
    info["supported"] = True

    def _read(name) -> Optional[int]:
        try:
            return int((gt / name).read_text().strip())
        except (OSError, ValueError):
            return None

    info["cur_mhz"] = _read("rps_cur_freq_mhz")
    info["min_mhz"] = _read("rps_min_freq_mhz")
    info["max_mhz"] = _read("rps_max_freq_mhz")
    info["boost_mhz"] = _read("rps_boost_freq_mhz")
    try:
        info["rc6"] = (gt / "rc6_enable").read_text().strip() == "1"
    except OSError:
        pass
    for key in ("prochot", "pl1", "ratl"):
        v = _read(f"throttle_reason_{key}")
        if v is not None:
            info["throttle"][key] = bool(v)
    return info


def set_gpu_freq_range(min_mhz: Optional[int], max_mhz: Optional[int]) -> dict:
    """Clamp the GPU frequency range. None values leave that bound alone."""
    gt = _find_gt()
    if gt is None:
        return {"success": False, "error": "No i915 GT sysfs found"}

    results = {"success": True, "actions": []}
    try:
        if max_mhz is not None:
            (gt / "rps_max_freq_mhz").write_text(str(max_mhz))
            results["actions"].append(f"GPU max: {max_mhz} MHz")
        if min_mhz is not None:
            (gt / "rps_min_freq_mhz").write_text(str(min_mhz))
            results["actions"].append(f"GPU min: {min_mhz} MHz")
    except OSError as e:
        log.error(f"Failed to set GPU freq range: {e}")
        results["success"] = False
        results["error"] = str(e)
    return results


def get_gpu_limits() -> dict:
    """Current min/max clamp, for UI display."""
    info = get_gpu_info()
    return {
        "supported": info["supported"],
        "min_mhz": info["min_mhz"],
        "max_mhz": info["max_mhz"],
        "cur_mhz": info["cur_mhz"],
        "gpu_max_mhz": info["boost_mhz"] or info["max_mhz"],
    }


def release_gpu_clamp() -> dict:
    """Restore the GPU max-frequency clamp to the hardware maximum (unclamp).

    rps_max_freq_mhz reflects the current clamp, so we restore it to the hardware
    boost ceiling (rps_boost_freq_mhz) which is the factory maximum.
    """
    gt = _find_gt()
    if gt is None:
        return {"success": False, "error": "No i915 GT sysfs found"}
    try:
        boost = int((gt / "rps_boost_freq_mhz").read_text().strip())
        (gt / "rps_max_freq_mhz").write_text(str(boost))
        return {"success": True, "actions": [f"GPU max: {boost} MHz (unclamped)"]}
    except (OSError, ValueError) as e:
        log.error(f"Failed to release GPU clamp: {e}")
        return {"success": False, "error": str(e)}
