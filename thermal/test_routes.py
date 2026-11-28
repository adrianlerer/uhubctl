import copy
import subprocess
import unittest
from types import SimpleNamespace
import routes

FAN = "05e3:0608 GenesysLogic USB2.0 Hub, USB 2.00, 4 ports, ppps"
DOCK = "2109:2817 VIA Labs, Inc. USB2.0 Hub, USB 2.10, 4 ports, ppps"


def listing(fan_location="2-1.4.3", fan=FAN, p1="0100 power", p2="0100 power",
            p3="0100 power", extra=""):
    return (f"Current status for hub 2-1.4 [{DOCK}]\n"
            "  Port 1: 0503 power highspeed enable connect [0bda:8153 Realtek USB LAN 0001]\n"
            "  Port 2: 0100 power\n"
            f"  Port 3: 0503 power highspeed enable connect [{fan}]\n"
            "  Port 4: 0503 power highspeed enable connect [0781:5583 SanDisk SSD 1234]\n"
            f"Current status for hub {fan_location} [{fan}]\n"
            f"  Port 1: {p1}\n  Port 2: {p2}\n  Port 3: {p3}\n  Port 4: 0100 power\n" + extra)


def authorization():
    port = {"tested_on": "2026-12-01", "operator": "IAL", "vbus_cut_observed": True,
            "other_fan_unaffected": True, "on_restored_observed": True,
            "default_on_after_replug": True}
    return {"version": 1, "route": "uhubctl", "uhubctl_sha256": "a" * 64,
            "hub": {"location": "2-1.4.3", "description": FAN, "dock_location": "2-1.4",
                    "protected_locations": ["2-1.4", "2-1"], "exclusive_to_fans": True},
            "ports": {"M5": dict(port, port=1), "M2": dict(port, port=2)},
            "authorized_by": "IAL", "statement": routes.STATEMENT}


def gate(text, auth=None):
    return routes.check_topology(routes.parse_listing(text), auth or authorization())


class FakeUhubctl:
    """Simula el binario: registra cada invocación y responde como uhubctl 2.6."""

    def __init__(self, text=None, power=None, fail=False, obey=True):
        self.calls, self.text, self.fail, self.obey = [], text, fail, obey
        self.power = power or {1: True, 2: True}

    def __call__(self, argv, **_):
        self.calls.append(argv)
        if self.fail:
            raise subprocess.TimeoutExpired(argv, 12)
        if len(argv) == 1:
            ports = {n: "0100 power" if on else "0000 off" for n, on in self.power.items()}
            return SimpleNamespace(returncode=0, stdout=self.text or listing(
                p1=ports[1], p2=ports[2]))
        port, action = int(argv[5]), argv[7]
        before = "0100 power" if self.power[port] else "0000 off"
        if self.obey:
            self.power[port] = action == "on"
        after = "0100 power" if self.power[port] else "0000 off"
        return SimpleNamespace(returncode=0, stdout=(
            f"Current status for hub 2-1.4.3 [{FAN}]\n  Port {port}: {before}\n"
            f"Sent power {action} request\n"
            f"New status for hub 2-1.4.3 [{FAN}]\n  Port {port}: {after}\n"))

    def actions(self):
        return [c for c in self.calls if len(c) > 1]


def route(fake, auth=None):
    return routes.UhubctlRoute("/opt/uhubctl", auth or authorization(), run=fake,
                               digest=lambda _: "a" * 64)


class ParseTests(unittest.TestCase):
    def test_reads_power_bit_and_devices(self):
        hubs = routes.parse_listing(listing(p2="0000 off"))
        fan = hubs[1]
        self.assertEqual((fan.location, fan.nports, fan.lpsm), ("2-1.4.3", 4, "ppps"))
        self.assertEqual([fan.ports[n].power for n in (1, 2)], [True, False])
        self.assertTrue(hubs[0].ports[1].connected)
        self.assertFalse(fan.ports[1].connected)

    def test_unknown_output_invalidates_everything(self):
        for bad in ("garbage\n", "  Port 1: 0100 power\n",
                    "Current status for hub 2-1 [x, USB 2.00, 4 ports]\n",
                    listing(extra="  Port 4: 0100 power\n"),
                    listing(extra="  Port 9: zzzz\n")):
            with self.assertRaises(routes.ListingError, msg=bad):
                routes.parse_listing(bad)

    def test_status_without_power_or_off_word_is_unknown(self):
        self.assertIsNone(routes.parse_listing(listing(p1="0002 enable"))[1].ports[1].power)


class TopologyTests(unittest.TestCase):
    def test_tested_layout_passes_and_reports_logical_power(self):
        g = gate(listing(p2="0000 off"))
        self.assertEqual((g.ok, g.power, g.observed), (True, {"M5": True, "M2": False}, False))

    def test_hub_moved_to_another_dock_port_is_refused(self):
        g = gate(listing(fan_location="2-1.4.2"))
        self.assertFalse(g.ok)
        self.assertIn("no visible", g.problems[0])
        self.assertEqual(g.power, {})

    def test_different_hub_at_same_location_is_refused(self):
        g = gate(listing(fan=FAN.replace("0608", "0610")))
        self.assertIn("topología cambiada", " ".join(g.problems))

    def test_hub_without_per_port_switching_is_refused(self):
        ganged = FAN.replace("ppps", "ganged")
        auth = authorization()
        auth["hub"]["description"] = ganged
        self.assertIn("corte por puerto", " ".join(gate(listing(fan=ganged), auth).problems))

    def test_data_device_on_any_fan_hub_port_is_refused(self):
        g = gate(listing(p3="0103 power enable connect [046d:c52b Logitech Receiver]"))
        self.assertFalse(g.ok)
        self.assertIn("exclusivo", " ".join(g.problems))

    def test_indistinguishable_twin_hub_is_ambiguous(self):
        twin = f"Current status for hub 2-1.4.1 [{FAN}]\n" + "".join(
            f"  Port {n}: 0100 power\n" for n in range(1, 5))
        self.assertIn("ambiguo", " ".join(gate(listing(extra=twin)).problems))

    def test_hub_chained_below_fan_hub_is_refused(self):
        child = f"Current status for hub 2-1.4.3.4 [{DOCK}]\n" + "".join(
            f"  Port {n}: 0100 power\n" for n in range(1, 5))
        self.assertIn("colgado", " ".join(gate(listing(extra=child)).problems))

    def test_unreadable_port_is_refused(self):
        text = listing().rsplit("  Port 4", 1)[0]
        self.assertIn("todos los puertos", " ".join(gate(text).problems))

    def test_mapped_port_beyond_hub_is_refused(self):
        auth = authorization()
        auth["ports"]["M2"]["port"] = 7
        self.assertIn("no existe", " ".join(gate(listing(), auth).problems))


class AuthorizationTests(unittest.TestCase):
    def problems(self, edit, **kw):
        auth = authorization()
        edit(auth)
        return routes.authorization_problems(auth, **kw)

    def test_complete_authorization_has_no_problems(self):
        self.assertEqual(routes.authorization_problems(authorization()),
                         ([], {"M5": [], "M2": []}))

    def test_same_port_for_both_fans_is_ambiguous(self):
        general, _ = self.problems(lambda a: a["ports"]["M2"].update(port=1))
        self.assertIn("puerto ambiguo", " ".join(general))

    def test_dock_or_ancestor_can_never_be_the_target(self):
        for location in ("2-1.4", "2-1", "3-2.1"):
            general, _ = self.problems(lambda a: a["hub"].update(location=location))
            self.assertTrue(general, location)
        general, _ = self.problems(lambda a: a["hub"]["protected_locations"].append("2-1.4.3.2"))
        self.assertIn("protegida", " ".join(general))
        general, _ = self.problems(lambda a: a["hub"].update(protected_locations=[]))
        self.assertTrue(general)

    def test_each_port_needs_its_own_complete_physical_test(self):
        for field in routes.PORT_FIELDS + ("operator", "tested_on"):
            _, per = self.problems(lambda a: a["ports"]["M5"].update({field: False}))
            self.assertTrue(per["M5"], field)
            self.assertEqual(per["M2"], [])
        _, per = self.problems(lambda a: a["ports"].pop("M2"))
        self.assertEqual(per["M2"], ["sin puerto asignado"])

    def test_explicit_statement_exclusivity_and_binary_hash_required(self):
        for edit in (lambda a: a.update(statement="ok"), lambda a: a.pop("authorized_by"),
                     lambda a: a["hub"].update(exclusive_to_fans="sí"),
                     lambda a: a.update(uhubctl_sha256="abc"), lambda a: a.update(route="b")):
            self.assertTrue(self.problems(edit)[0])


class UhubctlRouteTests(unittest.TestCase):
    def test_command_shape_is_exact_hub_single_port_on_or_off(self):
        self.assertEqual(routes.command("/opt/uhubctl", "2-1.4.3", 2, "off"),
                         ["/opt/uhubctl", "-l", "2-1.4.3", "-e", "-p", "2", "-a", "off"])
        for location, port, action in (("2-1.4.3", 2, "cycle"), ("2-1.4.3", 2, "toggle"),
                                       ("2-1.4.3", "1-4", "off"), ("2-1.4.3", 0, "off"),
                                       ("2-1.4.3 -f", 1, "on"), ("", 1, "on"),
                                       ("2-1.4.3", True, "on")):
            with self.assertRaises(routes.Refused):
                routes.command("/opt/uhubctl", location, port, action)

    def test_probe_only_lists(self):
        fake = FakeUhubctl()
        self.assertTrue(route(fake).probe().ok)
        self.assertEqual(fake.calls, [["/opt/uhubctl"]])

    def test_apply_targets_only_the_mapped_port_and_confirms(self):
        fake = FakeUhubctl()
        r = route(fake)
        self.assertIs(r.apply("M2", "off", r.probe()), False)
        self.assertEqual(fake.actions(), [routes.command("/opt/uhubctl", "2-1.4.3", 2, "off")])
        self.assertEqual(fake.power, {1: True, 2: False})

    def test_apply_refuses_without_a_passing_gate(self):
        fake = FakeUhubctl(text=listing(fan_location="2-1.4.2"))
        r = route(fake)
        with self.assertRaises(routes.Refused):
            r.apply("M5", "on", r.probe())
        self.assertEqual(fake.actions(), [])

    def test_lost_controller_or_changed_binary_closes_the_gate(self):
        self.assertIn("no disponible", route(FakeUhubctl(fail=True)).probe().problems[0])
        changed = routes.UhubctlRoute("/opt/uhubctl", authorization(), run=FakeUhubctl(),
                                      digest=lambda _: "b" * 64)
        self.assertIn("no es el probado", changed.probe().problems[0])

    def test_hub_that_ignores_the_order_is_reported_as_not_confirmed(self):
        r = route(FakeUhubctl(obey=False))
        self.assertIs(r.apply("M5", "off", r.probe()), True)


class LeaseDevice:
    """Controlador propuesto: el apagado vence solo y la salida se mide."""

    def __init__(self):
        self.now, self.until, self.lines, self.dead = 0, {1: 0, 2: 0}, [], False

    def __call__(self, line):
        if self.dead:
            raise OSError("sin respuesta")
        self.lines.append(line)
        word = line.split()
        if line == "ID?":
            return "FAN2 1 S123"
        if line == "ST?":
            return "ST " + " ".join("0" if self.now < self.until[c] else "1" for c in (1, 2))
        self.until[int(word[1])] = self.now + int(word[2]) if word[0] == "OFF" else 0
        return "OK"


class LeaseRouteTests(unittest.TestCase):
    def setUp(self):
        self.device = LeaseDevice()
        self.route = routes.LeaseRoute(self.device, "S123", {"M5": 1, "M2": 2}, 90)

    def test_state_is_measured_and_off_expires_without_host(self):
        g = self.route.probe()
        self.assertEqual((g.ok, g.observed, g.power), (True, True, {"M5": True, "M2": True}))
        self.assertIs(self.route.apply("M5", "off", g), False)
        self.device.now = 89
        self.assertEqual(self.route.probe().power, {"M5": False, "M2": True})
        self.device.now = 90                       # el anfitrión dejó de renovar
        self.assertEqual(self.route.probe().power, {"M5": True, "M2": True})

    def test_wrong_or_silent_controller_closes_the_gate(self):
        other = routes.LeaseRoute(self.device, "S999", {"M5": 1, "M2": 2}, 90)
        self.assertFalse(other.probe().ok)
        self.device.dead = True
        self.assertFalse(self.route.probe().ok)


if __name__ == "__main__":
    unittest.main()
