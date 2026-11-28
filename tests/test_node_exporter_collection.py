# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check node_exporter collection, machine matching, and sensor ignore rules against a real schema."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

import labrat.models  # noqa: F401  # Register canonical models referenced by discovery tables.
from labrat.collector import exporter
from labrat.collector.exporter_collection import collect_exporters, fast_interval, next_delay
from labrat.database import Base
from labrat.discovery.models import DiscoveredDevice, DiscoveredPort, DiscoverySource, ExporterTarget
from labrat.discovery.observation_ignores import ignore_target
from labrat.exporter_targets import attach

FIXTURES = Path(__file__).parent / "fixtures" / "node_exporter"
REAL_BATCH = exporter.run_batch
PAGES = {"192.0.2.11": "intel.prom", "192.0.2.21": "amd.prom", "m1.example": "intel.prom",
         "m2.example": "thermal_only.prom", "bad.example": "login.html"}


def fake_batch(targets, deadline):
    """Run the real batch with pages from fixtures instead of the network.

    Args:
        targets: The batch's targets.
        deadline: The batch deadline.

    Returns:
        list: Outcomes.
    """
    def fetcher(target, _deadline):
        host = target.key.split("//", 1)[1].rsplit(":", 1)[0]
        if host not in PAGES:
            return None, "connection"
        return (FIXTURES / PAGES[host]).read_text(encoding="utf-8"), None
    return REAL_BATCH(targets, deadline, fetcher=fetcher)


class CollectionTests(unittest.TestCase):
    """Both ways in write the right place, and turning one off cleans up."""

    def setUp(self):
        """Create a schema with a Proxmox source (two nodes) and a node_exporter source."""
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(engine)
        with self.sessions.begin() as db:
            self.proxmox = DiscoverySource(name="proxmox:lab", kind="proxmox", config_name="lab")
            self.standalone = DiscoverySource(name="node_exporter:lab", kind="node_exporter", config_name="lab")
            db.add_all([self.proxmox, self.standalone])
            db.flush()
            for name, address in (("node-a", "192.0.2.11"), ("node-b", "192.0.2.21")):
                db.add(DiscoveredDevice(source_id=self.proxmox.id, remote_id=name, name=name, category="server",
                                        details_json=json.dumps({"status": "online", "proxmox_node": {
                                            "status": "online", "ip": address}})))
            self.ids = (self.proxmox.id, self.standalone.id)
        self.config = {"integrations": {
            "proxmox": {"lab": {"url": "https://pve.example:8006", "token_id": "a@pve!t", "token_secret": "x",
                                "exporter_enabled": True, "live_interval_seconds": 20}},
            "node_exporter": {"lab": {"targets": ["http://m1.example:9100", "http://bad.example:9100",
                                                  "http://gone.example:9100"], "interval_seconds": 30}},
        }}

    def collect(self, **kwargs):
        """Run one collection with fixture pages.

        Args:
            **kwargs: Passed to ``collect_exporters``.

        Returns:
            int: Targets read.
        """
        with patch.object(exporter, "run_batch", fake_batch):
            return collect_exporters(self.sessions, self.config, 60, **kwargs)

    def test_both_modes_store_their_readings(self):
        self.assertEqual(self.collect(), 3)
        with Session(self.sessions.kw["bind"]) as db:
            node = db.scalar(select(DiscoveredDevice).where(DiscoveredDevice.remote_id == "node-b"))
            state = json.loads(node.details_json)["node_sensors"]
            self.assertEqual(state["cadence_seconds"], 20)
            self.assertTrue(state["collectors"]["hwmon"]["available"])
            rows = {row.target_key: json.loads(row.state_json) for row in db.scalars(select(ExporterTarget))}
            self.assertEqual(rows["http://m1.example:9100/metrics"]["identity"]["macs"], ["00005e005311", "00005e005312"])
            self.assertEqual(rows["http://bad.example:9100/metrics"]["collectors"]["hwmon"]["error"], "not metrics")
            self.assertEqual(rows["http://gone.example:9100/metrics"]["collectors"]["hwmon"]["error"], "connection")
            source = db.get(DiscoverySource, self.ids[1])
            self.assertEqual(source.last_error, "2 of 3 exporter(s) could not be read")

    def test_fast_poll_reads_only_due_targets(self):
        self.collect()
        self.assertEqual(fast_interval(self.sessions, self.config, 60), 20)
        self.assertEqual(self.collect(fast=True), 0, "nothing is due right after a full read")

    def test_mixed_intervals_wake_at_the_next_due_target(self):
        """A 30 s target beside 20 s ones is read at 30 s, not at the 40 s tick."""
        self.collect()
        with Session(self.sessions.kw["bind"]) as db:
            requested = {row.target_key: json.loads(row.state_json)["requested_at"] for row in db.scalars(select(ExporterTarget))}
        start = datetime.fromisoformat(min(requested.values()))
        delay = lambda seconds: next_delay(self.sessions, self.config, 60, now=start + timedelta(seconds=seconds))  # noqa: E731
        self.assertAlmostEqual(delay(0), 20, delta=1)
        # Pretend the 20 s Proxmox nodes were just read again at 20 s: the
        # standalone targets (30 s) fall due 10 s later.
        with self.sessions.begin() as db:
            for node in db.scalars(select(DiscoveredDevice)):
                details = json.loads(node.details_json)
                details["node_sensors"]["requested_at"] = (start + timedelta(seconds=20)).isoformat()
                node.details_json = json.dumps(details)
        self.assertAlmostEqual(delay(20), 10, delta=1)
        self.assertEqual(delay(31), 1.0, "an overdue or deferred target is retried at the next tick")

    def test_turning_off_and_removing_clean_up(self):
        self.collect()
        self.config["integrations"]["proxmox"]["lab"]["exporter_enabled"] = False
        self.config["integrations"]["node_exporter"]["lab"]["targets"] = ["http://m1.example:9100"]
        self.collect()
        with Session(self.sessions.kw["bind"]) as db:
            self.assertFalse(any("node_sensors" in json.loads(node.details_json)
                                 for node in db.scalars(select(DiscoveredDevice))))
            self.assertEqual([row.target_key for row in db.scalars(select(ExporterTarget))],
                             ["http://m1.example:9100/metrics"])


class MatchTests(unittest.TestCase):
    """Standalone targets attach to one machine, or to none with a reason."""

    def setUp(self):
        """Create machines with documentation-range MACs and a node_exporter source."""
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.source = DiscoverySource(name="node_exporter:lab", kind="node_exporter", config_name="lab")
        self.db.add(self.source)
        self.db.flush()

    def machine(self, name, *macs):
        """Add an observed machine with physical ports.

        Args:
            name: Its name.
            *macs: Its port MACs.

        Returns:
            DiscoveredDevice: The observation.
        """
        device = DiscoveredDevice(source_id=self.source.id, remote_id=name, name=name, category="server")
        self.db.add(device)
        self.db.flush()
        for index, mac in enumerate(macs):
            self.db.add(DiscoveredPort(discovered_device_id=device.id, remote_id=f"nic{index}", name=f"nic{index}", mac=mac))
        self.db.flush()
        return device

    def target(self, key, macs, nodename=None):
        """Add a target with identity evidence.

        Args:
            key: Its target key.
            macs: Its eligible MACs.
            nodename: Its hostname.
        """
        self.db.add(ExporterTarget(source_id=self.source.id, target_key=key, state_json=json.dumps(
            {"identity": {"macs": macs, "nodename": nodename}, "collectors": {}})))
        self.db.flush()

    def attach(self):
        """Group observations as the topology does and attach sensors.

        Returns:
            tuple: Nodes by ID and the target reports by key.
        """
        observations = list(self.db.scalars(select(DiscoveredDevice)))
        nodes = {f"observed:{item.id}": {"name": item.name, "ports": [
            {"mac": port.mac} for port in self.db.scalars(select(DiscoveredPort).where(
                DiscoveredPort.discovered_device_id == item.id))]} for item in observations}
        by_observation = {item.id: f"observed:{item.id}" for item in observations}
        reports = attach(self.db, nodes, by_observation, observations)
        return nodes, {report["target_key"]: report for report in reports}

    def test_mac_match_and_hostname_fallback(self):
        a = self.machine("alpha", "00:00:5e:00:53:11")
        self.machine("beta", "00:00:5e:00:53:21")
        self.target("http://a:9100/metrics", ["00005e005311", "00005e0053ff"])
        self.target("http://b:9100/metrics", [], "BETA.example")
        nodes, reports = self.attach()
        self.assertEqual((reports["http://a:9100/metrics"]["reason"], len(nodes[f"observed:{a.id}"]["sensors"])), ("mac", 1))
        self.assertEqual(reports["http://b:9100/metrics"]["reason"], "hostname")

    def test_conflicting_macs_block_the_hostname(self):
        self.machine("alpha", "00:00:5e:00:53:11")
        self.machine("beta", "00:00:5e:00:53:21")
        self.target("http://x:9100/metrics", ["00005e005311", "00005e005321"], "alpha")
        nodes, reports = self.attach()
        self.assertEqual(reports["http://x:9100/metrics"]["reason"], "ambiguous")
        self.assertFalse(any(node["sensors"] for node in nodes.values()))

    def test_one_machine_two_observations_and_duplicate_targets(self):
        first = self.machine("alpha", "00:00:5e:00:53:11")
        second = self.machine("alpha-bmc", "00:00:5e:00:53:11")
        self.target("http://b:9100/metrics", ["00005e005311"])
        self.target("http://a:9100/metrics", ["00005e005311"])
        observations = [first, second]
        nodes = {"device:1": {"name": "alpha", "ports": [{"mac": "00:00:5e:00:53:11"}, {"mac": "00:00:5e:00:53:11"}]}}
        reports = {item["target_key"]: item for item in attach(self.db, nodes, {first.id: "device:1", second.id: "device:1"},
                                                              observations)}
        self.assertEqual(reports["http://a:9100/metrics"]["reason"], "mac", "the lowest key wins")
        self.assertEqual(reports["http://b:9100/metrics"]["reason"], "duplicate")
        self.assertEqual([view["device_remote_id"] for view in nodes["device:1"]["sensors"]], ["http://a:9100/metrics"])

    def test_disabled_source_raises_nothing_and_yields(self):
        """A disabled source's readings are last known; an enabled duplicate takes the machine."""
        machine = self.machine("alpha", "00:00:5e:00:53:11")
        self.target("http://a:9100/metrics", ["00005e005311"])
        row = self.db.scalar(select(ExporterTarget))
        row.state_json = json.dumps({**json.loads(row.state_json), "collectors": {"hwmon": {
            "available": True, "sampled_at": "2026-01-01T00:00:00+00:00", "readings": []}}})
        self.source.enabled = False
        enabled = DiscoverySource(name="node_exporter:other", kind="node_exporter", config_name="other")
        self.db.add(enabled)
        self.db.flush()
        self.db.add(ExporterTarget(source_id=enabled.id, target_key="http://z:9100/metrics", state_json=json.dumps(
            {"identity": {"macs": ["00005e005311"]}, "collectors": {}})))
        self.db.flush()
        nodes, reports = self.attach()
        self.assertEqual(reports["http://z:9100/metrics"]["reason"], "mac", "the enabled source claims the machine")
        self.assertEqual(reports["http://a:9100/metrics"]["reason"], "duplicate")
        self.db.delete(self.db.scalar(select(ExporterTarget).where(ExporterTarget.source_id == enabled.id)))
        self.db.flush()
        nodes, _ = self.attach()
        view = nodes[f"observed:{machine.id}"]["sensors"][0]
        self.assertEqual((view["collectors"]["hwmon"]["available"], view["collectors"]["hwmon"]["error"]),
                         (False, "collection disabled"))

    def test_proxmox_mode_wins(self):
        node = self.machine("alpha", "00:00:5e:00:53:11")
        node.details_json = json.dumps({"node_sensors": {"collectors": {}, "cadence_seconds": 20}})
        self.target("http://a:9100/metrics", ["00005e005311"])
        nodes, reports = self.attach()
        self.assertEqual(reports["http://a:9100/metrics"]["reason"], "duplicate")
        self.assertEqual([view["mode"] for view in nodes[f"observed:{node.id}"]["sensors"]], ["proxmox"])

    def test_sensor_ignore_targets(self):
        self.target("http://a:9100/metrics", [])
        row = self.db.scalar(select(ExporterTarget))
        state = exporter.apply_snapshot(None, exporter.parse((FIXTURES / "intel.prom").read_text()), exporter.datetime.now(
            exporter.timezone.utc))
        row.state_json = json.dumps(state)
        self.db.flush()
        target, label = ignore_target(self.db, {"condition": "sensor-alarm", "source_id": self.source.id,
                                                "device_remote_id": "http://a:9100/metrics",
                                                "item": "platform_coretemp_0/temp1"})
        self.assertEqual(target["item"], "platform_coretemp_0/temp1")
        self.assertIn("Package id 0", label)
        with self.assertRaises(ValueError):
            ignore_target(self.db, {"condition": "sensor-alarm", "source_id": self.source.id,
                                    "device_remote_id": "http://a:9100/metrics", "item": "nope/temp9"})


if __name__ == "__main__":
    unittest.main()
