"""Channel and transmit power planning for the managed radios.

Pure functions: the inputs are built by ``rf.py`` from the APs' scans and
status, the outputs are applied by ``rf_service.py``.

The model:

- Two managed radios interfere in proportion to how loudly each hears the
  other (``weight``, from RSSI) times how much their channel blocks overlap
  (``rf_channels.overlap``). Radios on different bands never interfere.
- Each radio also pays an external cost per candidate channel: foreign
  access points it heard there, and the channel's measured busy time.
- Moving a radio costs a little (more with clients on it), so a plan only
  moves radios when that buys a real improvement.

The solver starts from the current channels and from several greedy
orderings, then improves each start by single-radio moves until none helps,
and keeps the cheapest result. Networks this controller manages have tens of
radios at most, so this runs in milliseconds and is deterministic (fixed
seed).
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Iterable

from apctl.rf_channels import Span, overlap, span_of

# RSSI (dBm) at which a neighbour counts as interference weight 1. -82 dBm is
# the 802.11 clear-channel threshold for a 20 MHz OFDM signal: anything louder
# makes the radios share airtime.
CCA_DBM = -82
MAX_WEIGHT = 1000.0
# Weight assumed between two radios on the same band when no scan has
# measured them yet (as if they heard each other at about -70 dBm): the
# planner then spreads them out instead of assuming they are independent.
UNKNOWN_WEIGHT = 16.0
# Weight for a pair where both radios were scanned and neither heard the other.
UNHEARD_WEIGHT = 0.05
# A foreign AP counts for half of a managed one at the same level: its load is
# unknown and usually lighter than ours.
FOREIGN_FACTOR = 0.5
# Cost per percent of measured busy time on a candidate channel.
BUSY_FACTOR = 0.1
# Cost of moving a radio, plus this much per connected client. A move by
# channel switch announcement costs clients little, but a single scan is a
# noisy measurement: a move must win by more than that noise.
MOVE_COST = 5.0
MOVE_COST_PER_CLIENT = 1.0


def weight(rssi: float) -> float:
    """Interference weight of a neighbour heard at ``rssi`` dBm."""
    return min(MAX_WEIGHT, 10 ** ((rssi - CCA_DBM) / 10))


@dataclass
class PlanRadio:
    key: str
    host: str
    band: str
    width: int
    current: int = 0
    candidates: list[int] = field(default_factory=list)
    # A fixed channel the planner must keep (operator pin); 0 = free.
    pinned: int = 0
    clients: int = 0
    # Extra cost per candidate channel (foreign APs, busy time).
    external: dict[int, float] = field(default_factory=dict)

    def choices(self) -> list[int]:
        if self.pinned:
            return [self.pinned]
        return list(self.candidates)

    def current_valid(self) -> bool:
        return self.current in self.choices()


@dataclass
class Plan:
    assignment: dict[str, int]
    cost_current: float | None
    cost_planned: float
    changes: list[dict]

    @property
    def improvement_pct(self) -> float:
        if self.cost_current is None:
            return 100.0
        if self.cost_current <= 0:
            return 0.0
        return round(100 * (self.cost_current - self.cost_planned) / self.cost_current, 1)


class _Model:
    def __init__(self, radios: list[PlanRadio], weights: dict[frozenset[str], float]) -> None:
        self.radios = {r.key: r for r in radios}
        self.order = [r.key for r in radios]
        self.neigh: dict[str, list[tuple[str, float]]] = {k: [] for k in self.order}
        for a in radios:
            for b in radios:
                if a.key < b.key and a.band == b.band:
                    w = weights.get(frozenset((a.key, b.key)), UNKNOWN_WEIGHT)
                    if w > 0:
                        self.neigh[a.key].append((b.key, w))
                        self.neigh[b.key].append((a.key, w))
        self._spans: dict[tuple[str, int, int], Span | None] = {}

    def span(self, key: str, ch: int) -> Span | None:
        r = self.radios[key]
        k = (r.band, ch, r.width)
        if k not in self._spans:
            self._spans[k] = span_of(r.band, ch, r.width)
        return self._spans[k]

    def own_cost(self, key: str, ch: int, *, moves: bool = True) -> float:
        r = self.radios[key]
        c = r.external.get(ch, 0.0)
        if moves and r.current and ch != r.current:
            c += MOVE_COST + MOVE_COST_PER_CLIENT * r.clients
        return c

    def pair_cost(self, key: str, ch: int, assign: dict[str, int]) -> float:
        s = self.span(key, ch)
        total = 0.0
        for other, w in self.neigh[key]:
            och = assign.get(other)
            if och:
                total += w * overlap(s, self.span(other, och))
        return total

    def total(self, assign: dict[str, int], *, moves: bool = True) -> float:
        cost = 0.0
        for k in self.order:
            ch = assign.get(k)
            if not ch:
                continue
            cost += self.own_cost(k, ch, moves=moves)
            # Each pair once: only count neighbours after this radio.
            s = self.span(k, ch)
            for other, w in self.neigh[k]:
                if other > k and assign.get(other):
                    cost += w * overlap(s, self.span(other, assign[other]))
        return cost

    def improve(self, assign: dict[str, int]) -> dict[str, int]:
        assign = dict(assign)
        for _ in range(50):
            changed = False
            for k in self.order:
                choices = self.radios[k].choices()
                if len(choices) < 2:
                    continue
                best_ch = assign.get(k, choices[0])
                best = self.own_cost(k, best_ch) + self.pair_cost(k, best_ch, assign)
                for ch in choices:
                    c = self.own_cost(k, ch) + self.pair_cost(k, ch, assign)
                    if c < best - 1e-9:
                        best, best_ch = c, ch
                if assign.get(k) != best_ch:
                    assign[k] = best_ch
                    changed = True
            if not changed:
                break
        return assign

    def greedy(self, order: Iterable[str]) -> dict[str, int]:
        assign: dict[str, int] = {}
        for k in order:
            choices = self.radios[k].choices()
            if not choices:
                continue
            assign[k] = min(choices, key=lambda ch: (self.own_cost(k, ch) + self.pair_cost(k, ch, assign), ch))
        return assign


def plan_channels(
    radios: list[PlanRadio],
    weights: dict[frozenset[str], float],
    *,
    seed: int = 0,
    restarts: int = 8,
) -> Plan:
    """Cheapest channel per radio (see module docstring)."""
    radios = sorted(radios, key=lambda r: r.key)
    model = _Model(radios, weights)
    planned = [r for r in radios if r.choices()]
    current = {r.key: r.current for r in planned if r.current_valid()}
    all_valid = len(current) == len(planned)

    starts: list[dict[str, int]] = []
    if current:
        # Radios whose current channel is not allowed get a greedy pick first.
        start = dict(current)
        for r in planned:
            if r.key not in start:
                start[r.key] = min(
                    r.choices(),
                    key=lambda ch, k=r.key: (model.own_cost(k, ch) + model.pair_cost(k, ch, start), ch),
                )
        starts.append(start)
    # Most-connected radios first, then shuffled orders.
    by_degree = sorted((r.key for r in planned), key=lambda k: (-sum(w for _, w in model.neigh[k]), k))
    starts.append(model.greedy(by_degree))
    rng = random.Random(seed)
    for _ in range(restarts):
        order = [r.key for r in planned]
        rng.shuffle(order)
        starts.append(model.greedy(order))

    best: dict[str, int] | None = None
    best_cost = 0.0
    for s in starts:
        a = model.improve(s)
        c = model.total(a)
        if best is None or c < best_cost - 1e-9:
            best, best_cost = a, c
    best = best or {}

    changes = []
    for r in planned:
        ch = best.get(r.key)
        if ch and ch != r.current:
            changes.append({"key": r.key, "host": r.host, "band": r.band, "from": r.current, "to": ch, "width": r.width})
    return Plan(
        assignment=best,
        cost_current=round(model.total(current, moves=False), 2) if all_valid and planned else None,
        cost_planned=round(model.total(best, moves=False), 2),
        changes=changes,
    )


def keep_current(plan: Plan, min_improvement_pct: float) -> bool:
    """True when a plan is not worth applying (hysteresis).

    A plan that moves a radio off a channel it may not use is always worth it;
    otherwise it must lower the interference cost by ``min_improvement_pct``.
    """
    if not plan.changes:
        return True
    if plan.cost_current is None:
        return False
    return plan.improvement_pct < min_improvement_pct


def plan_fallbacks(
    radios: list[PlanRadio],
    weights: dict[frozenset[str], float],
    assign: dict[str, int],
    options: dict[str, list[int]],
) -> dict[str, int]:
    """Channel each radio in ``options`` should fall back to after radar.

    ``options`` maps the radios that sit on a DFS channel to the channels they
    may fall back to (those that need no radar check). Each gets the cheapest
    one given the foreign networks it hears, the other radios where they are
    now (``assign``) and the fallbacks already chosen, so that two APs hit by
    the same radar do not land on the same channel.
    """
    radios = sorted(radios, key=lambda r: r.key)
    model = _Model(radios, weights)
    where = {k: ch for k, ch in assign.items() if k not in options and k in model.radios}
    out: dict[str, int] = {}
    order = sorted(
        (k for k in options if k in model.radios and options[k]),
        key=lambda k: (-sum(w for _, w in model.neigh[k]), k),
    )
    for k in order:
        ch = min(options[k], key=lambda c: (model.own_cost(k, c, moves=False) + model.pair_cost(k, c, where), c))
        out[k] = ch
        where[k] = ch
    return out


# -- transmit power ----------------------------------------------------------


@dataclass
class PowerRadio:
    key: str
    # Current transmit power (dBm) and the radio's limits.
    txpower: int
    min_dbm: int
    max_dbm: int
    # RSSI (dBm) at which each managed neighbour on the same band heard this
    # radio, measured while it transmitted at ``txpower``.
    heard_by: list[float] = field(default_factory=list)


def plan_power(
    radios: list[PowerRadio],
    *,
    target_dbm: int = -70,
    neighbours: int = 3,
    min_step_db: int = 3,
) -> dict[str, int]:
    """New transmit power per radio, only for radios that should change.

    Same idea as Cisco's TPC: lower a radio's power until its ``neighbours``-th
    loudest managed neighbour hears it at ``target_dbm``. A radio with fewer
    neighbours than that is the only coverage somewhere, so it goes back to
    full power. Changes smaller than ``min_step_db`` are skipped (hysteresis);
    the result is clamped to the radio's limits.
    """
    out: dict[str, int] = {}
    for r in radios:
        if r.max_dbm <= 0 or r.txpower <= 0:
            continue
        heard = sorted(r.heard_by, reverse=True)
        if len(heard) >= neighbours:
            want = r.txpower + (target_dbm - heard[neighbours - 1])
        else:
            want = r.max_dbm
        want = int(round(max(r.min_dbm, min(r.max_dbm, want))))
        if abs(want - r.txpower) >= min_step_db:
            out[r.key] = want
    return out
