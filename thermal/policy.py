"""Política de accionamiento pura: sin E/S, sin reloj propio, sin USB.

Convenciones (comprobadas en test_policy.py):
- La señal es el estado térmico de macOS (ordinal 0..3), no grados.
- ENCENDER cuando nivel >= on_level (inclusive) sostenido on_stable_s.
- APAGAR cuando nivel <= off_level (inclusive) sostenido off_stable_s.
- off_level < on_level <= immediate_level; immediate_level enciende sin espera.
- Lectura perdida (None) pide ENCENDER y nunca APAGAR.
- El límite anti-ciclo sólo puede retener ENCENDIDO; nunca fuerza un apagado.
"""
from collections import namedtuple
import math

LEVELS = ("nominal", "fair", "serious", "critical")
ON, OFF = "on", "off"
MIN_STABLE_S = 120      # "varios minutos": piso para ambas estabilidades
MIN_WINDOW_S = 600

Decision = namedtuple("Decision", "want reason fresh")

R_START = "arranque: encendido hasta comprobar enfriamiento sostenido"
R_OVERRIDE = "anulación manual: dejar encendido"
R_LOST = "lectura perdida: encendido por seguridad"
R_CLOCK = "reloj inconsistente: encendido por seguridad"
R_IMMEDIATE = "estado serio o crítico: encendido inmediato"
R_HOT = "calor sostenido"
R_HOLD = "por encima del umbral de apagado"
R_COOLING = "enfriando: esperando estabilidad para apagar"
R_MIN_ON = "anti-ciclo: tiempo mínimo encendido"
R_CYCLE = "anti-ciclo: límite de apagados por ventana; queda encendido"
R_COOL = "frío sostenido"
R_WARMING = "calentando: esperando estabilidad para encender"
R_MIN_OFF = "anti-ciclo: tiempo mínimo apagado"

_KEYS = {"source", "on_level", "off_level", "immediate_level", "on_stable_s",
         "off_stable_s", "min_on_s", "min_off_s", "max_off_per_window",
         "window_s", "max_gap_s"}


class ConfigError(ValueError):
    pass


def _number(data, key, low):
    value = data.get(key)
    if type(value) not in (int, float) or not value >= low or not math.isfinite(value):
        raise ConfigError(f"{key} debe ser un número >= {low}")
    return value


class Limits:
    """Umbrales validados de una Mac. Cada Mac tiene los suyos."""

    def __init__(self, data):
        if not isinstance(data, dict):
            raise ConfigError("la configuración de la Mac debe ser un objeto")
        extra = set(data) - _KEYS
        if extra or _KEYS - set(data):
            raise ConfigError(f"claves sobrantes o faltantes: {sorted(extra ^ (_KEYS - set(data)))}")
        if data["source"] == "celsius":
            raise ConfigError("grados no habilitados: ningún sensor fue validado en M5 Max "
                              "y M2 Pro sin privilegios amplios; use thermal_state")
        if data["source"] != "thermal_state":
            raise ConfigError("source debe ser thermal_state")
        for key in ("on_level", "off_level", "immediate_level"):
            if data[key] not in LEVELS:
                raise ConfigError(f"{key} debe ser uno de {LEVELS}")
            setattr(self, key, LEVELS.index(data[key]))
        if not self.off_level < self.on_level <= self.immediate_level:
            raise ConfigError("se exige off_level < on_level <= immediate_level")
        self.on_stable_s = _number(data, "on_stable_s", MIN_STABLE_S)
        self.off_stable_s = _number(data, "off_stable_s", MIN_STABLE_S)
        self.min_on_s = _number(data, "min_on_s", 0)
        self.min_off_s = _number(data, "min_off_s", 0)
        self.window_s = _number(data, "window_s", MIN_WINDOW_S)
        self.max_gap_s = _number(data, "max_gap_s", 1)
        self.max_off = data["max_off_per_window"]
        if type(self.max_off) is not int or self.max_off < 1:
            raise ConfigError("max_off_per_window debe ser un entero >= 1")


class Channel:
    """Estado de decisión de un ventilador. Arranca siempre pidiendo ON."""

    def __init__(self, limits, now, off_history=()):
        self.limits = limits
        self.want = ON
        self.changed = now          # el mínimo encendido corre desde el arranque
        self.rise = self.fall = None
        self.last_valid = None
        self.last_tick = now
        self.off_history = list(off_history)

    def _set(self, want, now):
        if want != self.want:
            self.want = want
            self.changed = now
            if want == OFF:
                self.off_history.append(now)
        self.rise = self.fall = None

    def step(self, level, now, keep_on=False):
        """level: 0..3 o None si no hay lectura fresca. Devuelve Decision."""
        lim = self.limits
        regress = now < self.last_tick
        self.last_tick = now
        # Entradas con fecha futura se conservan: cuentan contra el presupuesto.
        self.off_history = [t for t in self.off_history if t > now - lim.window_s]
        if level is None:
            self.last_valid = None
            self._set(ON, now)
            return Decision(ON, R_LOST, False)
        if regress:
            self.last_valid = now
            self._set(ON, now)
            return Decision(ON, R_CLOCK, False)
        if self.last_valid is not None and now - self.last_valid > lim.max_gap_s:
            self._set(ON, now)              # no asumir continuidad después de una pausa
        self.last_valid = now
        if keep_on:
            self._set(ON, now)
            return Decision(ON, R_OVERRIDE, True)
        if level >= lim.immediate_level:
            self._set(ON, now)
            return Decision(ON, R_IMMEDIATE, True)
        if self.want == ON:
            if level > lim.off_level:
                self.fall = None
                return Decision(ON, R_HOLD, True)
            if self.fall is None:
                self.fall = now
            if now - self.fall < lim.off_stable_s:
                return Decision(ON, R_COOLING, True)
            if now - self.changed < lim.min_on_s:
                return Decision(ON, R_MIN_ON, True)
            if len(self.off_history) >= lim.max_off:
                return Decision(ON, R_CYCLE, True)
            self._set(OFF, now)
            return Decision(OFF, R_COOL, True)
        if level < lim.on_level:
            self.rise = None
            return Decision(OFF, R_COOL, True)
        if self.rise is None:
            self.rise = now
        if now - self.rise < lim.on_stable_s:
            return Decision(OFF, R_WARMING, True)
        if now - self.changed < lim.min_off_s:
            return Decision(OFF, R_MIN_OFF, True)
        self._set(ON, now)
        return Decision(ON, R_HOT, True)
