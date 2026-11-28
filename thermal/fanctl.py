#!/usr/bin/env python3
"""Control de dos ventiladores USB. Arranca siempre en simulación.

Capas: fans.py (lectura, sin cambios) -> policy.py (decisión pura) ->
routes.py (alcance y ejecución). Este archivo sólo las une y muestra estado.
"""
import argparse
from collections import namedtuple
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

import fans
import policy
import routes

NAMES = routes.NAMES
STATE_DIR = Path.home() / ".cache" / "uhubctl-thermal"
SAY = {policy.ON: "ENCENDER", policy.OFF: "APAGAR"}
POWER = {True: "con energía", False: "sin energía", None: "sin dato"}
P_SIM = "desconocido (simulación: no se acciona ningún puerto)"
P_UNCONFIRMED = "desconocido (orden enviada y no confirmada)"

Status = namedtuple("Status", "machine level want reason mode command logical physical")


def write_json(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".fanctl-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def read_json(path):
    with path.open(encoding="utf-8") as f:
        return json.loads(f.read(65536))


def load_config(path):
    try:
        data = read_json(path)
        if data.get("version") != 1 or data.get("controller") != "M2":
            raise policy.ConfigError("versión no admitida o controlador distinto de M2")
        if data.get("route") != "uhubctl":
            raise policy.ConfigError("sólo la ruta uhubctl está cableada; la ruta B "
                                     "no tiene hardware ni transporte")
        limits = {name: policy.Limits(data["machines"][name]) for name in NAMES}
        if set(data["machines"]) != set(NAMES):
            raise policy.ConfigError("machines debe contener exactamente M5 y M2")
        for key in ("sample_stale_s", "tick_s"):
            if type(data.get(key)) not in (int, float) or not 5 <= data[key] <= 600:
                raise policy.ConfigError(f"{key} fuera de rango")
        for key in ("share_directory", "share_mount", "uhubctl_binary", "authorization_file"):
            value = data.get(key)
            if value is not None and not (isinstance(value, str) and os.path.isabs(value)):
                raise policy.ConfigError(f"{key} debe ser una ruta absoluta o null")
        if not data.get("share_directory"):
            raise policy.ConfigError("falta share_directory")
        mount, auth = data.get("share_mount"), data.get("authorization_file")
        if mount and not Path(data["share_directory"]).resolve().is_relative_to(Path(mount).resolve()):
            raise policy.ConfigError("share_directory debe estar dentro de share_mount")
        if mount and auth and Path(auth).resolve().is_relative_to(Path(mount).resolve()):
            raise policy.ConfigError("la autorización debe ser local, no del volumen compartido")
        return data, limits
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        raise SystemExit(f"Configuración inválida: {error}. No se accionó ningún puerto.")


def load_authorization(path):
    """Devuelve (auth o None, problemas generales, problemas por máquina, clave)."""
    empty = {name: ["sin autorización"] for name in NAMES}
    if not path:
        return None, ["no hay archivo de autorización configurado"], empty, None
    try:
        raw = Path(path).read_bytes()[:65536]
        auth = json.loads(raw)
    except (OSError, ValueError):
        return None, ["autorización ausente o ilegible"], empty, None
    general, per = routes.authorization_problems(auth)
    structural = routes.authorization_problems(auth, require_tests=False)[0]
    return (None if structural else auth), general, per, hashlib.sha256(raw).hexdigest()[:8]


def read_overrides(path):
    """Anulación manual. Si el archivo existe y no se entiende: todo encendido."""
    try:
        data = read_json(path)
        keep = data["keep_on"]
        if data.get("version") != 1 or set(keep) != set(NAMES) \
                or not all(type(v) is bool for v in keep.values()):
            raise ValueError
        return dict(keep)
    except FileNotFoundError:
        return {name: False for name in NAMES}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {name: True for name in NAMES}


def load_history(path, limits, now):
    """Apagados previos, para que el anti-ciclo sobreviva al reinicio.

    Estado ausente: sin historial. Estado ilegible: presupuesto agotado.
    """
    try:
        data = read_json(path)["off_history"]
        if not all(isinstance(data[name], list) and all(
                type(t) in (int, float) and math.isfinite(t) for t in data[name])
                for name in NAMES):
            raise ValueError
        return {name: list(data[name]) for name in NAMES}
    except FileNotFoundError:
        return {name: [] for name in NAMES}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return {name: [now] * limits[name].max_off for name in NAMES}


def actuate(route, gate, live, machine, decision, level):
    """Traduce una decisión en a lo sumo una orden. Nunca APAGA a ciegas."""
    want = decision.want
    if want == policy.OFF and not decision.fresh:
        want = policy.ON            # segunda barrera, independiente de la política
    logical = gate.power.get(machine) if gate and gate.ok else None
    base = dict(machine=machine, level=level, want=want, reason=decision.reason)
    if not live:
        return Status(mode="simulación", command=None, logical=logical, physical=P_SIM, **base)
    if not gate.ok:
        return Status(mode="real", command=None, logical=None,
                      physical="desconocido (" + "; ".join(gate.problems) + ")", **base)
    sent = None
    if logical is not (want == policy.ON) or (want == policy.OFF and route.renew):
        sent = want
        logical = route.apply(machine, want, gate)
    if logical is not (want == policy.ON):
        physical = P_UNCONFIRMED if sent else "desconocido"
    elif gate.observed:
        physical = ("encendido" if logical else "apagado") + " (medido por el controlador)"
    else:
        physical = (("encendido" if logical else "apagado")
                    + " según el hub; inferido de la prueba física, no medido")
    return Status(mode="real", command=sent, logical=logical, physical=physical, **base)


class Supervisor:
    def __init__(self, limits, read, overrides, route, live, now, history=None):
        """read(machine, now) -> estado o 'unknown'; live: máquinas autorizadas."""
        self.read, self.overrides, self.route, self.live = read, overrides, route, set(live)
        self.channels = {name: policy.Channel(limits[name], now, (history or {}).get(name, ()))
                         for name in NAMES}

    def tick(self, now):
        keep = self.overrides()
        gate = self.route.probe() if self.route else None
        result = {}
        for name in NAMES:
            state = self.read(name, now)
            level = policy.LEVELS.index(state) if state in policy.LEVELS else None
            decision = self.channels[name].step(level, now, keep.get(name, True))
            result[name] = actuate(self.route, gate, name in self.live, name, decision,
                                   state if level is not None else "unknown")
        return result

    def failsafe(self):
        """Al salir: pedir ON sólo en puertos autorizados y alcanzables."""
        sent = []
        if not self.route or not self.live:
            return sent
        gate = self.route.probe()
        if gate.ok:
            for name in sorted(self.live):
                self.route.apply(name, policy.ON, gate)
                sent.append(name)
        return sent

    def history(self):
        return {name: self.channels[name].off_history for name in NAMES}


def show(status, out=None):
    order = f"; orden enviada: {status.command.upper()}" if status.command else ""
    print(f"{status.machine} | térmico: {fans.LABEL[status.level]} | decisión: "
          f"{SAY[status.want]} ({status.reason}) | modo: {status.mode}{order} | "
          f"hub: {POWER[status.logical]} | físico: {status.physical}", file=out or sys.stdout)


def make_reader(config, m2_only=False):
    directory, mount = Path(config["share_directory"]), config.get("share_mount")
    local = config["controller"]

    def read(machine, now):
        if machine == local:
            return fans.thermal()
        if m2_only or (mount and not os.path.ismount(mount)):
            return "unknown"
        return fans.load(directory / (machine + ".json"), machine, now,
                         config["sample_stale_s"])[0]
    return read


def read_cpu_c(binary):
    """Fresh CPU average, never inferred from thermal pressure."""
    if binary is None:
        return None
    try:
        out = subprocess.run([str(binary), "pipe", "-s", "1", "-i", "500"],
                             capture_output=True, text=True, check=True, timeout=4)
        value = json.loads(out.stdout)["temp"]["cpu_temp_avg"]
        if type(value) in (int, float) and math.isfinite(value) and 0 < value <= 120:
            return value
    except (OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.SubprocessError):
        pass
    return None


def run(args):
    if args.live or args.confirm is not None:
        raise SystemExit("Modo real rechazado: esta versión sólo simula. "
                         "Falta validar el corte independiente de 5 V y el retorno seguro.")
    config, limits = load_config(args.config)
    fans.require_machine(config["controller"])
    if args.macmon and (not args.macmon.is_absolute() or not args.macmon.is_file()):
        raise SystemExit("--macmon debe apuntar a un ejecutable local verificado.")
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_path = STATE_DIR / "fanctl-state.json"
    with (STATE_DIR / "fanctl.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Ya hay un controlador en ejecución en esta Mac.")
        now = time.time()
        supervisor = Supervisor(limits, make_reader(config, args.m2_only),
                                lambda: read_overrides(STATE_DIR / "fanctl-override.json"),
                                None, (), now, load_history(state_path, limits, now))
        print("Modo: simulación (no se acciona ningún puerto)", file=sys.stderr)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        while True:
            now = time.time()
            result = supervisor.tick(now)
            cpu_c = read_cpu_c(args.macmon)
            for name in ("M2",) if args.m2_only else NAMES:
                show(result[name])
            sys.stdout.flush()
            write_json(state_path, {
                "version": 1, "saved": now, "tick_s": config["tick_s"],
                    "off_history": supervisor.history(), "m2_only": args.m2_only,
                    "cpu_c_m2": cpu_c, "cpu_source_m2": "macmon" if args.macmon else None,
                "status": {name: result[name]._asdict() for name in NAMES}})
            if args.once:
                return 0
            time.sleep(config["tick_s"])

def update_overrides(machine, keep_on):
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = STATE_DIR / "fanctl-override.json"
    with (STATE_DIR / "fanctl-override.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        keep = read_overrides(path)
        for name in NAMES if machine == "all" else (machine,):
            keep[name] = keep_on
        write_json(path, {"version": 1, "keep_on": keep})
    return keep


def override(args):
    keep = update_overrides(args.machine, not args.clear)
    for name in NAMES:
        print(f"{name}: " + ("dejar encendido" if keep[name] else "automático"))
    return 0


def status(args):
    try:
        data = read_json(STATE_DIR / "fanctl-state.json")
        age = time.time() - data["saved"]
        for name in NAMES:
            show(Status(**data["status"][name]))
        print(f"Último ciclo hace {age:.0f} s." + (" El controlador puede estar detenido: "
              "estado físico desconocido." if age > 120 else ""))
        return 0
    except (OSError, ValueError, KeyError, TypeError):
        print("Sin estado guardado: estado físico desconocido.")
        return 2


def replay(args):
    """Recorre un guion de estados con la política real. No toca USB ni macOS."""
    _, limits = load_config(args.config)
    script = read_json(args.scenario)
    tick, clock, feed, last = script["tick_s"], 0.0, {}, {}
    supervisor = Supervisor(limits, lambda m, now: feed[m], lambda: script.get(
        "keep_on", {name: False for name in NAMES}), None, (), 0.0)
    for count, m5, m2 in script["steps"]:
        feed.update(M5=m5 or "unknown", M2=m2 or "unknown")
        for _ in range(count):
            result = supervisor.tick(clock)
            for name in NAMES:
                key = (result[name].want, result[name].reason)
                if last.get(name) != key:
                    last[name] = key
                    print(f"t={clock:6.0f} s  ", end="")
                    show(result[name])
            clock += tick
    return 0


def diagnose(args):
    """Sólo lectura: chip, térmico, muestras, listado de hubs y autorización."""
    config, _ = load_config(args.config)
    chip = fans.hardware_chip()
    print(f"Chip comprobado: {chip or 'no identificado'}")
    if chip != fans.CHIPS[config["controller"]]:
        print(f"Este equipo no es el controlador ({fans.CHIPS[config['controller']]}). "
              "No se listan hubs.")
        return 2
    read, now = make_reader(config), time.time()
    for name in NAMES:
        print(f"{name}: térmico {fans.LABEL[read(name, now)]}")
    print("Grados: no disponibles. Ningún sensor validado en ambos chips.")
    auth, general, per, _ = load_authorization(config.get("authorization_file"))
    for line in general:
        print("Autorización: " + line)
    for name in NAMES:
        print(f"Autorización {name}: " + ("; ".join(per[name]) or "completa"))
    if args.candidate:
        try:
            ports = {k: int(v) for k, v in (i.split("=") for i in args.ports.split(","))}
        except ValueError:
            raise SystemExit("--ports debe tener la forma M5=1,M2=2")
        auth = {"version": 1, "route": "uhubctl",
                "hub": {"location": args.candidate, "dock_location": args.dock,
                        "protected_locations": [args.dock] + (args.protect or []),
                        "description": None},
                "ports": {name: {"port": ports[name]} for name in ports}}
    if not config.get("uhubctl_binary"):
        print("Sin binario de uhubctl configurado: no se listan hubs.")
        return 2
    binary = Path(config["uhubctl_binary"])
    try:
        out = subprocess.run([str(binary)], capture_output=True, text=True, timeout=12)
        if out.returncode != 0:
            raise ValueError(f"uhubctl terminó con código {out.returncode}")
        hubs = routes.parse_listing(out.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"No se pudo listar: {error}. No se cambió ningún puerto.")
        return 2
    for hub in hubs:
        print(f"Hub {hub.location} [{hub.description}]")
        for number, port in sorted(hub.ports.items()):
            print(f"  puerto {number}: {POWER[port.power]}"
                  + (f", con datos: {port.device}" if port.connected else ""))
    if not auth:
        print("Sin hub candidato. Repita con --candidate, --dock y --ports.")
        return 2
    if args.candidate:
        match = [h for h in hubs if h.location == args.candidate]
        auth["hub"]["description"] = match[0].description if match else "ausente, USB 0.00, 0 ports, nops"
        problems = routes.authorization_problems(auth, require_tests=False)[0]
        if problems:
            print("Candidato rechazado: " + "; ".join(problems))
            return 2
    gate = routes.check_topology(hubs, auth)
    if not gate.ok:
        print("Ruta A no utilizable ahora: " + "; ".join(gate.problems))
        return 2
    print("Topología coherente con " + ("el candidato." if args.candidate else "la ficha."))
    print("Sólo lectura: el bit de energía no acredita 5 V ni habilita accionamiento.")
    if args.candidate:
        print(f"sha256 del binario: {routes.sha256(binary)}")
        print("Descripción del candidato: " + auth["hub"]["description"])
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="decidir y mostrar; simulación sin acceso USB")
    r.add_argument("--config", type=Path, required=True)
    r.add_argument("--live", action="store_true", help=argparse.SUPPRESS)
    r.add_argument("--confirm", help=argparse.SUPPRESS)
    r.add_argument("--once", action="store_true")
    r.add_argument("--m2-only", action="store_true", help="no consultar SMB ni M5")
    r.add_argument("--macmon", type=Path, help="binario local para CPU promedio en °C")
    d = sub.add_parser("diagnose", help="sólo lectura; nunca cambia un puerto")
    d.add_argument("--config", type=Path, required=True)
    d.add_argument("--candidate", help="ubicación del hub de ventiladores a evaluar")
    d.add_argument("--dock", help="ubicación del hub del dock padre")
    d.add_argument("--protect", action="append", help="otra ubicación que nunca se toca")
    d.add_argument("--ports", help="asignación, por ejemplo M5=1,M2=2")
    o = sub.add_parser("override", help="anulación manual: dejar encendido")
    o.add_argument("--machine", choices=NAMES + ("all",), required=True)
    group = o.add_mutually_exclusive_group(required=True)
    group.add_argument("--keep-on", action="store_true")
    group.add_argument("--clear", action="store_true")
    sub.add_parser("status", help="último estado guardado")
    p = sub.add_parser("replay", help="probar la política con un guion, en cualquier sistema")
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--scenario", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "diagnose" and args.candidate and not (args.dock and args.ports):
        parser.error("--candidate exige --dock y --ports")
    return {"run": run, "diagnose": diagnose, "override": override,
            "status": status, "replay": replay}[args.command](args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
