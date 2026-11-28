import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import fanctl
import fans
import policy
import routes
from test_routes import FakeUhubctl, LeaseDevice, authorization, listing, route

CONFIG = json.loads((Path(__file__).parent / "fanctl.example.json").read_text())
LIMITS = {name: policy.Limits(dict(CONFIG["machines"]["M5"], min_on_s=0, min_off_s=0))
          for name in fanctl.NAMES}                 # ON fair 180 s, OFF nominal 300 s


class Rig:
    """Supervisor con lecturas, anulación y binario simulados."""

    def __init__(self, live=("M5", "M2"), fake=None, device=None, history=None, start=0):
        self.state = {"M5": "nominal", "M2": "nominal"}
        self.keep = {"M5": False, "M2": False}
        self.fake = fake or FakeUhubctl()
        self.route = (routes.LeaseRoute(device, "S123", {"M5": 1, "M2": 2}, 90)
                      if device else route(self.fake))
        self.t = start
        self.sup = fanctl.Supervisor(LIMITS, lambda m, now: self.state[m], lambda: self.keep,
                                     self.route, live, start, history)

    def run(self, seconds, **state):
        self.state.update(state)
        for _ in range(seconds // 30):
            result = self.sup.tick(self.t)
            self.t += 30
        return result

    def cool_down(self):
        result = self.run(330)
        assert all(s.want == "off" for s in result.values()), result
        return result


class SimulationTests(unittest.TestCase):
    def test_simulation_decides_but_never_sends_an_order(self):
        rig = Rig(live=())
        result = rig.cool_down()
        rig.run(600, M5="critical")
        rig.sup.failsafe()
        self.assertEqual(rig.fake.actions(), [])
        self.assertEqual(result["M5"].mode, "simulación")
        self.assertEqual(result["M5"].physical, fanctl.P_SIM)
        self.assertIsNone(result["M5"].command)

    def test_only_the_authorized_channel_is_live(self):
        rig = Rig(live=("M2",))
        result = rig.cool_down()
        self.assertEqual([c[5] for c in rig.fake.actions()], ["2"])
        self.assertEqual((result["M5"].mode, result["M2"].mode), ("simulación", "real"))


class LiveTests(unittest.TestCase):
    def test_thresholds_drive_one_order_per_transition(self):
        rig = Rig()
        result = rig.cool_down()
        self.assertEqual(sorted(c[5:] for c in rig.fake.actions()),
                         [["1", "-a", "off"], ["2", "-a", "off"]])
        self.assertIn("inferido de la prueba física, no medido", result["M5"].physical)
        rig.run(150, M5="fair")
        self.assertEqual(len(rig.fake.actions()), 2)            # aún sin estabilidad
        result = rig.run(60)
        self.assertEqual(rig.fake.actions()[-1][5:], ["1", "-a", "on"])
        self.assertEqual((result["M5"].want, result["M2"].want), ("on", "off"))
        rig.run(600)
        self.assertEqual(len(rig.fake.actions()), 3)            # sin órdenes repetidas

    def test_lost_wifi_reading_requests_on_and_never_off(self):
        rig = Rig()
        rig.cool_down()
        before = len(rig.fake.actions())
        result = rig.run(3600, M5="unknown")
        new = rig.fake.actions()[before:]
        self.assertEqual(new, [routes.command("/opt/uhubctl", "2-1.4.3", 1, "on")])
        self.assertEqual(result["M5"].reason, policy.R_LOST)
        self.assertEqual(fans.LABEL[result["M5"].level], "sin datos")
        self.assertEqual(result["M2"].want, "off")              # la otra Mac no se afecta

    def test_lost_reading_with_unreachable_port_sends_nothing_and_shows_unknown(self):
        rig = Rig()
        rig.cool_down()
        before = len(rig.fake.actions())
        rig.fake.fail = True                                     # controlador perdido
        result = rig.run(900, M5="unknown", M2="unknown")
        self.assertEqual(rig.fake.actions()[before:], [])
        for status in result.values():
            self.assertEqual(status.want, "on")
            self.assertIsNone(status.logical)
            self.assertTrue(status.physical.startswith("desconocido"))
        rig.fake.fail = False                                    # vuelve: pide ON
        rig.run(30)
        self.assertEqual(sorted(c[5:] for c in rig.fake.actions()[before:]),
                         [["1", "-a", "on"], ["2", "-a", "on"]])

    def test_topology_change_blocks_every_order_including_off(self):
        for text in (listing(fan_location="2-1.4.2"),
                     listing(p3="0103 power enable connect [0781:5583 SanDisk SSD]"),
                     listing(fan=routes.re.sub("0608", "0610", listing.__defaults__[1]))):
            rig = Rig()
            rig.fake.text = text
            result = rig.run(900)                                # frío: querría apagar
            self.assertEqual(rig.fake.actions(), [], text)
            self.assertEqual(result["M5"].want, "off")
            self.assertTrue(result["M5"].physical.startswith("desconocido ("))
            self.assertEqual(rig.sup.failsafe(), [])
            self.assertEqual(rig.fake.actions(), [])

    def test_second_barrier_refuses_off_without_fresh_reading(self):
        fake = FakeUhubctl()
        r = route(fake)
        stale_off = policy.Decision("off", "política defectuosa", False)
        status = fanctl.actuate(r, r.probe(), True, "M5", stale_off, "unknown")
        self.assertEqual((status.want, fake.actions()), ("on", []))
        fake.power[1] = False
        fanctl.actuate(r, r.probe(), True, "M5", stale_off, "unknown")
        self.assertEqual(fake.actions()[0][7], "on")

    def test_unconfirmed_order_is_shown_as_unknown(self):
        rig = Rig(fake=FakeUhubctl(obey=False))
        result = rig.cool_down()
        self.assertEqual(result["M5"].physical, fanctl.P_UNCONFIRMED)

    def test_resuming_after_controller_pause_asks_for_on_before_recounting(self):
        rig = Rig()
        rig.cool_down()
        rig.t += 3600
        result = rig.run(30)
        self.assertEqual([s.want for s in result.values()], ["on", "on"])
        self.assertEqual(rig.fake.power, {1: True, 2: True})

    def test_simulated_hub_does_not_restore_on_when_controller_stops(self):
        rig = Rig()
        rig.cool_down()
        rig.t += 3600
        # No tick/finally after an ungraceful stop: this hub has no autonomous watchdog.
        self.assertEqual(rig.fake.power, {1: False, 2: False})

    def test_manual_override_turns_on_and_holds(self):
        rig = Rig()
        rig.cool_down()
        rig.keep["M5"] = True
        result = rig.run(1800)
        self.assertEqual((result["M5"].want, result["M5"].reason), ("on", policy.R_OVERRIDE))
        self.assertEqual(rig.fake.power, {1: True, 2: False})

    def test_exit_requests_on_for_reachable_live_ports(self):
        rig = Rig()
        rig.cool_down()
        self.assertEqual(rig.sup.failsafe(), ["M2", "M5"])
        self.assertEqual(rig.fake.power, {1: True, 2: True})

    def test_lease_route_renews_off_and_fails_on_when_host_stops(self):
        device = LeaseDevice()
        rig = Rig(device=device)
        for _ in range(11):
            device.now = rig.t
            result = rig.run(30)
        self.assertEqual(result["M5"].physical, "apagado (medido por el controlador)")
        renewals = device.lines.count("OFF 1 90")
        device.now = rig.t
        rig.run(30)
        self.assertEqual(device.lines.count("OFF 1 90"), renewals + 1)
        device.now = rig.t + 90                                  # el anfitrión murió
        self.assertEqual(device("ST?"), "ST 1 1")


class RestartTests(unittest.TestCase):
    def test_restart_requests_on_first_and_relearns_cooling(self):
        fake = FakeUhubctl(power={1: False, 2: False})            # quedaron apagados
        rig = Rig(fake=fake, start=50_000)
        result = rig.run(30)
        self.assertEqual(sorted(c[5:] for c in fake.actions()),
                         [["1", "-a", "on"], ["2", "-a", "on"]])
        self.assertEqual(result["M5"].want, "on")
        rig.run(270)
        self.assertEqual(len(fake.actions()), 2)
        rig.run(30)
        self.assertEqual(fake.power, {1: False, 2: False})

    def test_state_files_survive_restart_and_corruption_is_conservative(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, over = Path(tmp) / "state.json", Path(tmp) / "override.json"
            self.assertEqual(fanctl.load_history(state, LIMITS, 9.0), {"M5": [], "M2": []})
            self.assertEqual(fanctl.read_overrides(over), {"M5": False, "M2": False})
            fanctl.write_json(state, {"off_history": {"M5": [1, 2], "M2": []}})
            self.assertEqual(fanctl.load_history(state, LIMITS, 9.0)["M5"], [1.0, 2.0])
            for bad in ("[", "{}", '{"off_history": {"M5": ["x"], "M2": []}}'):
                state.write_text(bad)
                self.assertEqual(fanctl.load_history(state, LIMITS, 9.0),
                                 {"M5": [9.0] * 4, "M2": [9.0] * 4}, bad)
            for bad in ("[", '{"version": 1, "keep_on": {"M5": false}}',
                        '{"version": 1, "keep_on": {"M5": 0, "M2": 0}}'):
                over.write_text(bad)
                self.assertEqual(fanctl.read_overrides(over), {"M5": True, "M2": True}, bad)

    def test_exhausted_history_after_restart_keeps_fan_on(self):
        rig = Rig(history={"M5": [0.0] * 4, "M2": []}, start=10)
        result = rig.run(900)
        self.assertEqual((result["M5"].want, result["M5"].reason), ("on", policy.R_CYCLE))
        self.assertEqual(result["M2"].want, "off")


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        patcher = patch("fanctl.STATE_DIR", self.dir / "state")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.binary = self.dir / "uhubctl"
        self.binary.write_bytes(b"binario de prueba")
        self.auth = authorization()
        self.auth["uhubctl_sha256"] = routes.sha256(self.binary)
        self.auth_path = self.dir / "autorizacion.json"
        self.config_path = self.dir / "config.json"
        self.save()

    def save(self, **config):
        self.auth_path.write_text(json.dumps(self.auth))
        base = dict(CONFIG, share_directory=str(self.dir), share_mount=None,
                    uhubctl_binary=str(self.binary), authorization_file=str(self.auth_path))
        self.config_path.write_text(json.dumps(dict(base, **config)))

    def cli(self, *argv, fake=None, chip="Apple M2 Pro"):
        fake = fake or FakeUhubctl()
        out, err = io.StringIO(), io.StringIO()
        with patch("fans.hardware_chip", return_value=chip), \
                patch("fans.thermal", return_value="nominal"), \
                patch("routes.subprocess.run", fake), patch("fanctl.subprocess.run", fake), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = fanctl.main([*argv, "--config", str(self.config_path)]
                                   if argv[0] not in ("override", "status") else list(argv))
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue() + err.getvalue(), fake

    def token(self):
        return fanctl.load_authorization(str(self.auth_path))[3]

    def test_run_defaults_to_simulation_even_with_full_authorization(self):
        code, text, fake = self.cli("run", "--once")
        self.assertEqual(code, 0)
        self.assertIn("simulación (no se acciona ningún puerto)", text)
        self.assertEqual(fake.calls, [])

    def test_real_mode_is_blocked_even_with_complete_authorization(self):
        for flags in (["--live"], ["--live", "--confirm", self.token()],
                      ["--confirm", self.token()]):
            code, _, fake = self.cli("run", "--once", *flags)
            self.assertIn("esta versión sólo simula", str(code))
            self.assertEqual(fake.calls, [])
        self.assertFalse((self.dir / "state").exists())

    def test_wrong_machine_refuses_before_any_usb_access(self):
        code, _, fake = self.cli("run", "--once", chip="Apple M5 Max")
        self.assertIn("requiere Apple M2 Pro", str(code))
        code, text, fake2 = self.cli("diagnose", chip="Apple M5 Max")
        self.assertEqual((code, fake.calls, fake2.calls), (2, [], []))

    def test_diagnose_is_read_only_and_does_not_print_a_key(self):
        code, text, fake = self.cli("diagnose")
        self.assertEqual(code, 0)
        self.assertEqual(fake.calls, [[str(self.binary)]])
        self.assertNotIn(self.token(), text)
        self.assertIn("no acredita 5 V", text)
        self.assertIn("Grados: no disponibles", text)

    def test_diagnose_candidate_never_prints_commands(self):
        self.save(authorization_file=None)
        code, text, fake = self.cli("diagnose", "--candidate", "2-1.4.3", "--dock", "2-1.4",
                                    "--ports", "M5=1,M2=2")
        self.assertEqual(code, 0)
        self.assertEqual(fake.calls, [[str(self.binary)]])
        self.assertNotIn("-a off", text)
        self.assertIn("ni habilita accionamiento", text)
        for candidate, ports in (("2-1.4", "M5=1,M2=2"), ("2-1.4.3", "M5=1,M2=1"),
                                 ("2-1.4.2", "M5=1,M2=2")):
            code, text, fake = self.cli("diagnose", "--candidate", candidate, "--dock",
                                        "2-1.4", "--ports", ports)
            self.assertEqual(code, 2, candidate)
            self.assertNotIn("-a off", text)
            self.assertEqual(fake.actions(), [])

    def test_override_command_persists_and_clears(self):
        self.cli("override", "--machine", "M5", "--keep-on")
        path = self.dir / "state" / "fanctl-override.json"
        self.assertEqual(fanctl.read_overrides(path), {"M5": True, "M2": False})
        self.cli("override", "--machine", "all", "--clear")
        self.assertEqual(fanctl.read_overrides(path), {"M5": False, "M2": False})

    def test_bad_config_is_rejected(self):
        for change in ({"route": "permiso"}, {"controller": "M9"}, {"tick_s": 1},
                       {"uhubctl_binary": "uhubctl"}, {"machines": {}}):
            self.save(**change)
            code, _, fake = self.cli("run", "--once")
            self.assertIn("Configuración inválida", str(code), change)
            self.assertEqual(fake.calls, [])
        self.save(share_mount=str(self.dir))
        code, _, _ = self.cli("run", "--once")
        self.assertIn("debe ser local", str(code))

    def test_replay_runs_anywhere_without_usb(self):
        scenario = Path(__file__).parent / "fanctl.scenario.json"
        code, text, fake = self.cli("replay", "--scenario", str(scenario))
        self.assertEqual((code, fake.calls), (0, []))
        self.assertIn("lectura perdida: encendido por seguridad", text)


if __name__ == "__main__":
    unittest.main()
