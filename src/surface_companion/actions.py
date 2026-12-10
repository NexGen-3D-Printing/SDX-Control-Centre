"""Everything the privileged daemon can be asked to do.

Pure Python with no D-Bus in it, so it can be tested against a fake sysfs tree.
Each action declares the polkit action that must be authorised before it runs.
"""
from __future__ import annotations

import json
import os
import re
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import automation, device, fixes, stress, sysfs, systemtest
from .fixes.base import Ctx
from .hw import battery, book, camera, clocks, display, pen, perf, power_profiles, sleep, thermal
from .pkg import community, distro as dist, nvidia, planner

POLKIT_READ = ""                                   # no authorisation needed
POLKIT_CONTROL = "org.sdxcontrolcentre.control"
POLKIT_DETACH = "org.sdxcontrolcentre.detach"
POLKIT_ADMIN = "org.sdxcontrolcentre.admin"

_LEGACY_STATE_DIR = Path("/var/lib/surface-companion")
_STATE_ENV = os.environ.get("SDX_STATE_DIR") or os.environ.get("SC_STATE_DIR")
STATE_DIR = Path(_STATE_ENV) if _STATE_ENV else Path("/var/lib/sdx-control-centre")
if not _STATE_ENV and not STATE_DIR.exists() and _LEGACY_STATE_DIR.exists():
    STATE_DIR = _LEGACY_STATE_DIR
Log = Callable[[str], None]


class Settings:
    """Values re-applied at start and after resume, because firmware tends to reset them."""
    def __init__(self, path: Path | None = None):
        self.path = path or STATE_DIR / "settings.json"
        try:
            self.data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.data = {}

    def set(self, key, value) -> None:
        self.data[key] = value
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, indent=1))
        except OSError:
            pass

    def clear(self, key) -> None:
        if key in self.data:
            del self.data[key]
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps(self.data, indent=1))
            except OSError:
                pass

    def overrides(self) -> dict:
        """Which settings the app is currently controlling (everything else is left to the system)."""
        o = {k: k in self.data for k in ("profile", "mem_sleep", "charge_limit", "dgpu_always_on")}
        o["lid_wake"] = "orig_lid_wake" in self.data
        o["auto_profile"] = "auto_profile" in self.data
        o["kbd_timeout"] = self.data.get("kbd_timeout")
        return o

    def tick_all(self) -> None:
        for name in ("auto", "power", "kbd"):
            c = getattr(self, name, None)
            if c:
                try:
                    c.tick()
                except Exception:  # noqa: BLE001 - a failing automation must never take the service down
                    pass

    def reapply(self) -> list[str]:
        errors = []
        if getattr(self, "auto", None):
            self.auto._last = None            # power source may have changed while asleep
            self.auto.tick()
        if getattr(self, "power", None):
            self.power._last = None
            self.power.tick()
        steps = [("profile", perf.set_profile), ("mem_sleep", sleep.set_mem_sleep),
                 ("charge_limit", battery.set_charge_limit), ("dgpu_always_on", book.set_dgpu_power)]
        for key, fn in steps:
            if key in self.data:
                try:
                    fn(self.data[key])
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{key}: {e}")
        return errors


class _TTL:
    def __init__(self, seconds: float):
        self.seconds, self.t, self.v = seconds, 0.0, None

    def get(self, fn):
        now = time.monotonic()
        if self.v is None or now - self.t > self.seconds:
            self.v, self.t = fn(), now
        return self.v


_dev_cache = _TTL(3600)
_distro_cache = _TTL(3600)
_thermal_cache = _TTL(8)
_slow_cache = _TTL(15)


def get_device() -> device.Device:
    return _dev_cache.get(device.detect)


def get_distro() -> dist.Distro:
    return _distro_cache.get(dist.detect)


def fast_state() -> dict:
    dev = get_device()
    return {
        "device": dev.to_dict(),
        "display": display.state(),
        "performance": perf.state(),
        "thermal": {**_thermal_cache.get(thermal.state)},
        "clocks": clocks.state(),
        "battery": battery.state(),
        "sleep": sleep.state(),
        "book": book.state() if dev.is_book or dev.has_dtx else {"dtx": False, "dgpu": None},
    }


def slow_state() -> dict:
    dev = get_device()
    return _slow_cache.get(lambda: {"pen": pen.state(), "camera": camera.state(dev.model)})


# ------------------------------------------------------------------ action implementations

def _ctx() -> Ctx:
    return Ctx(get_device(), get_distro())


def diagnostics(log: Log, out_dir: str | Path | None = None) -> str:
    """Collect a support bundle; same spirit as the project's scripts/diagnostics.sh."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    outdir = Path(out_dir) if out_dir else STATE_DIR
    outdir.mkdir(parents=True, exist_ok=True)
    work = outdir / f"diag-{stamp}"
    work.mkdir()
    cmds = {
        "uname.txt": ["uname", "-a"], "lsmod.txt": ["lsmod"], "lspci.txt": ["lspci", "-nnk"],
        "lsusb.txt": ["lsusb"], "dmesg-surface.txt": ["sh", "-c", "dmesg | grep -iE 'surface|ipts|ithc|ipu|iwlwifi|mwifiex|firmware'"],
        "failed-units.txt": ["systemctl", "--failed", "--no-pager"],
        "mokutil.txt": ["mokutil", "--sb-state"],
        "modules-ssam.txt": ["sh", "-c", "ls /sys/bus/surface_aggregator/devices"],
    }
    for name, argv in cmds.items():
        r = sysfs.run(argv, timeout=30)
        (work / name).write_text(r.stdout + r.stderr)
    dmi = {k: sysfs.read(f"/sys/class/dmi/id/{k}", "") for k in
           ("sys_vendor", "product_name", "product_family", "product_sku", "bios_version", "bios_date")}
    (work / "dmi.json").write_text(json.dumps(dmi, indent=1))
    (work / "state.json").write_text(json.dumps(fast_state(), indent=1))
    (work / "os-release").write_text(sysfs.read("/etc/os-release", "") or "")
    (work / "cmdline").write_text(sysfs.read("/proc/cmdline", "") or "")
    archive = outdir / f"sdx-control-centre-diagnostics-{stamp}.tar.gz"
    with tarfile.open(archive, "w:gz") as t:
        t.add(work, arcname=work.name)
    for f in work.iterdir():
        f.unlink()
    work.rmdir()
    os.chmod(archive, 0o644)
    log(f"Wrote {archive}")
    return str(archive)


# ------------------------------------------------------------------ linux-surface-power (experimental)

SP_REPO = "https://github.com/larsschellhas/linux-surface-power.git"
SP_SRC = "/opt/surface-power-src"
SP_VENV = "/opt/surface-power"
SP_DRYRUN_UNIT = "surface-powerd-dryrun.service"
SP_CONTROL_UNIT = "surface-powerd.service"
SP_HOOK = "/usr/lib/systemd/system-sleep/surface-power"
SP_MODLOAD = "/etc/modules-load.d/surface-power-cdev.conf"
SP_DEBUG_FLAG = STATE_DIR / "surface-power-debug"


def _sp_run(argv, timeout=120):
    try:
        r = sysfs.run(argv, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except Exception as e:  # noqa: BLE001
        return 1, str(e)


def surface_power_status() -> dict:
    rc_dry, _ = _sp_run(["systemctl", "is-active", SP_DRYRUN_UNIT])
    rc_ctl, _ = _sp_run(["systemctl", "is-active", SP_CONTROL_UNIT])
    installed = os.path.isdir(SP_VENV)
    mode = "control" if rc_ctl == 0 else ("dry-run" if rc_dry == 0 else None)
    version = ""
    rc, out = _sp_run(["git", "-C", SP_SRC, "describe", "--always", "--dirty"])
    if rc == 0:
        version = out.strip()
    if not version and installed:
        rc, out = _sp_run([f"{SP_VENV}/bin/pip", "show", "linux-surface-power"])
        for line in out.splitlines():
            if line.startswith("Version:"):
                version = line.split(":", 1)[1].strip()
    return {"installed": installed, "mode": mode, "running": mode is not None,
            "version": version, "debug": SP_DEBUG_FLAG.exists(), "src": SP_SRC}


def _sp_install_steps(mode: str, debug: bool) -> list:
    unit = SP_DRYRUN_UNIT if mode == "dryrun" else SP_CONTROL_UNIT
    steps = [
        planner.Step("Fetch linux-surface-power", "cmd", argv=["sh", "-c",
            f"if [ -d {SP_SRC}/.git ]; then git -C {SP_SRC} pull --ff-only; "
            f"else git clone --depth 1 {SP_REPO} {SP_SRC}; fi"]),
        planner.Step("Create venv", "cmd", argv=["sh", "-c",
            f"rm -rf {SP_VENV} && python3 -m venv --system-site-packages {SP_VENV}"]),
        planner.Step("Install package", "cmd", argv=["sh", "-c",
            f"{SP_VENV}/bin/pip install --quiet --no-build-isolation --no-deps --no-cache-dir {SP_SRC}"]),
        planner.Step(f"Install {unit}", "cmd", argv=["sh", "-c",
            f"sed 's|/usr/bin/surface-powerd|{SP_VENV}/bin/surface-powerd|' "
            f"{SP_SRC}/packaging/systemd/{unit} > /etc/systemd/system/{unit}"]),
        planner.Step("Install sleep hook", "cmd", argv=["sh", "-c",
            f"install -m 0755 {SP_SRC}/packaging/system-sleep/surface-power {SP_HOOK}"]),
        planner.Step("Load SSAM cdev module", "cmd", argv=["sh", "-c",
            f"echo surface_aggregator_cdev > {SP_MODLOAD} && modprobe surface_aggregator_cdev || true"]),
    ]
    if debug:
        steps.append(planner.Step("Enable debug logging", "cmd", argv=["sh", "-c",
            f"mkdir -p {STATE_DIR} && touch {SP_DEBUG_FLAG}"]))
    steps += [
        planner.Step("Reload systemd", "cmd", argv=["systemctl", "daemon-reload"]),
        planner.Step(f"Enable + start {unit}", "cmd", argv=["sh", "-c", f"systemctl enable --now {unit}"]),
    ]
    return steps


@dataclass
class Action:
    polkit: str
    fn: Callable
    job: bool = False       # long-running: runs in the background, streams output


def build(settings: Settings) -> dict[str, Action]:
    def apply_power_bundle(platform_id: str, set_platform: bool = True) -> dict:
        """Apply the power-profile bundle that maps to a platform profile id.

        Called when a platform profile is chosen (Performance page, auto-switch) so the
        fan / turbo / power-limit / GPU / core settings travel with the platform profile.
        """
        key = power_profiles.PLATFORM_TO_PROFILE.get(platform_id)
        if not key:
            return {}
        prof = power_profiles.get_manager().get(key)
        if prof is None:
            return {}
        return power_profiles.apply_profile(prof, platform_fn=perf.set_profile if set_platform else None)

    auto = settings.auto = automation.AutoProfile(settings)
    # When automatic profile switching flips the platform profile, also apply the
    # matching power-profile bundle (fan / turbo / limits / GPU / cores).
    auto.on_switch = lambda pid: apply_power_bundle(pid, set_platform=False)
    kbd = settings.kbd = automation.KbdTimeout(settings)
    power_mgr = power_profiles.get_manager()
    settings.power = automation.PowerAuto(power_mgr)

    def persist(key, fn, on_system=None):
        """Apply a setting and remember it. The value "system" instead hands control back: the app stops
        overriding it (and stops re-applying it after resume), optionally resetting it first."""
        def run(a):
            if a.get(key) == "system":
                if on_system:
                    try:
                        on_system()
                    except Exception:  # noqa: BLE001 - e.g. no charge limit on this battery; still release control
                        pass
                settings.clear(key)
                return
            fn(a)
            settings.set(key, a[key] if key in a else None)
        return run

    _persist_profile = persist("profile", lambda a: perf.set_profile(a["profile"]))

    def set_profile(a):
        _persist_profile(a)          # a fixed choice, or "system", both end automatic switching
        auto.disable()
        if a.get("profile") not in (None, "system"):
            # Wire the Performance page's platform-profile choice to the power-profile bundle
            # so fan / turbo / power-limit / GPU / core settings travel with it.
            apply_power_bundle(a["profile"], set_platform=False)

    def set_power_assignment(a):
        """Set which power profile applies on battery / on AC, and whether to auto-switch."""
        battery, ac, auto_on = a.get("battery"), a.get("ac"), a.get("auto")
        for v in (battery, ac):
            if v is not None and v not in power_mgr.profiles:
                raise ValueError(f"Unknown power profile: {v}")
        power_mgr.set_assignment(battery, ac, auto_on)
        if power_mgr.auto:
            # Apply the active bundle right away so the change is visible immediately.
            power_mgr.apply_active(platform_fn=perf.set_profile)
        return power_mgr.state()

    def set_kbd_timeout(a):
        v = a["seconds"]
        kbd.configure(None if v == "system" else int(v))

    def set_lid_wake(a):
        if "orig_lid_wake" not in settings.data:             # remember what the system had, to give it back later
            cur = sleep.state()["lid_wake"]
            if cur is not None:
                settings.set("orig_lid_wake", cur)
        sleep.set_lid_wake(bool(a["enabled"]))

    def sleep_system(a):
        """Hand all of sleep back to the system: sleep mode, lid action and lid wake."""
        settings.clear("mem_sleep")
        sleep.set_lid_action("default")
        orig = settings.data.get("orig_lid_wake")
        if orig is not None:
            try:
                sleep.set_lid_wake(bool(orig))
            except Exception:  # noqa: BLE001
                pass
        settings.clear("orig_lid_wake")

    def set_dgpu(a):
        on = bool(a["dgpu_always_on"])
        book.set_dgpu_power(on)
        if on:
            settings.set("dgpu_always_on", True)
        else:
            settings.clear("dgpu_always_on")      # auto = the system decides

    def apply_fix(a, log):
        f = fixes.get(a["id"])
        if f.scope != "system" or not f.apply:
            raise RuntimeError("This fix is not applied by the background service")
        f.apply(_ctx(), log)
        return f"{f.title}: done" + (" (restart to finish)" if f.reboot else "")

    def revert_fix(a, log):
        f = fixes.get(a["id"])
        if not f.revert:
            raise RuntimeError("This fix cannot be undone from here")
        f.revert(_ctx(), log)
        return f"{f.title}: undone"

    def do_install(a, log):
        plan = planner.plan_install(a["ids"], get_device(), get_distro())
        if plan.level == "unsupported" and not a.get("accept_unsupported"):
            raise ValueError("This system is not officially supported. The warning must be accepted first.")
        ok = planner.run_plan(plan, log, dry_run=bool(a.get("dry_run")))
        if not ok:
            raise RuntimeError("Installation did not complete")
        return "Restart to finish." if plan.reboot and not a.get("dry_run") else "Complete."

    def do_updates(a, log):
        for n in a["pkgs"]:
            if not re.fullmatch(r"[a-z0-9][a-z0-9+._-]*", str(n)):
                raise ValueError(f"Invalid package name: {n!r}")
        plan = planner.plan_update(get_distro(), a["pkgs"])
        if not planner.run_plan(plan, log, dry_run=bool(a.get("dry_run"))):
            raise RuntimeError("Update did not complete")
        return "Restart to finish." if plan.reboot else "Complete."

    def _run(argv, log, cwd=None, check=True):
        log("$ " + " ".join(argv))
        rc = planner._stream(argv, log, cwd=cwd)
        if rc and check:
            raise RuntimeError(f"{argv[0]} failed ({rc})")
        return rc

    def _community(a):
        drv = community.by_id(a["id"])
        if drv not in community.for_device(get_device()):
            raise ValueError("That driver is not for this device")
        return drv

    def install_community(a, log):
        drv = _community(a)
        if not a.get("accept_risk"):
            raise ValueError("The risk warning must be accepted first.")
        if drv.mode != "dkms":
            raise ValueError("This driver's installer runs as your user, not from the background service.")
        src = community.fetch(drv, STATE_DIR / "community", log)
        community.dkms_install(drv, get_device(), src, get_distro().family, log, _run)
        return "Installed. Restart, then test the cameras."

    def remove_community(a, log):
        drv = _community(a)
        if drv.mode != "dkms":
            raise ValueError("Undo this driver from its own installer (it runs as your user).")
        community.dkms_remove(drv, log, _run)
        return "Removed. Restart to finish."

    def get_community(a):
        out = []
        for drv in community.for_device(get_device()):
            out.append({"id": drv.id, "title": drv.title, "summary": drv.summary, "risks": drv.risks,
                        "url": drv.url, "commit": drv.commit, "mode": drv.mode, "license": drv.license,
                        "language": drv.language, "not_included": drv.not_included, "repo": drv.repo,
                        "installed": community.installed(drv)})
        return out

    def install_nvidia(a, log):
        pl = nvidia.plan(get_device(), get_distro())
        if pl["blockers"]:
            raise RuntimeError(" ".join(pl["blockers"]))
        if pl["interactive"]:
            raise RuntimeError("Secure Boot is on, so this has to run in a terminal where you can answer the key prompts.")
        steps = [planner.Step(s["title"], s["kind"], argv=s["argv"]) for s in pl["steps"]]
        if not planner.run_plan(planner.Plan(steps=steps), log):
            raise RuntimeError("Installing the NVIDIA driver did not complete")
        return "Installed. Restart to start using the NVIDIA driver."

    def run_stress(a, log):
        res = stress.run(int(a.get("seconds", 30)), log)
        return json.dumps(res)

    def check_updates(a, log):
        log("Checking for updates...")
        return json.dumps(planner.check_updates(get_distro()))

    def setup_repo(a, log):
        d = get_distro()
        if planner.assess(get_device(), d)["level"] == "blocked" or d.immutable or d.family not in ("debian", "fedora", "arch"):
            raise RuntimeError("The repository can't be set up automatically on this system.")
        plan = planner.Plan(steps=planner.repo_steps_for(d))
        if not planner.run_plan(plan, log):
            raise RuntimeError("Setting up the repository did not complete")
        return "Repository is set up. Check for updates again."

    # -- linux-surface-power (experimental power control) install / uninstall / logs
    def install_surface_power(a, log):
        mode = a.get("mode", "dryrun")
        if mode not in ("dryrun", "control"):
            raise ValueError("mode must be 'dryrun' or 'control'")
        plan = planner.Plan(steps=_sp_install_steps(mode, bool(a.get("debug"))))
        if not planner.run_plan(plan, log):
            raise RuntimeError("linux-surface-power install did not complete")
        return f"Installed linux-surface-power in {mode} mode."

    def uninstall_surface_power(a, log):
        steps = [
            planner.Step("Stop services", "cmd", argv=["sh", "-c",
                f"systemctl disable --now {SP_DRYRUN_UNIT} {SP_CONTROL_UNIT} || true"]),
            planner.Step("Remove units, hook and module-load", "cmd", argv=["sh", "-c",
                f"rm -f /etc/systemd/system/{SP_DRYRUN_UNIT} /etc/systemd/system/{SP_CONTROL_UNIT} "
                f"{SP_HOOK} {SP_MODLOAD}"]),
            planner.Step("Reload systemd", "cmd", argv=["systemctl", "daemon-reload"]),
            planner.Step("Remove venv", "cmd", argv=["sh", "-c", f"rm -rf {SP_VENV}"]),
        ]
        if not planner.run_plan(planner.Plan(steps=steps), log):
            raise RuntimeError("linux-surface-power uninstall did not complete")
        return "Removed linux-surface-power."

    def set_surface_power_mode(a, log):
        """Switch the running daemon between dry-run (log only) and control (full control)."""
        mode = a.get("mode")
        if mode not in ("dryrun", "control"):
            raise ValueError("mode must be 'dryrun' or 'control'")
        st = surface_power_status()
        if not st["installed"]:
            raise RuntimeError("linux-surface-power is not installed")
        dry = SP_DRYRUN_UNIT if mode == "dryrun" else SP_CONTROL_UNIT
        other = SP_CONTROL_UNIT if mode == "dryrun" else SP_DRYRUN_UNIT
        steps = [
            planner.Step(f"Stop {other}", "cmd", argv=["sh", "-c", f"systemctl disable --now {other} || true"]),
            planner.Step(f"Enable + start {dry}", "cmd", argv=["sh", "-c", f"systemctl enable --now {dry}"]),
        ]
        if not planner.run_plan(planner.Plan(steps=steps), log):
            raise RuntimeError(f"could not switch to {mode} mode")
        return f"Switched to {mode} mode."

    def surface_power_logs(a, log):
        debug = bool(a.get("debug"))
        stamp = time.strftime("%Y%m%d-%H%M%S")
        outdir = STATE_DIR
        outdir.mkdir(parents=True, exist_ok=True)
        txt = outdir / f"surface-power-logs-{stamp}.txt"
        archive = outdir / f"surface-power-logs-{stamp}.tar.gz"
        n = "5000" if debug else "500"
        script = (f"{{ journalctl -u {SP_CONTROL_UNIT} -u {SP_DRYRUN_UNIT} -n {n} --no-pager; "
                  f"echo '--- service status ---'; systemctl status {SP_CONTROL_UNIT} {SP_DRYRUN_UNIT} --no-pager; "
                  f"echo '--- status.json ---'; cat /run/surface-power/status.json; "
                  f"echo '--- version ---'; {SP_VENV}/bin/pip show linux-surface-power; "
                  f"echo '--- source ---'; git -C {SP_SRC} describe --always --dirty; "
                  f"}} > {txt} 2>&1; tar czf {archive} -C {outdir} surface-power-logs-{stamp}.txt")
        planner._stream(["sh", "-c", script], log)
        return str(archive)

    return {
        # reads
        "get_state": Action(POLKIT_READ, lambda a: {**fast_state(), "overrides": settings.overrides(),
                                                    "auto_profile_config": settings.data.get("auto_profile")}),
        "get_slow_state": Action(POLKIT_READ, lambda a: slow_state()),
        "get_fixes": Action(POLKIT_READ, lambda a: [x for x in fixes.evaluate(_ctx())]),
        "get_software": Action(POLKIT_READ, lambda a: {
            "distro": get_distro().to_dict(),
            "system": planner.system_status(get_device(), get_distro()),
            "assessment": planner.assess(get_device(), get_distro()),
            "nvidia": nvidia.info(),
            "components": planner.component_status(get_device(), get_distro())}),
        "get_community": Action(POLKIT_READ, get_community),
        "get_nvidia": Action(POLKIT_READ, lambda a: {**nvidia.info(), "plan": nvidia.plan(get_device(), get_distro())}),
        "list_tests": Action(POLKIT_READ, lambda a: [{"id": i, "title": systemtest.TITLES[i]} for i in systemtest.check_ids()]),
        "run_test": Action(POLKIT_READ, lambda a: systemtest.run_check(a["id"], systemtest.Ctx(get_device(), get_distro()))),
        "get_kernel": Action(POLKIT_READ, lambda a: planner.kernel_status(get_device(), get_distro())),
        "plan_install": Action(POLKIT_READ, lambda a: planner.plan_install(a["ids"], get_device(), get_distro()).to_dict()),
        # hardware controls
        "set_brightness": Action(POLKIT_CONTROL, lambda a: display.set_screen_percent(a["percent"])),
        "set_keyboard": Action(POLKIT_CONTROL, lambda a: display.set_keyboard_level(a["level"])),
        "set_profile": Action(POLKIT_CONTROL, set_profile),
        "set_auto_profile": Action(POLKIT_CONTROL, lambda a: auto.configure(a["battery"], a["ac"])),
        # Power profiles: named bundles (fan / turbo / limits / GPU / cores) + battery/AC assignment.
        "get_power_profiles": Action(POLKIT_READ, lambda a: power_mgr.state()),
        "apply_power_profile": Action(POLKIT_CONTROL,
                                      lambda a: power_profiles.apply_profile(power_mgr.get(a["key"]),
                                                                              platform_fn=perf.set_profile)),
        "update_power_profile": Action(POLKIT_CONTROL,
                                       lambda a: (power_mgr.update(a["key"], a.get("changes", {})),
                                                  power_mgr.state())[1]),
        "set_power_assignment": Action(POLKIT_CONTROL, set_power_assignment),
        "set_kbd_timeout": Action(POLKIT_CONTROL, set_kbd_timeout),
        "sleep_system": Action(POLKIT_CONTROL, sleep_system),
        "set_mem_sleep": Action(POLKIT_CONTROL, persist("mem_sleep", lambda a: sleep.set_mem_sleep(a["mem_sleep"]))),
        "set_lid_wake": Action(POLKIT_CONTROL, set_lid_wake),
        "set_lid_action": Action(POLKIT_CONTROL, lambda a: sleep.set_lid_action(a["action"])),
        "set_charge_limit": Action(POLKIT_CONTROL, persist("charge_limit", lambda a: battery.set_charge_limit(a["charge_limit"]),
                                                           on_system=lambda: battery.set_charge_limit(100))),
        "set_dgpu_power": Action(POLKIT_CONTROL, set_dgpu),
        "restart_touch": Action(POLKIT_CONTROL, lambda a: pen.restart_service()),
        "sleep_now": Action(POLKIT_CONTROL, lambda a: sleep.suspend_now(a.get("kind", "suspend"))),
        "detach_clipboard": Action(POLKIT_DETACH, lambda a: book.detach()),
        # privileged jobs
        "apply_fix": Action(POLKIT_ADMIN, apply_fix, job=True),
        "revert_fix": Action(POLKIT_ADMIN, revert_fix, job=True),
        "install": Action(POLKIT_ADMIN, do_install, job=True),
        "setup_repo": Action(POLKIT_ADMIN, setup_repo, job=True),
        "stress_test": Action(POLKIT_CONTROL, run_stress, job=True),
        "install_nvidia": Action(POLKIT_ADMIN, install_nvidia, job=True),
        "install_community": Action(POLKIT_ADMIN, install_community, job=True),
        "remove_community": Action(POLKIT_ADMIN, remove_community, job=True),
        "get_surface_power": Action(POLKIT_READ, lambda a: surface_power_status()),
        "install_surface_power": Action(POLKIT_ADMIN, install_surface_power, job=True),
        "uninstall_surface_power": Action(POLKIT_ADMIN, uninstall_surface_power, job=True),
        "set_surface_power_mode": Action(POLKIT_ADMIN, set_surface_power_mode),
        "surface_power_logs": Action(POLKIT_ADMIN, surface_power_logs, job=True),
        "check_updates": Action(POLKIT_READ, check_updates, job=True),
        "apply_updates": Action(POLKIT_ADMIN, do_updates, job=True),
        "diagnostics": Action(POLKIT_ADMIN, lambda a, log: diagnostics(log), job=True),
    }
