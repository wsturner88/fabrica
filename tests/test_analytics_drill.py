"""Analytics: material families, junk rows, estimated grams, and the per-printer drill-down.

    python3 tests/test_analytics_drill.py

The data tests run analytics.summary() against a throw-away SQLite log with a fixed "now" (no printer, no network). The page tests
read dashboard.html as text and, when Chrome / Edge is installed, open the real page with a stubbed `fetch` (the harness of
test_fix_dashboard.py), tap a printer row, and check the Back control and the "≈" label.
"""
import datetime
import json
import os
import re
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)
sys.path.insert(0, HERE)

import test_analytics as ta  # noqa: E402   (sets the temp config / cache environment, imports the server when it can)
import test_fix_dashboard as tfd  # noqa: E402

import analytics  # noqa: E402
import costs  # noqa: E402
import joblog  # noqa: E402

H, D, NOW = ta.H, ta.D, ta.NOW
HTML = tfd.HTML


def put(jl, src=None, **kw):
    """ta.put plus the grams_src column (None = an older row)."""
    jid = ta.put(jl, **kw)
    if src is not None:
        jl._exec("UPDATE jobs SET grams_src=? WHERE id=?", (src, jid))
    return jid


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="andrill-jl-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.jl = joblog.JobLog(os.path.join(self.dir, "jobs.sqlite"), tz="UTC", clock=lambda: NOW)
        self.addCleanup(self.jl.close)

    def S(self, period="30d", printer=None, **kw):
        return analytics.summary(self.jl, None, period, printer, NOW, **kw)


class FamilyTests(Base):
    def test_pctg_is_not_polycarbonate(self):
        import costs
        self.assertEqual(costs.material_family("PCTG"), "PCTG")
        self.assertEqual(costs.material_family("PC-CF"), "PC")
        self.assertEqual(costs.material_family("PETG HF"), "PETG")

    def test_the_family_of_a_name(self):
        f = costs.material_family
        for name, fam in [("PETG", "PETG"), ("PETG-HF", "PETG"), ("PETG HF", "PETG"), ("PETG BASIC", "PETG"), ("petg-cf", "PETG"),
                          ("PLA", "PLA"), ("PLA+", "PLA"), ("PLA-CF", "PLA"), ("PLA BASIC", "PLA"), ("PLA MATTE", "PLA"), ("PLA SILK", "PLA"),
                          ("ABS", "ABS"), ("ABS-GF", "ABS"), ("ASA", "ASA"), ("TPU", "TPU"), ("TPU 95A", "TPU"),
                          ("PA", "PA"), ("PA12-CF", "PA"), ("NYLON", "PA"), ("Nylon CF", "PA"), ("PC", "PC"), ("PC-ABS", "PC"),
                          ("", "?"), (None, "?"), ("?", "?"), ("  ", "?"), ("hips", "HIPS")]:
            self.assertEqual(f(name), fam, name)

    def test_pricing_still_uses_the_exact_name(self):
        rates = self.jl.rates()
        self.assertEqual(costs.price_per_kg(rates, "PETG-HF"), costs.price_per_kg(rates, "PETG"))     # by the prefix rule, unchanged
        self.assertEqual(costs.material_grams({"material": "PETG-HF", "grams_est": 10, "result": "finished", "percent": 100, "ended_at": 1}),
                         {"PETG-HF": 10.0})

    def test_one_row_per_family_with_the_exact_names_kept(self):
        put(self.jl, material="PETG", grams=100, end=NOW - 5 * H)
        put(self.jl, material="PETG-HF", grams=40, end=NOW - 4 * H)
        put(self.jl, material="PETG BASIC", grams=10, end=NOW - 3 * H)
        put(self.jl, material="PLA", grams=30, end=NOW - 2 * H)
        put(self.jl, material="PLA SILK", grams=5, end=NOW - 1 * H)
        put(self.jl, material="", grams=None, end=NOW - 6 * H)
        mats = {m["material"]: m for m in self.S()["by_material"]}
        self.assertEqual(sorted(mats), ["?", "PETG", "PLA"])
        self.assertEqual((mats["PETG"]["grams"], mats["PETG"]["prints"]), (150.0, 3))
        self.assertEqual([(n["name"], n["grams"]) for n in mats["PETG"]["names"]], [("PETG", 100.0), ("PETG-HF", 40.0), ("PETG BASIC", 10.0)])
        self.assertEqual([(n["name"], n["grams"]) for n in mats["PLA"]["names"]], [("PLA", 30.0), ("PLA SILK", 5.0)])
        self.assertEqual(mats["?"]["prints"], 1)
        self.assertEqual(mats["?"]["names"], [])
        self.assertEqual(self.S()["by_material"][0]["material"], "PETG")                 # biggest first
        self.assertAlmostEqual(mats["PETG"]["cost"], 150 * 0.022, places=2)               # cost still priced per exact name (PETG prefix)

    def test_a_multi_colour_print_lands_in_its_families(self):
        put(self.jl, material="PLA", grams=100, filaments=[{"type": "PLA", "used_g": 60}, {"type": "PETG-HF", "used_g": 40}])
        mats = {m["material"]: m["grams"] for m in self.S()["by_material"]}
        self.assertEqual((mats["PLA"], mats["PETG"]), (60.0, 40.0))

    def test_history_series_groups_by_family_too(self):
        j = lambda mat, g, end: {"ended_at": end, "started_at": end - 100, "result": "finished", "percent": 100, "grams_est": g, "material": mat}
        s = costs.material_series([j("PETG", 10, NOW), j("PETG-HF", 5, NOW), j("PLA+", 2, NOW)], "day")
        self.assertEqual(s[0]["by_material"], {"PETG": 15.0, "PLA": 2.0})
        self.assertEqual(s[0]["names"]["PETG"], {"PETG": 10.0, "PETG-HF": 5.0})


class JunkTests(Base):
    def test_junk_rows_are_left_out_of_every_number(self):
        put(self.jl, end=NOW - 3 * H, grams=50)
        put(self.jl, file="", started=False, end=NOW - 2 * H, grams=500)             # no file, no start
        put(self.jl, file=None, started=False, end=NOW - H, grams=500)
        put(self.jl, file="", end=NOW - H)                                             # no file but it did start: kept
        put(self.jl, file="x.gcode", started=False, end=NOW - H)                       # a file but no start: kept
        for period in ("30d", "all"):
            s = self.S(period, recent=50)
            self.assertEqual(s["totals"]["prints"], 3, period)
            self.assertEqual(sum(p["prints"] for p in s["by_printer"]), 3)
            self.assertEqual(len(s["recent_jobs"]), 3)
            self.assertEqual(sum(m["prints"] for m in s["by_material"]), 3)
            self.assertEqual(sum(b["finished"] + b["failed"] + b["other"] for b in s["trend"]["buckets"]), 3)
        self.assertEqual(self.jl._q("SELECT COUNT(*) AS n FROM jobs")[0]["n"], 5)    # filtered, never deleted
        self.assertEqual(self.S("30d", printer="A")["totals"]["prints"], 3)


class EstimateTests(Base):
    def test_estimated_grams_are_reported_beside_the_total(self):
        put(self.jl, src="file", grams=100, end=NOW - 5 * H)
        put(self.jl, src="estimate", grams=40, end=NOW - 4 * H)
        put(self.jl, src=None, grams=10, end=NOW - 3 * H)                              # an older row: a file fact
        put(self.jl, src="estimate", result="failed", grams=80, percent=50, end=NOW - 2 * H, printer="B", material="PETG-HF")   # 40 g used
        s = self.S()
        t = s["totals"]
        self.assertEqual((t["grams"], t["grams_estimated"]), (190.0, 80.0))
        bp = {p["printer"]: p for p in s["by_printer"]}
        self.assertEqual((bp["A"]["grams"], bp["A"]["grams_estimated"]), (150.0, 40.0))
        self.assertEqual((bp["B"]["grams"], bp["B"]["grams_estimated"]), (40.0, 40.0))
        mats = {m["material"]: m for m in s["by_material"]}
        self.assertEqual((mats["PLA"]["grams"], mats["PLA"]["grams_estimated"]), (150.0, 40.0))
        self.assertEqual((mats["PETG"]["grams"], mats["PETG"]["grams_estimated"]), (40.0, 40.0))

    def test_none_when_nothing_is_estimated(self):
        put(self.jl, src="printer", grams=20)
        s = self.S()
        self.assertEqual((s["totals"]["grams_estimated"], s["by_printer"][0]["grams_estimated"], s["by_material"][0]["grams_estimated"]), (0, 0, 0))
        self.assertEqual(self.S("all", recent=5)["recent_jobs"][0]["estimated"], False)


class DrillTests(Base):
    def setUp(self):
        super().setUp()
        for i in range(60):                                                             # 60 prints on A, one per hour
            put(self.jl, printer="A", file=f"Part {i}.gcode.3mf", end=NOW - (i + 1) * H, hours=0.5, grams=10,
                src="estimate" if i == 0 else "file")
        put(self.jl, printer="A", file="Old.gcode.3mf", end=NOW - 40 * D, grams=77)
        put(self.jl, printer="B", file="Other.gcode.3mf", end=NOW - H, grams=5)
        put(self.jl, printer="A", result="failed", file="Bad.gcode.3mf", end=NOW - 30 * 60, percent=40, grams=10, error="Spaghetti  detected")

    def test_recent_jobs_are_capped_newest_first_and_only_this_printer(self):
        s = self.S("30d", printer="A", recent=50)
        r = s["recent_jobs"]
        self.assertEqual(len(r), 50)
        self.assertEqual({x["printer"] for x in r}, {"A"})
        self.assertEqual([x["ts"] for x in r], sorted((x["ts"] for x in r), reverse=True))
        self.assertEqual(r[0]["file"], "Bad")                                          # newest; the file ending is not shown
        self.assertEqual((r[0]["result"], r[0]["result_word"], r[0]["reason"]), ("failed", "Failed", "Spaghetti detected"))
        self.assertEqual(r[0]["grams"], 4.0)                                           # 10 g x 40 %
        self.assertEqual(r[1]["file"], "Part 0")
        self.assertTrue(r[1]["estimated"])
        self.assertFalse(r[2]["estimated"])
        self.assertEqual((r[1]["grams"], r[1]["hours"]), (10.0, 0.5))
        self.assertEqual(s["totals"]["prints"], 61)                                    # the tiles cover the whole period, the list is capped
        self.assertEqual(len(s["by_printer"]), 1)

    def test_the_period_is_respected(self):
        self.assertNotIn("Old", [x["file"] for x in self.S("30d", printer="A", recent=200)["recent_jobs"]])
        s = self.S("all", printer="A", recent=200)
        self.assertEqual(len(s["recent_jobs"]), 62)
        self.assertEqual(s["recent_jobs"][-1]["file"], "Old")
        self.assertEqual([x["file"] for x in self.S("7d", printer="B", recent=5)["recent_jobs"]], ["Other"])

    def test_no_recent_list_unless_asked_and_the_case_of_the_name_does_not_matter(self):
        self.assertNotIn("recent_jobs", self.S("30d", printer="A"))
        self.assertEqual(len(self.S("30d", printer="a", recent=3)["recent_jobs"]), 3)
        self.assertEqual(self.S("30d", printer="Nobody", recent=3)["recent_jobs"], [])
        self.assertTrue(self.S("30d", printer="Nobody", recent=3)["empty"])

    def test_failure_reasons_and_material_families_are_for_this_printer(self):
        s = self.S("30d", printer="A", recent=5)
        self.assertEqual([(r["reason"], r["count"]) for r in s["failures"]["by_reason"]], [("Spaghetti detected", 1)])
        self.assertEqual([m["material"] for m in s["by_material"]], ["PLA"])


@unittest.skipUnless(ta.HAVE, "mcp + starlette + httpx needed to import the server")
class RouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from starlette.testclient import TestClient
        cls.c = TestClient(ta.server.mcp.streamable_http_app())
        cls.c.__enter__()
        ta.server.SETTINGS.update({"security.api_auth": "off"})
        ta.reset_fleet()
        ta.put_printer("Alpha", ["Work"])
        ta.put_printer("Beta", ["Work"])
        for i in range(3):
            put(ta.server.JOBLOG, printer="Alpha", end=NOW - i * H - 60, file=f"p{i}.gcode")
        put(ta.server.JOBLOG, printer="Beta", end=NOW - 60, file="q.gcode")

    @classmethod
    def tearDownClass(cls):
        ta.reset_fleet()
        cls.c.__exit__(None, None, None)

    def test_printer_alone_adds_the_recent_list_and_a_group_or_nothing_does_not(self):
        a = self.c.get("/api/analytics?period=all&printer=Alpha").json()
        self.assertEqual((a["totals"]["prints"], len(a["recent_jobs"])), (3, 3))
        self.assertEqual({j["printer"] for j in a["recent_jobs"]}, {"Alpha"})
        self.assertNotIn("recent_jobs", self.c.get("/api/analytics?period=all").json())
        self.assertNotIn("recent_jobs", self.c.get("/api/analytics?period=all&group=Work").json())
        self.assertNotIn("recent_jobs", self.c.get("/api/analytics?period=all&printer=Alpha&printer=Beta").json())


class StaticTests(unittest.TestCase):
    def test_the_page_pieces(self):
        for words in ('data-act="anPrinter"', 'data-p="${esc(p.printer)}"', "anPrinter: b => anDrill(b.dataset.p)", "anBack: () => anBack()",
                      'class="an-back" data-act="anBack"', "&#8249; Back", "Recent prints", "function anDetailHtml", "estimated from print time",
                      "const anEst = ", "'&printer=' + pu(AN.printer)", "AN.printer = null;"):
            self.assertIn(words, HTML, words)
        self.assertNotIn("insertAdjacentHTML", HTML[HTML.index("// ==== analytics ===="):HTML.index("// ==== end analytics ====")])

    def test_names_are_escaped_and_never_in_a_handler(self):
        js = HTML[HTML.index("// ==== analytics ===="):HTML.index("// ==== end analytics ====")]
        for needle in ("esc(r.file)", "esc(AN.printer)", "esc(names(m))"):
            self.assertIn(needle, js, needle)
        self.assertNotRegex(js, r"""\bon[a-z]+="[^"]*\$\{""")


DRIVER = r"""
const A = (printer) => ({period: '30d', since: 1, until: 2, currency: '$', cost_basis: 'filament', empty: false,
  totals: {prints: 12, finished: 10, failed: 1, cancelled: 1, unknown: 0, running: 0, decided: 12, success_rate: 0.8333, hours: 20, grams: 3200, filament_kg: 3.2, grams_estimated: 1200,
           filament_cost: 70, wasted_cost: 4, good_parts: 10, parts_unknown_prints: 0, cost_per_good_part: 7},
  by_printer: [{printer: 'Printer-A', prints: 6, finished: 5, failed: 1, success_rate: 0.83, hours: 10, utilization: 0.2, grams: 1600, grams_estimated: 1200, cost: 35, online_pct: 99, observed_h: 100},
               {printer: P1, prints: 6, finished: 5, failed: 1, success_rate: 0.83, hours: 10, utilization: 0.2, grams: 1600, grams_estimated: 0, cost: 35, online_pct: 98, observed_h: 100}],
  by_material: [{material: 'PETG', prints: 8, finished: 7, failed: 1, success_rate: 0.87, grams: 2900, grams_estimated: 1200, cost: 60,
                 names: [{name: 'PETG', grams: 2000}, {name: 'PETG-HF', grams: 900}]}, {material: 'PLA', prints: 4, finished: 3, failed: 1, success_rate: 0.75, grams: 300, grams_estimated: 0, cost: 6, names: [{name: 'PLA', grams: 300}]}],
  failures: {by_outcome: [{outcome: 'failed', count: 1}, {outcome: 'cancelled', count: 1}, {outcome: 'unknown', count: 0}], failed_or_cancelled: 2, wasted_cost: 4,
             by_reason: [{reason: 'Spaghetti detected', outcome: 'failed', count: 1}], reasons_other: 0, top_files: []},
  top_files: [{file: 'Phone Stand', prints: 6, finished: 5, failed: 1, success_rate: 0.83, parts: 0, parts_unknown_prints: 5}],
  trend: {bucket: 'day', buckets: [{start: '2026-10-17', finished: 3, failed: 1, other: 0}, {start: '2026-10-18', finished: 2, failed: 0, other: 0}], partial_first: false},
  uptime: {available: false, since: null, since_iso: '', partial: true},
  ...(printer ? {recent_jobs: [
    {id: 3, printer, file: 'Phone Stand', ts: 1.79e9, ts_iso: '', result: 'finished', result_word: 'Finished', hours: 1.5, grams: 41, estimated: true, reason: null},
    {id: 2, printer, file: P3, ts: 1.789e9, ts_iso: '', result: 'failed', result_word: 'Failed', hours: 0.2, grams: 6, estimated: false, reason: 'Spaghetti detected'}]} : {})});
window.__stubs.push((u, m) => {
  if(u === '/api/fleet') return J([]);
  if(u === '/api/ui-version') return J({v: '1'});
  if(u === '/api/auth/me') return J({});
  if(u === '/api/groups') return J([]);
  if(u.startsWith('/api/analytics')){ const p = /printer=([^&]+)/.exec(u); return J(A(p ? decodeURIComponent(p[1]) : null)); }
  return null;
});
const wait = async (f, n) => { for(let i = 0; i < (n || 80) && !f(); i++) await sleep(100); };
const calls = () => window.__calls.filter(c => c.startsWith('GET /api/analytics'));
const T = R.t = {};
await openAnalytics(); await wait(() => document.querySelector('#an-body .an-t'));
const tileText = () => [...document.querySelectorAll('.an-t')].map(t => t.textContent.replace(/\s+/g, ' ')).join(' | ');
T.fleetTiles = tileText();
T.fleetRows = [...document.querySelectorAll('#an-body .tr[data-act="anPrinter"]')].map(r => r.dataset.p);
T.fleetMaterials = [...document.querySelectorAll('#an-body .an-names')].map(e => e.textContent);
T.fleetBack = !!document.querySelector('.an-back');
document.querySelector('#an-body .tr[data-act="anPrinter"]').click();
await wait(() => document.querySelector('.an-back') && document.querySelector('#an-body .an-dh'));
T.detailCall = calls().pop(); T.detailTitle = document.querySelector('#an-body .an-dh').textContent;
T.detailText = $('an-body').textContent.replace(/\s+/g, ' ');
T.detailTiles = tileText();
T.recentRows = [...document.querySelectorAll('#an-body .tr:not(.h)')].filter(r => r.textContent.includes('\u2714 Finished') || r.textContent.includes('\u2716 Failed')).map(r => r.textContent.replace(/\s+/g, ' ').trim());
T.backH = Math.round(document.querySelector('.an-back').getBoundingClientRect().height);
T.headTops = [...document.querySelectorAll('#an-head > h1, #an-ctl > *')].filter(e => e.offsetParent !== null).map(e => Math.round(e.getBoundingClientRect().top + e.getBoundingClientRect().height / 2));
T.headRows = new Set(T.headTops.map(x => Math.round(x / 36))).size;
T.docW = [document.documentElement.scrollWidth, innerWidth];
T.groupHidden = !document.querySelector('.an-grp');
// the period choice stays in the drill-down
document.querySelector('.an-per button[data-p="7d"]').click(); await sleep(300);
T.periodCall = calls().pop();
// the hostile-named printer
anBack(); await wait(() => document.querySelector('#an-body .tr[data-act="anPrinter"]'));
T.afterBackCall = calls().pop(); T.afterBackDrill = AN.printer; T.afterBackBtn = !!document.querySelector('.an-back'); T.afterBackGroup = !!document.querySelector('#an-head .an-per');
const hostile = [...document.querySelectorAll('#an-body .tr[data-act="anPrinter"]')][1];
T.hostileData = hostile.dataset.p === P1;
hostile.click(); await wait(() => document.querySelector('#an-body .an-dh') && document.querySelector('#an-body .an-dh').textContent.includes('img'));
T.hostileCall = calls().pop(); T.injected = injected();
document.querySelector('.an-back').click(); await wait(() => !document.querySelector('.an-back') && document.querySelector('.an-tiles'));
T.finalBack = !document.querySelector('.an-back') && !!document.querySelector('.an-tiles');
"""


@unittest.skipUnless(tfd.CHROME, "no Chrome / Edge found for the browser tests")
class BrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.R = None

    def res(self):
        if BrowserTests.R is None:
            BrowserTests.R = tfd.run_page(self, DRIVER)
            self.assertNotIn("error", BrowserTests.R, BrowserTests.R.get("error"))
        return BrowserTests.R

    def test_the_fleet_view_marks_estimates_and_lists_families(self):
        t = self.res()["t"]
        self.assertIn("≈ 3.20 kg", t["fleetTiles"])
        self.assertIn("includes ≈ 1.20 kg estimated from print time", t["fleetTiles"])
        self.assertEqual(t["fleetRows"][0], "Printer-A")
        self.assertEqual(t["fleetMaterials"], ["PETG 2.00 kg · PETG-HF 900 g"])
        self.assertFalse(t["fleetBack"])

    def test_tapping_a_printer_opens_its_drill_down_for_the_same_period(self):
        t = self.res()["t"]
        self.assertIn("period=30d&printer=Printer-A", t["detailCall"])
        self.assertNotIn("group=", t["detailCall"])
        self.assertIn("Printer-A", t["detailTitle"])
        for words in ("Recent prints", "Phone Stand", "✔ Finished", "✖ Failed", "Spaghetti detected", "By material", "PETG-HF"):
            self.assertIn(words, t["detailText"], words)
        self.assertIn("≈ 41 g", " ".join(t["recentRows"]))                      # the estimated print carries the sign
        self.assertNotIn("≈", [r for r in t["recentRows"] if "Failed" in r][0])
        self.assertIn("≈", t["detailTiles"])
        self.assertTrue(t["groupHidden"])                                                # the Back control takes the group picker's place
        self.assertIn("period=7d&printer=Printer-A", t["periodCall"])

    def test_one_toolbar_row_no_sideways_scroll_and_a_finger_sized_back(self):
        t = self.res()["t"]
        self.assertEqual(t["headRows"], 1)
        self.assertGreaterEqual(t["backH"], 35)
        self.assertLessEqual(t["docW"][0], t["docW"][1] + 1)

    def test_back_returns_to_the_fleet_and_a_hostile_name_stays_text(self):
        t = self.res()["t"]
        self.assertIsNone(t["afterBackDrill"])
        self.assertNotIn("printer=", t["afterBackCall"])
        self.assertFalse(t["afterBackBtn"])
        self.assertTrue(t["afterBackGroup"])
        self.assertTrue(t["hostileData"])
        self.assertIn("printer=", t["hostileCall"])
        self.assertEqual(t["injected"], 0)
        self.assertTrue(t["finalBack"])


if __name__ == "__main__":
    unittest.main()
