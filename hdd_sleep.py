#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
hdd_sleep.py - QNAP HDD sleep management (QTS)

Prevents QTS from waking HDDs during operation:
  * start : swapoff -a + remove HDD partitions from the system RAIDs (md9/md13)
            + force the HDDs into standby (hdparm -Y, configurable)
  * stop  : re-add HDD partitions to the RAIDs (swap stays disabled)
  * status: live evaluation of the current state

HDDs are detected via the rotational flag (/sys/block/<dev>/queue/rotational)
plus a model exclusion list, so the device names (/dev/sdX) may freely change
after reboots or OS updates. SSDs and NVMe devices always stay in the RAIDs.

Never touched:
  * NVMe devices
  * devices with rotational=0 (SSDs)
  * devices matching keep_models (default: "USB DISK MODULE" - the QTS boot
    device, which reports rotational=1 but must never be attacked)

Compatible with Python 2.7 and Python 3.x.
"""

from __future__ import print_function

import argparse
import glob
import json
import os
import re
import subprocess
import sys

SCRIPT_VERSION = "1.2.0"

# --------------------------------------------------------------------------
# Default configuration (overridden by a config file if present)
# --------------------------------------------------------------------------
DEFAULT_CONFIG = {
    # Arrays from which HDDs are removed
    "arrays": ["md9", "md13"],
    # Partition per array that is removed / re-added
    # (md9 -> partition 1, md13 -> partition 4 - the QTS system partition layout)
    "partition_map": {"md9": 1, "md13": 4},
    # Models that are never removed, even if they report rotational=1
    "ssd_model_patterns": ["SSD", "NVME"],
    # Extra models that always stay in the RAIDs
    # (substring match, case-insensitive; e.g. boot devices)
    "keep_models": ["USB DISK MODULE"],
    # Run swapoff -a on start
    "swapoff_on_start": True,
    # Actively put the affected HDDs to sleep (hdparm -Y) on start.
    # Also useful if the RAID config is already correct but a disk was woken
    # up by a recent access - it is forced back into standby.
    "sleep_on_start": True,
}

EXIT_ACTIVE = 0      # status: HDD sleep active
EXIT_INACTIVE = 1    # status: HDD sleep inactive / start|stop error
EXIT_ERROR = 2       # fatal error


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def log(msg):
    print(msg)


def warn(msg):
    print("WARNING: %s" % msg)


def read_file(path):
    try:
        with open(path, "r") as fh:
            return fh.read().strip()
    except (IOError, OSError):
        return ""


def run(cmd, dry_run=False):
    """Run a command, returns (rc, output)."""
    if dry_run:
        print("  [dry-run] %s" % " ".join(cmd))
        return 0, ""
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        out = proc.communicate()[0]
        if not isinstance(out, str):          # Python 3: bytes -> str
            out = out.decode("utf-8", "replace")
        return proc.returncode, out
    except OSError as exc:
        return 127, str(exc)


def load_config(path=None):
    cfg = dict(DEFAULT_CONFIG)
    candidates = []
    if path:
        candidates.append(path)
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        candidates.append(os.path.join(here, "hdd_sleep.conf.json"))
        candidates.append("/etc/config/hdd_sleep.conf.json")

    for cand in candidates:
        if cand and os.path.isfile(cand):
            try:
                with open(cand, "r") as fh:
                    data = json.load(fh)
                if not isinstance(data, dict):
                    raise ValueError("configuration must be a JSON object")
                cfg.update(data)
                cfg["_config_file"] = cand
            except (ValueError, IOError, OSError) as exc:
                warn("cannot read config %s: %s" % (cand, exc))
            break
    return cfg


# --------------------------------------------------------------------------
# Device detection
# --------------------------------------------------------------------------
class Disk(object):
    def __init__(self, name, rotational, model, vendor, serial):
        self.name = name                 # e.g. "sda" or "nvme0n1"
        self.rotational = rotational
        self.model = model
        self.vendor = vendor
        self.serial = serial

    @property
    def display(self):
        parts = [p for p in (self.vendor, self.model) if p]
        return " ".join(parts) if parts else "(unknown model)"

    @property
    def partitions(self):
        return sorted(
            os.path.basename(p)
            for p in glob.glob("/sys/block/%s/%s*" % (self.name, self.name))
            if re.match(r"^%s\d+$" % re.escape(self.name), os.path.basename(p))
        )


def list_block_disks():
    """Collect all physical block devices (sd* + nvme*)."""
    disks = []
    for syspath in sorted(glob.glob("/sys/block/*")):
        name = os.path.basename(syspath)
        if not re.match(r"^(sd[a-z]+|nvme\d+n\d+)$", name):
            continue  # skip ram*, loop*, md*, dm-*, ...

        rotational = read_file(os.path.join(syspath, "queue", "rotational"))
        model = read_file(os.path.join(syspath, "device", "model"))
        vendor = read_file(os.path.join(syspath, "device", "vendor"))
        serial = read_file(os.path.join(syspath, "device", "serial"))

        if not model:                      # NVMe: model lives at the controller
            model = read_file(os.path.join(syspath, "device", "device", "model"))
        if not serial:
            serial = read_file(os.path.join(syspath, "device", "device", "serial"))

        disks.append(Disk(name, rotational, model.strip(), vendor.strip(), serial.strip()))
    return disks


def is_hdd(disk, cfg):
    """True if the device is an HDD that should be removed."""
    if disk.name.startswith("nvme"):
        return False
    if disk.rotational != "1":
        return False  # SSDs/NVMe report rotational=0

    haystack = ("%s %s" % (disk.model, disk.vendor)).upper()

    # Boot devices and anything explicitly protected (e.g. "USB DISK MODULE")
    for pattern in cfg.get("keep_models", []):
        if pattern and pattern.upper() in haystack:
            return False
    for pattern in cfg.get("ssd_model_patterns", []):
        if pattern and pattern.upper() in haystack:
            return False
    return True


def classify_disks(cfg):
    """Return (hdds, kept) - kept = SSDs/NVMe/protected devices."""
    hdds, kept = [], []
    for disk in list_block_disks():
        if is_hdd(disk, cfg):
            hdds.append(disk)
        else:
            kept.append(disk)
    return hdds, kept


# --------------------------------------------------------------------------
# RAID / swap state
# --------------------------------------------------------------------------
def swap_active():
    lines = [l for l in read_file("/proc/swaps").splitlines() if l.strip()]
    return len(lines) > 1  # only the header line => no swap active


def swap_devices():
    lines = [l for l in read_file("/proc/swaps").splitlines() if l.strip()]
    return [l.split()[0] for l in lines[1:]]


def md_members(mddev):
    """
    Return dict: /dev/sdXN -> state ("active sync", "faulty", ...)
    or None if the array does not exist / mdadm failed.
    """
    rc, out = run(["mdadm", "--detail", "/dev/%s" % mddev])
    if rc != 0:
        return None
    members = {}
    for line in out.splitlines():
        stripped = line.strip()
        if not stripped or not stripped[0].isdigit():
            continue
        fields = stripped.split()
        if len(fields) < 6:
            continue
        dev = fields[-1]
        if not dev.startswith("/dev/"):
            continue
        state = " ".join(fields[4:-1])
        members[dev] = state
    return members


def member_is_active(state):
    return ("faulty" not in state) and ("removed" not in state) and ("stale" not in state)


def resolve_part(disk_name, partnum):
    return "/dev/%s%d" % (disk_name, partnum)


def disk_power_state(disk):
    """Return the ATA power state of a disk via 'hdparm -C' or None on error."""
    rc, out = run(["hdparm", "-C", "/dev/%s" % disk.name])
    if rc != 0:
        return None
    match = re.search(r"drive state is:\s*(\w+)", out)
    return match.group(1) if match else None


def sleep_disk(disk, dry_run):
    """
    Force a disk into standby (hdparm -Y).
    Returns 0 on success, 1 on failure, 2 if hdparm is unavailable.
    """
    state = disk_power_state(disk)
    if state == "standby":
        log("  %-9s already in standby - nothing to do" % disk.name)
        return 0
    if state is None:
        # hdparm missing or device does not answer
        rc, out = run(["hdparm", "-V"], dry_run)
        if rc != 0:
            warn("  hdparm is not available - cannot put %s to sleep" % disk.name)
            return 2
        warn("  cannot read power state of %s (%s)" % (disk.name, out.strip()))
        return 1

    log("  %-9s power state '%s' -> forcing standby (hdparm -Y) ..." % (
        disk.name, state))
    rc, out = run(["hdparm", "-Y", "/dev/%s" % disk.name], dry_run)
    if rc != 0:
        warn("  hdparm -Y %s failed: %s" % (disk.name, out.strip()))
        return 1
    return 0


def check_partition_coverage(cfg, hdds, mddev, partnum, members, dry_run):
    """Warn about active HDD partitions that are not covered by partition_map."""
    if dry_run:
        return
    hdd_names = set(d.name for d in hdds)
    for dev, state in sorted(members.items()):
        parent = os.path.basename(dev)
        m = re.match(r"^(sd[a-z]+)\d+$", parent)
        if not m or m.group(1) not in hdd_names:
            continue
        if not member_is_active(state):
            continue
        if int(re.sub(r"\D", "", parent) or 0) != int(partnum):
            warn("  %s is an active HDD partition in %s but not covered by "
                 "partition_map - please check!" % (dev, mddev))


# --------------------------------------------------------------------------
# Actions
# --------------------------------------------------------------------------
def do_start(cfg, dry_run):
    rc_total = 0

    hdds, _ = classify_disks(cfg)
    if not hdds:
        warn("No HDDs found - nothing to do.")
        return EXIT_INACTIVE
    log("Detected HDDs: %s" % ", ".join(
        "%s (%s)" % (d.name, d.display) for d in hdds))

    # 1) Disable swap
    if cfg.get("swapoff_on_start", True):
        if swap_active():
            log("Disabling swap (swapoff -a) ...")
            rc, out = run(["swapoff", "-a"], dry_run)
            if rc != 0:
                warn("swapoff failed: %s" % out.strip())
                rc_total = 1
            else:
                log("  swap is now off.")
        else:
            log("Swap is already disabled.")
    else:
        log("swapoff_on_start=0 -> swap left untouched.")

    # 2) Remove HDD partitions from the arrays
    arrays = cfg.get("arrays", [])
    partmap = dict((str(k), v) for k, v in cfg.get("partition_map", {}).items())

    for mddev in arrays:
        members = md_members(mddev)
        if members is None:
            warn("array /dev/%s does not exist or mdadm failed - skipped." % mddev)
            rc_total = 1
            continue

        partnum = partmap.get(mddev)
        if partnum is None:
            warn("no partition_map entry for %s - skipped." % mddev)
            rc_total = 1
            continue

        log("Array /dev/%s:" % mddev)
        for disk in hdds:
            part = resolve_part(disk.name, partnum)
            if part not in members:
                log("  %-12s not in array (already removed)" % part)
                continue
            if not member_is_active(members[part]):
                log("  %-12s already marked as faulty" % part)
                continue
            log("  %-12s removing (mdadm --fail) ..." % part)
            rc, out = run(["mdadm", "/dev/%s" % mddev, "--fail", part], dry_run)
            if rc != 0:
                warn("  mdadm --fail %s failed: %s" % (part, out.strip()))
                rc_total = 1

        check_partition_coverage(cfg, hdds, mddev, partnum, members, dry_run)

    # 3) Force the HDDs into standby
    if cfg.get("sleep_on_start", True):
        log("Putting HDDs to sleep:")
        for disk in hdds:
            rc = sleep_disk(disk, dry_run)
            if rc != 0:
                rc_total = 1
    else:
        log("sleep_on_start=0 -> disks are not forced into standby.")

    if rc_total == 0:
        log("start: HDD sleep is now active.")
    else:
        warn("start: finished with warnings/errors.")
    return EXIT_ACTIVE if rc_total == 0 else EXIT_INACTIVE


def do_stop(cfg, dry_run):
    rc_total = 0

    hdds, _ = classify_disks(cfg)
    if not hdds:
        warn("No HDDs found - nothing to do.")
        return EXIT_INACTIVE
    log("Detected HDDs: %s" % ", ".join(
        "%s (%s)" % (d.name, d.display) for d in hdds))

    arrays = cfg.get("arrays", [])
    partmap = dict((str(k), v) for k, v in cfg.get("partition_map", {}).items())

    for mddev in arrays:
        members = md_members(mddev)
        if members is None:
            warn("array /dev/%s does not exist or mdadm failed - skipped." % mddev)
            rc_total = 1
            continue

        partnum = partmap.get(mddev)
        if partnum is None:
            warn("no partition_map entry for %s - skipped." % mddev)
            rc_total = 1
            continue

        log("Array /dev/%s:" % mddev)
        for disk in hdds:
            part = resolve_part(disk.name, partnum)
            if not os.path.exists(part) and not dry_run:
                warn("  %-12s does not exist - skipped" % part)
                rc_total = 1
                continue

            state = members.get(part)
            if state is not None and member_is_active(state):
                log("  %-12s already active in the array" % part)
                continue

            log("  %-12s re-adding (mdadm --re-add) ..." % part)
            rc, out = run(["mdadm", "/dev/%s" % mddev, "--re-add", part], dry_run)
            if rc != 0:
                warn("  mdadm --re-add %s failed: %s" % (part, out.strip()))
                rc_total = 1

    if swap_active():
        log("Note: swap is still disabled. Run 'swapon -a' if needed.")

    if rc_total == 0:
        log("stop: HDDs are back in the RAIDs.")
    else:
        warn("stop: finished with warnings/errors.")
    return EXIT_ACTIVE if rc_total == 0 else EXIT_INACTIVE


def do_status(cfg):
    log("HDD sleep status (v%s)" % SCRIPT_VERSION)
    log("=" * 60)

    if cfg.get("_config_file"):
        log("Config        : %s" % cfg["_config_file"])
    else:
        log("Config        : built-in defaults (no config file found)")

    hdds, kept = classify_disks(cfg)

    log("")
    log("HDDs (removed from the RAIDs on 'start'):")
    if hdds:
        for d in hdds:
            power = disk_power_state(d)
            log("  - %-9s %s  [rotational=%s, power=%s]%s" % (
                d.name, d.display, d.rotational,
                power if power else "unknown",
                ("  serial=" + d.serial) if d.serial else ""))
    else:
        log("  (none found)")

    log("Kept in the RAIDs (SSD / NVMe / protected):")
    if kept:
        for d in kept:
            log("  - %-9s %s  [rotational=%s]" % (d.name, d.display, d.rotational))
    else:
        log("  (none found)")

    log("")
    if swap_active():
        log("Swap : ON  (%s)" % ", ".join(swap_devices()))
        swap_ok = False
    else:
        log("Swap : OFF")
        swap_ok = True

    raid_ok = True
    arrays = cfg.get("arrays", [])
    partmap = dict((str(k), v) for k, v in cfg.get("partition_map", {}).items())

    for mddev in arrays:
        log("")
        log("Array /dev/%s:" % mddev)
        members = md_members(mddev)
        if members is None:
            warn("  not reachable / does not exist")
            raid_ok = False
            continue

        partnum = partmap.get(mddev)
        active_members = [d for d, s in sorted(members.items())
                          if member_is_active(s)]
        log("  active members : %s" % (", ".join(active_members) or "(none)"))

        for disk in hdds:
            part = resolve_part(disk.name, partnum if partnum else 0)
            state = members.get(part)
            if state is None:
                log("  %-12s : not in array (removed)  OK" % part)
            elif member_is_active(state):
                log("  %-12s : ACTIVE in array (%s)  !!" % (part, state))
                raid_ok = False
            else:
                log("  %-12s : %s  OK" % (part, state))

        for disk in kept:
            part = resolve_part(disk.name, partnum if partnum else 0)
            state = members.get(part)
            if state is not None:
                log("  %-12s : %s (kept in RAID)" % (part, state))

    log("")
    log("=" * 60)
    if raid_ok and swap_ok:
        log("RESULT: HDD SLEEP ACTIVE - HDDs may sleep.")
        return EXIT_ACTIVE

    reasons = []
    if not raid_ok:
        reasons.append("HDDs still in the RAIDs or array not reachable")
    if not swap_ok:
        reasons.append("swap is still enabled")
    log("RESULT: HDD SLEEP INACTIVE (%s)" % "; ".join(reasons))
    return EXIT_INACTIVE


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="hdd_sleep.py",
        description="QNAP HDD sleep: remove HDDs from md9/md13 so QTS does not "
                    "wake them during operation.")
    parser.add_argument("command", choices=["start", "stop", "status"],
                        help="start: remove HDDs + swapoff | "
                             "stop: re-add HDDs to the RAIDs | "
                             "status: show the current state")
    parser.add_argument("-c", "--config", metavar="FILE",
                        help="path to the JSON configuration file")
    parser.add_argument("-n", "--dry-run", action="store_true",
                        help="only show what would be done (no changes)")
    parser.add_argument("--version", action="version",
                        version="hdd_sleep.py %s" % SCRIPT_VERSION)
    args = parser.parse_args(argv)

    cfg = load_config(args.config)

    if args.command in ("start", "stop") and not args.dry_run:
        if not hasattr(os, "geteuid") or os.geteuid() != 0:
            warn("this command must be run as root.")
            return EXIT_ERROR

    if args.command == "start":
        return do_start(cfg, args.dry_run)
    if args.command == "stop":
        return do_stop(cfg, args.dry_run)
    return do_status(cfg)


if __name__ == "__main__":
    sys.exit(main())
