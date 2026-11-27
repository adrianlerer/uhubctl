#!/usr/bin/env python3
"""Read-only thermal monitor and USB capability probe; no power commands."""
import argparse
from datetime import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

STATE = ("nominal", "fair", "serious", "critical")
LABEL = {"nominal": "normal", "fair": "elevado", "serious": "serio",
         "critical": "crítico", "unknown": "sin datos"}
NAMES = ("M5", "M2")
CHIPS = {"M5": "Apple M5 Max", "M2": "Apple M2 Pro"}
READ_THERMAL = ('ObjC.import("Foundation"); '
                'String($.NSProcessInfo.processInfo.thermalState);')
NOTIFY = ('on run argv\n'
          'display notification (item 1 of argv) with title "Ventiladores Mac"\n'
          'end run')


def hardware_chip():
    """Obtain chip identity, never the computer name or Dot label."""
    for command in (["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"],
                    ["/usr/sbin/system_profiler", "SPHardwareDataType", "-json"]):
        try:
            result = subprocess.run(command, check=True, capture_output=True,
                                    text=True, timeout=8)
            if command[0].endswith("system_profiler"):
                rows = json.loads(result.stdout)["SPHardwareDataType"]
                if len(rows) != 1:
                    continue
                value = rows[0].get("chip_type")
            else:
                value = result.stdout.strip()
            if value in CHIPS.values():
                return value
        except (OSError, ValueError, TypeError, KeyError, AttributeError,
                subprocess.SubprocessError):
            continue
    return None


def require_machine(machine):
    found = hardware_chip()
    if found != CHIPS[machine]:
        raise SystemExit(f"{machine} requiere {CHIPS[machine]}; "
                         f"chip comprobado: {found or 'no identificado'}. Sin lecturas publicadas.")


def thermal():
    try:
        out = subprocess.run(
            ["/usr/bin/osascript", "-l", "JavaScript", "-e", READ_THERMAL],
            capture_output=True, text=True, check=True, timeout=8)
        value = int(out.stdout.strip())
        return STATE[value] if 0 <= value < len(STATE) else "unknown"
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown"


class Advice:
    def __init__(self, wait=180, stale=90):
        self.wait = wait
        self.stale = stale
        self.level = 0
        self.fair_since = None
        self.last = None

    def update(self, state, now):
        if self.last is not None and (now - self.last >= self.stale or now < self.last):
            self.fair_since = None
        self.last = now
        if state == "nominal":
            self.level = 0
        if state != "fair":
            self.fair_since = None
        if state == "fair" and self.fair_since is None:
            self.fair_since = now
        if state in ("serious", "critical"):
            level = STATE.index(state)
        elif state == "fair" and now - self.fair_since >= self.wait:
            level = 1
        else:
            level = 0
        if level > self.level:
            self.level = level
            return LABEL[state]
        return None


def publish(path, machine, state, now):
    payload = {"version": 1, "machine": machine, "state": state, "unix": now}
    fd, temp = tempfile.mkstemp(prefix=".thermal-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
            f.write("\n")
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def load(path, machine, now, stale):
    try:
        with path.open(encoding="utf-8") as f:
            data = json.loads(f.read(2048))
        if not isinstance(data, dict):
            return "unknown", None
        t = data.get("unix")
        if (data.get("version") != 1 or data.get("machine") != machine
                or type(t) not in (int, float) or not math.isfinite(t)
                or not 0 <= now - t < stale or data.get("state") not in STATE):
            return "unknown", None
        return data["state"], t
    except (OSError, ValueError, OverflowError):
        return "unknown", None


def alert(machine, level, notifications):
    message = f"{machine}: estado térmico {level}. Puede encender su ventilador."
    print(message, file=sys.stderr, flush=True)
    if notifications:
        try:
            subprocess.run(["/usr/bin/osascript", "-e", NOTIFY, "--", message],
                           check=True, timeout=8, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            print("Notificación de macOS no confirmada.", file=sys.stderr)


def sample(args):
    path = args.directory / (args.machine + ".json")
    if not args.directory.is_dir():
        raise SystemExit("La carpeta debe existir y ser privada.")
    if args.mount and (not args.mount.is_absolute() or
                       not args.directory.resolve().is_relative_to(args.mount.resolve())):
        raise SystemExit("La carpeta debe estar en el volumen indicado.")
    if args.mount and not os.path.ismount(args.mount):
        raise SystemExit("El volumen SMB no está montado.")
    require_machine(args.machine)
    advice = Advice()
    lock_dir = Path.home() / ".cache" / "uhubctl-thermal"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (lock_dir / (args.machine + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Ya hay un lector con ese nombre en esta Mac.")
        while True:
            state = thermal()
            if args.mount and not os.path.ismount(args.mount):
                raise SystemExit("SMB desconectado. Se detuvo la publicación; no se escribirá localmente.")
            try:
                publish(path, args.machine, state, time.time())
            except OSError:
                raise SystemExit("No se pudo actualizar la lectura.")
            level = advice.update(state, time.monotonic())
            if level:
                alert(args.machine, level, args.notify)
            if args.once:
                print(f"{args.machine}: {LABEL[state]}")
                return 0 if state in STATE else 2
            time.sleep(30)


def view(args):
    advice = {name: Advice() for name in NAMES}
    last_content = {}
    while True:
        now = time.time()
        for machine in NAMES:
            state, at = load(args.directory / (machine + ".json"), machine, now, 90)
            label = LABEL[state]
            stamp = datetime.fromtimestamp(at).astimezone().strftime("%H:%M:%S") if at else ""
            print(f"{machine}: {label}" + (f" (muestra {stamp})" if stamp else ""))
            content = (state, at)
            if args.follow and content != last_content.get(machine):
                last_content[machine] = content
                level = advice[machine].update(state, at if at is not None else now)
                if level:
                    alert(machine, level, args.notify)
        sys.stdout.flush()
        if not args.follow:
            return 0
        time.sleep(10)


def probe(args):
    require_machine("M2")
    if not args.binary.is_absolute() or not args.binary.is_file():
        raise SystemExit("Indique la ruta absoluta del binario verificado de uhubctl.")
    try:
        out = subprocess.run([str(args.binary)], timeout=12)
    except (OSError, subprocess.SubprocessError):
        raise SystemExit("No se pudo listar los hubs. No se cambió ningún puerto.")
    print("Este listado no comprueba si un puerto corta los 5 V.",
          file=sys.stderr)
    return out.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("sample", help="publicar estado térmico local cada 30 s")
    s.add_argument("--machine", choices=NAMES, required=True)
    s.add_argument("--directory", type=Path, required=True)
    s.add_argument("--mount", type=Path, help="raíz del volumen SMB, para el emisor remoto")
    s.add_argument("--once", action="store_true")
    s.add_argument("--notify", action="store_true")
    v = sub.add_parser("view", help="leer las dos Macs; sin datos después de 90 s")
    v.add_argument("--directory", type=Path, required=True)
    v.add_argument("--follow", action="store_true")
    v.add_argument("--notify", action="store_true")
    p = sub.add_parser("probe", help="listar hubs en M2 Pro con uhubctl, sin acciones")
    p.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    return {"sample": sample, "view": view, "probe": probe}[args.command](args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
