"""Time-of-use accounting for a Home Assistant tariff-state sensor (no HA imports)."""
from __future__ import annotations

from collections import deque


def parse_home_rate(value: object) -> float | None:
    try:
        rate = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return rate if 0 <= rate <= 10 else None


def tariff_period(state: str | None) -> str:
    # ZLinky full names can be singular or plural; older TIC meters may expose HC../HP..
    normalized = " ".join((state or "").upper().split())
    if normalized in {"HEURE CREUSE", "HEURES CREUSES", "HC", "HC.."}:
        return "off_peak"
    if normalized in {"HEURE PLEINE", "HEURES PLEINES", "HP", "HP.."}:
        return "peak"
    return "fallback"


def is_off_peak(state: str | None) -> bool:
    return tariff_period(state) == "off_peak"


class TariffClock:
    """Split each sampling interval at the actual tariff state-change timestamps."""

    def __init__(self, timestamp: float, state: str | None) -> None:
        self._sampled_at = timestamp
        self._off_peak = is_off_peak(state)
        self._changes: deque[tuple[float, bool]] = deque()

    def observe(self, timestamp: float, state: str | None) -> None:
        off_peak = is_off_peak(state)
        last_off_peak = self._changes[-1][1] if self._changes else self._off_peak
        if last_off_peak != off_peak:
            last_at = self._changes[-1][0] if self._changes else self._sampled_at
            self._changes.append((max(last_at, timestamp), off_peak))

    def sample(self, timestamp: float) -> tuple[float, float]:
        """Return (total seconds, off-peak seconds) since the previous sample."""
        start = self._sampled_at
        if timestamp <= start:
            return 0.0, 0.0
        off_peak_seconds = 0.0
        cursor = start
        while self._changes and self._changes[0][0] <= timestamp:
            change_at, off_peak = self._changes.popleft()
            if self._off_peak:
                off_peak_seconds += change_at - cursor
            self._off_peak = off_peak
            cursor = change_at
        if self._off_peak:
            off_peak_seconds += timestamp - cursor
        self._sampled_at = timestamp
        return timestamp - start, off_peak_seconds


class CounterTariffWindow:
    """Keep the tariff split until a kWh counter reports a different value."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._elapsed = self._off_peak = 0.0

    def sample(self, seconds: float, off_peak_seconds: float, delta: float | None) -> float:
        # None (no reading/baseline) and negative deltas end the window without credit.
        if delta is None:
            self.reset()
            return 0.0
        self._elapsed += seconds
        self._off_peak += off_peak_seconds
        if delta == 0:
            return 0.0
        share = self._off_peak / self._elapsed if delta > 0 and self._elapsed > 0 else 0.0
        self.reset()
        return share


def grid_cost(kwh: float, off_peak_kwh: float, peak_price: float, off_peak_price: float) -> float:
    """Price unobserved energy at the peak rate; never allocate more than the total."""
    off_peak_kwh = max(0.0, min(off_peak_kwh, kwh))
    return (kwh - off_peak_kwh) * peak_price + off_peak_kwh * off_peak_price
