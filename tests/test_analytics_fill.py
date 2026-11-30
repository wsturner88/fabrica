"""Tests for filling in missing job grams: refill_missing, the print-time estimate, the printer ask at print start
(PrusaLink / Moonraker), the material fallback and the History junk filter.

    python3 tests/test_analytics_fill.py

SQLite in a throwaway temp dir, a fake clock, in-process fake printers; no printer or network anywhere.
"""
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "app"))

_TMP = tempfile.mkdtemp(prefix="analytics-fill-test-")
os.environ["BAMBU_MCP_CONFIG"] = os.path.join(_TMP, "none.yml")
os.environ["BAMBU_MCP_CACHE"] = os.path.join(_TMP, "data", "metacache.json")
os.environ.pop("BAMBU_MCP_API_AUTH", None)

import joblog  # noqa: E402
import moonraker  # noqa: E402
import prusalink  # noqa: E402
import server  # noqa: E402

T0 = 1_760_000_000.0
H = 3600.0


def setUpModule():
    p = mock.patch("socket.socket.connect", side_effect=AssertionError("network access in a test"))
    p.start()
    unittest.addModuleCleanup(p.stop)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="fill-")
        self.facts = {}                         # (printer, file) -> resolver answer
        self.jl = joblog.JobLog(os.path.join(self.dir, "jobs.sqlite"), resolver=lambda p, f: self.facts.get((p, f)),
                                clock=lambda: T0 + 10 * 86400)

    def row(self, **kw):
        f = dict(printer="Mk4", file="Phone Stand", file_key="phone stand", started_at=T0, ended_at=T0 + 2 * H,
                 duration_s=2 * H, result="finished", percent=100.0, filaments="[]", source="event", last_seen_at=T0)
        f.update(kw)
        return self.jl._insert(**f)

    def get(self, jid):
        return self.jl._q("SELECT * FROM jobs WHERE id=?", (jid,))[0]

    def real_rows(self, printer="Mk4", n=3, gph=20.0, material="PETG"):
        """n finished jobs with file grams: gph grams per hour over 2 h."""
        for i in range(n):
            self.row(printer=printer, file=f"Real {i}", file_key=f"real {i}", grams_est=gph * 2, grams_src="file",
                     material=material, started_at=T0 - 100 * H - i * 3 * H, ended_at=T0 - 98 * H - i * 3 * H)


class RefillTests(Base):
    def test_blank_ended_job_is_filled_late(self):
        j = self.row()
        self.facts[("Mk4", "Phone Stand")] = {"grams": 31.5, "seconds": 7000, "material": "PETG", "colour": "#112233",
                                              "filaments": [{"type": "PETG", "color": "#112233", "used_g": 31.5}], "parts": 1,
                                              "parts_source": "assumed"}
        self.assertEqual(self.jl.refill_missing(), 1)
        r = self.get(j)
        self.assertEqual((r["grams_est"], r["grams_src"], r["material"], r["colour"], r["est_seconds"], r["parts"]),
                         (31.5, "late", "PETG", "#112233", 7000, 1))
        self.assertEqual(json.loads(r["filaments"])[0]["used_g"], 31.5)
        self.assertEqual((r["result"], r["percent"], r["started_at"], r["ended_at"], r["duration_s"]),
                         ("finished", 100.0, T0, T0 + 2 * H, 2 * H))
        self.assertEqual(r["grams_used"], 31.5)

    def test_only_empty_columns_are_filled(self):
        j = self.row(material="ASA", colour="#FFFFFF", est_seconds=5000, parts=4)
        self.facts[("Mk4", "Phone Stand")] = {"grams": 10, "seconds": 7000, "material": "PETG", "colour": "#000000", "parts": 1}
        self.jl.refill_missing()
        r = self.get(j)
        self.assertEqual((r["material"], r["colour"], r["est_seconds"], r["parts"], r["grams_est"]), ("ASA", "#FFFFFF", 5000, 4, 10.0))

    def test_running_rows_and_rows_with_file_grams_are_untouched(self):
        running = self.row(ended_at=None, result="running", duration_s=None)
        has = self.row(file="Other", file_key="other", grams_est=12.0, grams_src="file", material="PLA")
        old = self.row(file="Old", file_key="old", grams_est=9.0)                       # an older row: grams_src NULL
        self.facts.update({("Mk4", "Phone Stand"): {"grams": 99}, ("Mk4", "Other"): {"grams": 99}, ("Mk4", "Old"): {"grams": 99}})
        self.assertEqual(self.jl.refill_missing(), 0)
        self.assertIsNone(self.get(running)["grams_est"])
        self.assertEqual((self.get(has)["grams_est"], self.get(has)["grams_src"]), (12.0, "file"))
        self.assertEqual((self.get(old)["grams_est"], self.get(old)["grams_src"]), (9.0, None))

    def test_a_resolver_error_skips_the_row(self):
        a, b = self.row(file="Bad", file_key="bad"), self.row(file="Good", file_key="good")

        def res(p, f):
            if f == "Bad":
                raise RuntimeError("boom")
            return {"grams": 5.0}
        self.jl.resolver = res
        self.jl.refill_missing()
        self.assertNotEqual(self.get(a)["grams_src"], "late")     # skipped (at most the print-time estimate from the good row's rate)
        self.assertEqual(self.get(b)["grams_src"], "late")

    def test_estimate_row_is_upgraded_only_by_real_grams(self):
        self.real_rows()
        j = self.row()
        self.jl.refill_missing()
        r = self.get(j)
        self.assertEqual(r["grams_src"], "estimate")
        self.assertAlmostEqual(r["grams_est"], 40.0, places=1)           # 20 g/h x 2 h
        self.assertEqual(r["material"], "PETG")                          # the printer's usual material
        self.jl.refill_retry_s = 0
        self.jl.refill_missing()
        self.assertEqual(self.get(j)["grams_src"], "estimate")           # the resolver still knows nothing: unchanged
        self.facts[("Mk4", "Phone Stand")] = {"grams": 33.0, "material": "PLA"}
        self.jl.refill_missing()
        r = self.get(j)
        self.assertEqual((r["grams_est"], r["grams_src"], r["material"]), (33.0, "late", "PLA"))

    def test_estimate_math_finished_and_cancelled(self):
        self.real_rows(gph=15.0)
        fin = self.row(file="Fin", file_key="fin", duration_s=4 * H, ended_at=T0 + 4 * H)
        can = self.row(file="Can", file_key="can", result="cancelled", percent=40.0, duration_s=1.5 * H, ended_at=T0 + 1.5 * H)
        self.jl.refill_missing()
        f, c = self.get(fin), self.get(can)
        self.assertAlmostEqual(f["grams_est"], 15.0 * 4, places=1)
        self.assertEqual(f["grams_src"], "estimate")
        self.assertAlmostEqual(c["grams_est"] * 0.4, 15.0 * 1.5, places=1)      # grams_est x fr = rate x hours printed
        self.assertAlmostEqual(c["grams_used"], 15.0 * 1.5, places=1)

    def test_cancelled_almost_at_zero_and_unknown_percent_are_skipped(self):
        self.real_rows()
        a = self.row(file="A", file_key="a", result="cancelled", percent=3.0, duration_s=H)
        b = self.row(file="B", file_key="b", result="failed", percent=None, duration_s=H)
        self.jl.refill_missing()
        self.assertIsNone(self.get(a)["grams_est"])
        self.assertIsNone(self.get(b)["grams_est"])

    def test_no_estimate_without_own_jobs_or_fleet_data(self):
        j = self.row()
        self.jl.refill_missing()
        self.assertIsNone(self.get(j)["grams_est"])
        self.real_rows(printer="Mk4", n=2)                                # only 2 own jobs: not enough, and no other printer
        self.jl.refill_retry_s = 0
        self.jl.refill_missing()
        r = self.get(j)
        self.assertEqual(r["grams_src"], "estimate")                      # the fleet median is those two jobs: allowed
        j2 = self.row(printer="Voron", file="V", file_key="v")
        self.assertEqual(self.jl._usual_rate("Voron"), self.jl._usual_rate("Mk4"))   # < 3 own jobs: the fleet's median
        # an own median once the printer has 3 of its own
        self.real_rows(printer="Voron", n=3, gph=8.0)
        self.assertAlmostEqual(self.jl._usual_rate("Voron"), 8.0)

    def test_no_data_anywhere_means_no_rate(self):
        self.assertIsNone(self.jl._usual_rate("Mk4"))
        # short jobs and estimate rows never feed the rate
        self.row(grams_est=50.0, duration_s=300, grams_src="file")
        self.row(grams_est=50.0, duration_s=H, grams_src="estimate")
        self.assertIsNone(self.jl._usual_rate("Mk4"))

    def test_material_from_file_name_wins_for_an_estimate(self):
        self.real_rows(material="PLA")
        j = self.row(file="Bracket_0.4n_0.2mm_PETG_MK4_2h", file_key="bracket")
        self.jl.refill_missing()
        self.assertEqual(self.get(j)["material"], "PETG")

    def test_close_estimates_when_nothing_else_exists(self):
        self.real_rows(gph=10.0)
        jl = self.jl
        jid = jl.on_event({"kind": "print_started", "printer": "Mk4", "ts": T0, "data": {"job": "Some Thing"}})
        self.assertIsNone(self.get(jid)["grams_est"])
        jl.on_event({"kind": "print_finished", "printer": "Mk4", "ts": T0 + 3 * H, "data": {"job": "Some Thing"}})
        r = self.get(jid)
        self.assertEqual(r["grams_src"], "estimate")
        self.assertAlmostEqual(r["grams_est"], 30.0, places=1)

    def test_close_marks_file_when_the_retry_finds_facts(self):
        jid = self.jl.on_event({"kind": "print_started", "printer": "Mk4", "ts": T0, "data": {"job": "Some Thing"}})
        self.facts[("Mk4", "Some Thing")] = {"grams": 7.0}
        self.jl.on_event({"kind": "print_finished", "printer": "Mk4", "ts": T0 + H, "data": {"job": "Some Thing"}})
        r = self.get(jid)
        self.assertEqual((r["grams_est"], r["grams_src"]), (7.0, "file"))

    def test_start_with_cached_grams_is_file(self):
        self.facts[("Mk4", "Cached")] = {"grams": 4.0}
        jid = self.jl.on_event({"kind": "print_started", "printer": "Mk4", "ts": T0, "data": {"job": "Cached"}})
        self.assertEqual(self.get(jid)["grams_src"], "file")


class PrinterAskAtStart(Base):
    def test_asker_used_only_when_the_cache_has_nothing(self):
        asked = []

        def asker(p, f):
            asked.append(f)
            return {"grams": 12.0, "material": "PETG"}
        self.jl.printer_asker = asker
        self.facts[("Mk4", "Cached")] = {"grams": 4.0}
        a = self.jl.on_event({"kind": "print_started", "printer": "Mk4", "ts": T0, "data": {"job": "Cached"}})
        self.assertEqual(asked, [])
        self.assertEqual(self.get(a)["grams_src"], "file")
        b = self.jl.on_event({"kind": "print_started", "printer": "Voron", "ts": T0, "data": {"job": "Fresh"}})
        end = time.monotonic() + 3                      # the printer is asked in the background: wait for the row to fill
        while time.monotonic() < end and self.get(b)["grams_src"] is None:
            time.sleep(0.02)
        self.assertEqual(asked, ["Fresh"])
        r = self.get(b)
        self.assertEqual((r["grams_est"], r["grams_src"], r["material"]), (12.0, "printer", "PETG"))

    def test_a_slow_printer_never_holds_up_logging(self):
        def asker(p, f):
            time.sleep(1.5)
            return {"grams": 9.0}
        self.jl.printer_asker = asker
        t = time.monotonic()
        jid = self.jl.on_event({"kind": "print_started", "printer": "Voron", "ts": T0, "data": {"job": "Slow"}})
        self.assertLess(time.monotonic() - t, 0.5, "the print start waited for the printer")
        self.assertIsNone(self.get(jid)["grams_est"])
        end = time.monotonic() + 4
        while time.monotonic() < end and self.get(jid)["grams_src"] is None:
            time.sleep(0.05)
        self.assertEqual((self.get(jid)["grams_est"], self.get(jid)["grams_src"]), (9.0, "printer"))

    def test_a_raising_asker_never_breaks_logging(self):
        def asker(p, f):
            raise RuntimeError("printer on fire")
        self.jl.printer_asker = asker
        jid = self.jl.on_event({"kind": "print_started", "printer": "Mk4", "ts": T0, "data": {"job": "Fresh"}})
        self.assertIsNotNone(jid)
        self.assertIsNone(self.get(jid)["grams_est"])


class FakeHttp:
    uses_files_api = True
    has_camera = False

    def __init__(self, name, kind, facts=None, delay=0.0, boom=False):
        self.name, self.kind, self.facts, self.delay, self.boom, self.calls = name, kind, facts, delay, boom, []

    def file_facts(self, job, timeout=5):
        self.calls.append((job, timeout))
        if self.delay:
            time.sleep(self.delay)
        if self.boom:
            raise OSError("unreachable")
        return dict(self.facts or {})


class FakeBambu:
    kind = "bambu"
    uses_files_api = False
    has_camera = False

    def __init__(self, name):
        self.name, self.calls = name, []

    def file_facts(self, job, timeout=5):        # even a driver that had it must not be asked
        self.calls.append(job)
        return {"weight_g": 50.0}


class ServerResolverTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(server.PRINTERS)
        server._FILES_SEEN.clear()

    def tearDown(self):
        server.PRINTERS.clear()
        server.PRINTERS.update(self._saved)
        server._FILES_SEEN.clear()

    def test_moonraker_and_prusalink_are_asked_when_the_cache_is_empty(self):
        for kind in ("moonraker", "prusalink"):
            p = FakeHttp("Rig", kind, {"name": "Phone Stand.gcode", "weight_g": 21.5, "filament_type": "PETG", "print_seconds": 5000})
            server.PRINTERS["rig"] = p
            res = server._job_resolver("Rig", "Phone Stand", ask_printer=True)
            self.assertEqual((res["grams"], res["material"], res["seconds"]), (21.5, "PETG", 5000))
            self.assertEqual(len(p.calls), 1)
            self.assertLessEqual(p.calls[0][1], 5.0)

    def test_no_ask_without_the_flag_and_none_when_the_cache_has_grams(self):
        p = FakeHttp("Rig", "moonraker", {"name": "x", "weight_g": 9.0})
        server.PRINTERS["rig"] = p
        self.assertEqual(server._job_resolver("Rig", "Phone Stand"), {})          # the plain resolver is caches only
        self.assertEqual(p.calls, [])
        server._FILES_SEEN["rig"] = {"phone stand": {"name": "Phone Stand.gcode", "weight_g": 3.0, "filament_type": "PLA"}}
        res = server._job_resolver("Rig", "Phone Stand", ask_printer=True)
        self.assertEqual(res["grams"], 3.0)
        self.assertEqual(p.calls, [])

    def test_a_listing_entry_without_grams_still_asks(self):
        p = FakeHttp("Rig", "moonraker", {"name": "x.gcode", "weight_g": 9.0, "filament_type": "ABS"})
        server.PRINTERS["rig"] = p
        server._FILES_SEEN["rig"] = {"phone stand": {"name": "Phone Stand.gcode", "print_seconds": 4000}}
        res = server._job_resolver("Rig", "Phone Stand", ask_printer=True)
        self.assertEqual((res["grams"], res["material"], res["seconds"]), (9.0, "ABS", 4000))

    def test_the_ask_respects_the_timeout(self):
        p = FakeHttp("Rig", "moonraker", {"name": "x", "weight_g": 9.0}, delay=2.0)
        server.PRINTERS["rig"] = p
        with mock.patch.object(server, "PRINTER_ASK_TIMEOUT_S", 0.2):
            t0 = time.monotonic()
            res = server._job_resolver("Rig", "Phone Stand", ask_printer=True)
            took = time.monotonic() - t0
        self.assertEqual(res, {})
        self.assertLess(took, 1.0)

    def test_a_raising_driver_never_raises_into_the_log(self):
        server.PRINTERS["rig"] = FakeHttp("Rig", "prusalink", boom=True)
        self.assertEqual(server._job_resolver("Rig", "Phone Stand", ask_printer=True), {})

    def test_bambu_and_octoprint_are_never_asked(self):
        b = FakeBambu("Bam")
        server.PRINTERS["bam"] = b
        self.assertEqual(server._job_resolver("Bam", "Plate", ask_printer=True), {})
        self.assertEqual(b.calls, [])
        o = FakeHttp("Octo", "octoprint", {"weight_g": 5.0})
        server.PRINTERS["octo"] = o
        self.assertEqual(server._job_resolver("Octo", "Plate", ask_printer=True), {})
        self.assertEqual(o.calls, [])

    def test_the_hub_job_log_is_wired_to_ask_at_start_only(self):
        self.assertIsNotNone(server.JOBLOG.printer_asker)
        p = FakeHttp("Rig", "moonraker", {"name": "x", "weight_g": 9.0})
        server.PRINTERS["rig"] = p
        server.JOBLOG.resolver("Rig", "Phone Stand")                  # the resolver the end of a print / refill uses
        self.assertEqual(p.calls, [])


class DriverFactsTests(unittest.TestCase):
    def test_moonraker_file_facts(self):
        d = moonraker.MoonrakerPrinter("Rig", "http://192.168.1.20")
        seen = []

        def call(method, path, headers=None, timeout=8, what="request"):
            seen.append((path, timeout))
            if "print_stats" in path:
                return {"status": {"print_stats": {"filename": "jobs/Phone Stand.gcode"}}}
            return {"estimated_time": 5000, "filament_weight_total": 18.4, "filament_type": "PETG"}
        d._call = call
        e = d.file_facts("jobs/Phone Stand", timeout=3)
        self.assertEqual((e["weight_g"], e["filament_type"], e["print_seconds"]), (18.4, "PETG", 5000))
        self.assertTrue(all(t == 3 for _p, t in seen))
        self.assertEqual(d.file_facts("Another Job"), {})                      # not the running file: nothing

    def test_prusalink_file_facts_from_the_job_meta(self):
        d = prusalink.PrusaLinkPrinter("Core", "http://192.168.1.21")
        d._get_json = lambda path, timeout=4, what="read": {
            "file": {"name": "PHONE~1.BGC", "display_name": "Phone Stand_0.4n_0.2mm_PETG_COREONE_2h5m.bgcode", "path": "/usb",
                     "meta": {"filament used [g]": 22.8, "filament_type": "PETG", "estimated printing time (normal mode)": "2h 5m 0s"}}}
        e = d.file_facts("Phone Stand_0.4n_0.2mm_PETG_COREONE_2h5m")
        self.assertEqual((e["weight_g"], e["filament_type"], e["print_seconds"]), (22.8, "PETG", 7500))
        self.assertEqual(d.file_facts("Something else"), {})


class MaterialFallbackTests(unittest.TestCase):
    def test_pla_is_no_longer_invented(self):
        r = joblog.resolved_from_file_entry({"name": "Plain.gcode", "filament_mm": 5000, "print_seconds": 3600})
        self.assertGreater(r["grams"], 0)
        self.assertFalse(r["material"])
        self.assertNotIn("PLA", json.dumps(r["filaments"]))

    def test_material_from_the_file_name(self):
        r = joblog.resolved_from_file_entry({"name": "Clip_0.4n_0.2mm_PETG_MK4_1h.gcode", "filament_mm": 5000})
        self.assertEqual(r["material"], "PETG")
        r = joblog.resolved_from_file_entry({"name": "x.gcode", "weight_g": 10.0, "materials": ["TPU"]})
        self.assertEqual(r["material"], "TPU")
        r = joblog.resolved_from_file_entry({"name": "x.gcode", "weight_g": 10.0, "filament_type": "ASA"})
        self.assertEqual(r["material"], "ASA")

    def test_name_matching_prefers_longer_names_and_whole_words(self):
        f = joblog.material_from_name
        self.assertEqual(f("a_PETG_b"), "PETG")
        self.assertEqual(f("a_PLA+_b"), "PLA")
        self.assertEqual(f("PAPER holder"), None)
        self.assertEqual(f("Benchy"), None)
        self.assertEqual(f("x-PA-CF.gcode"), "PA")
        self.assertEqual(f("x_pc_y"), "PC")


class JunkRowTests(Base):
    def test_junk_rows_are_left_out_of_history_but_stay_in_the_table(self):
        good = self.row()
        j1 = self.row(file=None, file_key=None, started_at=None, ended_at=T0, duration_s=None, result="unknown")
        j2 = self.row(file="", file_key=None, started_at=None, ended_at=T0, duration_s=None, result="unknown")
        odd = self.row(file=None, file_key=None, started_at=T0, ended_at=T0 + 60)          # a start time: not junk
        ids = {r["id"] for r in self.jl.recent_jobs(limit=50)}
        self.assertEqual(ids, {good, odd})
        st = self.jl.stats(period="all", now=T0 + 10 * 86400)
        self.assertEqual(st["jobs"], 2)
        self.assertEqual(len(self.jl._q("SELECT id FROM jobs")), 4)



class UsualMaterialRule(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.d = tempfile.mkdtemp()
        self.jl = joblog.JobLog(os.path.join(self.d, "j.sqlite"))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.d, True)

    def add(self, mat, g):
        self.jl._insert(printer="P", file="x", file_key="x", started_at=1.0, ended_at=2.0, result="finished",
                        grams_est=g, material=mat, filaments="[]", source="event", last_seen_at=2.0)

    def test_one_job_is_not_enough(self):
        self.add("PLA", 100)
        self.assertIsNone(self.jl._usual_material("P"))

    def test_a_clear_majority_is_used(self):
        for _ in range(3):
            self.add("PETG", 100)
        self.add("PLA", 30)
        self.assertEqual(self.jl._usual_material("P"), "PETG")

    def test_a_mix_gives_no_guess(self):
        for m in ("PETG", "PLA", "PETG", "PLA"):
            self.add(m, 100)
        self.assertIsNone(self.jl._usual_material("P"))


class CachedFileEntry(unittest.TestCase):
    """A file-based printer's job is filled from the saved file-facts cache when no listing has it (after a restart)."""

    def test_match_by_name_without_folder_and_ambiguity(self):
        import server
        cache = {"Rig|Jobs/Phone Stand_PETG_1h.gcode|100": {"weight_g": 21.5, "materials": ["PETG"]},
                 "Rig|Other.gcode|5": {"thumb": "x.png"},
                 "Rig|A/Dup.gcode|1": {"weight_g": 5.0}, "Rig|B/Dup.gcode|2": {"weight_g": 9.0},
                 "Rig|C/Same.gcode|1": {"weight_g": 7.0}, "Rig|D/Same.gcode|2": {"weight_g": 7.0}}
        with mock.patch.object(server, "_cache_load", return_value=cache):
            e = server._cached_file_entry("Rig", "Phone Stand_PETG_1h")
            self.assertEqual((e["weight_g"], e["materials"]), (21.5, ["PETG"]))
            self.assertIsNone(server._cached_file_entry("Rig", "Other"))        # no weight: nothing to give
            self.assertIsNone(server._cached_file_entry("Rig", "Dup"))          # two different files of that name
            self.assertEqual(server._cached_file_entry("Rig", "Same")["weight_g"], 7.0)   # same facts twice: fine
            self.assertIsNone(server._cached_file_entry("Other-Printer", "Phone Stand_PETG_1h"))

if __name__ == "__main__":
    unittest.main()
