import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import fans


class ThermalTests(unittest.TestCase):
    def test_sustained_elevation_and_immediate_escalation(self):
        a = fans.Advice()
        for t in range(0, 180, 30):
            self.assertIsNone(a.update("fair", t))
        self.assertEqual(a.update("fair", 180), "elevado")
        self.assertEqual(a.update("serious", 210), "serio")
        self.assertEqual(a.update("critical", 240), "crítico")
        self.assertIsNone(a.update("critical", 270))
        a.update("nominal", 300)
        self.assertEqual(a.update("serious", 330), "serio")

    def test_missing_data_does_not_count_as_sustained(self):
        a = fans.Advice(wait=60)
        a.update("fair", 0)
        a.update("fair", 30)
        self.assertIsNone(a.update("fair", 120))
        a.update("unknown", 150)
        self.assertIsNone(a.update("fair", 180))
        self.assertIsNone(a.update("fair", 210))
        self.assertEqual(a.update("fair", 240), "elevado")

    def test_freshness_machine_identity_and_invalid_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "M5.json"
            fans.publish(p, "M5", "nominal", 20)
            self.assertEqual(fans.load(p, "M5", 109, 90), ("nominal", 20))
            self.assertEqual(fans.load(p, "M5", 110, 90), ("unknown", None))
            self.assertEqual(fans.load(p, "M2", 20, 90), ("unknown", None))
            self.assertEqual(fans.load(p, "M5", 19, 90), ("unknown", None))
            p.write_text(json.dumps({"version": 1, "machine": "M5",
                                     "state": "nominal", "unix": float("nan")}))
            self.assertEqual(fans.load(p, "M5", 60, 90), ("unknown", None))
            p.write_text("[")
            self.assertEqual(fans.load(p, "M5", 60, 90), ("unknown", None))

    def test_unmounted_share_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            with self.assertRaisesRegex(SystemExit, "no está montado"):
                fans.sample(SimpleNamespace(directory=p, mount=p, machine="M2"))
            self.assertEqual(list(p.iterdir()), [])

    def test_chip_mismatch_and_unknown_fail_closed(self):
        with patch("fans.hardware_chip", return_value="Apple M5 Max"):
            fans.require_machine("M5")
            with self.assertRaisesRegex(SystemExit, "Apple M2 Pro"):
                fans.require_machine("M2")
        with patch("fans.hardware_chip", return_value=None):
            with self.assertRaisesRegex(SystemExit, "no identificado"):
                fans.probe(SimpleNamespace(binary=Path("/tmp/uhubctl")))

    def test_chip_can_be_read_without_hostname(self):
        import subprocess
        rows = {"SPHardwareDataType": [{"chip_type": "Apple M2 Pro",
                                       "machine_name": "MacM5"}]}
        with patch("fans.subprocess.run", side_effect=[
                subprocess.CalledProcessError(1, "sysctl"),
                SimpleNamespace(stdout=json.dumps(rows))]):
            self.assertEqual(fans.hardware_chip(), "Apple M2 Pro")

    def test_probe_invokes_only_verified_binary_without_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "uhubctl"
            p.touch()
            with patch("fans.hardware_chip", return_value="Apple M2 Pro"), \
                    patch("fans.subprocess.run") as run, contextlib.redirect_stderr(io.StringIO()):
                run.return_value.returncode = 0
                self.assertEqual(fans.probe(SimpleNamespace(binary=p)), 0)
                run.assert_called_once_with([str(p)], timeout=12)


if __name__ == "__main__":
    unittest.main()
