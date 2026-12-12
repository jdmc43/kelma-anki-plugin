"""FSRS-7 for interim intervals in Anki (pure Python, no dependencies).

A float port of open-spaced-repetition/fsrs-rs v7.0.0 ``src/model_v7.rs`` and
the review step of ``src/model.rs`` (BSD-3-Clause, Copyright (c) 2023, Open
Spaced Repetition; see THIRD_PARTY_NOTICES.md), plus Kelma's scheduling policy
``kelma-fsrs7-policy`` v4. It follows KelmaSync's Go ``Scheduler7``
operation for operation; ``tests/fixtures/fsrs-rs-7.0.0-vectors.json``,
``tests/fixtures/kelma-fsrs7-policy-v2-vectors.json``,
``tests/fixtures/kelma-fsrs7-policy-v3-vectors.json`` and
``tests/fixtures/kelma-fsrs7-policy-v4-vectors.json`` (shared byte-for-byte
with KelmaSync, Kelma Review and the web) pin it.

Policy: memory advances with the elapsed time in fractional days on every
answer, so same-day reviews count. New and forgotten cards go through the
learning and relearning steps exactly as Anki and FSRS-6 do (``learning_step``);
a card that leaves its steps, and a review answered Hard, Good or Easy, is a
Review due after the interval rounded (half to even) to whole days, at least
one. With no steps for its phase, FSRS-7 picks short delays itself: an interval
that rounds to at least a day is a Review interval; shorter ones stay Learning
(or Relearning after Review), due after the interval in whole minutes, at least
60 s. An answer given before the account switched to FSRS-7
(``Config.switched_at_ms``, v2) can't leave a card short-term: it is a Review
due one day later instead. With "Spread out due dates" on (``Config.fuzz_since_ms``,
v4), an answer given since then that makes the card a Review is due after
``fuzzed_days`` of its whole days. ``Config.policy_version`` 1 or 2 reproduces the
older policies, which use the first step only as a minimum delay.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Iterable, Optional, Sequence

POLICY_VERSION = 4

DEFAULT_PARAMETERS: tuple[float, ...] = (
    0.1104, 2.2395, 3.9221, 11.7841, 6.1686, 0.6457, 3.6807, 1.9795, 0.0, 1.3826, 0.7024, 0.5999,
    0.8146, 0.6398, 1.0, 1.3207, 0.6707, 3.8668, 0.4416, 0.0934, 1.8631, 0.6162, 1.0869, 0.1567,
    0.0801, 0.2421, 0.9464, 0.1433, 0.7145, 0.0, 0.5667, 0.3734, 0.5333, 0.3048,
)

# fsrs-rs parameter_clipper_v7.rs. Parameters 1-3 must also be non-decreasing
# and parameter 26 at least max(parameter 25, 0.5).
_BOUNDS: tuple[tuple[float, float], ...] = (
    (0.0001, 50), (0.0001, 100), (0.0001, 100), (0.0001, 100),
    (1, 10), (0.001, 4), (0.1, 4),
    (0, 4), (0, 1.2), (0.3, 3), (0.01, 1.5), (0.1, 1), (0, 3.5), (0, 1), (1, 7),
    (0, 4), (0, 2), (0.5, 6), (0.001, 1.5), (0.001, 1), (0, 5), (0, 1), (1, 7),
    (0.01, 0.25), (0.01, 0.95), (0.2, 0.85), (0.5, 0.99), (0.01, 1), (0.1, 1),
    (0, 0.9), (0.1, 1.1), (0, 1), (0, 0.6), (0, 0.6),
)

DAY_MS = 86_400_000
_S_MIN, _S_MAX = 0.0001, 36_500.0
_D_MIN, _D_MAX = 1.0, 10.0
_DR_MIN, _DR_MAX = 0.0001, 0.9999
_NEWTON_STEPS = 7
_BISECTION_STEPS = 50
_MIN_T = 1.0 / 86_400.0

LEARNING, REVIEW, RELEARNING = "Learning", "Review", "Relearning"
RATINGS = {"Again": 1, "Hard": 2, "Good": 3, "Easy": 4}


def _clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


def round_half_even(value: float) -> float:
    lower = math.floor(value)
    difference = value - lower
    if difference > 0.5:
        return lower + 1.0
    if difference < 0.5:
        return float(lower)
    return float(lower) if lower % 2 == 0 else lower + 1.0


def validate_parameters(parameters: Sequence[float]) -> None:
    """Raise ValueError unless parameters are a valid FSRS-7 set."""
    if len(parameters) != 34:
        raise ValueError(f"FSRS-7 needs 34 parameters, got {len(parameters)}")
    for index, value in enumerate(parameters):
        low, high = _BOUNDS[index]
        if 1 <= index <= 3:
            low = max(low, parameters[index - 1])
        if index == 26:
            low = max(low, parameters[25])
        if not math.isfinite(value) or value < low or value > high:
            raise ValueError(f"FSRS-7 parameter[{index}]={value} outside [{low},{high}]")


@dataclass(frozen=True)
class Memory:
    stability: float
    difficulty: float
    stability_fast: float


class Model:
    """The FSRS-7 memory model for one parameter set."""

    def __init__(self, parameters: Sequence[float] = DEFAULT_PARAMETERS) -> None:
        validate_parameters(parameters)
        self.w = tuple(float(value) for value in parameters)

    def _initial_difficulty(self, rating: int) -> float:
        return self.w[4] - math.exp(self.w[5] * (rating - 1)) + 1.0

    def _next_difficulty(self, difficulty: float, rating: int, retention: float) -> float:
        delta = -self.w[6] * (rating - 3.0)
        if rating == 1:
            delta *= retention + 0.1
        damped = difficulty + (10.0 - difficulty) * delta / 9.0
        return _clamp(self._initial_difficulty(4) * 0.01 + damped * 0.99, _D_MIN, _D_MAX)

    def _stability_for_set(self, last_s: float, last_d: float, r: float, rating: int, start: int) -> float:
        w = self.w
        hard_penalty = w[start + 6] if rating == 2 else 1.0
        easy_bonus = w[start + 7] if rating == 4 else 1.0
        failure = w[start + 3] * ((last_s + 1.0) ** w[start + 4] - 1.0) * math.exp((1.0 - r) * w[start + 5])
        post_lapse = min(last_s, failure)
        increase = (
            math.exp(w[start] - 1.5)
            * (11.0 - last_d)
            * last_s ** (-w[start + 1])
            * (math.exp((1.0 - r) * w[start + 2]) - 1.0)
            * hard_penalty
            * easy_bonus
            + 1.0
        )
        result = max(post_lapse, last_s * increase) if rating > 1 else post_lapse
        return _clamp(result, _S_MIN, _S_MAX)

    def _fast_recall(self, t: float, stability_fast: float) -> float:
        t = max(t, 0.0)
        s_fast = _clamp(stability_fast, _S_MIN, _S_MAX)
        decay = -_clamp(self.w[23] * s_fast ** (self.w[33] - 0.3), 0.01, 0.95)
        factor = math.exp(min(math.log(self.w[25]) / decay, 60.0)) - 1.0
        return (1.0 + factor * (t / s_fast)) ** decay

    def _curve(self, t: float, memory: Memory) -> tuple[float, float]:
        """Recall probability after t days, and its derivative in t."""
        w = self.w
        t = max(t, 0.0)
        s = max(memory.stability, _S_MIN)
        s_fast = max(memory.stability_fast, _S_MIN)
        d = _clamp(memory.difficulty, _D_MIN, _D_MAX)

        decay1 = -_clamp(w[23] * s_fast ** (w[33] - 0.3), 0.01, 0.95)
        factor1 = math.exp(min(math.log(w[25]) / decay1, 60.0)) - 1.0
        base1 = 1.0 + factor1 * (t / s_fast)
        r1 = base1 ** decay1
        dr1 = decay1 * base1 ** (decay1 - 1.0) * factor1 / s_fast

        decay2 = -_clamp(w[24], 0.01, 0.95)
        factor2 = w[26] ** (1.0 / decay2) - 1.0
        timescale = math.exp((d - 5.0) * (w[32] - 0.3))
        base2 = 1.0 + factor2 * timescale * (t / s)
        r2 = base2 ** decay2
        dr2 = decay2 * base2 ** (decay2 - 1.0) * factor2 * timescale / s

        weight1 = w[27] * s_fast ** (-w[29])
        weight2 = w[28] * s ** w[30] * math.exp((d - 5.0) * (w[31] - 0.5))
        retention = (weight1 * r1 + weight2 * r2) / (weight1 + weight2)
        derivative = (weight1 * dr1 + weight2 * dr2) / max(weight1 + weight2, 1e-9)
        return retention * (1.0 - 2e-5) + 1e-5, derivative * (1.0 - 2e-5)

    def retrievability(self, t: float, memory: Memory) -> float:
        return self._curve(t, memory)[0]

    def initial_memory(self, rating: int) -> Memory:
        stability = _clamp(self.w[rating - 1], _S_MIN, _S_MAX)
        return Memory(
            stability,
            _clamp(self._initial_difficulty(rating), _D_MIN, _D_MAX),
            _clamp(stability * 0.8, _S_MIN, _S_MAX),
        )

    def next_memory(self, previous: Memory, elapsed_days: float, rating: int) -> Memory:
        last = Memory(
            _clamp(previous.stability, _S_MIN, _S_MAX),
            _clamp(previous.difficulty, _D_MIN, _D_MAX),
            _clamp(previous.stability_fast, _S_MIN, _S_MAX),
        )
        elapsed = max(elapsed_days, 0.0)
        r = self.retrievability(elapsed, last)
        slow = self._stability_for_set(last.stability, last.difficulty, r, rating, 7)
        r_fast = self._fast_recall(elapsed, last.stability_fast)
        fast = self._stability_for_set(last.stability_fast, last.difficulty, r_fast, rating, 15)
        if rating == 1:
            fast = min(fast, slow * 0.8)
        return Memory(slow, self._next_difficulty(last.difficulty, rating, r), _clamp(fast, _S_MIN, _S_MAX))

    def _bisection(self, memory: Memory, desired: float) -> float:
        low, high = 0.0, max(memory.stability, memory.stability_fast, 1.0)
        while self.retrievability(high, memory) > desired and high < _S_MAX:
            high = min(high * 2.0, _S_MAX)
        for _ in range(_BISECTION_STEPS):
            mid = (low + high) * 0.5
            if self.retrievability(mid, memory) > desired:
                low = mid
            else:
                high = mid
        return _clamp((low + high) * 0.5, 0.0, _S_MAX)

    def interval(self, memory: Memory, desired_retention: float) -> float:
        """Fractional days until recall falls to desired_retention."""
        desired = _clamp(desired_retention, _DR_MIN, _DR_MAX)
        if desired >= _DR_MAX:
            return 0.0
        state = Memory(
            _clamp(memory.stability, _S_MIN, _S_MAX),
            _clamp(memory.difficulty, _D_MIN, _D_MAX),
            _clamp(memory.stability_fast, _S_MIN, _S_MAX),
        )
        min_log_t, max_log_t = math.log(_MIN_T), math.log(_S_MAX)
        log_t = math.log(max(state.stability, state.stability_fast, _MIN_T))
        for _ in range(_NEWTON_STEPS):
            log_t = _clamp(log_t, min_log_t, max_log_t)
            t = _clamp(math.exp(log_t), _MIN_T, _S_MAX)
            recall, derivative = self._curve(t, state)
            slope = min(derivative * t, -1e-12)
            log_t -= _clamp((recall - desired) / slope, -4.0, 4.0)
            if not math.isfinite(log_t):
                return self._bisection(state, desired)
        interval = _clamp(math.exp(log_t), 0.0, _S_MAX)
        recall = self.retrievability(interval, state)
        if math.isfinite(recall) and abs(recall - desired) <= 1e-3:
            return interval
        return self._bisection(state, desired)


@dataclass(frozen=True)
class Card:
    """A card's FSRS-7 schedule after its latest review."""

    state: str
    memory: Memory
    due_at_ms: int
    last_review_ms: int
    interval_days: float  # unrounded model interval, before the maximum interval
    step: Optional[int] = None  # the learning or relearning step, while the card is in its steps


@dataclass(frozen=True)
class Config:
    parameters: tuple[float, ...] = DEFAULT_PARAMETERS
    desired_retention: float = 0.9
    learning_steps_seconds: tuple[int, ...] = (60, 600)
    relearning_steps_seconds: tuple[int, ...] = (600,)
    maximum_interval: int = 36_500
    # When the account switched to FSRS-7 (KelmaSync's fsrs7_switched_at_ms); None = unknown.
    switched_at_ms: Optional[int] = None
    policy_version: int = POLICY_VERSION
    # When the account turned "Spread out due dates" on (KelmaSync's fuzzing_since_ms); None = off.
    fuzz_since_ms: Optional[int] = None


_MASK64 = (1 << 64) - 1


def _splitmix64(value: int) -> int:
    """SplitMix64 (one step), modulo 2^64."""
    z = (value + 0x9E3779B97F4A7C15) & _MASK64
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK64
    return z ^ (z >> 31)


def fuzzed_days(days: int, maximum_interval: int, previous_answer_ms: int) -> int:
    """Policy v4's spread of a Review interval of ``days`` whole days, as every port computes it.

    The standard FSRS ranges (±15% up to a week, ±10% to 20 days, ±5% beyond,
    plus a day) and a draw seeded with the card's previous answer (epoch ms; 0
    for its first), known before the answer, so the apps agree to the day.
    """
    if days < 3:
        return days
    d = float(days)
    delta = 1.0 + 0.15 * max(min(d, 7.0) - 2.5, 0.0)
    delta += 0.10 * max(min(d, 20.0) - 7.0, 0.0)
    delta += 0.05 * max(d - 20.0, 0.0)
    low = max(2, math.floor(d - delta + 0.5))
    high = min(math.floor(d + delta + 0.5), maximum_interval)
    low = min(low, high)
    unit = (_splitmix64(previous_answer_ms & _MASK64) >> 11) / float(1 << 53)
    return low + math.floor(unit * (high - low + 1))


def learning_step(step: int, rating: int, steps_seconds: Sequence[int]) -> Optional[tuple[int, int]]:
    """(next step, delay in ms) through Anki-style learning steps, or None when the card graduates.

    Again restarts the steps; Hard repeats the step (on the first step: halfway
    to the second, or 1.5 times a lone step); Good moves on; Easy graduates. A
    step past the end of the list (the steps were shortened) graduates unless
    the answer is Again.
    """
    steps = [seconds * 1000 for seconds in steps_seconds]
    if not steps or (step >= len(steps) and rating != 1):
        return None
    if rating == 1:
        return 0, steps[0]
    if rating == 2:
        if step > 0:
            return step, steps[step]
        return 0, steps[0] * 3 // 2 if len(steps) == 1 else (steps[0] + steps[1]) // 2
    if rating == 3 and step + 1 < len(steps):
        return step + 1, steps[step + 1]
    return None


class Scheduler:
    """FSRS-7 with kelma-fsrs7-policy v4."""

    def __init__(self, config: Config = Config()) -> None:
        if not 0 < config.desired_retention <= 1:
            raise ValueError("desired retention must be in (0, 1]")
        if not 1 <= config.maximum_interval <= 36_500:
            raise ValueError("maximum interval must be in [1, 36500]")
        if not 1 <= config.policy_version <= POLICY_VERSION:
            raise ValueError(f"unknown FSRS-7 policy v{config.policy_version}")
        self.config = config
        self.model = Model(config.parameters)

    def review(self, card: Optional[Card], rating: int, reviewed_at_ms: int) -> Card:
        result = self._place(card, rating, reviewed_at_ms)
        fuzz_since = self.config.fuzz_since_ms
        if (result.state == REVIEW and self.config.policy_version >= 4 and fuzz_since is not None
                and reviewed_at_ms >= fuzz_since):
            days = (result.due_at_ms - reviewed_at_ms) // DAY_MS
            previous = card.last_review_ms if card is not None else 0
            spread = fuzzed_days(days, self.config.maximum_interval, previous)
            return replace(result, due_at_ms=reviewed_at_ms + spread * DAY_MS)
        return result

    def _place(self, card: Optional[Card], rating: int, reviewed_at_ms: int) -> Card:
        if rating not in (1, 2, 3, 4):
            raise ValueError(f"invalid rating {rating}")
        if card is None:
            memory = self.model.initial_memory(rating)
            previous_state, previous_step = LEARNING, 0
        else:
            elapsed = max((reviewed_at_ms - card.last_review_ms) / DAY_MS, 0.0)
            memory = self.model.next_memory(card.memory, elapsed, rating)
            previous_state, previous_step = card.state, card.step
        raw = self.model.interval(memory, self.config.desired_retention)
        interval = min(raw, float(self.config.maximum_interval))
        days = round_half_even(interval)
        relearning = previous_state in (REVIEW, RELEARNING)
        steps = self.config.relearning_steps_seconds if relearning else self.config.learning_steps_seconds
        graduated = Card(REVIEW, memory, reviewed_at_ms + max(int(days), 1) * DAY_MS, reviewed_at_ms, raw)
        switched_at = self.config.switched_at_ms
        if switched_at is not None and reviewed_at_ms < switched_at:
            return graduated
        if steps and self.config.policy_version >= 3:
            if previous_state == REVIEW:
                if rating != 1:
                    return graduated
                return Card(RELEARNING, memory, reviewed_at_ms + steps[0] * 1000, reviewed_at_ms, raw, step=0)
            moved = learning_step(previous_step or 0, rating, steps)
            if moved is None:
                return graduated
            return Card(previous_state, memory, reviewed_at_ms + moved[1], reviewed_at_ms, raw, step=moved[0])
        if days >= 1:
            return graduated
        # Policy v1 and v2 use the first step as the floor; v3 gets here only without steps.
        floor_ms = (steps[0] if steps else 60) * 1000
        delay_ms = max(int(round_half_even(interval * 1440)) * 60_000, floor_ms)
        return Card(RELEARNING if relearning else LEARNING, memory, reviewed_at_ms + delay_ms, reviewed_at_ms, raw)

    def replay(self, reviews: Iterable[tuple[int, int]]) -> Optional[Card]:
        """Replay (reviewed_at_ms, rating) pairs ordered by time; None if there are none."""
        card: Optional[Card] = None
        for reviewed_at_ms, rating in sorted(reviews):
            card = self.review(card, rating, reviewed_at_ms)
        return card

    def retrievability(self, card: Card, at_ms: int) -> float:
        return self.model.retrievability(max((at_ms - card.last_review_ms) / DAY_MS, 0.0), card.memory)
