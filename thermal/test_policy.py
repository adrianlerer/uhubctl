import unittest
import policy
from policy import ON, OFF

BASE = {"source": "thermal_state", "on_level": "serious", "off_level": "nominal",
        "immediate_level": "critical", "on_stable_s": 180, "off_stable_s": 300,
        "min_on_s": 600, "min_off_s": 120, "max_off_per_window": 2,
        "window_s": 3600, "max_gap_s": 90}
N, F, S, C = range(4)


def limits(**changes):
    return policy.Limits(dict(BASE, **changes))


def feed(channel, level, start, stop, step=30, keep_on=False):
    """Alimenta muestras en [start, stop] y devuelve la última decisión."""
    for t in range(start, stop + 1, step):
        decision = channel.step(level, t, keep_on)
    return decision


def cooled(lim=None, history=()):
    """Canal ya apagado por la vía normal en t=600."""
    channel = policy.Channel(lim or limits(), 0, history)
    assert feed(channel, N, 0, 600).want == OFF
    return channel


class ThresholdTests(unittest.TestCase):
    def test_starts_on_and_needs_sustained_cool_and_minimum_on_time(self):
        c = policy.Channel(limits(), 0)
        self.assertEqual(c.want, ON)
        self.assertEqual(feed(c, N, 0, 270), (ON, policy.R_COOLING, True))
        self.assertEqual(feed(c, N, 300, 570), (ON, policy.R_MIN_ON, True))
        self.assertEqual(c.step(N, 600), (OFF, policy.R_COOL, True))

    def test_off_threshold_is_inclusive_and_band_holds_on(self):
        c = policy.Channel(limits(off_level="fair", min_on_s=0), 0)
        self.assertEqual(feed(c, S, 0, 900).reason, policy.R_HOLD)   # sobre off_level
        self.assertEqual(feed(c, F, 930, 1200).reason, policy.R_COOLING)
        self.assertEqual(c.step(F, 1230).want, OFF)                  # nivel == off_level

    def test_on_threshold_is_inclusive_and_needs_stability(self):
        c = cooled()
        self.assertEqual(feed(c, F, 630, 3000).want, OFF)            # bajo on_level: nunca
        self.assertEqual(feed(c, S, 3030, 3180), (OFF, policy.R_WARMING, True))
        self.assertEqual(c.step(S, 3210), (ON, policy.R_HOT, True))  # nivel == on_level

    def test_interrupted_heat_or_cool_restarts_the_count(self):
        c = cooled()
        feed(c, S, 630, 780)
        c.step(N, 810)
        self.assertEqual(feed(c, S, 840, 990).want, OFF)
        self.assertEqual(c.step(S, 1020).want, ON)
        feed(c, N, 1050, 1320)
        c.step(F, 1350)                                              # corta el enfriamiento
        self.assertEqual(feed(c, N, 1380, 1650).want, ON)
        self.assertEqual(c.step(N, 1680).want, OFF)

    def test_immediate_level_ignores_stability_and_minimum_off(self):
        c = cooled()
        self.assertEqual(c.step(C, 630), (ON, policy.R_IMMEDIATE, True))

    def test_minimum_off_delays_ordinary_on(self):
        c = cooled(limits(min_off_s=900))
        self.assertEqual(feed(c, S, 630, 1470).reason, policy.R_MIN_OFF)
        self.assertEqual(c.step(S, 1500).want, ON)

    def test_sample_gap_does_not_count_as_stability(self):
        c = policy.Channel(limits(min_on_s=0), 0)
        feed(c, N, 0, 240)
        self.assertEqual(c.step(N, 400).want, ON)                    # hueco de 160 s > 90
        self.assertEqual(feed(c, N, 430, 670).want, ON)
        self.assertEqual(c.step(N, 700).want, OFF)

    def test_invalid_limits_are_rejected(self):
        for changes in ({"off_level": "serious"}, {"on_level": "nominal"},
                        {"immediate_level": "fair"}, {"off_stable_s": 60},
                        {"on_stable_s": 119}, {"max_off_per_window": 0},
                        {"window_s": 60}, {"source": "celsius"}, {"extra": 1},
                        {"min_on_s": float("nan")}, {"min_on_s": True}):
            with self.assertRaises(policy.ConfigError, msg=changes):
                limits(**changes)
        with self.assertRaisesRegex(policy.ConfigError, "grados no habilitados"):
            limits(source="celsius")


class LossTests(unittest.TestCase):
    def test_lost_reading_never_yields_off_even_after_long_cool(self):
        c = policy.Channel(limits(min_on_s=0), 0)
        feed(c, N, 0, 270)
        for t in range(300, 7200, 30):
            self.assertEqual(c.step(None, t), (ON, policy.R_LOST, False))

    def test_lost_reading_turns_an_off_fan_on_at_once(self):
        c = cooled()
        self.assertEqual(c.step(None, 630), (ON, policy.R_LOST, False))

    def test_recovery_after_loss_requires_full_stability_again(self):
        c = policy.Channel(limits(min_on_s=0), 0)
        feed(c, N, 0, 270)
        c.step(None, 300)
        self.assertEqual(feed(c, N, 330, 600).want, ON)
        self.assertEqual(c.step(N, 630).want, OFF)

    def test_clock_going_backwards_turns_on_and_is_not_fresh(self):
        c = cooled()
        self.assertEqual(c.step(N, 100), (ON, policy.R_CLOCK, False))


class AntiCycleAndOverrideTests(unittest.TestCase):
    def test_cycle_limit_holds_on_and_never_forces_off(self):
        c = policy.Channel(limits(min_on_s=0, min_off_s=0), 0)
        t, offs = 0, 0
        for _ in range(3):                      # tres intentos de ciclo; se admiten dos
            for t in range(t, t + 301, 30):
                d = c.step(N, t)
            offs += d.want == OFF
            if d.want == ON:
                self.assertEqual(d.reason, policy.R_CYCLE)
            d = c.step(C, t + 30)
            self.assertEqual(d.want, ON)
            t += 60
        self.assertEqual(offs, 2)
        self.assertEqual(feed(c, N, t, 3600).reason, policy.R_CYCLE)
        self.assertEqual(feed(c, N, 3630, 4200).want, OFF)   # vencida la ventana

    def test_override_keeps_on_and_clearing_requires_stability(self):
        c = cooled()
        self.assertEqual(c.step(N, 630, keep_on=True), (ON, policy.R_OVERRIDE, True))
        self.assertEqual(feed(c, N, 660, 5000, keep_on=True).want, ON)
        self.assertEqual(feed(c, N, 5030, 5300).want, ON)
        self.assertEqual(c.step(N, 5330).want, OFF)


class RestartTests(unittest.TestCase):
    def test_restart_begins_on_whatever_the_previous_state_was(self):
        old = cooled()
        new = policy.Channel(limits(), 10_000, old.off_history)
        self.assertEqual(new.want, ON)
        self.assertEqual(feed(new, N, 10_000, 10_570).want, ON)
        self.assertEqual(new.step(N, 10_600).want, OFF)

    def test_off_history_survives_restart_and_blocks_cycling(self):
        new = policy.Channel(limits(), 1000, off_history=[400, 700])
        self.assertEqual(feed(new, N, 1000, 3990).reason, policy.R_CYCLE)
        self.assertEqual(new.step(N, 4020).want, OFF)        # 400 salió de la ventana

    def test_future_dated_history_counts_against_the_budget(self):
        new = policy.Channel(limits(), 0, off_history=[9e9, 9e9])
        self.assertEqual(feed(new, N, 0, 7200).reason, policy.R_CYCLE)


if __name__ == "__main__":
    unittest.main()
