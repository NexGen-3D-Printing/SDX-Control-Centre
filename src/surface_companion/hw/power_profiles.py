"""Power profiles: named bundles of fan, CPU, GPU and power-limit settings.

Each profile bundles everything that shapes how hard the machine works and how
loud/cool it runs:

  - platform profile   (low-power / balanced / balanced-performance / performance)
  - fan mode           (off / normal / quiet / balanced / performance / auto)
  - turbo              (intel_pstate no_turbo on/off, or leave alone)
  - PL1 / PL2          (RAPL long/short power limits, watts; None = leave alone)
  - GPU max MHz        (i915 RPS clamp; None = leave alone)
  - CPU governor       (powersave / schedutil / performance; None = leave alone)
  - CPU cores          (which logical CPUs stay online; None/"all" = keep all)

Four built-in profiles map onto the platform-profile names the Performance page
already uses, so picking a platform profile there can apply the whole bundle:

  battery_saver        -> low-power              (fan off, turbo off, GPU clamped, low PL)
  recommended          -> balanced
  better_performance   -> balanced-performance
  best_performance     -> performance

Assignments pick which bundle applies on battery vs on AC, with an optional
auto-switch on power-source change. Everything is persisted and re-applied after
resume, because the firmware resets fan state and power limits on wake.

All hardware writes degrade gracefully: if a control is not present on this
device (no SAM fan device, no RAPL, no i915 RPS) the profile simply skips it.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Optional

from . import fan, gpu
from .. import sysfs

log = logging.getLogger(__name__)

STATE_DIR = Path(os.environ.get("SDX_STATE_DIR") or os.environ.get("SC_STATE_DIR")
                 or "/var/lib/sdx-control-centre")
PROFILES_FILE = STATE_DIR / "power_profiles.json"

# Platform profile id each power profile maps onto (the Performance page's choice ids).
PLATFORM_FOR = {
    "battery_saver": "low-power",
    "recommended": "balanced",
    "better_performance": "balanced-performance",
    "best_performance": "performance",
}
PLATFORM_TO_PROFILE = {v: k for k, v in PLATFORM_FOR.items()}

ORDER = ["battery_saver", "recommended", "better_performance", "best_performance"]

FAN_MODES = ["auto", "off", "normal", "quiet", "balanced", "performance"]
GOVERNORS = ["powersave", "schedutil", "performance"]


@dataclass
class PowerProfile:
    key: str
    label: str
    platform: str                      # platform_profile id
    fan_mode: str = "auto"
    turbo: Optional[bool] = None
    pl1_w: Optional[float] = None
    pl2_w: Optional[float] = None
    gpu_max_mhz: Optional[int] = None
    governor: Optional[str] = None
    cores: Optional[str] = None        # "all", "p", "e", or comma-separated cpu ids

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "PowerProfile":
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in d.items() if k in known})


def default_profiles() -> dict[str, PowerProfile]:
    """The four built-in profiles. Cores default to "all" so nothing is offlined
    until the user chooses otherwise; fan-off on battery gives the silent, throttle-first
    behaviour (the EC throttles instead of spinning the fan on this hardware)."""
    return {
        "battery_saver": PowerProfile(
            key="battery_saver", label="Battery Saver", platform="low-power",
            fan_mode="off", turbo=False, pl1_w=10.0, pl2_w=15.0,
            gpu_max_mhz=550, governor="powersave", cores="all"),
        "recommended": PowerProfile(
            key="recommended", label="Recommended", platform="balanced",
            fan_mode="auto", turbo=True, pl1_w=15.0, pl2_w=25.0,
            gpu_max_mhz=None, governor="schedutil", cores="all"),
        "better_performance": PowerProfile(
            key="better_performance", label="Better Performance", platform="balanced-performance",
            fan_mode="auto", turbo=True, pl1_w=20.0, pl2_w=30.0,
            gpu_max_mhz=None, governor="performance", cores="all"),
        "best_performance": PowerProfile(
            key="best_performance", label="Best Performance", platform="performance",
            fan_mode="performance", turbo=True, pl1_w=28.0, pl2_w=35.0,
            gpu_max_mhz=None, governor="performance", cores="all"),
    }


# ---------------------------------------------------------------- CPU topology

def cpu_topology() -> dict:
    """Logical CPU ids split into P-core threads and E-core threads (Intel 12th gen+).

    P-cores carry hyperthreading (two logical CPUs per core); E-cores have one.
    Returns {"online": [...], "p": [...], "e": [...], "cores": n}.
    """
    online, p, e = [], [], []
    seen_cores: set[int] = set()
    for cpu in range(0, 64):
        base = f"/sys/devices/system/cpu/cpu{cpu}"
        if not os.path.exists(base):
            continue
        try:
            with open(f"{base}/online") as f:
                if f.read().strip() != "1":
                    continue
        except OSError:
            online.append(cpu)          # no online file (uniprocessor): treat as online
            continue
        online.append(cpu)
        try:
            with open(f"{base}/topology/thread_siblings_list") as f:
                siblings = f.read().strip()
        except OSError:
            siblings = str(cpu)
        # A sibling list with a range or comma means SMT -> P-core thread.
        is_p = ("," in siblings) or ("-" in siblings)
        if is_p and cpu not in p:
            p.append(cpu)
        elif not is_p:
            e.append(cpu)
    return {"online": online, "p": p, "e": e, "cores": len(online)}


def _resolve_cores(spec: Optional[str]) -> Optional[list[int]]:
    """Turn a core spec into the list of logical CPUs to keep online, or None for "leave alone"."""
    if spec is None:
        return None
    spec = (spec or "all").strip().lower()
    topo = cpu_topology()
    if spec in ("", "all"):
        return topo["online"]
    if spec == "p":
        keep = set(topo["p"])
    elif spec == "e":
        keep = set(topo["e"])
    else:
        keep = set()
        for part in spec.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                a, b = part.split("-", 1)
                keep.update(range(int(a), int(b) + 1))
            else:
                keep.add(int(part))
    keep.add(0)                         # never offline the boot CPU
    return sorted(keep)


def set_online_cores(keep: list[int]) -> dict:
    """Offline every online CPU not in `keep`; online any in `keep` that is offline."""
    topo = cpu_topology()
    keep_set = set(keep) | {0}
    changed, failed = [], []
    for cpu in topo["online"]:
        if cpu not in keep_set:
            try:
                with open(f"/sys/devices/system/cpu/cpu{cpu}/online", "w") as f:
                    f.write("0")
                changed.append(-cpu)
            except OSError:
                failed.append(cpu)
    for cpu in sorted(keep_set):
        path = f"/sys/devices/system/cpu/cpu{cpu}/online"
        if os.path.exists(path):
            try:
                with open(path) as f:
                    if f.read().strip() != "1":
                        with open(path, "w") as f:
                            f.write("1")
                        changed.append(cpu)
            except OSError:
                failed.append(cpu)
    return {"changed": changed, "failed": failed, "online": sorted(keep_set)}


# ---------------------------------------------------------------- applying a profile

def _set_rapl(pl1_w: Optional[float], pl2_w: Optional[float], log_: list) -> None:
    base = "/sys/class/powercap/intel-rapl:0"
    if not os.path.isdir(base):
        return
    for name, watts, idx in (("constraint_0_power_limit_uw", pl1_w, 0),
                             ("constraint_1_power_limit_uw", pl2_w, 1)):
        if watts is None:
            continue
        path = f"{base}/{name}"
        try:
            with open(path, "w") as f:
                f.write(str(int(watts * 1_000_000)))
            log_.append(f"PL{idx}: {watts} W")
        except OSError as e:
            log.debug("RAPL write failed %s: %s", path, e)


def _set_turbo(turbo: Optional[bool], log_: list) -> None:
    if turbo is None:
        return
    path = "/sys/devices/system/cpu/intel_pstate/no_turbo"
    try:
        with open(path, "w") as f:
            f.write("0" if turbo else "1")
        log_.append(f"turbo {'on' if turbo else 'off'}")
    except OSError as e:
        log.debug("turbo write failed: %s", e)


def _set_governor(governor: Optional[str], log_: list) -> None:
    if governor is None:
        return
    topo = cpu_topology()
    for cpu in topo["online"]:
        try:
            with open(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_governor", "w") as f:
                f.write(governor)
        except OSError:
            break
    log_.append(f"governor {governor}")


def apply_profile(profile: PowerProfile, *, platform_fn=None) -> dict:
    """Apply one power profile bundle. Returns a report of what changed / was skipped."""
    report: dict = {"profile": profile.key, "label": profile.label, "applied": [], "skipped": []}
    log_ = report["applied"]

    # 1. Platform profile (drives PPD / EC fan curve on its own).
    if platform_fn is not None:
        try:
            platform_fn(profile.platform)
            log_.append(f"platform {profile.platform}")
        except Exception as e:  # noqa: BLE001
            report["skipped"].append(f"platform: {e}")

    # 2. Fan mode via SAM (best effort; absent on machines without the cdev node).
    if profile.fan_mode and profile.fan_mode != "auto":
        res = fan.apply_fan_mode(profile.fan_mode)
        if res["success"]:
            log_.extend(res["applied"])
        else:
            report["skipped"].append(f"fan: {res.get('error')}")

    # 3. Turbo.
    _set_turbo(profile.turbo, log_)

    # 4. Power limits.
    _set_rapl(profile.pl1_w, profile.pl2_w, log_)

    # 5. GPU clamp.
    if profile.gpu_max_mhz is not None:
        res = gpu.set_gpu_freq_range(None, profile.gpu_max_mhz)
        if res["success"]:
            log_.extend(res["actions"])
        else:
            report["skipped"].append(f"gpu: {res.get('error')}")
    else:
        # Unclamp if a previous profile clamped it.
        res = gpu.release_gpu_clamp()
        if res["success"]:
            log_.extend(res["actions"])

    # 6. Governor.
    _set_governor(profile.governor, log_)

    # 7. CPU cores (last, so the limits are in place before we shrink the pool).
    keep = _resolve_cores(profile.cores)
    if keep is not None:
        res = set_online_cores(keep)
        if res["failed"]:
            report["skipped"].append(f"cores: could not set {res['failed']}")
        log_.append(f"cores online: {len(res['online'])}")
    return report


# ---------------------------------------------------------------- manager + persistence

class PowerProfileManager:
    def __init__(self, path: Path | None = None):
        self.path = path or PROFILES_FILE
        self.profiles: dict[str, PowerProfile] = default_profiles()
        self.battery: str = "battery_saver"
        self.ac: str = "recommended"
        self.auto: bool = False
        self.load()

    def load(self) -> None:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return
        for key, d in (data.get("profiles") or {}).items():
            if key in self.profiles:
                self.profiles[key] = PowerProfile.from_dict({**self.profiles[key].to_dict(), **d})
        self.battery = data.get("battery", self.battery)
        self.ac = data.get("ac", self.ac)
        self.auto = bool(data.get("auto", False))

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({
                "profiles": {k: p.to_dict() for k, p in self.profiles.items()},
                "battery": self.battery, "ac": self.ac, "auto": self.auto,
            }, indent=2))
        except OSError as e:
            log.error("could not save power profiles: %s", e)

    def get(self, key: str) -> Optional[PowerProfile]:
        return self.profiles.get(key)

    def update(self, key: str, changes: dict) -> Optional[PowerProfile]:
        p = self.profiles.get(key)
        if p is None:
            return None
        for f in ("fan_mode", "turbo", "pl1_w", "pl2_w", "gpu_max_mhz", "governor", "cores", "label"):
            if f in changes:
                setattr(p, f, changes[f])
        self.save()
        return p

    def set_assignment(self, battery: Optional[str] = None, ac: Optional[str] = None,
                       auto: Optional[bool] = None) -> None:
        if battery is not None:
            self.battery = battery
        if ac is not None:
            self.ac = ac
        if auto is not None:
            self.auto = auto
        self.save()

    def on_battery(self) -> bool:
        from ..automation import on_ac
        ac = on_ac()
        return ac is False

    def active_key(self) -> str:
        return self.battery if self.on_battery() else self.ac

    def apply_active(self, platform_fn=None) -> dict:
        return apply_profile(self.profiles[self.active_key()], platform_fn=platform_fn)

    def state(self) -> dict:
        topo = cpu_topology()
        return {
            "profiles": {k: p.to_dict() for k, p in self.profiles.items()},
            "order": ORDER,
            "battery": self.battery,
            "ac": self.ac,
            "auto": self.auto,
            "on_battery": self.on_battery(),
            "active": self.active_key(),
            "topology": topo,
            "fan": fan.get_fan_state(),
            "gpu": gpu.get_gpu_limits(),
            "supported": {"fan": fan.present(), "gpu": gpu.get_gpu_limits()["supported"]},
        }


_manager: Optional[PowerProfileManager] = None


def get_manager() -> PowerProfileManager:
    global _manager
    if _manager is None:
        _manager = PowerProfileManager()
    return _manager
