#!/usr/bin/env python3
"""Panel privado de simulación. Sin acceso USB y sin servicios de nube."""
import argparse
import base64
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time

import fanctl
import fans

ASSETS = Path(__file__).with_name("panel")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}\n?")
TAILNET = re.compile(r"https://[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.ts\.net")


def init_key(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(secrets.token_urlsafe(32) + "\n")


def load_key(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise ValueError("La clave debe ser un archivo privado local con permisos 0600.")
        key = f.read(46)
    if not TOKEN.fullmatch(key):
        raise ValueError("Clave inválida; generarla con init-key.")
    return key.strip()


def snapshot(now):
    keep = fanctl.read_overrides(fanctl.STATE_DIR / "fanctl-override.json")
    try:
        data = fanctl.read_json(fanctl.STATE_DIR / "fanctl-state.json")
        saved, tick = data["saved"], data.get("tick_s", 30)
        if (data.get("version") != 1 or type(saved) not in (int, float)
                or not math.isfinite(saved) or type(tick) not in (int, float)
                or not 5 <= tick <= 600 or not 0 <= now - saved < min(120, tick * 2 + 10)):
            raise ValueError
        rows = data["status"]
        if not isinstance(rows, dict):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        saved, rows, data = None, {}, {}
    celsius = data.get("cpu_c_m2")
    if (data.get("cpu_source_m2") != "macmon" or type(celsius) not in (int, float)
            or not 0 < celsius <= 120):
        celsius = None
    cards = []
    for name in fanctl.NAMES:
        row = rows.get(name)
        valid = (isinstance(row, dict) and row.get("machine") == name
                 and row.get("mode") == "simulación")
        level = row.get("level") if valid else None
        want = row.get("want") if valid else None
        why = row.get("reason") if valid else None
        cards.append({"id": name, "state": level if level in fans.STATE else None,
                      "decision": want if want in ("on", "off") else None,
                      "reason": why if isinstance(why, str) else None,
                      "keep_on": keep[name], "celsius": celsius if name == "M2" else None, "fan": None})
    return {"mode": "simulation", "saved": saved, "age_seconds": int(now - saved)
            if saved is not None else None, "machines": cards, "physical_control": False,
            "m2_only": data.get("m2_only") is True}


def handler(key, remote_origin=None):
    expected = "Basic " + base64.b64encode(("panel:" + key).encode()).decode()

    class Panel(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self, *_):
            pass

        def respond(self, status, payload, content_type, unauthorized=False):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                             "style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            if unauthorized:
                self.send_header("WWW-Authenticate", 'Basic realm="Panel privado", charset="UTF-8"')
            self.end_headers()
            self.wfile.write(payload)

        def json(self, status, data, unauthorized=False):
            self.respond(status, json.dumps(data, ensure_ascii=False, allow_nan=False).encode(),
                         "application/json; charset=utf-8", unauthorized)

        def trusted(self, mutation=False):
            local = f"http://127.0.0.1:{self.server.server_port}"
            origins = {local} | ({remote_origin} if remote_origin else set())
            hosts = {origin.split("://", 1)[1] for origin in origins}
            if self.headers.get_all("Host") is None or self.headers.get_all("Host") != [self.headers["Host"]] \
                    or self.headers["Host"] not in hosts:
                self.json(HTTPStatus.FORBIDDEN, {"error": "Host no permitido"})
                return False
            headers = self.headers.get_all("Authorization") or []
            if len(headers) != 1 or not hmac.compare_digest(headers[0].encode(), expected.encode()):
                self.json(HTTPStatus.UNAUTHORIZED, {"error": "Acceso privado"}, unauthorized=True)
                return False
            if mutation:
                origin = self.headers.get_all("Origin") or []
                if len(origin) != 1 or origin[0] not in origins:
                    self.json(HTTPStatus.FORBIDDEN, {"error": "Origen no permitido"})
                    return False
            return True

        def do_GET(self):
            if not self.trusted():
                return
            if self.path == "/api/status":
                self.json(HTTPStatus.OK, snapshot(time.time()))
                return
            files = {"/": ("index.html", "text/html"), "/panel.js": ("panel.js", "text/javascript"),
                     "/panel.css": ("panel.css", "text/css")}
            if self.path in files:
                f, mime = files[self.path]
                self.respond(HTTPStatus.OK, (ASSETS / f).read_bytes(), mime + "; charset=utf-8")
            else:
                self.json(HTTPStatus.NOT_FOUND, {"error": "Ruta no disponible"})

        def do_POST(self):
            if not self.trusted(mutation=True):
                return
            if self.path != "/api/override":
                self.json(HTTPStatus.NOT_FOUND, {"error": "Ruta no disponible"})
                return
            try:
                length = self.headers.get_all("Content-Length") or []
                if (len(length) != 1 or not length[0].isascii() or not length[0].isdecimal()
                        or len(length[0]) > 3 or not 1 <= int(length[0]) <= 256
                        or self.headers.get("Transfer-Encoding")
                        or self.headers.get_content_type() != "application/json"):
                    raise ValueError
                body = json.loads(self.rfile.read(int(length[0])))
                if (not isinstance(body, dict) or set(body) != {"machine", "keep_on"}
                        or body["machine"] not in fanctl.NAMES or type(body["keep_on"]) is not bool):
                    raise ValueError
            except (ValueError, OSError):
                self.json(HTTPStatus.BAD_REQUEST, {"error": "Orden no admitida"})
                return
            try:
                fanctl.update_overrides(body["machine"], body["keep_on"])
            except OSError:
                self.json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "No se guardó la preferencia"})
                return
            self.json(HTTPStatus.OK, {"saved": True, "mode": "simulation",
                                      "machine": body["machine"], "keep_on": body["keep_on"]})

    return Panel


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init-key")
    serve = sub.add_parser("serve")
    for command in (init, serve):
        command.add_argument("--key-file", type=Path, default=fanctl.STATE_DIR / "panel.key")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--remote-origin", help="URL exacta HTTPS de Tailscale Serve; sólo red privada")
    args = parser.parse_args()
    try:
        if args.command == "init-key":
            init_key(args.key_file)
            print(f"Clave privada creada en {args.key_file}; usuario del panel: panel")
            return
        if not 1 <= args.port <= 65535 or (args.remote_origin and not TAILNET.fullmatch(args.remote_origin)):
            parser.error("Puerto inválido o URL distinta de https://equipo.red.ts.net")
        fans.require_machine("M2")
        key = load_key(args.key_file)
        with ThreadingHTTPServer(("127.0.0.1", args.port), handler(key, args.remote_origin)) as server:
            print(f"Panel de simulación activo en http://127.0.0.1:{args.port}", flush=True)
            server.serve_forever()
    except (OSError, ValueError) as exc:
        raise SystemExit(f"No se inició la operación: {exc}")


if __name__ == "__main__":
    main()
