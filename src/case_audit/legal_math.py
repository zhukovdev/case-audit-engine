"""Deterministic legal math core (Layer 3).

All money is ``Decimal``; no ``float`` is accepted from configuration. Every case
parameter comes from a JSON config (see ``examples/synthetic_case.json``).

Implements:
  * Art. 395 Civil Code of the RF interest: a payment made on day P keeps the old
    principal through P, the reduced principal applies from P + 1; sub-periods are
    split on key-rate changes, on P + 1 and on year-length changes (365/366);
    each sub-period is rounded to 0.01 with ROUND_HALF_UP.
  * Art. 183 APK RF indexation estimate: chained annual CPI factor.
  * Writ-of-execution deadline control (presentation term from entry into force
    or from the last return of the writ).
  * Recovery scenarios built from the above.
"""

from __future__ import annotations

import argparse
import calendar
import json
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

CENT = Decimal("0.01")
HUNDRED = Decimal(100)
ZERO = Decimal("0.00")
DEFAULT_RATES_DIR = Path(__file__).resolve().parents[2] / "data" / "rates"


# --------------------------------------------------------------------------- #
# Primitives
# --------------------------------------------------------------------------- #
def q2(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def fmt_rub(value: Decimal) -> str:
    """``1234567.5`` -> ``1 234 567,50``."""
    return format(q2(value), ",.2f").replace(",", " ").replace(".", ",")


def days_in_year(year: int) -> int:
    return 366 if calendar.isleap(year) else 365


def add_years(d: date, years: int) -> date:
    """Shift by whole years; 29 Feb falls back to 28 Feb (earlier = conservative)."""
    try:
        return d.replace(year=d.year + years)
    except ValueError:
        return date(d.year + years, 2, 28)


def to_decimal(value: Any, field: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{field}: float/bool not allowed, use a decimal string")
    if isinstance(value, (str, int, Decimal)):
        try:
            return Decimal(value)
        except ArithmeticError as exc:
            raise ValueError(f"{field}: invalid decimal {value!r}") from exc
    raise ValueError(f"{field}: unsupported type {type(value).__name__}")


def to_date(value: Any, field: str) -> date:
    if not isinstance(value, str):
        raise ValueError(f"{field}: ISO date string expected")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field}: invalid ISO date {value!r}") from exc


def _require(obj: Mapping[str, Any], key: str, where: str) -> Any:
    if key not in obj:
        raise ValueError(f"{where}: missing required key '{key}'")
    return obj[key]


def _load_json(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh, parse_float=Decimal)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top-level JSON object expected")
    return data


# --------------------------------------------------------------------------- #
# Reference tables
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RateTable:
    """Key-rate history: ascending ``(effective_from, percent)``."""

    entries: Tuple[Tuple[date, Decimal], ...]

    def __post_init__(self) -> None:
        dates = [d for d, _ in self.entries]
        if not dates or dates != sorted(set(dates)):
            raise ValueError("rate table must be non-empty, strictly ascending by date")

    def rate_on(self, d: date) -> Decimal:
        if d < self.entries[0][0]:
            raise ValueError(f"no key rate defined on {d.isoformat()} (table starts {self.entries[0][0]})")
        current = self.entries[0][1]
        for eff, pct in self.entries:
            if eff > d:
                break
            current = pct
        return current

    def change_dates(self) -> List[date]:
        return [d for d, _ in self.entries]


def load_rate_table(path: Path) -> RateTable:
    data = _load_json(path)
    rows = _require(data, "rates", str(path))
    return RateTable(
        tuple(
            (to_date(r["effective_from"], "effective_from"), to_decimal(r["rate_percent"], "rate_percent"))
            for r in rows
        )
    )


def load_cpi_table(path: Path) -> Dict[int, Decimal]:
    data = _load_json(path)
    raw = _require(data, "annual_cpi_percent", str(path))
    return {int(y): to_decimal(v, f"cpi[{y}]") for y, v in raw.items()}


# --------------------------------------------------------------------------- #
# Art. 395 Civil Code
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Payment:
    pay_date: date
    amount: Decimal
    channel: str
    doc_ref: str


@dataclass(frozen=True)
class AccrualRow:
    start: date
    end: date
    days: int
    principal: Decimal
    rate: Decimal
    year_days: int
    interest: Decimal


@dataclass(frozen=True)
class Art395Result:
    total: Decimal
    rows: Tuple[AccrualRow, ...]
    ending_principal: Decimal


def _principal_on(initial: Decimal, paid_by_date: Mapping[date, Decimal], d: date) -> Decimal:
    """Principal in force on day ``d``: all payments strictly BEFORE ``d`` are deducted."""
    paid = sum((a for pd, a in paid_by_date.items() if pd < d), ZERO)
    return max(initial - paid, ZERO)


def calc_art395(
    start: date,
    end: date,
    payments: Sequence[Payment],
    initial_principal: Decimal,
    rates: RateTable,
) -> Art395Result:
    """Interest under Art. 395 Civil Code over ``[start, end]`` inclusive."""
    if end < start:
        return Art395Result(ZERO, (), initial_principal)

    paid: Dict[date, Decimal] = {}
    for p in payments:
        paid[p.pay_date] = paid.get(p.pay_date, ZERO) + p.amount

    splits = {start}
    splits.update(d for d in rates.change_dates() if start < d <= end)
    splits.update(pd + timedelta(days=1) for pd in paid if start < pd + timedelta(days=1) <= end)
    for yr in range(start.year + 1, end.year + 1):
        jan1 = date(yr, 1, 1)
        if days_in_year(yr - 1) != days_in_year(yr) and start < jan1 <= end:
            splits.add(jan1)

    ordered = sorted(splits)
    rows: List[AccrualRow] = []
    total = ZERO
    for i, s in enumerate(ordered):
        e = ordered[i + 1] - timedelta(days=1) if i + 1 < len(ordered) else end
        principal = _principal_on(initial_principal, paid, s)
        days = (e - s).days + 1
        rate = rates.rate_on(s)
        yd = days_in_year(s.year)
        interest = q2(principal * Decimal(days) * rate / (HUNDRED * Decimal(yd)))
        rows.append(AccrualRow(s, e, days, principal, rate, yd, interest))
        total += interest

    ending = max(initial_principal - sum((a for pd, a in paid.items() if pd <= end), ZERO), ZERO)
    return Art395Result(total, tuple(rows), ending)


# --------------------------------------------------------------------------- #
# Art. 183 APK RF indexation (chained CPI)
# --------------------------------------------------------------------------- #
def cpi_chain_factor(
    cpi: Mapping[int, Decimal],
    first_year: int,
    as_of: date,
    current_year_pct: Optional[Decimal] = None,
    pro_rate_current_year: bool = True,
) -> Decimal:
    """Product of ``(1 + pct/100)`` for ``first_year .. as_of.year``.

    Full years come from the CPI table. The year of ``as_of`` uses the table if
    present, otherwise ``current_year_pct`` (forecast); optionally pro-rated by
    elapsed days.
    """
    factor = Decimal(1)
    for year in range(first_year, as_of.year):
        if year not in cpi:
            raise ValueError(f"CPI for {year} missing in reference table")
        factor *= Decimal(1) + cpi[year] / HUNDRED
    pct = cpi.get(as_of.year, current_year_pct)
    if pct is None:
        raise ValueError(f"CPI for {as_of.year} missing and no forecast supplied")
    share = Decimal(1)
    if pro_rate_current_year:
        elapsed = (as_of - date(as_of.year, 1, 1)).days + 1
        share = Decimal(elapsed) / Decimal(days_in_year(as_of.year))
    return factor * (Decimal(1) + pct / HUNDRED * share)


def indexation_amount(base: Decimal, factor: Decimal) -> Decimal:
    return q2(base * (factor - Decimal(1)))


# --------------------------------------------------------------------------- #
# Writs of execution: presentation deadlines
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Writ:
    writ_id: str
    case_ref: str
    force_date: date
    last_return_date: Optional[date]
    principal: Decimal
    interest: Decimal
    costs: Decimal
    term_years: int = 3

    @property
    def total(self) -> Decimal:
        return self.principal + self.interest + self.costs


@dataclass(frozen=True)
class WritStatus:
    writ: Writ
    deadline: date
    days_left: int
    state: str  # "expired" | "urgent" | "active"


def writ_deadline(writ: Writ) -> date:
    """Term runs from entry into force, restarting from the last return of the writ."""
    start = writ.last_return_date or writ.force_date
    return add_years(start, writ.term_years)


def writ_status(writ: Writ, as_of: date, warn_days: int = 90) -> WritStatus:
    deadline = writ_deadline(writ)
    left = (deadline - as_of).days
    if left < 0:
        state = "expired"
    elif left <= warn_days:
        state = "urgent"
    else:
        state = "active"
    return WritStatus(writ, deadline, left, state)


# --------------------------------------------------------------------------- #
# Case config
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PaymentMode:
    name: str
    channels: Optional[Tuple[str, ...]]
    use_anchor: bool
    include_post_anchor: bool


@dataclass(frozen=True)
class CaseConfig:
    case_id: str
    as_of: date
    initial_principal: Decimal
    payments: Tuple[Payment, ...]
    anchor_date: Optional[date]
    anchor_remaining: Optional[Decimal]
    modes: Tuple[PaymentMode, ...]
    primary_mode: str
    limitation_years: int
    extended_start: Optional[date]
    discount_percent: Tuple[Decimal, ...]
    cpi_first_year: Optional[int]
    cpi_forecast: Tuple[Decimal, ...]
    cpi_pro_rate: bool
    writs: Tuple[Writ, ...]
    warn_days: int


def parse_case(data: Mapping[str, Any]) -> CaseConfig:
    where = "case"
    payments = tuple(
        Payment(
            to_date(_require(p, "date", "payment"), "payment.date"),
            to_decimal(_require(p, "amount", "payment"), "payment.amount"),
            str(p.get("channel", "unknown")),
            str(p.get("doc_ref", "")),
        )
        for p in _require(data, "payments", where)
    )
    recon = data.get("reconciliation") or {}
    anchor_date = to_date(recon["anchor_date"], "anchor_date") if "anchor_date" in recon else None
    anchor_rem = to_decimal(recon["remaining_principal"], "remaining_principal") if "remaining_principal" in recon else None
    if (anchor_date is None) != (anchor_rem is None):
        raise ValueError("reconciliation: anchor_date and remaining_principal go together")

    pm = data.get("payment_modes") or {}
    modes_raw: Mapping[str, Any] = pm.get("modes") or {
        "as_recorded": {"channels": None, "use_anchor": False, "include_post_anchor": True}
    }
    modes = tuple(
        PaymentMode(
            name,
            tuple(m["channels"]) if m.get("channels") else None,
            bool(m.get("use_anchor", False)),
            bool(m.get("include_post_anchor", True)),
        )
        for name, m in modes_raw.items()
    )
    primary = str(pm.get("primary", modes[0].name))
    if primary not in {m.name for m in modes}:
        raise ValueError(f"payment_modes.primary '{primary}' is not defined")
    if any(m.use_anchor for m in modes) and anchor_date is None:
        raise ValueError("a payment mode uses the anchor but reconciliation is not set")

    sc = data.get("scenarios") or {}
    cpi = sc.get("cpi") or {}
    writs = tuple(
        Writ(
            writ_id=str(_require(w, "writ_id", "writ")),
            case_ref=str(w.get("case_ref", "")),
            force_date=to_date(_require(w, "force_date", "writ"), "writ.force_date"),
            last_return_date=to_date(w["last_return_date"], "last_return_date") if w.get("last_return_date") else None,
            principal=to_decimal(w.get("principal", "0"), "writ.principal"),
            interest=to_decimal(w.get("interest", "0"), "writ.interest"),
            costs=to_decimal(w.get("costs", "0"), "writ.costs"),
            term_years=int(w.get("term_years", 3)),
        )
        for w in data.get("writs") or []
    )
    return CaseConfig(
        case_id=str(_require(data, "case_id", where)),
        as_of=to_date(_require(data, "as_of_date", where), "as_of_date"),
        initial_principal=to_decimal(_require(data, "initial_principal", where), "initial_principal"),
        payments=tuple(sorted(payments, key=lambda p: p.pay_date)),
        anchor_date=anchor_date,
        anchor_remaining=anchor_rem,
        modes=modes,
        primary_mode=primary,
        limitation_years=int(sc.get("limitation_years", 3)),
        extended_start=to_date(sc["extended_start"], "extended_start") if sc.get("extended_start") else None,
        discount_percent=tuple(to_decimal(x, "discount_percent") for x in sc.get("discount_percent", [])),
        cpi_first_year=int(cpi["first_year"]) if "first_year" in cpi else None,
        cpi_forecast=tuple(to_decimal(x, "forecast_current_year_pct") for x in cpi.get("forecast_current_year_pct", [])),
        cpi_pro_rate=bool(cpi.get("pro_rate_current_year", True)),
        writs=writs,
        warn_days=int(data.get("warn_days", 90)),
    )


def load_case(path: Path) -> CaseConfig:
    return parse_case(_load_json(path))


# --------------------------------------------------------------------------- #
# Payment schedule per reconciliation mode
# --------------------------------------------------------------------------- #
def build_schedule(case: CaseConfig, mode: PaymentMode) -> List[Payment]:
    pays = [p for p in case.payments if mode.channels is None or p.channel in mode.channels]
    if not mode.use_anchor:
        return pays
    assert case.anchor_date is not None and case.anchor_remaining is not None
    pre = [p for p in pays if p.pay_date <= case.anchor_date]
    post = [p for p in pays if p.pay_date > case.anchor_date]
    delta = (case.initial_principal - case.anchor_remaining) - sum((p.amount for p in pre), ZERO)
    out = list(pre)
    if delta != 0:
        out.append(Payment(case.anchor_date, delta, "reconcile", "reconciliation to official remaining"))
    if mode.include_post_anchor:
        out.extend(post)
    return out


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    description: str
    principal: Decimal
    interest_395: Decimal
    indexation_low: Decimal
    indexation_high: Decimal
    status: str  # "live_writ" | "claimable_now" | "at_risk_limitation" | "deferred"

    @property
    def total_low(self) -> Decimal:
        return self.principal + self.interest_395 + self.indexation_low

    @property
    def total_high(self) -> Decimal:
        return self.principal + self.interest_395 + self.indexation_high


@dataclass(frozen=True)
class SensitivityRow:
    mode: str
    remaining: Decimal
    interest_safe: Decimal
    interest_extended: Optional[Decimal]


@dataclass(frozen=True)
class Report:
    case_id: str
    as_of: date
    safe_start: date
    remaining_principal: Decimal
    daily_accrual: Decimal
    scenarios: Tuple[Scenario, ...]
    safe_rows: Tuple[AccrualRow, ...]
    sensitivity: Tuple[SensitivityRow, ...]
    writ_statuses: Tuple[WritStatus, ...]
    expired_total: Decimal


def build_report(case: CaseConfig, rates: RateTable, cpi: Mapping[int, Decimal]) -> Report:
    safe_start = add_years(case.as_of, -case.limitation_years) + timedelta(days=1)
    mode_by_name = {m.name: m for m in case.modes}

    def run(mode: PaymentMode) -> Tuple[Art395Result, Optional[Art395Result]]:
        sched = build_schedule(case, mode)
        safe = calc_art395(safe_start, case.as_of, sched, case.initial_principal, rates)
        ext = (
            calc_art395(case.extended_start, case.as_of, sched, case.initial_principal, rates)
            if case.extended_start
            else None
        )
        return safe, ext

    safe, ext = run(mode_by_name[case.primary_mode])
    rem = safe.ending_principal

    ind_low = ind_high = ZERO
    if case.cpi_first_year is not None and case.cpi_forecast:
        factors = [
            cpi_chain_factor(cpi, case.cpi_first_year, case.as_of, f, case.cpi_pro_rate) for f in case.cpi_forecast
        ]
        ind_low = indexation_amount(rem, min(factors))
        ind_high = indexation_amount(rem, max(factors))

    scenarios: List[Scenario] = []
    for pct in case.discount_percent:
        scenarios.append(
            Scenario(
                f"settlement_{pct.normalize():f}",
                f"Settlement at {pct.normalize():f}% discount to remaining principal",
                q2(rem * (HUNDRED - pct) / HUNDRED),
                ZERO, ZERO, ZERO, "live_writ",
            )
        )
    scenarios.append(Scenario("conservative", "Remaining principal only", rem, ZERO, ZERO, ZERO, "live_writ"))
    scenarios.append(
        Scenario("strong", f"Principal + Art. 395 inside the {case.limitation_years}-year window",
                 rem, safe.total, ZERO, ZERO, "claimable_now")
    )
    if ext is not None:
        scenarios.append(
            Scenario("extended", "Principal + Art. 395 from extended start (part is limitation-barred if pleaded)",
                     rem, ext.total, ZERO, ZERO, "at_risk_limitation")
        )
    if ind_high > 0:
        scenarios.append(
            Scenario("maximum", "Strong + Art. 183 APK indexation estimate (claimable only after execution/bankruptcy)",
                     rem, safe.total, ind_low, ind_high, "deferred")
        )

    sens = []
    for m in case.modes:
        s, e = run(m)
        sens.append(SensitivityRow(m.name, s.ending_principal, s.total, e.total if e else None))

    statuses = tuple(writ_status(w, case.as_of, case.warn_days) for w in case.writs)
    expired_total = sum((s.writ.total for s in statuses if s.state == "expired"), ZERO)
    daily = q2(rem * rates.rate_on(case.as_of) / (HUNDRED * Decimal(days_in_year(case.as_of.year))))
    return Report(case.case_id, case.as_of, safe_start, rem, daily, tuple(scenarios), safe.rows,
                  tuple(sens), statuses, expired_total)


# --------------------------------------------------------------------------- #
# Rendering / CLI
# --------------------------------------------------------------------------- #
def render_markdown(r: Report) -> str:
    out = [
        f"# Recovery scenarios: {r.case_id} as of {r.as_of.isoformat()}",
        "",
        f"- Remaining principal: {fmt_rub(r.remaining_principal)}",
        f"- Art. 395 daily accrual at as-of rate: {fmt_rub(r.daily_accrual)}",
        f"- Limitation-safe window start: {r.safe_start.isoformat()}",
        "",
        "| Scenario | Status | Principal | Art. 395 | Indexation | Total |",
        "| :-- | :-- | --: | --: | --: | --: |",
    ]
    for s in r.scenarios:
        idx = fmt_rub(s.indexation_low) if s.indexation_low == s.indexation_high else (
            f"{fmt_rub(s.indexation_low)} .. {fmt_rub(s.indexation_high)}")
        tot = fmt_rub(s.total_low) if s.total_low == s.total_high else (
            f"{fmt_rub(s.total_low)} .. {fmt_rub(s.total_high)}")
        out.append(f"| {s.scenario_id} | {s.status} | {fmt_rub(s.principal)} | {fmt_rub(s.interest_395)} | {idx} | {tot} |")
    out += ["", "## Writ deadlines", "", "| Writ | Deadline | Days left | State | Total |", "| :-- | :-- | --: | :-- | --: |"]
    for st in r.writ_statuses:
        out.append(f"| {st.writ.writ_id} | {st.deadline.isoformat()} | {st.days_left} | {st.state} | {fmt_rub(st.writ.total)} |")
    out += ["", f"Expired writs total (excluded from all scenarios): {fmt_rub(r.expired_total)}",
            "", "## Sensitivity to payment reconciliation mode", "",
            "| Mode | Remaining | Art. 395 (safe window) | Art. 395 (extended) |", "| :-- | --: | --: | --: |"]
    for row in r.sensitivity:
        ext = fmt_rub(row.interest_extended) if row.interest_extended is not None else "n/a"
        out.append(f"| {row.mode} | {fmt_rub(row.remaining)} | {fmt_rub(row.interest_safe)} | {ext} |")
    return "\n".join(out) + "\n"


def report_to_json(r: Report) -> str:
    def s(x: Decimal) -> str:
        return str(q2(x))

    payload = {
        "case_id": r.case_id,
        "as_of": r.as_of.isoformat(),
        "safe_start": r.safe_start.isoformat(),
        "remaining_principal": s(r.remaining_principal),
        "daily_accrual": s(r.daily_accrual),
        "scenarios": [
            {"id": x.scenario_id, "status": x.status, "principal": s(x.principal), "interest_395": s(x.interest_395),
             "indexation_low": s(x.indexation_low), "indexation_high": s(x.indexation_high),
             "total_low": s(x.total_low), "total_high": s(x.total_high)}
            for x in r.scenarios
        ],
        "writs": [
            {"id": w.writ.writ_id, "deadline": w.deadline.isoformat(), "days_left": w.days_left, "state": w.state}
            for w in r.writ_statuses
        ],
        "expired_total": s(r.expired_total),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic recovery-scenario calculator")
    ap.add_argument("case", type=Path, help="case JSON config")
    ap.add_argument("--rates-dir", type=Path, default=DEFAULT_RATES_DIR)
    ap.add_argument("--format", choices=("md", "json"), default="md")
    args = ap.parse_args(argv)
    case = load_case(args.case)
    rates = load_rate_table(args.rates_dir / "cbr_key_rate.json")
    cpi = load_cpi_table(args.rates_dir / "rosstat_cpi.json")
    report = build_report(case, rates, cpi)
    sys.stdout.write(render_markdown(report) if args.format == "md" else report_to_json(report) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
