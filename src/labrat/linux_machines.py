# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Show plain Linux machines on the Cluster page from their exporters alone.

A machine here is one host read by a standalone ``node_exporter`` target,
a ``smartctl_exporter`` target, or both: targets pair by the host in their
URLs (``http://192.0.2.10:9100`` and ``http://192.0.2.10:9633`` are one
machine). No discovery source is needed. A machine is named after the
machine discovery already knows it as when its node_exporter evidence
matches one (``labrat/exporter_targets.py``), otherwise by its
node_exporter hostname, otherwise by its host.

Each machine is shaped like a Proxmox node view (``api/cluster.py``), so the
Cluster page's node cards, node screen, drive shelves, and ZFS cards draw it,
and carries the Linux-only parts (filesystems, GPUs, the operating system)
and its health verdict (``labrat/machine_health.py``). The machines form one
extra source, ``{"kind": "linux"}``, after the Proxmox ones.

Used by: api.cluster, integrations.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from labrat.coerce import json_object
from labrat.collector import exporter
from labrat.collector.smartctl import KIND as SMART_KIND
from labrat.discovery.models import DiscoverySource, ExporterTarget
from labrat.exporter_targets import sensor_view, target_report
from labrat.machine_health import machine_health

SOURCE_ID = "linux"
SOURCE_NAME = "Linux machines"
#: What node_exporter cannot say about a ZFS pool.
POOL_NOTE = ("State from node_exporter; space estimated from the mounted datasets. "
             "node_exporter does not report the pool's drives, errors, or scrubs.")
#: Mount points that make the drive they live on the boot drive.
BOOT_MOUNTS = ("/", "/boot", "/boot/efi")
_PARTITION = re.compile(r"^(?:/dev/)?(nvme\d+)n\d+(?:p\d+)?$|^(?:/dev/)?(mmcblk\d+)(?:p\d+)?$|"
                        r"^(?:/dev/)?([shvx]d[a-z]+)\d*$")


def base_device(name: str) -> str | None:
    """The drive a block device or partition belongs to, as smartctl names it.

    Args:
        name: Such as ``/dev/sdc2``, ``nvme0n1p2``, or ``mmcblk0p1``.

    Returns:
        str | None: ``sdc``, ``nvme0``, ``mmcblk0``; None for anything else
            (a ZFS dataset, an LVM volume).
    """
    match = _PARTITION.match(name or "")
    return next((group for group in match.groups() if group), None) if match else None


def _host(key: str) -> str:
    """The host a target key reads.

    Args:
        key: A target key (``exporter.target_key``).

    Returns:
        str: The lower-case host name or address.
    """
    return (urlsplit(key).hostname or key).lower()


def _current(block: Any, cadence: Any, now: datetime) -> bool:
    """Whether a stored block is current.

    Args:
        block: The block (``sampled_at``, ``available``).
        cadence: The target's cadence in seconds.
        now: The time to judge at.

    Returns:
        bool: As ``exporter.block_current``.
    """
    return isinstance(block, dict) and exporter.block_current(
        block, cadence if isinstance(cadence, int) else None, now)


def _drives(state: dict | None, system: dict, filesystems: list[dict]) -> list[dict]:
    """A machine's drives from smartctl_exporter, with their roles.

    A drive holding ``/``, ``/boot``, or ``/boot/efi`` is the boot drive;
    ``used`` names the mount points on it. When smartctl could not tell a
    drive's kind, the kernel's rotational flag (node_exporter) does.

    Args:
        state: The smartctl target's stored state, or None.
        system: The node_exporter ``system`` block (may be empty).
        filesystems: The machine's filesystems.

    Returns:
        list[dict]: Drive records, the shape of Proxmox disk records.
    """
    smart = (state or {}).get("smart")
    if not isinstance(smart, dict):
        return []
    mounts: dict[str, list[str]] = {}
    for item in filesystems:
        drive = base_device(item.get("device") or "")
        if drive:
            mounts.setdefault(drive, []).append(item["mount"])
    rotational = {base_device(disk.get("device") or ""): disk.get("rotational")
                  for disk in system.get("disks") or [] if isinstance(disk, dict)}
    drives = []
    for raw in smart.get("drives") or []:
        if not isinstance(raw, dict) or not raw.get("device"):
            continue
        disk = {**raw, "smart": dict(raw.get("smart") or {}), "osds": []}
        on = mounts.get(disk["device"], [])
        disk["boot"] = any(mount in BOOT_MOUNTS for mount in on)
        disk["used"] = ", ".join(on) if on else "not mounted"
        if not disk.get("type") and rotational.get(disk["device"]) is not None:
            disk["type"] = "hdd" if rotational[disk["device"]] else "ssd"
        drives.append(disk)
    return drives


def _gpus(sensors: list[dict], system: dict) -> list[dict]:
    """Each graphics card's temperatures, fan, and power, from hwmon.

    Args:
        sensors: The machine's sensor views.
        system: The ``system`` block (GPU power by chip).

    Returns:
        list[dict]: ``name``, ``chip``, ``edge``, ``hotspot``, ``memory``
            (°C), ``fan_rpm``, ``power_w``, ``power_cap_w``.
    """
    found: dict[str, dict] = {}
    for view in sensors:
        hwmon = (view.get("collectors") or {}).get("hwmon") or {}
        for reading in hwmon.get("readings") or []:
            if reading.get("role") != "gpu":
                continue
            gpu = found.setdefault(reading["chip"], {"chip": reading["chip"], "edge": None, "hotspot": None,
                                                     "memory": None, "fan_rpm": None})
            raw = str(reading.get("label") or "")
            label = raw.split(" ", 2)[-1] if raw.startswith("GPU") else raw
            if reading.get("kind") == "fan":
                gpu["fan_rpm"] = reading.get("value")
            elif label in ("edge", "junction", "mem"):
                gpu[{"edge": "edge", "junction": "hotspot", "mem": "memory"}[label]] = reading.get("value")
    power = {item.get("chip"): item for item in system.get("gpus") or [] if isinstance(item, dict)}
    gpus = []
    for index, chip in enumerate(sorted(set(found) | set(power))):
        gpu = found.get(chip) or {"chip": chip, "edge": None, "hotspot": None, "memory": None, "fan_rpm": None}
        gpu.update(name=f"GPU {index + 1}" if len(set(found) | set(power)) > 1 else "GPU",
                   power_w=(power.get(chip) or {}).get("power_w"), power_cap_w=(power.get(chip) or {}).get("power_cap_w"))
        gpus.append(gpu)
    return gpus


def _storage(name: str, filesystems: list[dict], pools: list[dict]) -> list[dict]:
    """The machine's storage as the Cluster page's pool rows.

    Each non-ZFS filesystem is one row and each ZFS pool one row (its
    datasets share the pool's free space, so they are not counted apart).
    Rows are named after the machine, so two machines' ``/`` stay apart.

    Args:
        name: The machine's name.
        filesystems: The machine's filesystems.
        pools: Its ZFS pools.

    Returns:
        list[dict]: ``storage``, ``type``, ``total``, ``used``, ``shared``.
    """
    rows = [{"storage": f"{name} {item['mount']}", "type": item["fstype"], "total": item["size"],
             "used": item["size"] - (item["avail"] or 0), "shared": False}
            for item in filesystems if item.get("fstype") != "zfs" and item.get("size")]
    rows += [{"storage": f"{name} {pool['name']}", "type": "zfspool", "total": pool["size"], "used": pool["alloc"] or 0,
              "shared": False} for pool in pools if pool.get("size")]
    return rows


def machine_view(name: str, host: str, node: tuple[DiscoverySource, ExporterTarget] | None,
                 smart: tuple[DiscoverySource, ExporterTarget] | None, now: datetime,
                 matched: dict | None = None) -> dict:
    """Build one machine's node view.

    Args:
        name: The machine's name.
        host: The host its exporters share.
        node: Its node_exporter source and target row, or None.
        smart: Its smartctl_exporter source and target row, or None.
        now: The time to judge freshness at.
        matched: ``{"name", "reason"}`` when its node_exporter evidence
            matched a machine discovery knows, else None.

    Returns:
        dict: The view (Proxmox node keys, plus ``kind``, ``host``, ``os``,
            ``board``, ``filesystems``, ``gpus``, ``exporters``, ``health``).
    """
    state = json_object(node[1].state_json) if node else {}
    smart_state = json_object(smart[1].state_json) if smart else None
    enabled = bool(node and node[0].enabled)
    system = state.get("system") if isinstance(state.get("system"), dict) else {}
    current = enabled and _current(system, state.get("cadence_seconds"), now)
    sensors = [sensor_view(state, mode="standalone", source=node[0], device_remote_id=node[1].target_key)] if node else []
    filesystems = [dict(item) for item in system.get("filesystems") or [] if isinstance(item, dict)]
    # node_exporter reports a pool's state only: say so where the pool views
    # would show `zpool status` text.
    pools = [{**item, "status": item.get("status") or POOL_NOTE} for item in system.get("pools") or []
             if isinstance(item, dict)]
    drives = _drives(smart_state, system, filesystems)
    smart_block = (smart_state or {}).get("smart") if isinstance((smart_state or {}).get("smart"), dict) else {}
    drives_current = None
    if smart:
        drives_current = bool(smart[0].enabled) and _current(smart_block, smart_state.get("cadence_seconds"), now)
    memory = system.get("memory") if isinstance(system.get("memory"), dict) else None
    health = machine_health(
        current=current if node else bool(drives_current), last_read=system.get("sampled_at") if node else smart_block.get("sampled_at"),
        drives=drives, pools=pools, filesystems=filesystems, sensors=sensors, memory=memory if current else None,
        drives_current=drives_current if node else None, drives_read=smart_block.get("sampled_at"),
        error=(system.get("error") if node else smart_block.get("error")) or None, now=now)
    root = next((item for item in filesystems if item["mount"] == "/"), None)
    os_info = system.get("os") if isinstance(system.get("os"), dict) else {}
    total = (memory or {}).get("total")
    available = (memory or {}).get("available")
    swap_total = (memory or {}).get("swap_total")
    swap_free = (memory or {}).get("swap_free")
    sampled = system.get("sampled_at") or smart_block.get("sampled_at")
    tried = sampled or (system.get("error") if node else smart_block.get("error"))
    status = "online" if current or (not node and drives_current) else "unreachable" if tried else "unknown"
    return {
        "id": f"{SOURCE_ID}:{host}", "kind": "linux", "name": name, "remote_id": name, "host": host,
        "status": status, "available": current, "sampled_at": sampled, "live_at": None,
        "cpu": system.get("cpu") if current else None, "maxcpu": system.get("cpus"), "threads": system.get("cpus"),
        "cores": system.get("cores"), "sockets": system.get("sockets"), "cpu_model": system.get("cpu_model"),
        "mem": total - available if total and available is not None else None, "maxmem": total,
        "swap_used": swap_total - swap_free if swap_total and swap_free is not None else 0, "swap_total": swap_total,
        "rootfs_used": root["size"] - (root["avail"] or 0) if root else None, "rootfs_total": root["size"] if root else None,
        "uptime": system.get("uptime_seconds") if current else None, "loadavg": system.get("load") if current else None,
        "history": [{"t": point["t"], "cpu": point.get("cpu"), "mem": point.get("mem")}
                    for point in system.get("history") or [] if isinstance(point, dict) and "t" in point],
        "storage": _storage(name, filesystems, pools), "zfs": pools, "disks": drives if smart else None,
        "os": os_info.get("name"), "kernel": os_info.get("kernel"), "arch": os_info.get("arch"),
        "board": system.get("board"), "filesystems": filesystems, "gpus": _gpus(sensors, system),
        "pve_version": None, "pci": None, "certificates": None, "services": None, "versions": None,
        "errors": system.get("errors") or [], "nics": [], "bonds": [], "sensors": sensors,
        "matched": matched,
        "exporters": {
            "node": {"target": node[1].target_key, "source": node[0].name, "current": current,
                     "read_at": system.get("sampled_at"), "error": system.get("error"),
                     "requested_at": state.get("requested_at")} if node else None,
            "smart": {"target": smart[1].target_key, "source": smart[0].name, "current": drives_current,
                      "read_at": smart_block.get("sampled_at"), "error": smart_block.get("error"),
                      "requested_at": smart_state.get("requested_at"),
                      "version": (smart_block.get("exporter") or {}).get("version")} if smart else None,
        },
        "health": health,
    }


def machines(db: Session, now: datetime | None = None) -> list[dict]:
    """Every plain Linux machine an exporter integration reads.

    Args:
        db: Open read session.
        now: The time to judge freshness at (tests).

    Returns:
        list[dict]: Machine views, in node order (``api.cluster.node_order``).
    """
    from labrat.api.cluster import node_order
    now = now or datetime.now(timezone.utc)
    sources = {source.id: source for source in db.scalars(select(DiscoverySource).where(
        DiscoverySource.kind.in_(("node_exporter", SMART_KIND))))}
    if not sources:
        return []
    rows = sorted((row for row in db.scalars(select(ExporterTarget).where(ExporterTarget.source_id.in_(sources))))
                  , key=lambda row: (not sources[row.source_id].enabled, row.target_key))
    if not rows:
        return []
    reports = {(report["source_id"], report["target_key"]): report for report in target_report(db)}
    hosts: dict[str, dict[str, Any]] = {}
    for row in rows:
        source = sources[row.source_id]
        slot = "node" if source.kind == "node_exporter" else "smart"
        entry = hosts.setdefault(_host(row.target_key), {})
        entry.setdefault(slot, (source, row))
    views, names = [], set()
    for host, entry in hosts.items():
        node = entry.get("node")
        state = json_object(node[1].state_json) if node else {}
        report = reports.get((node[0].id, node[1].target_key)) if node else None
        matched = {"name": report["node_name"], "reason": report["reason"]} \
            if report and report.get("node_id") and report.get("node_name") else None
        nodename = ((state.get("identity") or {}).get("nodename") if isinstance(state.get("identity"), dict) else None)
        name = (matched or {}).get("name") or (nodename if isinstance(nodename, str) and nodename.strip() else None) or host
        if name.lower() in names:
            name = f"{name} ({host})"
        names.add(name.lower())
        views.append(machine_view(name, host, node, entry.get("smart"), now, matched))
    return sorted(views, key=lambda view: node_order(view["name"]))


def source_view(db: Session, now: datetime | None = None) -> dict | None:
    """The Linux machines as one Cluster page source.

    Args:
        db: Open read session.
        now: The time to judge freshness at (tests).

    Returns:
        dict | None: A source view (``api/cluster.py``'s shape, no guests or
            networks), or None when no exporter target is stored.
    """
    nodes = machines(db, now)
    if not nodes:
        return None
    stamps = [node["sampled_at"] for node in nodes if node["sampled_at"]]
    return {"id": SOURCE_ID, "kind": "linux", "name": SOURCE_NAME, "last_success_at": max(stamps) if stamps else None,
            "cluster": None, "nodes": nodes, "guests": [], "networks": []}
