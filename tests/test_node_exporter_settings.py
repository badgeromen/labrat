# Copyright 2026 LabRat contributors
# SPDX-License-Identifier: Apache-2.0

"""Check the node_exporter settings: the standalone form, Proxmox's exporter fields, and the connection test."""

from pathlib import Path
import unittest
from unittest.mock import patch

from labrat.collector import exporter
from labrat.integrations import IntegrationError, candidate, test_connection

FIXTURES = Path(__file__).parent / "fixtures" / "node_exporter"


def form(**changes):
    """Build a standalone node_exporter submission.

    Args:
        **changes: Fields to add or override.

    Returns:
        dict: The form.
    """
    return {"kind": "node_exporter", "is_new": "1", "display_name": "Lab machines",
            "targets": "http://m1.example:9100\n\n  http://M1.example:9100/metrics \nhttps://m2.example",
            "username": "", "password": "", "interval_seconds": "20", "tls_mode": "verify", "ca_bundle": "", **changes}


class StandaloneFormTests(unittest.TestCase):
    """A target list instead of one controller address."""

    def test_targets_and_interval(self):
        kind, name, settings, is_new = candidate(form(), {})
        self.assertEqual((kind, name, is_new), ("node_exporter", "lab-machines", True))
        self.assertNotIn("url", settings)
        self.assertEqual(settings["targets"], ["http://m1.example:9100", "http://M1.example:9100/metrics", "https://m2.example"])
        self.assertEqual(settings["interval_seconds"], 20)
        self.assertEqual(candidate(form(interval_seconds="0"), {})[2]["interval_seconds"], 0, "0 means full scans only")
        for bad in ({"interval_seconds": "5"}, {"targets": ""}, {"targets": "http://user:pw@m1.example:9100"},
                    {"targets": "ftp://m1.example"}):
            with self.subTest(bad=bad), self.assertRaises(IntegrationError):
                candidate(form(**bad), {})

    def test_saved_password_only_for_the_same_targets(self):
        saved = {"integrations": {"node_exporter": {"lab": {"display_name": "Lab", "targets": ["http://m1.example:9100"],
                                                            "username": "reader", "password": "test-secret"}}}}
        same = form(is_new="0", name="lab", display_name="Lab", targets="http://m1.example:9100", username="reader")
        self.assertEqual(candidate(same, saved)[2]["password"], "test-secret")
        moved = dict(same, targets="http://elsewhere.example:9100")
        self.assertNotIn("password", candidate(moved, saved)[2], "a new target never inherits the secret")


class ProxmoxFieldTests(unittest.TestCase):
    """The Proxmox form's exporter group is validated by the collector's reader."""

    def proxmox(self, **changes):
        """Build a Proxmox submission.

        Args:
            **changes: Fields to add or override.

        Returns:
            dict: The form.
        """
        return {"kind": "proxmox", "is_new": "1", "display_name": "Cluster", "url": "https://pve.example:8006",
                "token_id": "reader@pve!inventory", "token_secret": "test-secret", "tls_mode": "verify", "ca_bundle": "",
                "exporter_enabled": "1", "exporter_scheme": "https", "exporter_port": "9100",
                "exporter_tls": "accept_self_signed", **changes}

    def test_exporter_fields(self):
        settings = candidate(self.proxmox(), {})[2]
        self.assertEqual((settings["exporter_enabled"], settings["exporter_scheme"], settings["exporter_port"],
                          settings["exporter_tls"]), (True, "https", 9100, "accept_self_signed"))
        self.assertFalse(candidate(self.proxmox(exporter_enabled=""), {})[2]["exporter_enabled"])
        for bad in ({"exporter_port": "0"}, {"exporter_ca_bundle": "relative/ca.pem"}):
            with self.subTest(bad=bad), self.assertRaises(IntegrationError):
                candidate(self.proxmox(**bad), {})


class ConnectionTestTests(unittest.TestCase):
    """The test reads the first target once and reports safely."""

    def run_test(self, body, error=None):
        """Test a connection with a scripted exporter.

        Args:
            body: The page the exporter answers with.
            error: A failure kind instead.

        Returns:
            tuple[bool, str]: The result.
        """
        real = exporter.run_batch
        with patch.object(exporter, "run_batch", lambda targets, deadline: real(
                targets, deadline, fetcher=lambda target, _deadline: (body, error))):
            return test_connection("node_exporter", candidate(form(), {})[2])

    def test_results(self):
        ok, message = self.run_test((FIXTURES / "intel.prom").read_text())
        self.assertTrue(ok)
        self.assertIn("7 temperature sensors", message)
        self.assertEqual(self.run_test((FIXTURES / "login.html").read_text()),
                         (False, "That address did not answer with node_exporter metrics."))
        self.assertEqual(self.run_test(None, "http 401"), (False, "The exporter refused the credentials."))


if __name__ == "__main__":
    unittest.main()
