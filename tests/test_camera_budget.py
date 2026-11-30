"""Camera budget (owner decision 2026-11-30): a printer's camera link is Local (default, pictures as before) or Remote
(reached over a slow / metered link, e.g. a VPN to another site).

    python3 tests/test_camera_budget.py

Why: four cameras at another site were read as full 2K video around the clock (an always-on wall screen asked for every
printer's picture every 5 s, which kept each camera's stream open) - about 166 GB of upload a week. Now:
  * Remote + idle    -> the kept picture, renewed at most every `camera.remote_idle_min` minutes; the camera is opened for
                        one picture and closed again at once;
  * Remote           -> the camera's small stream where it has one (.../stream1 -> .../stream2);
  * any printer OFF  -> the camera is not read at all (snapshot and live view answer 503 "Printer is off - camera stopped");
  * printing         -> as before (the spaghetti watch needs its pictures);
  * a person / agent asking for a picture now (?fresh=1, the MCP tool) gets a fresh one, and a Remote camera still closes after.
Everything is in-process fakes; no camera, no network.
"""
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
sys.path.insert(0, APP)
sys.path.insert(0, HERE)

_TMP = tempfile.mkdtemp(prefix="cambudget-test-")
os.environ["BAMBU_MCP_CONFIG"] = os.path.join(_TMP, "none.yml")
os.environ["BAMBU_MCP_CACHE"] = os.path.join(_TMP, "data", "metacache.json")
os.environ.pop("BAMBU_MCP_API_AUTH", None)
os.environ.pop("BAMBU_MCP_ALLOWED_HOSTS", None)

import camera  # noqa: E402
import fleet_store  # noqa: E402

try:
    import server  # noqa: E402
    from starlette.testclient import TestClient  # noqa: E402
    HAVE = True
except Exception:      # pragma: no cover - the app's deps are not installed
    HAVE = False

with open(os.path.join(APP, "dashboard.html"), encoding="utf8") as _fh:
    HTML = _fh.read()

FRAME = b"\xff\xd8\xff\xe0" + b"JPEGDATA" * 8 + b"\xff\xd9"
CLIENT = None


def setUpModule():
    global CLIENT
    if HAVE:
        server.PRINTERS.clear()
        CLIENT = TestClient(server.mcp.streamable_http_app())
        CLIENT.__enter__()


def tearDownModule():
    if CLIENT is not None:
        CLIENT.__exit__(None, None, None)
    shutil.rmtree(_TMP, ignore_errors=True)


class FakeCam(camera._SharedReader):
    """Opens a 'session' (counted), stores a frame every 0.1 s while there is demand, closes when demand stops."""

    def __init__(self):
        super().__init__("fake", idle_timeout=30.0)
        self.sessions = 0
        self.open = False

    def _session(self):
        self.sessions += 1
        self.open = True
        try:
            while not self._idle_or_stopped():
                self._store_frame(FRAME)
                time.sleep(0.1)
            raise camera._Done()
        finally:
            self.open = False


def wait_until(fn, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.05)
    return fn()


class SubStream(unittest.TestCase):
    def test_stream1_becomes_stream2_and_the_login_is_kept(self):
        self.assertEqual(camera.sub_stream_url("rtsp://u:p@10.0.0.5:554/stream1"), "rtsp://u:p@10.0.0.5:554/stream2")
        self.assertEqual(camera.sub_stream_url("rtsps://10.0.0.5/cam/stream1"), "rtsps://10.0.0.5/cam/stream2")

    def test_anything_else_is_unchanged(self):
        for u in ("rtsp://10.0.0.5/live", "rtsp://10.0.0.5/stream11", "http://10.0.0.5/stream1",
                  "rtsps://bblp:x@10.0.0.5:322/streaming/live/1", "", None):
            self.assertEqual(camera.sub_stream_url(u), u)

    def test_the_ffmpeg_command_follows_the_choice(self):
        cam = camera.RtspCameraStream("rtsp://u:p@10.0.0.5:554/stream1")
        self.assertIn("rtsp://u:p@10.0.0.5:554/stream1", cam._cmd("ffmpeg"))
        cam.prefer_sub_stream = True
        self.assertIn("rtsp://u:p@10.0.0.5:554/stream2", cam._cmd("ffmpeg"))


class KeptPicture(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        self.cam.stop()

    async def test_one_picture_then_the_camera_closes_at_once(self):
        self.cam = cam = FakeCam()
        got = await cam.aget_frame_once(3)
        self.assertEqual(got[0], FRAME)
        self.assertTrue(wait_until(lambda: not cam.open, 3), "the camera stayed open after one picture")
        self.assertEqual(cam.sessions, 1)

    async def test_a_kept_picture_is_served_without_opening_the_camera(self):
        self.cam = cam = FakeCam()
        await cam.astill(600, 3)
        self.assertTrue(wait_until(lambda: not cam.open, 3))
        for _ in range(5):                                   # the wall screen asking every 5 s
            got = await cam.astill(600, 3)
            self.assertEqual(got[0], FRAME)
        self.assertEqual(cam.sessions, 1)

    async def test_an_old_kept_picture_is_renewed_once(self):
        self.cam = cam = FakeCam()
        await cam.astill(600, 3)
        self.assertTrue(wait_until(lambda: not cam.open, 3))
        with cam._lock:
            cam._still_ts -= 700                             # 11+ minutes old
        await cam.astill(600, 3)
        self.assertEqual(cam.sessions, 2)
        self.assertTrue(wait_until(lambda: not cam.open, 3))

    async def test_a_live_viewer_keeps_the_camera_open(self):
        self.cam = cam = FakeCam()
        cam.add_viewer()
        self.assertTrue(wait_until(lambda: cam.fresh_frame() is not None, 3))
        await cam.aget_frame_once(3)
        time.sleep(1.5)
        self.assertTrue(cam.open, "one picture closed a camera somebody is watching")
        cam.remove_viewer()


class Store(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.store = fleet_store.FleetStore(self.d)
        self.mgr = fleet_store.FleetManager(self.store, {}, log=lambda *a: None)
        self.mgr.add("moonraker", {"name": "Printer-A", "url": "http://127.0.0.1:9"}, skip_test=True)

    def test_local_is_the_default_and_nothing_is_stored(self):
        self.assertEqual(self.mgr.list_public()[0]["camera_link"], "local")
        self.assertNotIn("camera_link", self.store.get("Printer-A"))

    def test_remote_saves_without_a_printer_test_and_back(self):
        from unittest import mock
        with mock.patch.object(fleet_store.Family, "probe", side_effect=AssertionError("the printer was probed")):
            res = self.mgr.update("Printer-A", {"camera_link": "remote"})
            self.assertEqual(res["changed"], ["camera_link"])
            self.assertEqual(res["printer"]["camera_link"], "remote")
            self.assertNotIn("camera_link", res["printer"]["values"])
            res = self.mgr.update("Printer-A", {"camera_link": "local"})
        self.assertEqual(res["printer"]["camera_link"], "local")
        self.assertNotIn("camera_link", self.store.get("Printer-A"))

    def test_a_bad_value_is_refused_in_words(self):
        with self.assertRaises(fleet_store.FleetError):
            self.mgr.update("Printer-A", {"camera_link": "satellite"})

    def test_a_hand_edited_value_is_read_leniently(self):
        self.assertEqual(fleet_store.record_camera_link({"camera_link": " Remote "}), "remote")
        self.assertEqual(fleet_store.record_camera_link({"camera_link": 7}), "local")
        self.assertEqual(fleet_store.record_camera_link(None), "local")


class FakePrinter:
    has_camera = True

    def __init__(self, name, cam):
        self.name, self._cam = name, cam
        self.snap = {"connected": True, "state": "IDLE"}

    def camera(self):
        return self._cam

    def snapshot(self):
        return dict(self.snap, printer=self.name)


@unittest.skipUnless(HAVE, "mcp + starlette + httpx needed to import the server")
class Routes(unittest.TestCase):
    def setUp(self):
        server.SETTINGS.update({"security.api_auth": "on"})
        for k in server.AUTH.keys.list_public():
            server.AUTH.delete_key(k["id"])
        _r, ctl = server.AUTH.create_key("ctl", "control")
        self.h = {"Authorization": "Bearer " + ctl}
        for p in list(server.FLEET.store.records()):
            server.FLEET.remove(p["name"], True)
        server.FLEET.add("moonraker", {"name": "Far", "url": "http://127.0.0.1:9"}, skip_test=True)
        server.FLEET.add("moonraker", {"name": "Near", "url": "http://127.0.0.1:9"}, skip_test=True)
        server.FLEET.update("Far", {"camera_link": "remote"})
        self.far, self.near = FakePrinter("Far", FakeCam()), FakePrinter("Near", FakeCam())
        server.PRINTERS["far"], server.PRINTERS["near"] = self.far, self.near
        self.addCleanup(self.far._cam.stop)
        self.addCleanup(self.near._cam.stop)

    def get(self, name, q=""):
        return CLIENT.get(f"/api/printer/{name}/snapshot{q}", headers=self.h)

    def test_remote_idle_serves_the_kept_picture_and_says_when_it_was_taken(self):
        r = self.get("Far")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, FRAME)
        taken = int(r.headers["X-Picture-Time"])
        self.assertAlmostEqual(taken, time.time(), delta=5)
        self.assertTrue(wait_until(lambda: not self.far._cam.open, 3), "a Remote idle camera stayed open")
        for _ in range(4):
            r = self.get("Far")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(int(r.headers["X-Picture-Time"]), taken)
        self.assertEqual(self.far._cam.sessions, 1)
        self.assertTrue(self.far._cam.prefer_sub_stream, "a Remote printer must use the small stream")

    def test_fresh_asks_the_camera_again_but_still_closes_it(self):
        self.get("Far")
        self.assertTrue(wait_until(lambda: not self.far._cam.open, 3))
        self.assertEqual(self.get("Far", "?fresh=1").status_code, 200)
        self.assertEqual(self.far._cam.sessions, 2)
        self.assertTrue(wait_until(lambda: not self.far._cam.open, 3))

    def test_a_printer_that_is_off_is_never_read(self):
        for prn in (self.far, self.near):
            prn.snap = {"connected": False, "state": "DISCONNECTED"}
            for q in ("", "?fresh=1"):
                r = self.get(prn.name, q)
                self.assertEqual(r.status_code, 503)
                self.assertEqual(r.json()["error"], server.CAMERA_OFF_MSG)
            r = CLIENT.get(f"/api/printer/{prn.name}/stream", headers=self.h)
            self.assertEqual(r.status_code, 503)
            self.assertEqual(prn._cam.sessions, 0)

    def test_a_short_blip_is_not_off(self):
        self.far.snap = {"connected": False, "reconnecting": True, "state": "RUNNING"}
        self.assertEqual(server._camera_state(self.far), "active")

    def test_a_printing_remote_printer_keeps_its_normal_pictures(self):
        self.far.snap = {"connected": True, "state": "RUNNING"}
        self.assertEqual(self.get("Far").status_code, 200)
        time.sleep(1.5)
        self.assertTrue(self.far._cam.open, "a printing printer's camera must stay open for the spaghetti watch")

    def test_local_is_unchanged(self):
        self.assertEqual(self.get("Near").status_code, 200)
        time.sleep(1.5)
        self.assertTrue(self.near._cam.open, "a Local printer's camera closes as before (after ~30 s), not at once")
        self.assertFalse(self.near._cam.prefer_sub_stream)

    def test_the_fleet_and_printer_lists_say_the_link(self):
        self.assertEqual(server._camera_fields(self.far)["camera_link"], "remote")
        self.assertEqual(server._camera_fields(self.near)["camera_link"], "local")
        rows = {p["name"]: p for p in CLIENT.get("/api/printers", headers=self.h).json()["printers"]}
        self.assertEqual(rows["Far"]["camera_link"], "remote")

    def test_a_remote_screen_that_has_the_picture_gets_nothing_newer(self):
        r = self.get("Far")
        taken = r.headers["X-Picture-Time"]
        r2 = self.get("Far", "?since=" + taken)
        self.assertEqual(r2.status_code, 204)
        self.assertEqual(r2.content, b"")
        self.assertEqual(r2.headers["X-Picture-Time"], taken)
        self.assertEqual(self.get("Far", "?since=" + str(int(taken) - 1)).status_code, 200)     # older than the kept one: send it
        self.assertEqual(self.get("Far", "?since=junk").status_code, 200)

    def test_the_setting_exists_with_ten_minutes(self):
        self.assertEqual(server.SETTINGS.get("camera.remote_idle_min"), 10)
        self.assertEqual(server._remote_idle_seconds(), 600.0)


class Dashboard(unittest.TestCase):
    def test_the_form_has_the_local_remote_picker_and_saves_it(self):
        self.assertIn("function psLinkCard", HTML)
        self.assertIn("values.camera_link =", HTML)
        self.assertIn("all.push('camera_link')", HTML)

    def test_a_remote_screen_fetches_seldom_and_only_newer_pictures(self):
        self.assertIn("function screenAuto", HTML)
        self.assertIn("'&since=' + Math.floor(T.picAt / 1000)", HTML)
        self.assertIn("if(r.status === 204)", HTML)
        self.assertIn('data-act="screenToggle"', HTML)
        self.assertIn("SCREEN_REMOTE ? camEvery(it)", HTML)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_the_automatic_rule_by_address(self):
        import json
        import re
        import subprocess
        fn = re.search(r"function screenAuto\(\)\{.*?\n\}", HTML, re.S).group(0)
        cases = {"100.101.102.103": True, "100.64.0.1": True, "hub-box": True, "hub-box.tail0000.ts.net": True,
                 "100.128.0.1": False, "192.168.1.20": False, "hub.local": False, "localhost": False, "::1": False}
        js = fn + "\nconst out = {};\nfor (const h of " + json.dumps(list(cases)) + ") { globalThis.location = {hostname: h}; out[h] = screenAuto(); }\n" \
             "console.log(JSON.stringify(out));"
        got = json.loads(subprocess.run(["node", "-e", "var location; " + js.replace("globalThis.location", "location")],
                                        capture_output=True, text=True, timeout=20).stdout)
        self.assertEqual(got, cases)

    def test_pictures_carry_their_time_and_the_printer_screen_asks_fresh(self):
        self.assertIn("X-Picture-Time", HTML)
        self.assertIn("(T === PT ? '&fresh=1' : '')", HTML)
        self.assertIn("/snapshot?fresh=1", HTML)          # the watch-area editor


if __name__ == "__main__":
    unittest.main()
