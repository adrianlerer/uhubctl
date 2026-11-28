import base64
from concurrent.futures import ThreadPoolExecutor
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import fanctl
import panel_server

KEY = "X" * 43


class PanelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        p = patch.object(fanctl, "STATE_DIR", self.root)
        p.start()
        self.addCleanup(p.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          panel_server.handler(KEY, "https://m2.private.ts.net"))
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .04})
        thread.start()

        def stop():
            self.server.shutdown()
            self.server.server_close()
            thread.join()
        self.addCleanup(stop)

    def call(self, path, payload=None, auth=True, origin=None, host=None):
        headers = {}
        if auth:
            headers["Authorization"] = "Basic " + base64.b64encode(f"panel:{KEY}".encode()).decode()
        if origin:
            headers["Origin"] = origin
        if host:
            headers["Host"] = host
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=2)
        try:
            if payload is None:
                conn.request("GET", path, headers=headers)
            else:
                headers["Content-Type"] = "application/json"
                conn.request("POST", path, json.dumps(payload), headers=headers)
            resp = conn.getresponse()
            return resp.status, resp.read(), resp.getheader("Cache-Control")
        finally:
            conn.close()

    def test_auth_host_and_no_caches(self):
        self.assertEqual(self.call("/api/status", auth=False)[0], 401)
        self.assertEqual(self.call("/api/status", host="public.example")[0], 403)
        code, html, cache = self.call("/")
        self.assertEqual((code, cache), (200, "no-store"))
        self.assertIn(b"M2 Pro", html)
        self.assertIn(b"M5 Max", html)
        self.assertEqual(self.call("/../../panel.key")[0], 404)

    def test_fresh_and_stale_snapshots_are_distinct(self):
        state = self.root / "fanctl-state.json"
        rows = {m:{"machine":m,"level":"fair","mode":"simulación","want":"on","reason":"estado"}
                for m in ("M2", "M5")}
        fanctl.write_json(state, {"version":1, "saved":time.time(), "tick_s":30, "status":rows})
        response = json.loads(self.call("/api/status")[1])
        self.assertFalse(response["physical_control"])
        self.assertEqual([r["state"] for r in response["machines"]], ["fair", "fair"])
        self.assertTrue(all(r["fan"] is None and r["celsius"] is None for r in response["machines"]))
        fanctl.write_json(state, {"version":1, "saved":time.time()-75, "tick_s":30, "status":rows})
        response = json.loads(self.call("/api/status")[1])
        self.assertIsNone(response["saved"])
        self.assertTrue(all(r["state"] is None and r["decision"] is None for r in response["machines"]))

    def test_untrusted_origin_and_physical_orders_are_rejected(self):
        payload = {"machine":"M2", "keep_on":True}
        for origin in (None, "null", "https://public.example"):
            self.assertEqual(self.call("/api/override", payload, origin=origin)[0], 403)
        self.assertEqual(self.call("/api/override", dict(payload, physical=True),
                                   origin="https://m2.private.ts.net")[0], 400)
        self.assertFalse((self.root / "fanctl-override.json").exists())

    def test_private_clients_share_preferences_and_never_touch_usb(self):
        remote = "https://m2.private.ts.net"
        local = f"http://127.0.0.1:{self.server.server_port}"
        with patch("fanctl.routes.UhubctlRoute", side_effect=AssertionError("no USB")):
            with ThreadPoolExecutor(2) as workers:
                sends = [workers.submit(self.call, "/api/override", {"machine":m, "keep_on":True},
                         origin=origin) for m, origin in (("M2", local), ("M5", remote))]
                self.assertEqual([x.result()[0] for x in sends], [200, 200])
            rows = json.loads(self.call("/api/status")[1])["machines"]
            self.assertTrue(all(r["keep_on"] for r in rows))
            self.assertEqual(self.call("/api/override", {"machine":"M5", "keep_on":False}, origin=remote)[0], 200)
            rows = {r["id"]:r for r in json.loads(self.call("/api/status")[1])["machines"]}
            self.assertTrue(rows["M2"]["keep_on"])
            self.assertFalse(rows["M5"]["keep_on"])

    def test_key_is_exclusive_private_and_not_a_symlink(self):
        key = self.root / "key"
        panel_server.init_key(key)
        self.assertEqual(len(panel_server.load_key(key)), 43)
        with self.assertRaises(FileExistsError):
            panel_server.init_key(key)
        link = self.root / "link"
        link.symlink_to(key)
        with self.assertRaises(OSError):
            panel_server.load_key(link)
        key.chmod(0o644)
        with self.assertRaises(ValueError):
            panel_server.load_key(key)

    def test_cpu_sensor_is_only_m2_and_expires(self):
        path = self.root / "fanctl-state.json"
        now = time.time()
        data = {"version":1, "saved":now, "status":{}, "m2_only":True,
                "cpu_c_m2":47.25, "cpu_source_m2":"macmon"}
        fanctl.write_json(path, data)
        snap = panel_server.snapshot(now)
        self.assertTrue(snap["m2_only"])
        self.assertEqual({row["id"]:row["celsius"] for row in snap["machines"]},
                         {"M5":None,"M2":47.25})
        self.assertIsNone(panel_server.snapshot(now+100)["machines"][1]["celsius"])

    def test_macmon_samples_only_one_value_and_rejects_invalid(self):
        with patch("fanctl.subprocess.run") as invoke:
            for val, expected in ((42.2,42.2), (None,None), (0,None), (True,None), (121,None)):
                invoke.return_value.stdout = json.dumps({"temp":{"cpu_temp_avg":val}})
                self.assertEqual(fanctl.read_cpu_c(Path("/opt/bin/macmon")), expected)
            self.assertEqual(invoke.call_args.args[0], ["/opt/bin/macmon","pipe","-s","1","-i","500"])

    def test_m2_only_never_accesses_smb(self):
        read = fanctl.make_reader({"controller":"M2", "share_directory":"/Volumes/SMB",
                                   "share_mount":"/Volumes/SMB"}, True)
        with patch("fans.thermal", return_value="nominal"), patch("fans.load") as load, patch("fanctl.os.path.ismount") as mount:
            self.assertEqual(read("M2", 0), "nominal")
            self.assertEqual(read("M5", 0), "unknown")
            load.assert_not_called()
            mount.assert_not_called()
