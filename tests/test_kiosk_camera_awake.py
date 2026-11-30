"""Owner 2026-11-30: the 10-inch office wall screen (?kiosk=1) froze its fleet pictures ("Camera paused") ten minutes after the
last touch - only the 5-inch was exempt. Both wall screens now keep fleet stills running and go back to the fleet when left idle."""
import pathlib
import re
import unittest

HTML = (pathlib.Path(__file__).resolve().parent.parent / "app" / "dashboard.html").read_text()


def _func(name):
    m = re.search(r"function " + name + r"\(\)\{(.*?)\n\}", HTML, re.S)
    assert m, name
    return m.group(1)


class KioskCameraAwake(unittest.TestCase):
    def test_kiosk_flag_covers_both_wall_screens(self):
        self.assertIn("const KIOSK = L5 || kioskParse(location.search);", HTML)

    def test_idle_pause_skips_wall_screens_on_fleet(self):
        body = _func("camIdleCheck")
        self.assertIn("if(KIOSK && !CAM.full && $('home').classList.contains('on')) return false;", body)
        self.assertNotIn("if(L5 && !CAM.full", body)

    def test_wall_screens_return_to_fleet(self):
        body = _func("l5HomeCheck")
        self.assertIn("if(!KIOSK || !visible()) return false;", body)

    def test_ordinary_browsers_still_pause(self):
        body = _func("camIdleCheck")
        self.assertIn("if(Date.now() - CAM.last <= CAM_IDLE_MS) return false;", body)
        self.assertIn("CAM.paused = true;", body)


if __name__ == "__main__":
    unittest.main()
