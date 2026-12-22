"""Unit tests for the deterministic legal math core. Synthetic data only."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import List

from case_audit import legal_math as lm

ROOT = Path(__file__).resolve().parents[1]
CASE_PATH = ROOT / "examples" / "synthetic_case.json"
RATES_DIR = ROOT / "data" / "rates"
D = Decimal


def flat_rates(pct: str = "10.00") -> lm.RateTable:
    return lm.RateTable(((date(2020, 1, 1), D(pct)),))


def pay(d: date, amount: str) -> lm.Payment:
    return lm.Payment(d, D(amount), "bank", "test")


class TestPrimitives(unittest.TestCase):
    def test_q2_half_up(self) -> None:
        self.assertEqual(lm.q2(D("0.005")), D("0.01"))
        self.assertEqual(lm.q2(D("0.004")), D("0.00"))

    def test_fmt_rub(self) -> None:
        self.assertEqual(lm.fmt_rub(D("1234567.5")), "1 234 567,50")
        self.assertEqual(lm.fmt_rub(D("-0.01")), "-0,01")

    def test_floats_rejected(self) -> None:
        with self.assertRaises(ValueError):
            lm.to_decimal(1.5, "x")
        with self.assertRaises(ValueError):
            lm.to_decimal(True, "x")
        self.assertEqual(lm.to_decimal("1.50", "x"), D("1.50"))

    def test_add_years_leap_day(self) -> None:
        self.assertEqual(lm.add_years(date(2024, 2, 29), 3), date(2027, 2, 28))
        self.assertEqual(lm.add_years(date(2021, 3, 10), 3), date(2024, 3, 10))

    def test_rate_before_table_raises(self) -> None:
        with self.assertRaises(ValueError):
            flat_rates().rate_on(date(2019, 12, 31))


class TestArt395(unittest.TestCase):
    def test_short_period_365(self) -> None:
        r = lm.calc_art395(date(2025, 1, 10), date(2025, 1, 19), [], D("1000000.00"), flat_rates())
        self.assertEqual(r.total, D("2739.73"))  # 1e6 * 10 * 10 / (100 * 365)
        self.assertEqual(sum(x.days for x in r.rows), 10)

    def test_full_leap_year_uses_366(self) -> None:
        r = lm.calc_art395(date(2024, 1, 1), date(2024, 12, 31), [], D("1000000.00"), flat_rates())
        self.assertEqual(r.total, D("100000.00"))
        self.assertEqual({x.year_days for x in r.rows}, {366})

    def test_split_on_year_length_change(self) -> None:
        r = lm.calc_art395(date(2023, 12, 31), date(2024, 1, 1), [], D("1000000.00"), flat_rates())
        self.assertEqual([x.year_days for x in r.rows], [365, 366])
        self.assertEqual([x.interest for x in r.rows], [D("273.97"), D("273.22")])
        self.assertEqual(r.total, D("547.19"))

    def test_split_on_rate_change(self) -> None:
        rates = lm.RateTable(((date(2020, 1, 1), D("10.00")), (date(2025, 1, 5), D("20.00"))))
        r = lm.calc_art395(date(2025, 1, 1), date(2025, 1, 10), [], D("1000000.00"), rates)
        self.assertEqual([(x.days, x.rate) for x in r.rows], [(4, D("10.00")), (6, D("20.00"))])
        self.assertEqual(r.total, D("4383.56"))

    def test_payment_reduces_principal_next_day(self) -> None:
        p = [pay(date(2025, 1, 10), "100000.00")]
        r = lm.calc_art395(date(2025, 1, 10), date(2025, 1, 11), p, D("1000000.00"), flat_rates())
        self.assertEqual([x.principal for x in r.rows], [D("1000000.00"), D("900000.00")])
        self.assertEqual(r.ending_principal, D("900000.00"))

    def test_payment_before_start_is_deducted(self) -> None:
        p = [pay(date(2025, 1, 1), "250000.00")]
        r = lm.calc_art395(date(2025, 2, 1), date(2025, 2, 1), p, D("1000000.00"), flat_rates())
        self.assertEqual(r.rows[0].principal, D("750000.00"))

    def test_total_equals_sum_of_rows_and_empty_range(self) -> None:
        p = [pay(date(2024, 3, 3), "1000.00"), pay(date(2024, 9, 9), "2000.00")]
        r = lm.calc_art395(date(2023, 6, 1), date(2025, 6, 1), p, D("500000.00"), flat_rates())
        self.assertEqual(r.total, sum((x.interest for x in r.rows), D("0")))
        self.assertEqual(r.ending_principal, D("497000.00"))
        empty = lm.calc_art395(date(2025, 2, 1), date(2025, 1, 1), [], D("1.00"), flat_rates())
        self.assertEqual(empty.total, D("0.00"))
        self.assertEqual(empty.rows, ())

    def test_principal_never_negative(self) -> None:
        p = [pay(date(2025, 1, 1), "2000.00")]
        r = lm.calc_art395(date(2025, 1, 5), date(2025, 1, 6), p, D("1000.00"), flat_rates())
        self.assertEqual(r.total, D("0.00"))
        self.assertEqual(r.ending_principal, D("0.00"))


class TestIndexation(unittest.TestCase):
    CPI = {2020: D("10"), 2021: D("10")}

    def test_chain_without_prorating(self) -> None:
        f = lm.cpi_chain_factor(self.CPI, 2020, date(2022, 6, 30), D("10"), pro_rate_current_year=False)
        self.assertEqual(f, D("1.331"))
        self.assertEqual(lm.indexation_amount(D("1000000.00"), f), D("331000.00"))

    def test_prorating_bounds(self) -> None:
        f = lm.cpi_chain_factor(self.CPI, 2020, date(2022, 7, 2), D("10"))
        expected = D("1.21") * (D(1) + D("0.1") * D(183) / D(365))
        self.assertEqual(f, expected)
        self.assertTrue(D("1.21") < f < D("1.331"))

    def test_missing_year_raises(self) -> None:
        with self.assertRaises(ValueError):
            lm.cpi_chain_factor(self.CPI, 2019, date(2022, 6, 30), D("10"))
        with self.assertRaises(ValueError):
            lm.cpi_chain_factor(self.CPI, 2020, date(2022, 6, 30), None)

    def test_reference_chain_2020_2025(self) -> None:
        cpi = lm.load_cpi_table(RATES_DIR / "rosstat_cpi.json")
        f = lm.cpi_chain_factor(cpi, 2020, date(2026, 12, 31), D("0"), pro_rate_current_year=False)
        self.assertEqual(f.quantize(D("0.0001")), D("1.5812"))


class TestWrits(unittest.TestCase):
    def _writ(self, **kw: object) -> lm.Writ:
        base = dict(writ_id="W", case_ref="", force_date=date(2021, 3, 10), last_return_date=None,
                    principal=D("0"), interest=D("5.00"), costs=D("1.00"))
        base.update(kw)
        return lm.Writ(**base)  # type: ignore[arg-type]

    def test_expired(self) -> None:
        st = lm.writ_status(self._writ(), date(2026, 6, 30))
        self.assertEqual((st.deadline, st.state), (date(2024, 3, 10), "expired"))
        self.assertLess(st.days_left, 0)

    def test_return_restarts_term(self) -> None:
        w = self._writ(last_return_date=date(2024, 1, 31))
        self.assertEqual(lm.writ_deadline(w), date(2027, 1, 31))

    def test_urgent_and_active(self) -> None:
        w = self._writ(last_return_date=date(2024, 1, 31))
        self.assertEqual(lm.writ_status(w, date(2027, 1, 1)).state, "urgent")
        self.assertEqual(lm.writ_status(w, date(2026, 6, 30)).state, "active")

    def test_deadline_day_itself_is_not_expired(self) -> None:
        st = lm.writ_status(self._writ(), date(2024, 3, 10))
        self.assertEqual((st.days_left, st.state), (0, "urgent"))


class TestSyntheticCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.case = lm.load_case(CASE_PATH)
        cls.rates = lm.load_rate_table(RATES_DIR / "cbr_key_rate.json")
        cls.cpi = lm.load_cpi_table(RATES_DIR / "rosstat_cpi.json")
        cls.report = lm.build_report(cls.case, cls.rates, cls.cpi)

    def test_reference_rates(self) -> None:
        self.assertEqual(self.rates.rate_on(date(2024, 2, 29)), D("16.00"))
        self.assertEqual(self.rates.rate_on(date(2026, 6, 30)), D("14.25"))

    def test_payment_modes_and_reconciliation(self) -> None:
        by_name = {s.mode: s.remaining for s in self.report.sensitivity}
        self.assertEqual(by_name["as_recorded"], D("9124999.50"))
        self.assertEqual(by_name["bank_only"], D("9250000.00"))
        self.assertEqual(by_name["anchored"], D("9123999.50"))
        self.assertEqual(self.report.remaining_principal, D("9123999.50"))

    def test_anchor_balance_equals_official_remaining(self) -> None:
        mode = next(m for m in self.case.modes if m.name == "anchored")
        sched = lm.build_schedule(self.case, mode)
        on_anchor = self.case.initial_principal - sum(
            (p.amount for p in sched if p.pay_date <= date(2024, 1, 31)), D("0"))
        self.assertEqual(on_anchor, D("9249000.00"))

    def test_safe_window_is_three_years_with_leap_day(self) -> None:
        self.assertEqual(self.report.safe_start, date(2023, 7, 1))
        self.assertEqual(sum(r.days for r in self.report.safe_rows), 1096)
        for r in self.report.safe_rows:
            self.assertEqual(r.year_days, 366 if r.start.year == 2024 else 365)
            self.assertEqual(lm.days_in_year(r.start.year), lm.days_in_year(r.end.year))

    def test_scenario_ordering(self) -> None:
        t = {s.scenario_id: s for s in self.report.scenarios}
        chain: List[Decimal] = [t["settlement_50"].total_low, t["settlement_40"].total_low,
                                t["settlement_30"].total_low, t["conservative"].total_low,
                                t["strong"].total_low, t["extended"].total_low]
        self.assertEqual(chain, sorted(chain))
        self.assertEqual(len(set(chain)), len(chain))
        self.assertLess(t["maximum"].total_low, t["maximum"].total_high)
        self.assertGreater(t["maximum"].total_low, t["strong"].total_low)
        self.assertEqual(t["strong"].status, "claimable_now")
        self.assertEqual(t["maximum"].status, "deferred")

    def test_expired_writs_excluded_from_scenarios(self) -> None:
        self.assertEqual(self.report.expired_total, D("310000.00"))
        self.assertEqual([w.state for w in self.report.writ_statuses], ["expired", "active"])
        for s in self.report.scenarios:
            self.assertEqual(s.principal + s.interest_395 + s.indexation_high, s.total_high)
            self.assertLess(s.principal, self.case.initial_principal)

    def test_daily_accrual(self) -> None:
        expected = lm.q2(D("9123999.50") * D("14.25") / (D(100) * D(365)))
        self.assertEqual(self.report.daily_accrual, expected)

    def test_config_rejects_unknown_primary_mode(self) -> None:
        data = json.loads(CASE_PATH.read_text(encoding="utf-8"))
        data["payment_modes"]["primary"] = "nope"
        with self.assertRaises(ValueError):
            lm.parse_case(data)

    def test_cli_json_output(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = lm.main([str(CASE_PATH), "--rates-dir", str(RATES_DIR), "--format", "json"])
        self.assertEqual(code, 0)
        out = json.loads(buf.getvalue())
        self.assertEqual(out["case_id"], "SYNTH-001")
        self.assertEqual(out["remaining_principal"], "9123999.50")

    def test_markdown_render_smoke(self) -> None:
        md = lm.render_markdown(self.report)
        self.assertIn("SYNTH-001", md)
        self.assertIn("SYN-WRIT-1", md)


if __name__ == "__main__":
    unittest.main()
