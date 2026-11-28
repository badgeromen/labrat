# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check the node_exporter reader: parsing, per-collector state, CPU choice, and fair batches."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from labrat.collector import exporter
from labrat.collector.exporter import Target

FIXTURES = Path(__file__).parent / "fixtures" / "node_exporter"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def page(name):
    """Read a fixture page.

    Args:
        name: File name under ``fixtures/node_exporter``.

    Returns:
        str: Its text.
    """
    return (FIXTURES / name).read_text(encoding="utf-8")


def readings(snapshot, collector="hwmon"):
    """Index a snapshot's readings by key.

    Args:
        snapshot: A parsed page.
        collector: Which collector.

    Returns:
        dict: Readings by key.
    """
    return {item["key"]: item for item in snapshot.readings[collector]}


class ParseTests(unittest.TestCase):
    """Only the kept families are read, joined by (chip, sensor)."""

    def test_intel_page(self):
        snapshot = exporter.parse(page("intel.prom"))
        self.assertEqual(snapshot.collectors, {"hwmon": True, "thermal_zone": True})
        hwmon = readings(snapshot)
        package = hwmon["platform_coretemp_0/temp1"]
        self.assertEqual((package["label"], package["chip_name"], package["value"], package["max"], package["crit"]),
                         ("Package id 0", "coretemp", 58.0, 80.0, 100.0))
        # Repeated labels get the chip name; unlabeled sensors keep their key.
        self.assertEqual(hwmon["nvme_nvme0/temp1"]["display"], "Composite")
        self.assertEqual(hwmon["platform_nct6775_656/temp1"]["label"], "temp1")
        # A zero max means none; a NaN value is dropped.
        self.assertIsNone(hwmon["platform_nct6775_656/temp1"]["max"])
        self.assertNotIn("platform_nct6775_656/temp7", hwmon)
        self.assertEqual((hwmon["platform_nct6775_656/fan2"]["kind"], hwmon["platform_nct6775_656/fan2"]["value"]),
                         ("fan", 1022.0))
        self.assertEqual(len(snapshot.readings["thermal_zone"]), 2)
        # lo, all-zero, locally administered (docker, tap), and repeated MACs are left out.
        self.assertEqual(snapshot.macs, ["00005e005311", "00005e005312"])
        self.assertEqual(snapshot.nodename, "lab-node-1")

    def test_repeated_labels_name_their_chip(self):
        text = page("amd.prom") + 'node_hwmon_sensor_label{chip="pci0000:00_0000:00:18_3",label="Composite",sensor="temp3"} 1\n'
        hwmon = readings(exporter.parse(text))
        self.assertEqual(hwmon["nvme_nvme0/temp1"]["display"], "Composite · nvme")
        self.assertEqual(hwmon["pci0000:00_0000:00:18_3/temp3"]["display"], "Composite · k10temp")

    def test_not_a_metrics_page(self):
        self.assertIsNone(exporter.parse(page("login.html")))
        self.assertIsNone(exporter.parse(""))

    def test_missing_and_failed_collectors(self):
        self.assertEqual(exporter.parse(page("hwmon_missing.prom")).collectors, {"hwmon": None, "thermal_zone": True})
        self.assertEqual(exporter.parse(page("partial.prom")).collectors, {"hwmon": False, "thermal_zone": True})

    def test_label_escapes_and_out_of_range(self):
        text = ('node_scrape_collector_success{collector="hwmon"} 1\n'
                'node_hwmon_sensor_label{chip="c",label="A \\"quoted\\" one",sensor="temp1"} 1\n'
                'node_hwmon_temp_celsius{chip="c",sensor="temp1"} 40\n'
                'node_hwmon_temp_celsius{chip="c",sensor="temp2"} 400\n'
                'node_hwmon_temp_celsius{chip="c",sensor="temp3"} +Inf\n'
                'node_hwmon_temp_celsius{chip="c" broken} 1\n')
        hwmon = readings(exporter.parse(text))
        self.assertEqual(list(hwmon), ["c/temp1"])
        self.assertEqual(hwmon["c/temp1"]["label"], 'A "quoted" one')


class IncompletePageTests(unittest.TestCase):
    """A page that does not parse cleanly never erases or stops anything."""

    def test_malformed_hwmon_line_keeps_last_good_readings(self):
        first = exporter.apply_snapshot(None, exporter.parse(page("intel.prom")), NOW)
        broken = exporter.parse('node_scrape_collector_success{collector="hwmon"} 1\n'
                                'node_scrape_collector_success{collector="thermal_zone"} 1\n'
                                'node_hwmon_temp_celsius{chip="c",sensor="temp1"} warm\n'
                                'node_thermal_zone_temp{type="acpitz",zone="0"} 30\n')
        self.assertEqual((broken.collectors, broken.incomplete), ({"hwmon": False, "thermal_zone": True}, {"hwmon"}))
        outcome = exporter.Outcome(Target("http://m:9100/metrics", None, True, None), "read", snapshot=broken,
                                   requested_at=NOW + timedelta(seconds=30))
        state = exporter.settle(first, outcome, 20)
        hwmon = state["collectors"]["hwmon"]
        self.assertEqual((hwmon["available"], hwmon["error"], hwmon["sampled_at"]), (False, "hwmon incomplete", NOW.isoformat()))
        self.assertEqual(hwmon["readings"], first["collectors"]["hwmon"]["readings"])
        self.assertEqual(len(state["collectors"]["thermal_zone"]["readings"]), 1)

    def test_blank_lines_and_errors_stay_with_their_target(self):
        text = "   \n\t\n" + page("intel.prom")
        self.assertIsNotNone(exporter.parse(text))

        def fetcher(target, deadline):
            if "bad" in target.key:
                raise RuntimeError("boom")
            return text, None
        outcomes = {item.target.key: item for item in exporter.run_batch(
            [Target("http://bad:1/metrics", None, True, None), Target("http://good:1/metrics", None, True, None)],
            5, fetcher=fetcher)}
        self.assertEqual((outcomes["http://bad:1/metrics"].status, outcomes["http://bad:1/metrics"].error), ("failed", "error"))
        self.assertEqual(outcomes["http://good:1/metrics"].status, "read")


class DeadlineTests(unittest.TestCase):
    """The batch returns by its deadline; a request still running then is a failed read."""

    def test_in_flight_request_is_cut_off(self):
        def slow(target, deadline):
            time.sleep(0.3)
            return page("intel.prom"), None
        started = time.monotonic()
        outcomes = exporter.run_batch([Target("http://slow:1/metrics", None, True, None)], 0.05, fetcher=slow)
        self.assertLess(time.monotonic() - started, 0.2, "the batch does not wait for the slow request")
        self.assertEqual((outcomes[0].status, outcomes[0].error), ("failed", "deadline"))
        self.assertIsNotNone(outcomes[0].requested_at)
        time.sleep(0.35)  # Let the abandoned request finish and give back its slot.

    def test_late_result_is_refused(self):
        clock = {"t": 0.0}

        def late(target, deadline):
            clock["t"] = deadline + 1  # Finished, but after the deadline.
            return page("intel.prom"), None
        outcomes = exporter.run_batch([Target("http://late:1/metrics", None, True, None)], 5, fetcher=late,
                                      clock=lambda: clock["t"])
        self.assertEqual((outcomes[0].status, outcomes[0].error), ("failed", "deadline"))

    def test_parse_past_the_deadline_is_refused(self):
        clock = {"t": 0.0}
        real_parse = exporter.parse

        def slow_parse(text):
            clock["t"] = 10  # Fetched on time; parsing ran past the deadline.
            return real_parse(text)
        with patch.object(exporter, "parse", slow_parse):
            outcomes = exporter.run_batch([Target("http://m:1/metrics", None, True, None)], 5,
                                          fetcher=lambda target, deadline: (page("intel.prom"), None),
                                          clock=lambda: clock["t"])
        self.assertEqual((outcomes[0].status, outcomes[0].error), ("failed", "deadline"))


class CpuTests(unittest.TestCase):
    """The CPU reading comes from CPU evidence only."""

    def blocks(self, name):
        """Parse a fixture into collector blocks.

        Args:
            name: Fixture file name.

        Returns:
            dict: Its collector blocks.
        """
        snapshot = exporter.parse(page(name))
        return exporter.apply_snapshot(None, snapshot, NOW)["collectors"]

    def test_coretemp_package_wins_over_a_hotter_drive(self):
        found = exporter.cpu_temperature(self.blocks("intel.prom"))
        self.assertEqual((found["collector"], found["reading"]["label"], found["reading"]["value"]),
                         ("hwmon", "Package id 0", 58.0))

    def test_k10temp_uses_tctl_without_tdie(self):
        self.assertEqual(exporter.cpu_temperature(self.blocks("amd.prom"))["reading"]["label"], "Tctl")

    def test_hottest_socket_wins_at_the_best_level(self):
        text = ('node_scrape_collector_success{collector="hwmon"} 1\n'
                + "".join(f'node_hwmon_chip_names{{chip="k{n}",chip_name="k10temp"}} 1\n'
                          f'node_hwmon_sensor_label{{chip="k{n}",label="Tdie",sensor="temp2"}} 1\n'
                          f'node_hwmon_temp_celsius{{chip="k{n}",sensor="temp2"}} {value}\n'
                          f'node_hwmon_sensor_label{{chip="k{n}",label="Tctl",sensor="temp1"}} 1\n'
                          f'node_hwmon_temp_celsius{{chip="k{n}",sensor="temp1"}} 99\n'
                          for n, value in ((0, 94), (1, 45))))
        blocks = exporter.apply_snapshot(None, exporter.parse(text), NOW)["collectors"]
        found = exporter.cpu_temperature(blocks)["reading"]
        self.assertEqual((found["label"], found["value"]), ("Tdie", 94.0))

    def test_thermal_zone_only_machine(self):
        found = exporter.cpu_temperature(self.blocks("thermal_only.prom"))
        self.assertEqual((found["collector"], found["reading"]["value"]), ("thermal_zone", 52.5))

    def test_no_cpu_evidence(self):
        blocks = self.blocks("amd.prom")
        blocks["hwmon"]["readings"] = [item for item in blocks["hwmon"]["readings"] if item["chip_name"] == "nvme"]
        self.assertIsNone(exporter.cpu_temperature(blocks))


class StateTests(unittest.TestCase):
    """Each collector keeps its own time and state."""

    def test_partial_read_keeps_old_hwmon_time(self):
        first = exporter.apply_snapshot(None, exporter.parse(page("intel.prom")), NOW)
        later = NOW + timedelta(minutes=5)
        second = exporter.apply_snapshot(first, exporter.parse(page("partial.prom")), later)
        hwmon, zones = second["collectors"]["hwmon"], second["collectors"]["thermal_zone"]
        self.assertEqual(hwmon["sampled_at"], NOW.isoformat())
        self.assertEqual((hwmon["available"], hwmon["error"]), (False, "hwmon not collected"))
        self.assertEqual(hwmon["readings"], first["collectors"]["hwmon"]["readings"])
        self.assertEqual((zones["sampled_at"], zones["available"], len(zones["readings"])), (later.isoformat(), True, 1))
        self.assertFalse(exporter.block_current(hwmon, 20, later))
        self.assertTrue(exporter.block_current(zones, 20, later))

    def test_successful_empty_read_replaces_readings(self):
        first = exporter.apply_snapshot(None, exporter.parse(page("intel.prom")), NOW)
        empty = exporter.parse('node_scrape_collector_success{collector="hwmon"} 1\n'
                               'node_scrape_collector_success{collector="thermal_zone"} 1\n')
        second = exporter.apply_snapshot(first, empty, NOW + timedelta(seconds=30))
        self.assertEqual(second["collectors"]["hwmon"]["readings"], [])
        self.assertTrue(second["collectors"]["hwmon"]["available"])

    def test_failure_keeps_last_known(self):
        first = exporter.apply_snapshot(None, exporter.parse(page("intel.prom")), NOW)
        failed = exporter.apply_failure(first, "timeout")
        for name in exporter.COLLECTORS:
            self.assertEqual(failed["collectors"][name]["sampled_at"], NOW.isoformat())
            self.assertEqual((failed["collectors"][name]["available"], failed["collectors"][name]["error"]),
                             (False, "timeout"))
        self.assertEqual(exporter.apply_failure(None, "connection")["collectors"]["hwmon"]["readings"], [])

    def test_freshness_window(self):
        block = {"available": True, "sampled_at": NOW.isoformat(), "readings": []}
        self.assertTrue(exporter.block_current(block, 20, NOW + timedelta(seconds=89)))
        self.assertFalse(exporter.block_current(block, 20, NOW + timedelta(seconds=91)))
        self.assertTrue(exporter.block_current(block, 60, NOW + timedelta(seconds=179)))
        self.assertFalse(exporter.block_current(block, 60, NOW + timedelta(seconds=181)))


class TargetKeyTests(unittest.TestCase):
    """Exporter URLs normalize to one key; unsafe forms are refused."""

    def test_forms(self):
        self.assertEqual(exporter.target_key("http://Host.Example:9100"), "http://host.example:9100/metrics")
        self.assertEqual(exporter.target_key("https://host.example/metrics"), "https://host.example:443/metrics")
        self.assertEqual(exporter.target_key("http://192.0.2.10:9100/m"), "http://192.0.2.10:9100/m")
        for bad in ("ftp://host", "http://user:pw@host:9100", "http://host:9100/?a=1", "http://host#x", "http://"):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                exporter.target_key(bad)


class BatchTests(unittest.TestCase):
    """One deadline for the batch, least recently read first."""

    def test_starved_target_leads_the_next_batch(self):
        """Four hanging exporters ahead of a healthy one: it is read by the second poll."""
        clock = {"t": 0.0}
        healthy = "http://healthy:9100/metrics"

        def fetcher(target, deadline):
            if target.key == healthy:
                return page("intel.prom"), None
            time.sleep(0.05)  # All four start together, then hang past the deadline.
            clock["t"] = max(clock["t"], deadline)
            return None, "timeout"

        targets = {f"http://slow{n}:9100/metrics": f"2026-01-01T11:58:0{n}+00:00" for n in range(4)}
        targets[healthy] = "2026-01-01T11:59:00+00:00"
        stamps = iter(NOW + timedelta(seconds=n) for n in range(100))
        history = []
        for _round in range(2):
            batch = [Target(key, None, True, requested) for key, requested in targets.items()]
            outcomes = exporter.run_batch(batch, 4, fetcher=fetcher, clock=lambda: clock["t"], now=lambda: next(stamps))
            for outcome in outcomes:
                if outcome.status != "deferred":
                    targets[outcome.target.key] = outcome.requested_at.isoformat()
            history.append({outcome.target.key: outcome.status for outcome in outcomes}[healthy])
        self.assertEqual(history, ["deferred", "read"])

    def test_deferred_and_not_metrics(self):
        outcomes = exporter.run_batch([Target("http://a:1/metrics", None, True, None)], 0,
                                      fetcher=lambda target, deadline: (page("intel.prom"), None))
        self.assertEqual(outcomes[0].status, "deferred")
        self.assertIsNone(exporter.settle({"x": 1}, outcomes[0], 20))
        outcomes = exporter.run_batch([Target("http://a:1/metrics", None, True, None)], 5,
                                      fetcher=lambda target, deadline: (page("login.html"), None))
        self.assertEqual((outcomes[0].status, outcomes[0].error), ("failed", "not metrics"))
        state = exporter.settle(None, outcomes[0], 20)
        self.assertEqual((state["cadence_seconds"], state["url_host"], state["collectors"]["hwmon"]["error"]),
                         (20, "a", "not metrics"))


if __name__ == "__main__":
    unittest.main()
