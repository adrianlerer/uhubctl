"""Rutas de control. Ninguna decide; sólo comprueban alcance y ejecutan.

Ruta A (UhubctlRoute): corte por puerto del hub con uhubctl. El hub informa
un bit lógico de energía; los 5 V reales no son medibles por software.
Ruta B (LeaseRoute): controlador externo de dos canales, propuesto y sin
hardware. Apagado como permiso que vence: si el anfitrión calla, enciende.
"""
from collections import namedtuple
import hashlib
import re
import subprocess

Hub = namedtuple("Hub", "location description nports lpsm ports")
Port = namedtuple("Port", "status power connected device")
# power: {máquina: True/False/None}; observed: True sólo si el dato es medido
Gate = namedtuple("Gate", "ok problems power observed")

LOCATION = re.compile(r"^\d+-\d+(\.\d+)*$")
_HUB = re.compile(r"^(Current|New) status for hub (\S+) \[(.*)\]$")
_PORT = re.compile(r"^  Port (\d+): ([0-9a-f]{4})((?: [A-Za-z0-9.]+)*)(?: \[(.*)\])?$")
_SPEC = re.compile(r", USB [0-9a-f]+\.[0-9a-f]{2}, (\d+) ports, (ppps|ganged|nops)$")
_SENT = re.compile(r"^Sent power (on|off) request$")
NAMES = ("M5", "M2")
PORT_FIELDS = ("vbus_cut_observed", "other_fan_unaffected",
               "on_restored_observed", "default_on_after_replug")
STATEMENT = "AUTORIZO EL ACCIONAMIENTO DE ESTOS PUERTOS"


class ListingError(ValueError):
    pass


class Refused(RuntimeError):
    pass


def parse_listing(text, section="Current"):
    """Convierte la salida de uhubctl. Cualquier línea desconocida invalida todo."""
    hubs, current, keep = [], None, False
    for line in text.splitlines():
        if not line.strip() or _SENT.match(line):
            continue
        head = _HUB.match(line)
        if head:
            spec = _SPEC.search(head.group(3))
            if not spec or not LOCATION.match(head.group(2)):
                raise ListingError(f"encabezado de hub no reconocido: {line!r}")
            keep = head.group(1) == section
            current = Hub(head.group(2), head.group(3), int(spec.group(1)),
                          spec.group(2), {})
            if keep:
                hubs.append(current)
            continue
        port = _PORT.match(line)
        if not port or current is None:
            raise ListingError(f"línea no reconocida: {line!r}")
        number, flags = int(port.group(1)), port.group(3).split()
        if number in current.ports:
            raise ListingError(f"puerto repetido: {line!r}")
        power = True if "power" in flags else False if "off" in flags else None
        connected = "connect" in flags or port.group(4) is not None
        current.ports[number] = Port(port.group(2), power, connected, port.group(4))
    return hubs


def _descends(location, ancestor):
    return location.startswith(ancestor + ".")


def authorization_problems(auth, require_tests=True):
    """Validación estática. Devuelve (problemas generales, {máquina: problemas})."""
    general, per = [], {name: [] for name in NAMES}
    hub = auth.get("hub") if isinstance(auth, dict) else None
    ports = auth.get("ports") if isinstance(auth, dict) else None
    if not isinstance(hub, dict) or not isinstance(ports, dict):
        return ["autorización sin hub o sin puertos"], per
    if auth.get("version") != 1 or auth.get("route") != "uhubctl":
        general.append("versión o ruta de autorización no admitida")
    loc, dock = hub.get("location"), hub.get("dock_location")
    protected = hub.get("protected_locations")
    if not all(isinstance(x, str) and LOCATION.match(x) for x in (loc, dock)):
        return general + ["ubicación de hub o de dock inválida"], per
    if (not isinstance(protected, list) or dock not in protected
            or not all(isinstance(x, str) and LOCATION.match(x) for x in protected)):
        return general + ["protected_locations debe listar ubicaciones e incluir el dock"], per
    if not _descends(loc, dock):
        general.append("el hub de ventiladores debe colgar del dock, no ser el dock")
    if any(loc == p or _descends(p, loc) for p in protected):
        general.append("el hub elegido es, o contiene, una ubicación protegida")
    if not isinstance(hub.get("description"), str) or not _SPEC.search(hub["description"]):
        general.append("descripción de hub ausente o no reconocida")
    if require_tests:
        if hub.get("exclusive_to_fans") is not True:
            general.append("falta declarar el hub exclusivo para ventiladores")
        if auth.get("statement") != STATEMENT or not auth.get("authorized_by"):
            general.append("falta la autorización explícita firmada")
        digest = auth.get("uhubctl_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            general.append("falta el sha256 del binario usado en la prueba")
    seen = {}
    for name in NAMES:
        record = ports.get(name)
        if record is None:
            per[name].append("sin puerto asignado")
            continue
        number = record.get("port") if isinstance(record, dict) else None
        if type(number) is not int or number < 1:
            per[name].append("número de puerto inválido")
            continue
        seen.setdefault(number, []).append(name)
        if require_tests:
            missing = [f for f in PORT_FIELDS if record.get(f) is not True]
            if missing or not record.get("tested_on") or not record.get("operator"):
                per[name].append("prueba física supervisada incompleta: "
                                 + ", ".join(missing or ["fecha u operador"]))
    for number, names in seen.items():
        if len(names) > 1:
            general.append(f"puerto ambiguo: {number} asignado a {' y '.join(names)}")
    if set(ports) - set(NAMES):
        general.append("puertos asignados a máquinas desconocidas")
    return general, per


def check_topology(hubs, auth):
    """Compara un listado fresco con lo autorizado. Sólo lectura."""
    hub_auth, problems, power = auth["hub"], [], {}
    loc = hub_auth["location"]
    found = [h for h in hubs if h.location == loc]
    if not found:
        return Gate(False, [f"hub {loc} no visible: topología cambiada o controlador perdido"],
                    {}, False)
    if len(found) > 1:
        return Gate(False, [f"hub {loc} aparece {len(found)} veces: ambiguo"], {}, False)
    hub = found[0]
    if hub.description != hub_auth["description"]:
        problems.append("el hub en esa ubicación no es el probado: topología cambiada")
    if hub.lpsm != "ppps":
        problems.append("el hub no declara corte por puerto")
    if sum(h.description == hub.description for h in hubs) > 1:
        problems.append("hay otro hub indistinguible conectado: puerto ambiguo")
    if any(_descends(h.location, loc) for h in hubs):
        problems.append("hay otro hub colgado del hub de ventiladores")
    if sorted(hub.ports) != list(range(1, hub.nports + 1)):
        problems.append("no se pudieron leer todos los puertos del hub")
    busy = sorted(n for n, p in hub.ports.items() if p.connected)
    if busy:
        problems.append(f"hay dispositivos con datos en los puertos {busy}: "
                        "el hub debe ser exclusivo para ventiladores")
    for name in NAMES:
        record = auth["ports"].get(name)
        if not isinstance(record, dict):
            continue
        port = hub.ports.get(record.get("port"))
        if port is None:
            problems.append(f"{name}: el puerto asignado no existe en el hub")
        else:
            power[name] = port.power
    return Gate(not problems, problems, power if not problems else {}, False)


def command(binary, location, port, action):
    """Única forma admitida de una orden: un hub exacto, un puerto, on u off."""
    if action not in ("on", "off") or type(port) is not int or port < 1:
        raise Refused("acción o puerto no admitidos")
    if not LOCATION.match(location):
        raise Refused("ubicación no admitida")
    return [str(binary), "-l", location, "-e", "-p", str(port), "-a", action]


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


class UhubctlRoute:
    """Ruta A. probe() lista sin argumentos; apply() exige una puerta vigente."""
    name, renew = "uhubctl", False

    def __init__(self, binary, auth, run=None, digest=sha256):
        self.binary, self.auth, self.digest = binary, auth, digest
        self.run = run or (lambda *a, **k: subprocess.run(*a, **k))

    def _trusted(self):
        expected = self.auth.get("uhubctl_sha256")
        return expected is None or self.digest(self.binary) == expected

    def probe(self):
        try:
            if not self._trusted():
                return Gate(False, ["el binario de uhubctl no es el probado"], {}, False)
            out = self.run([str(self.binary)], capture_output=True, text=True, timeout=12)
            if out.returncode != 0:
                return Gate(False, ["uhubctl no pudo listar los hubs"], {}, False)
            return check_topology(parse_listing(out.stdout), self.auth)
        except (OSError, subprocess.SubprocessError, ListingError) as error:
            return Gate(False, [f"controlador no disponible: {error}"], {}, False)

    def apply(self, machine, want, gate):
        """Devuelve la energía lógica que informa el hub tras la orden, o None."""
        if not gate.ok:
            raise Refused("puerto no verificado en este ciclo")
        argv = command(self.binary, self.auth["hub"]["location"],
                       self.auth["ports"][machine]["port"], want)
        try:
            out = self.run(argv, capture_output=True, text=True, timeout=20)
            hubs = parse_listing(out.stdout, section="New")
        except (OSError, subprocess.SubprocessError, ListingError):
            return None
        if out.returncode != 0 or len(hubs) != 1:
            return None
        port = hubs[0].ports.get(self.auth["ports"][machine]["port"])
        return port.power if port else None


class LeaseRoute:
    """Ruta B propuesta: controlador de dos canales con apagado por permiso.

    Protocolo de texto sobre un transporte inyectado (no hay hardware elegido):
      ID?            -> "FAN2 1 <serie>"
      ST?            -> "ST <c1> <c2>"   1 = 5 V medidos a la salida del canal
      ON <canal>     -> "OK"
      OFF <canal> <s>-> "OK"             vence a los <s> segundos y vuelve a ON
    El apagado debe renovarse en cada ciclo; sin anfitrión, el canal enciende.
    """
    name, renew = "permiso", True

    def __init__(self, exchange, serial, channels, lease_s):
        self.exchange, self.serial = exchange, serial
        self.channels, self.lease_s = channels, lease_s

    def _state(self):
        match = re.fullmatch(r"ST ([01]) ([01])", self.exchange("ST?"))
        if not match:
            raise OSError("estado ilegible")
        return {name: match.group(self.channels[name]) == "1" for name in self.channels}

    def probe(self):
        try:
            if self.exchange("ID?") != f"FAN2 1 {self.serial}":
                return Gate(False, ["el controlador no es el probado"], {}, False)
            return Gate(True, [], self._state(), True)
        except OSError as error:
            return Gate(False, [f"controlador no disponible: {error}"], {}, False)

    def apply(self, machine, want, gate):
        if not gate.ok:
            raise Refused("controlador no verificado en este ciclo")
        channel = self.channels[machine]
        line = f"ON {channel}" if want == "on" else f"OFF {channel} {self.lease_s}"
        try:
            if self.exchange(line) != "OK":
                return None
            return self._state()[machine]
        except OSError:
            return None
