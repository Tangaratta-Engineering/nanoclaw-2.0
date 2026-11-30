import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, os.path.dirname(__file__))
import diary_core as c
import diary as cli

TZ = c.TZ
REF = dt.datetime(2026, 10, 23, 14, 0, tzinfo=TZ)  # Fri 23 Oct 2026, 14:00 Sydney

# Generic fixture (not any person's regimen): exercises every rule type.
MEDS = {
    "alpha": {"class": "nsaid", "unit_mg": 7.5, "per_dose_max_mg": 7.5, "min_interval_h": 12, "max_24h_mg": 15},
    "beta": {"class": "nsaid", "unit_mg": 200},
    "para": {"unit_mg": 500, "min_interval_h": 4, "max_24h_mg": 4000, "soft_24h_mg": 3000},
    "combo": {"counts_as": {"para": 500}, "unit_mg": 530, "stopped": True, "stopped_note": "stopped by the doctor"},
    "relaxant": {"unit_mg": 100, "max_24h_units": 2},
}


def dose(drug, hours_ago, mg=None, units=None, i=[0]):
    i[0] += 1
    t = REF - dt.timedelta(hours=hours_ago)
    d = c.make_dose(drug, MEDS, mg=mg, units=units, at=t, ref=REF)
    d.update(id=f"d{i[0]}", t=t)
    return d


def breaches(ds, drug=None):
    return [f for f in c.evaluate(ds, MEDS) if f[3] == "breach" and (drug is None or f[1] == drug)]


class Time(unittest.TestCase):
    def w(self, s):
        return c.parse_when(s, REF)

    def test_relative(self):
        self.assertEqual(self.w("just then")[0], REF)
        self.assertEqual(self.w("30 minutes ago")[0], REF - dt.timedelta(minutes=30))
        self.assertEqual(self.w("about 2 hours ago")[0], REF - dt.timedelta(hours=2))
        self.assertEqual(self.w("half an hour ago")[0], REF - dt.timedelta(minutes=30))
        self.assertEqual(self.w("an hour ago")[0], REF - dt.timedelta(hours=1))

    def test_clock_times(self):
        self.assertEqual(self.w("11am")[0], REF.replace(hour=11))
        self.assertEqual(self.w("~2pm")[0], REF.replace(hour=14))
        t, note = self.w("4pm")  # later than now -> yesterday, and says so
        self.assertEqual(t, REF.replace(hour=16) - dt.timedelta(days=1)); self.assertIn("yesterday", note)
        self.assertEqual(self.w("yesterday 10pm")[0], REF.replace(hour=22) - dt.timedelta(days=1))
        self.assertEqual(self.w("last night 11pm")[0], REF.replace(hour=23) - dt.timedelta(days=1))

    def test_unresolvable_is_an_error_not_a_guess(self):
        for s in ("earlier", "this morning sometime", "a while back"):
            with self.assertRaises(ValueError):
                self.w(s)


class Rules(unittest.TestCase):
    def test_per_dose_max(self):
        self.assertTrue(breaches([dose("alpha", 1, mg=15)], "alpha"))
        self.assertFalse(breaches([dose("alpha", 1)], "alpha"))

    def test_min_interval(self):
        bad = breaches([dose("alpha", 11), dose("alpha", 0.1)], "alpha")
        self.assertTrue(any("minimum 12" in f[2] for f in bad))
        self.assertFalse(breaches([dose("alpha", 13), dose("alpha", 0.1)], "alpha"))

    def test_same_minute_duplicate_is_still_an_interval_breach(self):
        a, b = dose("alpha", 0), dose("alpha", 0)
        self.assertTrue(any("minimum 12" in f[2] for f in breaches([a, b], "alpha")))

    def test_rolling_24h_cap(self):
        ds = [dose("para", 20, units=2), dose("para", 15, units=2), dose("para", 10, units=2), dose("para", 5, units=2), dose("para", 0.5, units=1)]
        self.assertTrue(any("over the 4000" in f[2] for f in breaches(ds, "para")))
        spread = [dose("para", 40, units=2), dose("para", 30, units=2), dose("para", 20, units=2), dose("para", 10, units=2), dose("para", 0.5, units=2)]
        self.assertFalse(any("over the 4000" in f[2] for f in breaches(spread, "para")))  # 5 g overall, but never more than 3 g in any 24 h

    def test_soft_limit_is_a_warning_not_a_breach(self):
        ds = [dose("para", 20, units=2), dose("para", 14, units=2), dose("para", 8, units=2), dose("para", 3, units=1)]
        fs = c.evaluate(ds, MEDS)
        self.assertTrue(any(f[3] == "warning" for f in fs)); self.assertFalse(any(f[3] == "breach" for f in fs))

    def test_combination_product_counts_toward_the_ingredient(self):
        ds = [dose("para", 10, units=4), dose("combo", 5, units=3), dose("para", 0.5, units=1)]  # 2000+1500+500 plus interval
        fs = c.evaluate(ds, MEDS)
        self.assertTrue(any(f[1] == "combo" and "stopped" in f[2] for f in fs))
        ds2 = ds + [dose("combo", 0.2, units=2)]
        self.assertTrue(any("over the 4000" in f[2] for f in breaches(ds2)))

    def test_different_nsaids_same_day(self):
        self.assertTrue(any("same day" in f[2] for f in breaches([dose("alpha", 3), dose("beta", 1)])))
        old = [dose("alpha", 30), dose("beta", 1)]  # different calendar days (30 h apart)
        self.assertFalse(any("same day" in f[2] for f in breaches(old)))

    def test_unit_cap(self):
        self.assertTrue(any("units" in f[2] for f in breaches([dose("relaxant", 8), dose("relaxant", 4), dose("relaxant", 0.5)])))
        self.assertFalse(breaches([dose("relaxant", 8), dose("relaxant", 0.5)]))

    def test_backfilled_dose_checked_in_order(self):
        # recorded late, but time order decides: the later of the two is the one inside the interval
        ds = sorted([dose("alpha", 1), dose("alpha", 6)], key=lambda d: d["t"])
        self.assertTrue(breaches(ds, "alpha"))


class NextAllowed(unittest.TestCase):
    def test_after_interval_and_window(self):
        ds = [dose("alpha", 2)]
        t = c.next_allowed("alpha", MEDS, ds, REF)
        self.assertEqual(t, (REF - dt.timedelta(hours=2)) + dt.timedelta(hours=12))

    def test_free_to_take_now(self):
        self.assertLessEqual(c.next_allowed("para", MEDS, [], REF), REF)

    def test_stopped_drug_has_no_next(self):
        self.assertIsNone(c.next_allowed("combo", MEDS, [], REF))

    def test_waits_for_old_doses_to_leave_the_window(self):
        ds = [dose("para", 23, units=2), dose("para", 19, units=2), dose("para", 15, units=2), dose("para", 11, units=2), dose("para", 7, units=2), dose("para", 3, units=2)]
        # 12 x 500 = 6000 mg is already over; the next allowed is when the total falls back to <= 3500
        t = c.next_allowed("para", MEDS, ds, REF)
        self.assertGreater(t, REF)
        cand = dict(c.make_dose("para", MEDS, at=t, ref=REF), id="x", t=t)
        self.assertFalse([f for f in c.evaluate(ds + [cand], MEDS) if f[0] == "x" and f[3] == "breach"])

    def test_unknown_drug_is_refused(self):
        with self.assertRaises(ValueError):
            c.make_dose("mystery", MEDS, at=REF, ref=REF)


class Storage(unittest.TestCase):
    def setUp(self):
        c.DATA = tempfile.mkdtemp()
        with open(os.path.join(c.DATA, "meds.json"), "w") as f:
            json.dump({"drugs": MEDS}, f)

    def run_cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--ref", REF.isoformat(), *args])
        return rc, out.getvalue()

    def test_log_dose_check_and_status(self):
        rc, out = self.run_cli("log", "--severity", "6", "--location", "base of skull", "--at", "30 minutes ago")
        self.assertEqual(rc, 0); self.assertIn("6/10", out)
        rc, out = self.run_cli("dose", "--drug", "alpha", "--at", "just then")
        self.assertIn("Logged alpha 7.5 mg", out); self.assertNotIn("BREACH", out)
        rc, out = self.run_cli("check", "--drug", "alpha")
        self.assertIn("NOT ALLOWED", out); self.assertIn("Earliest allowed: Sat 24 Oct 02:00", out)
        rc, out = self.run_cli("dose", "--drug", "alpha", "--at", "20 minutes ago")
        self.assertIn("BREACH", out.splitlines()[0])  # the breach is the first line
        rc, out = self.run_cli("status")
        self.assertIn("alpha", out)

    def test_amend_keeps_history_and_void_hides_from_totals(self):
        self.run_cli("dose", "--drug", "para", "--units", "2", "--at", "1 hour ago")
        rec = [r for r in c.load() if r["kind"] == "dose"][0]
        self.run_cli("amend", rec["id"], "--units", "1", "--mg", "500", "--reason", "he said one tablet")
        self.assertEqual([r for r in c.load() if r["id"] == rec["id"]][0]["mg"], 500)
        raw = open(os.path.join(c.DATA, "entries.jsonl")).read().splitlines()
        self.assertEqual(len(raw), 2)  # the original line is still there
        self.run_cli("amend", rec["id"], "--void")
        self.assertEqual(c.doses(c.load()), [])
        self.assertEqual(len(open(os.path.join(c.DATA, "entries.jsonl")).read().splitlines()), 3)

    def test_render_and_export(self):
        self.run_cli("log", "--severity", "5", "--location", "temple", "--at", "2 hours ago")
        self.run_cli("dose", "--drug", "para", "--units", "2", "--at", "1 hour ago")
        rc, out = self.run_cli("render", "--days", "1")
        self.assertIn("## Friday 23 October 2026", out); self.assertIn("para 1000 mg", out); self.assertIn("5/10", out)
        rc, out = self.run_cli("export", "--start", "2026-10-23", "--end", "2026-10-23")
        self.assertIn("max 5/10", out); self.assertIn("para 1000 mg", out); self.assertIn("Limit breaches: none", out)

    def test_bad_input_exits_nonzero(self):
        rc, _ = self.run_cli("log", "--severity", "11")
        self.assertEqual(rc, 1)
        rc, _ = self.run_cli("dose", "--drug", "alpha", "--at", "earlier")
        self.assertEqual(rc, 1)


class People(unittest.TestCase):
    CFG = {
        "default_person": "jordan",
        "drugs": MEDS,
        "people": {
            "alex": {"display_name": "Alex", "drugs": {"para": {"unit_mg": 500, "min_interval_h": 4, "max_24h_mg": 4000}, "beta": {"class": "nsaid", "unit_mg": 200, "min_interval_h": 6},
                                                       "gamma": {"class": "nsaid", "unit_mg": 200, "min_interval_h": 6},
                                                       "combo": {"unit_mg": 530, "counts_as": {"para": 500}},
                                                       "orphan": {"unit_mg": 100, "counts_as": {"nothere": 5}}, "bare": {"unit_mg": 10}}},
            "pat": {"display_name": "Pat", "drugs": {"combo": {"unit_mg": 530, "min_interval_h": 4, "counts_as": {"para": 500}}}},
            "sam": {"display_name": "Sam", "drugs": {"para": {"unit_mg": 240, "per_dose_max_mg": 300, "min_interval_h": 4, "max_24h_mg": 1200}}},
            "kit": {"display_name": "Kit"},
        },
    }

    def setUp(self):
        c.DATA = tempfile.mkdtemp()
        with open(os.path.join(c.DATA, "meds.json"), "w") as f:
            json.dump(self.CFG, f)

    def run_cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()) as err:
            rc = cli.main(["--ref", REF.isoformat(), *args])
        return rc, out.getvalue(), err.getvalue()

    def files(self):
        return sorted(os.path.relpath(os.path.join(d, f), c.DATA) for d, _, fs in os.walk(c.DATA) for f in fs)

    def snapshot(self):
        snap = {}
        for f in self.files():
            with open(os.path.join(c.DATA, f)) as fh:
                snap[f] = fh.read()
        return snap

    def test_isolation_of_24h_totals(self):
        self.run_cli("dose", "--drug", "para", "--units", "2", "--at", "1 hour ago")
        _, before, _ = self.run_cli("status")
        self.run_cli("--person", "alex", "dose", "--drug", "para", "--units", "4", "--at", "30 minutes ago")
        _, after, _ = self.run_cli("status")
        self.assertEqual(before, after)
        self.assertIn("para 1000 / 4000", after)
        _, out, _ = self.run_cli("--person", "alex", "status")
        self.assertIn("para 2000 / 4000", out)
        self.assertEqual(len(c.doses(c.load())), 1)
        self.assertEqual(len(c.doses(c.load("alex"))), 1)
        # reverse: the default person's dose does not change alex's total
        self.run_cli("dose", "--drug", "para", "--units", "2", "--at", "10 minutes ago")
        _, out2, _ = self.run_cli("--person", "alex", "status")
        self.assertEqual(out, out2)

    def test_persons_nsaid_does_not_clash_with_default_check(self):
        self.run_cli("--person", "alex", "dose", "--drug", "beta", "--at", "2 hours ago")
        rc, out, _ = self.run_cli("check", "--drug", "alpha", "--at", "just then")
        self.assertTrue(out.startswith("OK:"), out); self.assertNotIn("same day", out)

    def test_default_nsaid_does_not_clash_with_persons_dose(self):
        self.run_cli("dose", "--drug", "alpha", "--at", "3 hours ago")
        rc, out, _ = self.run_cli("--person", "alex", "dose", "--drug", "gamma", "--at", "just then")
        self.assertEqual(rc, 0); self.assertNotIn("BREACH", out); self.assertNotIn("same day", out)

    def test_same_day_nsaid_rule_still_fires_within_a_person(self):
        self.run_cli("--person", "alex", "dose", "--drug", "beta", "--at", "3 hours ago")
        rc, out, _ = self.run_cli("--person", "alex", "dose", "--drug", "gamma", "--at", "just then")
        self.assertIn("BREACH: gamma and beta taken on the same day", out)
        rc, out, _ = self.run_cli("--person", "alex", "check", "--drug", "gamma", "--at", "just then")
        self.assertIn("NOT ALLOWED for Alex", out); self.assertIn("same day", out)

    def test_default_output_has_no_person_naming(self):
        rc, out, _ = self.run_cli("dose", "--drug", "para", "--units", "1", "--at", "1 hour ago")
        self.assertRegex(out, r"Logged para 500 mg at \w{3} 23 Oct 13:00 \(id e-\d+\)")
        self.assertNotIn(" for ", out.split("\n")[0])
        _, out, _ = self.run_cli("check", "--drug", "alpha")
        self.assertTrue(out.startswith("OK: alpha 7.5 mg at"))
        _, out, _ = self.run_cli("render", "--days", "1")
        self.assertTrue(out.startswith("## Friday"))
        self.assertEqual(self.files(), ["entries.jsonl", "meds.json"])
        self.assertNotIn("person", c.load()[0])

    def test_default_person_name_resolves_to_default(self):
        self.run_cli("--person", "Jordan", "dose", "--drug", "para", "--units", "1", "--at", "1 hour ago")
        self.assertEqual(self.files(), ["entries.jsonl", "meds.json"])
        self.assertEqual(len(c.doses(c.load())), 1)
        _, out, _ = self.run_cli("--person", "jordan", "status")
        self.assertFalse(out.startswith("jordan"))

    def test_unknown_person_refused_and_nothing_written(self):
        for args in (("dose", "--drug", "para"), ("check", "--drug", "para"), ("log", "--severity", "3"), ("status",), ("render",), ("export", "--start", "2026-10-01", "--end", "2026-10-23"), ("amend", "x", "--void")):
            rc, out, err = self.run_cli("--person", "casey", *args)
            self.assertEqual(rc, 1, args)
            self.assertEqual(err.strip(), "diary: unknown person 'casey'; ask George, never create one")
        self.assertEqual(self.files(), ["meds.json"])

    def test_drug_without_limits_refused_for_dose_and_check(self):
        msg = "diary: no limits set for Sam and beta: ask George to set them; children's doses depend on weight and age"
        for cmd in ("dose", "check"):
            rc, out, err = self.run_cli("--person", "sam", cmd, "--drug", "beta", "--mg", "200")
            self.assertEqual((rc, out), (1, "")); self.assertEqual(err.strip(), msg)
        rc, out, err = self.run_cli("dose", "--person", "kit", "--drug", "para")
        self.assertEqual(rc, 1); self.assertIn("no limits set for Kit and para", err)
        self.assertEqual(self.files(), ["meds.json"])
        # alpha is a default-person drug: Sam has no limits for it either, and para uses Sam's own limits
        rc, out, err = self.run_cli("--person", "sam", "dose", "--drug", "alpha")
        self.assertEqual(rc, 1)
        rc, out, _ = self.run_cli("--person", "sam", "dose", "--drug", "para", "--mg", "400")
        self.assertIn("BREACH", out); self.assertIn("300 mg per-dose maximum", out)

    def test_missing_ingredient_or_empty_entry_refused(self):
        tail = ": ask George to set them; children's doses depend on weight and age"
        cases = [("pat", "combo", None), ("alex", "orphan", "nothere"), ("alex", "bare", None)]
        for person, drug, what in cases:
            if (person, drug) == ("pat", "combo"):
                continue  # pat has para-less combo: covered below
            for cmd in ("dose", "check"):
                rc, out, err = self.run_cli("--person", person, cmd, "--drug", drug)
                self.assertEqual((rc, out), (1, ""), (person, drug))
                self.assertEqual(err.strip(), f"diary: no limits set for {person.capitalize()} and {what or drug}{tail}")
        for cmd in ("dose", "check"):  # combo present, ingredient 'para' missing from Pat's map
            rc, out, err = self.run_cli("--person", "pat", cmd, "--drug", "combo")
            self.assertEqual(rc, 1); self.assertEqual(err.strip(), f"diary: no limits set for Pat and para{tail}")
        self.assertEqual(self.files(), ["meds.json"])
        # a combo whose ingredient has limits is accepted, and counts toward that ingredient
        rc, out, _ = self.run_cli("--person", "alex", "dose", "--drug", "combo", "--units", "1", "--at", "1 hour ago")
        self.assertEqual(rc, 0); self.assertIn("para 500 / 4000", out)

    def test_default_unknown_drug_message_unchanged(self):
        rc, _, err = self.run_cli("dose", "--drug", "mystery")
        self.assertIn("unknown medication 'mystery'", err)

    def test_amend_cannot_cross_people(self):
        self.run_cli("dose", "--drug", "para", "--units", "1", "--at", "3 hours ago")
        self.run_cli("--person", "alex", "dose", "--drug", "para", "--units", "1", "--at", "3 hours ago")
        did = c.load()[0]["id"]; aid = c.load("alex")[0]["id"]
        self.assertTrue(aid.startswith("alex-e-")); self.assertFalse(did.startswith("alex"))
        snap = self.snapshot()
        rc, _, err = self.run_cli("amend", aid, "--void")
        self.assertEqual(rc, 1); self.assertIn(f"no entry {aid}", err); self.assertIn("belongs to another person: pass --person", err)
        rc, _, err = self.run_cli("--person", "alex", "amend", did, "--void")
        self.assertEqual(rc, 1); self.assertIn(f"no entry {did} for Alex", err); self.assertIn("pass --person", err)
        rc, _, err = self.run_cli("--person", "sam", "amend", aid, "--void")
        self.assertEqual(rc, 1)
        rc, _, err = self.run_cli("amend", "nowhere", "--void")
        self.assertEqual(err.strip(), "diary: no entry nowhere")
        self.assertEqual(snap, self.snapshot())
        rc, _, _ = self.run_cli("--person", "alex", "amend", aid, "--void")
        self.assertEqual(rc, 0)
        self.assertEqual(c.load("alex"), []); self.assertEqual(len(c.load()), 1)

    def test_per_person_headers(self):
        self.run_cli("--person", "sam", "log", "--severity", "4", "--location", "ear", "--at", "1 hour ago")
        self.run_cli("--person", "sam", "dose", "--drug", "para", "--units", "1", "--at", "1 hour ago")
        _, out, _ = self.run_cli("--person", "sam", "status"); self.assertEqual(out.splitlines()[0], "Sam's medication status")
        _, out, _ = self.run_cli("--person", "sam", "render", "--days", "1"); self.assertEqual(out.splitlines()[0], "# Sam's pain and medication diary"); self.assertIn("ear", out)
        _, out, _ = self.run_cli("--person", "sam", "export", "--start", "2026-10-23", "--end", "2026-10-23")
        self.assertEqual(out.splitlines()[0], "Clinician summary for Sam 2026-10-23 to 2026-10-23"); self.assertIn("para 240 mg", out)
        _, out, _ = self.run_cli("--person", "sam", "render", "--date", "2026-01-01"); self.assertEqual(out.strip(), "No entries for Sam in that range.")
        _, out, _ = self.run_cli("--person", "sam", "log", "--severity", "2"); self.assertIn("Logged pain for Sam at", out)
        _, out, _ = self.run_cli("--person", "sam", "check", "--drug", "para", "--mg", "240", "--at", "6 hours ago"); self.assertIn("OK: para 240 mg for Sam at", out)
        _, out, _ = self.run_cli("--person", "sam", "dose", "--drug", "para", "--mg", "240", "--at", "now"); self.assertIn("BREACH", out); self.assertIn("mg for Sam at", out)
        _, out, _ = self.run_cli("--person", "sam", "check", "--drug", "para", "--mg", "240"); self.assertIn("NOT ALLOWED for Sam:", out)
        # nothing of Sam's shows for the default person
        _, out, _ = self.run_cli("render", "--days", "1"); self.assertEqual(out, "No entries in that range.\n")

    def test_legacy_records_belong_to_the_default_person(self):
        legacy = {"kind": "dose", "drug": "para", "mg": 500, "units": 1, "at": (REF - dt.timedelta(hours=1)).isoformat(timespec="minutes"), "id": "e-1", "logged": REF.isoformat()}
        with open(os.path.join(c.DATA, "entries.jsonl"), "w") as f:
            f.write(json.dumps(legacy) + "\n")
        _, out, _ = self.run_cli("status"); self.assertIn("para 500 / 4000", out)
        _, out, _ = self.run_cli("--person", "alex", "status"); self.assertIn("para 0 / 4000", out)
        _, out, _ = self.run_cli("--person", "alex", "render", "--days", "1"); self.assertIn("No entries for Alex", out)
        # a stray record in a person's file that names someone else is ignored
        os.makedirs(os.path.join(c.DATA, "people", "alex"))
        with open(os.path.join(c.DATA, "people", "alex", "entries.jsonl"), "w") as f:
            f.write(json.dumps(dict(legacy, id="alex-e-9", person="sam")) + "\n" + json.dumps(legacy) + "\n")
        self.assertEqual(c.load("alex"), [])

    def test_person_flag_position_and_case(self):
        for args in (("--person", "SAM", "status"), ("status", "--person", "sam"), ("--person", " Sam ", "status", "--person", "sam")):
            rc, out, _ = self.run_cli(*args)
            self.assertEqual(rc, 0, args); self.assertEqual(out.splitlines()[0], "Sam's medication status")
        rc, out, _ = self.run_cli("dose", "--drug", "para", "--mg", "240", "--person", "Sam", "--at", "2 hours ago")
        self.assertIn("for Sam", out); self.assertEqual(self.files(), ["meds.json", os.path.join("people", "sam", "entries.jsonl")])

    def test_key_validation_and_config_errors(self):
        with self.assertRaises(ValueError):
            c.append({"kind": "note"}, "../evil")
        self.assertEqual(self.files(), ["meds.json"])
        bad = dict(self.CFG, people={"Jordan": {"drugs": {}}})
        with open(os.path.join(c.DATA, "meds.json"), "w") as f:
            json.dump(bad, f)
        rc, _, err = self.run_cli("--person", "jordan", "status")
        self.assertEqual(rc, 1); self.assertIn("default_person", err)

    def test_example_config_loads(self):
        ex = os.path.join(os.path.dirname(__file__), "..", "meds.example.json")
        cfg = c.load_config(ex)
        key, disp, drugs = c.resolve_person(cfg, "sam")
        self.assertEqual((key, disp), ("sam", "Sam")); self.assertEqual(list(drugs), ["paracetamol"])
        self.assertEqual(c.resolve_person(cfg, "jordan")[0], None)
        self.assertEqual(c.load_meds(ex), cfg["drugs"])


if __name__ == "__main__":
    unittest.main()
