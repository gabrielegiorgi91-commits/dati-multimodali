"""D2 belief rule for C2: the believed end of a known interruption is the conditional
quantile (default: median) of its duration given how long it has already lasted, from a
Kaplan-Meier estimate on real interruption episodes detected by interruptions.py.

Data used (declared): episodes with strong evidence whose start was observed
(not left-censored); duration = upper bound `duration_hi_s`; episodes still open at the end
of collection are right-censored. Beyond the last observed duration the data say nothing:
the rule then believes the interruption lasts the whole day (as the conservative rule of C2).

Limits: one day of bus/tram data (no metro); only interruptions long enough to be detected
(gap >= max(20 min, 3 headways)), so short interruptions are missing and the rule
overestimates them; the duration is how long the service was missing at the stop, not the
duration of the cause. Same interface as the C2 rules: rule(effect, tau) -> believed end."""
import pandas as pd

PERSIST_END = 48 * 3600          # same "whole day" value as C2 (c2_dynamic.PERSIST_END)


def kaplan_meier(durations, censored):
    """Kaplan-Meier survival S(t) = P(T > t). Returns [(t, S(t))] at each distinct event time,
    increasing. Censored observations count as at risk up to and including their time."""
    obs = sorted(zip(durations, censored))
    n = len(obs)
    steps, s, i = [], 1.0, 0
    while i < n:
        t = obs[i][0]
        d = c = 0
        while i < n and obs[i][0] == t:
            if obs[i][1]:
                c += 1
            else:
                d += 1
            i += 1
        at_risk = n - (i - d - c)
        if d:
            s *= 1 - d / at_risk
            steps.append((int(t), s))
    return steps


def load_durations(path, evidence='forte'):
    """(durations in seconds, right-censored flags) of the episodes with the given evidence and an
    observed start."""
    e = pd.read_parquet(path)
    e = e[(e.evidence == evidence) & ~e.left_censored]
    if e.empty:
        raise ValueError(f'nessun episodio {evidence} con inizio osservato in {path}')
    return e.duration_hi_s.astype(int).tolist(), e.right_censored.astype(bool).tolist()


class DurationRule:
    def __init__(self, durations, censored, q=0.5, source=''):
        if not 0 < q < 1:
            raise ValueError('quantile fuori da (0, 1)')
        self.steps = kaplan_meier(durations, censored)
        if not self.steps:
            raise ValueError('nessuna durata osservata per intero')
        self.q = q
        self.n = len(durations)
        self.n_censored = sum(bool(c) for c in censored)
        self.source = source
        self.__name__ = f'predictive_km_q{q}'

    def survival(self, a):
        s = 1.0
        for t, st in self.steps:
            if t > a:
                break
            s = st
        return s

    def remaining_end(self, a):
        """Smallest event time t > a with S(t) <= q * S(a), i.e. the conditional q-quantile of the
        duration given it exceeds a; None when the data end before it (no estimate)."""
        target = self.q * self.survival(a)
        for t, st in self.steps:
            if t > a and st <= target + 1e-12:
                return t
        return None

    def __call__(self, e, tau):
        a = max(0, int(tau) - int(e.start))
        t = self.remaining_end(a)
        return PERSIST_END if t is None else int(e.start) + t

    def summary(self):
        """Believed total duration (min) after 0, 30, 60, 90 and 120 minutes already elapsed."""
        out = {}
        for m in (0, 30, 60, 90, 120):
            t = self.remaining_end(m * 60)
            out[m] = None if t is None else round(t / 60, 1)
        return dict(episodes=self.n, censored=self.n_censored, quantile=self.q,
                    last_event_min=round(self.steps[-1][0] / 60, 1), believed_total_min=out,
                    source=self.source)


def from_episodes(path, q=0.5, evidence='forte'):
    d, c = load_durations(path, evidence)
    return DurationRule(d, c, q, source=str(path))
