"""Klipper / Moonraker driver for Fabrica (Voron, Ender-with-Klipper, Creality K1, Sovol, ...).

Moonraker is the HTTP/JSON API server that sits in front of Klipper. This driver
mirrors the public surface of `OctoPrintPrinter` in bambu.py so server.py /
backup.py can treat it the same way (see docs/drivers.md for the wiring recipe).

Endpoints used (Moonraker web API; see "uncertain" notes in docs/drivers.md):
    GET    /server/info                          Moonraker + Klipper connection state, versions
    GET    /printer/info                         Klipper version / state message
    GET    /printer/objects/query?print_stats&virtual_sdcard&display_status
                                  &extruder&heater_bed&webhooks    live status (one request)
    GET    /printer/objects/list                 which Klipper objects are loaded (is [exclude_object] in printer.cfg?)
    GET    /server/files/list?root=gcodes        every G-code file (recursive, flat)
    GET    /server/files/metadata?filename=      slicer metadata (estimated_time, filament_total, ...)
    GET    /server/files/gcodes/<path>           download a file (Range supported)
    DELETE /server/files/gcodes/<path>           delete a file
    POST   /printer/print/start?filename=        start printing an existing file
    POST   /printer/print/pause|resume|cancel    job control
    POST   /printer/firmware_restart             bring Klipper back after a shutdown/error (connect_serial, guarded)
    GET    /server/webcams/list                  configured webcams (snapshot_url / stream_url)

Authentication: normally none on a trusted LAN (Moonraker `trusted_clients`).
If your Moonraker needs one, give an API key; it is sent as `X-Api-Key`.

Webcams: Mainsail/Fluidd configure them in Moonraker, usually with RELATIVE urls
such as `/webcam/?action=snapshot` served by nginx on port 80 — NOT on Moonraker's
own port 7125. Relative URLs are therefore resolved against the printer's host
(dropping port 7125; keeping any other port, so a reverse proxy works).
"""

import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import http.client

from bambu import (PrinterError, PrinterBusy, PrinterUnreachable, ConnectNeedsConfirm, make_opener, REDIRECT_MSG, strip_userinfo, scrub_text, _require_idle_for_delete, _require_can_receive,
                   read_capped, multipart_form, FILE_MAX_BYTES)   # read_capped, multipart_form, FILE_MAX_BYTES: rename
import controls as _controls
from controls import ControlUnsupported
from camera import PollingCameraStream

_CAM_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # credential-free camera fetches may follow redirects
_OPENER = make_opener()     # LAN printer: no env proxy, and a redirect is an error, never followed
_UA = "fabrica-moonraker"
_GCODE_EXT = (".gcode", ".gco", ".g", ".bgcode")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "0.0.0.0")
MOONRAKER_PORT = 7125

_LIGHT_NAME = re.compile(r"light|led|lamp", re.I)      # also covers "caselight"
_LIGHT_KINDS = ("output_pin", "led", "neopixel", "dotstar")
_FILAMENT_MACROS = {"unload": ("unload_filament", "m702"), "load": ("load_filament", "m701")}   # the printer's own, in order of preference
DEFAULT_UNLOAD_MM, DEFAULT_LOAD_MM = 100.0, 90.0
JOG_FEED = {"X": 6000, "Y": 6000, "Z": 600}      # mm/min: a quick sideways tap, a slow Z tap
EXTRUDE_FEED = 300                               # mm/min (5 mm/s): gentle enough for a cold-ish hotend's first push
_OBJECTS = "print_stats&virtual_sdcard&display_status&extruder&heater_bed&toolhead&webhooks"
_NOZZLE_OBJ = re.compile(r"^extruder(\d*)$")
_SENSOR_KINDS = ("heater_generic", "temperature_sensor", "temperature_fan", "temperature_probe", "temperature_host")
MAX_TEMP_OBJECTS = 32               # a runaway config must not make the status URL huge


def _perr(msg: str, status=None, cls=PrinterError) -> PrinterError:
    e = cls(msg)
    e.status = status          # HTTP status when there was one (None for transport errors)
    return e


def _http_msg(e: urllib.error.HTTPError) -> str:
    """Reason for an HTTPError incl. Moonraker's {"error": {"message": ...}} body."""
    detail = ""
    try:
        body = e.read(2048).decode("utf-8", "replace").strip()
        try:
            j = json.loads(body)
            err = j.get("error") if isinstance(j, dict) else None
            detail = err.get("message", "") if isinstance(err, dict) else (err or "")
        except ValueError:
            detail = body[:120] if body and "<" not in body else ""
    except Exception:
        pass
    if 300 <= e.code < 400:
        return f"{e.code} {REDIRECT_MSG}"
    return f"{e.code} {e.reason}" + (f": {detail}" if detail else "")


def _normalize_creds(creds) -> str:
    if not creds:
        return ""
    if isinstance(creds, str):
        return creds
    return creds.get("api_key") or ""


def _strip_ext(name: str) -> str:
    return re.sub(r"\.(b?gcode|gco|g)$", "", name or "", flags=re.I)


class MoonrakerPrinter:
    kind = "moonraker"
    # --- driver traits the server/backup can branch on instead of `kind == "octoprint"`
    uses_files_api = True          # file listing is files(), not sd_list()
    backup_mid_print_ok = True     # files live on the Klipper host's disk, not on the mcu
    WEBCAM_OK_TTL = 600
    WEBCAM_NONE_TTL = 60
    SNAPSHOT_TTL = 3
    META_LOOKUPS_PER_LISTING = 100
    EXCLUDE_RETRY_S = 60               # ==== plate contents ==== a failed look is repeated after this long
    EXCLUDE_RECHECK_S = 1800           # a "not set up" answer is looked at again this often (printer.cfg may have been fixed)
    EXCLUDE_NOTE = "Exclude objects not set up in printer.cfg"

    CONFIG_FIELDS = [
        {"name": "name", "label": "Printer name", "type": "text", "required": True,
         "help": "Short name agents and the dashboard use for this printer, e.g. Voron. Letters, digits, "
                 "dash, underscore or dot - no spaces. It cannot be changed later."},
        {"name": "url", "label": "Moonraker address", "type": "url", "required": True,
         "placeholder": "192.168.1.60", "guide_step": "address",
         "help": "The address of the Klipper host (Raspberry Pi etc.) - the one you type in a browser to open "
                 "Mainsail or Fluidd, e.g. 192.168.1.60 (http:// is added for you). Moonraker's port 7125 "
                 "is used automatically."},
        {"name": "api_key", "label": "API key", "type": "password", "required": False,
         "secret": True, "guide_step": "trusted",
         "help": "Only if Moonraker asks for one. Most home setups do not: Moonraker trusts the local "
                 "network if it is listed under [authorization] trusted_clients in moonraker.conf. "
                 "Leave empty unless the test says a key is needed."},
        {"name": "camera_base_url", "label": "Klipper web page address", "type": "url",
         "required": False, "advanced": True, "placeholder": "http://192.168.1.60", "guide_step": "camera",
         "help": "Only needed when Mainsail / Fluidd isn't on port 80 of the printer's address. "
                 "Not for cameras \u2014 use \U0001F4F7 Camera above."},
        {"name": "model", "label": "Model", "type": "text", "required": False, "advanced": True,
         "placeholder": "Voron 2.4", "help": "Display only."},
        {"name": "unload_mm", "label": "Unload length (mm)", "type": "text", "required": False, "advanced": True,
         "placeholder": "100", "help": "Controls > Unload, when Klipper has no UNLOAD_FILAMENT macro of its own: how far the "
                                       "filament is pulled back out of the hotend (default 100 mm; a long Bowden tube needs more)."},
        {"name": "load_mm", "label": "Load length (mm)", "type": "text", "required": False, "advanced": True,
         "placeholder": "90", "help": "Controls > Load, when Klipper has no LOAD_FILAMENT macro of its own: how far the filament "
                                      "is pushed in (default 90 mm; a long Bowden tube needs more)."},
    ]
    CONFIG_REQUIRE_ONE_OF = []

    FILAMENT_NOZZLE_TEMP = True        # load / unload: the Hub says how hot (controls.py), Klipper has no AMS to decide

    def __init__(self, name, url, creds=None, model="", camera_base_url="", unload_mm=None, load_mm=None):
        self.name, self.model = name, model
        self.unload_mm = self._len_mm(unload_mm, DEFAULT_UNLOAD_MM)
        self.load_mm = self._len_mm(load_mm, DEFAULT_LOAD_MM)
        self._extrude_cfg = None           # (timestamp, min_extrude_temp or None)
        self.url = strip_userinfo(url).rstrip("/")       # a password typed into the address is dropped (N-7)
        self.api_key = _normalize_creds(creds)
        self.camera_base_url = (camera_base_url or "").rstrip("/")
        self._last = None
        self._last_ts = 0.0
        self._last_err = None
        self._ok = False
        self._snap_lock = threading.Lock()
        self._meta = {}                    # (name, size, modified) -> metadata dict
        self._cam_lock = threading.Lock()
        self._cam_guard = threading.Lock()
        self._cam_probed = 0.0
        self._cam_ok = False
        self._cam_info = None              # {"snapshot": abs url, "stream": ..., flip/rotate flags}
        self._cam_refreshing = False
        self._camera = None
        self._caps_cache = None            # (timestamp, {lights, macros, extruder, bed})
        self._temp_objs = None             # temperature objects Klipper has: {"nozzles": [ids], "sensors": [ids]}; None = not read yet
        self._excl = None                  # ==== plate contents ==== is [exclude_object] loaded? True / False / None = not looked yet
        self._excl_ts = 0.0                # when it was last looked at (or tried)

    # ---- construction helpers ----------------------------------------------

    @staticmethod
    def _len_mm(v, default):
        """A filament length in mm from a config value: a number in (0, 1500], else the default."""
        try:
            f = float(v)
        except (TypeError, ValueError):
            return default
        return f if f == f and 0 < f <= 1500 else default

    @classmethod
    def from_config(cls, cfg: dict, env=None):
        """Build from one `printers:` entry of config.yml. The API key (if any) comes from
        the env var named by `api_key_env`; an inline `api_key` is accepted too."""
        env = os.environ if env is None else env
        if not cfg.get("url"):
            raise PrinterError(f"Moonraker printer '{cfg.get('name', '?')}' needs a 'url'.")
        key = env.get(cfg["api_key_env"], "") if cfg.get("api_key_env") else cfg.get("api_key", "")
        return cls(cfg["name"], cfg["url"], key, cfg.get("model", ""),
                   camera_base_url=cfg.get("camera_base_url", ""),
                   unload_mm=cfg.get("unload_mm"), load_mm=cfg.get("load_mm"))

    # ---- HTTP plumbing ------------------------------------------------------

    def _open(self, method, path, headers=None, timeout=8):
        h = {"User-Agent": _UA, **(headers or {})}
        if self.api_key:
            h["X-Api-Key"] = self.api_key
        try:
            req = urllib.request.Request(self.url + path, method=method, headers=h,
                                         data=b"" if method in ("POST", "PUT") else None)
        except ValueError as e:
            raise urllib.error.URLError(f"invalid address {self.url!r}") from e
        return _OPENER.open(req, timeout=timeout)

    def _call(self, method, path, headers=None, timeout=8, what="request"):
        """Perform a request, return the unwrapped Moonraker `result` (or None). Raises PrinterError."""
        try:
            with self._open(method, path, headers=headers, timeout=timeout) as r:
                raw = r.read(16 * 1024 * 1024)
                status = r.status
        except urllib.error.HTTPError as e:
            try:
                if e.code in (401, 403):
                    raise _perr("Moonraker requires authentication (HTTP %d) — set a valid API key, "
                                "or add this machine to Moonraker's trusted_clients." % e.code,
                                e.code) from e
                raise _perr(f"Moonraker refused to {what} ({_http_msg(e)}).", e.code) from e
            finally:
                e.close()
        except (urllib.error.URLError, socket.timeout, OSError, http.client.HTTPException) as e:
            raise _perr(f"Could not reach Moonraker at {self.url}: {scrub_text(e)}", cls=PrinterUnreachable) from e
        if not 200 <= status < 300:
            raise _perr(f"Moonraker did not accept the request to {what} (HTTP {status}).", status)
        if not raw.strip():
            return None
        try:
            j = json.loads(raw)
        except ValueError:
            raise _perr(f"{self.url} did not answer like Moonraker (not JSON).") from None
        return j.get("result", j) if isinstance(j, dict) else j

    def _file_path(self, filename: str) -> str:
        return "/server/files/gcodes/" + urllib.parse.quote(filename.lstrip("/"), safe="/")

    # ---- lifecycle ----------------------------------------------------------

    def connect(self):
        """Moonraker is polled, not streamed; warm the webcam probe in the background."""
        threading.Thread(target=self._refresh_webcam, daemon=True).start()

    def disconnect(self):
        """Stop the shared snapshot poller (the only long-lived thing this driver owns;
        nothing else is held open). Idempotent, safe before connect(), never raises."""
        with self._cam_guard:
            cam, self._camera = self._camera, None
        if cam is not None:
            try:
                cam.stop()
            except Exception:
                pass

    def refresh(self, wait=0):
        self._last_ts = 0.0

    # Klipper states (Moonraker /server/info `klippy_state`) in which a restart is the right fix
    _RESTARTABLE = ("shutdown", "error", "disconnected")
    RESTART_QUESTION = ("This restarts Klipper (FIRMWARE_RESTART). Only do this if the printer shows an error.")

    def connect_serial(self, confirm_restart=False):
        """Parity with OctoPrintPrinter.connect_serial, but SAFE: "connect" is never a blind restart.

        Looks first (GET /server/info for Moonraker's own klippy_state, then print_stats), then:
          * Moonraker unreachable          -> PrinterUnreachable, NOTHING sent (a network blip is not a Klipper fault)
          * print_stats printing / paused  -> PrinterBusy, ALWAYS refused, whatever else is true
          * klippy_state ready             -> nothing sent: "already connected"
          * klippy_state startup           -> nothing sent: Klipper is still coming up
          * klippy_state shutdown / error / disconnected -> a restart is allowed, but only with
            confirm_restart=True (the UI's explicit second tap); without it ConnectNeedsConfirm, nothing sent.

        Which restart: POST /printer/firmware_restart (= FIRMWARE_RESTART), not /printer/restart (= RESTART).
        Per the Klipper docs RESTART only reloads the host software and "will not clear error state from the
        micro-controller"; FIRMWARE_RESTART also resets the MCU, which is what leaves 'shutdown' (and an
        'error' from a lost MCU). It is a superset of RESTART for a config error, so one call fits every
        restartable state. (With klippy_state 'disconnected' Moonraker itself cannot reach the Klipper
        service and answers 503: that is reported in words; restart the Klipper service from Mainsail/Fluidd.)"""
        try:
            info = self._call("GET", "/server/info", timeout=5, what="read the Klipper state")
        except PrinterUnreachable as e:
            raise PrinterUnreachable(f"Can't reach {self.name} over the network ({scrub_text(e)}). "
                                     "Nothing was sent.") from e
        except PrinterError as e:
            raise _perr(f"{e} Nothing was sent.", getattr(e, "status", None)) from e
        ks = str(info.get("klippy_state") or "").lower() if isinstance(info, dict) else ""
        if not ks:
            raise _perr(f"{self.url} did not answer like Moonraker (no klippy_state); nothing was sent.")
        # a running print is checked whatever klippy_state says; 500/503 here just means Klipper is down
        ps = None
        try:
            res = self._call("GET", "/printer/objects/query?print_stats", timeout=5, what="read the job state")
            ps = (((res or {}).get("status") or {}).get("print_stats") or {}) if isinstance(res, dict) else {}
        except PrinterUnreachable as e:
            raise PrinterUnreachable(f"Can't reach {self.name} over the network ({scrub_text(e)}). "
                                     "Nothing was sent.") from e
        except PrinterError as e:
            if getattr(e, "status", None) not in (500, 503) or ks == "ready":
                raise _perr(f"Could not read {self.name}'s job state ({e}); nothing was sent.",
                            getattr(e, "status", None)) from e
        job = str((ps or {}).get("state") or "").lower()
        if job in ("printing", "paused"):
            raise PrinterBusy(f"{self.name} is {job}: connect is never sent to a printer that is {job} "
                              "(it would abort the job). Nothing was sent.")
        if ks == "ready":
            self.refresh()
            return f"{self.name} is already connected (Klipper is ready); nothing was sent."
        if ks == "startup":
            self.refresh()
            return f"{self.name}: Klipper is still starting up; nothing was sent. Check again in a minute."
        if ks not in self._RESTARTABLE:
            raise _perr(f"{self.name}: unexpected Klipper state '{ks}'; nothing was sent.")
        if confirm_restart is not True:
            raise ConnectNeedsConfirm(f"{self.name}: Klipper is '{ks}'. {self.RESTART_QUESTION}")
        self._call("POST", "/printer/firmware_restart", what="restart the firmware", timeout=15)
        self.refresh()
        return f"firmware restart requested for {self.name} (Klipper was '{ks}')"

    # ---- probe (powers "Test connection") ----------------------------------

    @classmethod
    def probe(cls, url, creds=None, timeout=5) -> dict:
        """Check `url` is a reachable Moonraker. Never raises.
        -> {"ok","model","firmware","has_camera","error"} (+ "warning" when Klipper is not ready)."""
        out = {"ok": False, "model": None, "firmware": None, "has_camera": False,
               "error": None, "warning": None}
        try:
            p = cls("probe", url, creds)
            info = p._call("GET", "/server/info", timeout=timeout)
        except PrinterError as e:
            msg = str(e)
            if getattr(e, "status", None) in (401, 403):
                out["error"] = ("Moonraker wants an API key (or this machine is not in its "
                                "trusted_clients). Enter the key and test again.")
            elif "Could not reach" in msg:
                out["error"] = f"Could not connect to {url}: {msg.split(': ', 1)[-1]}"
            elif getattr(e, "status", None) == 404 or "not like Moonraker" in msg or "not JSON" in msg:
                out["error"] = f"{url} does not look like Moonraker ({msg})"
            else:
                out["error"] = msg
            return out
        except Exception as e:
            out["error"] = f"Invalid settings: {e}"
            return out
        if not isinstance(info, dict) or "klippy_state" not in info:
            out["error"] = f"{url} answered, but not like Moonraker (unexpected /server/info reply)."
            return out
        out["ok"] = True
        out["firmware"] = f"Moonraker {info['moonraker_version']}" if info.get("moonraker_version") else None
        if info.get("klippy_state") != "ready":
            out["warning"] = (f"Moonraker is reachable but Klipper is '{info.get('klippy_state')}'"
                              " — the printer will show as not connected until it is restarted.")
        else:
            try:
                pi = p._call("GET", "/printer/info", timeout=timeout) or {}
                if pi.get("software_version"):
                    out["firmware"] = f"Klipper {pi['software_version']} / " + (out["firmware"] or "Moonraker")
            except PrinterError:
                pass
        # Klipper has no notion of "model"; the user supplies it (CONFIG_FIELDS "model").
        try:
            out["has_camera"] = p._discover_camera(timeout=timeout) is not None
        except Exception:
            pass
        return out

    # ---- status -------------------------------------------------------------

    # print_stats.state -> hub state
    STATE_MAP = {
        "standby": "IDLE",
        "printing": "RUNNING",
        "paused": "PAUSE",
        "complete": "FINISH",
        "cancelled": "FAILED",     # user cancel — Bambu calls this FAILED too
        "error": "FAILED",
    }

    @staticmethod
    def _r1(v):
        return round(v, 1) if isinstance(v, (int, float)) else None

    # ==== plate contents ====
    def _check_exclude_object(self):
        """Is Klipper's [exclude_object] section loaded? One small read-only GET (`/printer/objects/list`) per connect: a printer
        without it cannot cancel one object, and the G-code's EXCLUDE_OBJECT_* lines do nothing. Called from _poll while Klipper is
        ready; the answer is kept, a failed look is repeated after EXCLUDE_RETRY_S, and "not set up" is looked at again every
        EXCLUDE_RECHECK_S (a Klipper restart, seen as 'not ready', forgets it at once). Never raises."""
        now = time.time()
        if self._excl is True:
            return
        if self._excl is False and now - self._excl_ts < self.EXCLUDE_RECHECK_S:
            return
        if self._excl is None and now - self._excl_ts < self.EXCLUDE_RETRY_S:
            return
        self._excl_ts = now
        try:
            res = self._call("GET", "/printer/objects/list", timeout=4, what="list the Klipper objects")
        except PrinterError:
            return                                  # keep what we knew (None = unknown, shown as nothing)
        objs = res.get("objects") if isinstance(res, dict) else None
        if isinstance(objs, list):
            self._excl = "exclude_object" in objs
            self._temp_objs = self.classify_temp_objects(objs)      # the same list also tells which temperature sensors exist
    # ==== end plate contents ====

    def _temp_objects(self) -> dict:
        """The temperature objects this Klipper has (extruder, extruder1.., heater_generic / temperature_sensor /
        temperature_fan / temperature_probe / temperature_host). They are read from the SAME /printer/objects/list answer
        that _check_exclude_object already fetches once per connect (no extra request, no extra polling load), so the
        first poll after a connect shows nozzle and bed only and the next one adds the sensors."""
        return self._temp_objs or {}

    @staticmethod
    def classify_temp_objects(objs) -> dict:
        """Object names (from /printer/objects/list) -> {"nozzles": ["extruder", "extruder1"..], "sensors": [...]}."""
        noz, sens = [], []
        for o in objs:
            o = str(o)
            m = _NOZZLE_OBJ.match(o)
            if m:
                noz.append((int(m.group(1) or 0), o))
            elif o.partition(" ")[0] in _SENSOR_KINDS and o.partition(" ")[2]:
                sens.append(o)
        return {"nozzles": [o for _, o in sorted(noz)], "sensors": sens[:MAX_TEMP_OBJECTS]}

    def _poll(self):
        found = self._temp_objects()
        extra = [o for o in found.get("nozzles", []) if o != "extruder"] + found.get("sensors", [])
        query = _OBJECTS + "".join("&" + urllib.parse.quote(o) for o in extra)
        try:
            res = self._call("GET", "/printer/objects/query?" + query, timeout=4, what="read status")
        except PrinterError as e:
            if getattr(e, "status", None) in (500, 503):
                return self._poll_klippy_down()
            self._ok, self._last, self._last_err = False, None, scrub_text(e)
            return
        status = (res or {}).get("status") if isinstance(res, dict) else None
        if not isinstance(status, dict):
            self._ok, self._last, self._last_err = False, None, "unexpected reply from /printer/objects/query"
            return
        self._ok, self._last_err = True, None
        ps, vs = status.get("print_stats") or {}, status.get("virtual_sdcard") or {}
        ds, ex = status.get("display_status") or {}, status.get("extruder") or {}
        bed, wh = status.get("heater_bed") or {}, status.get("webhooks") or {}
        th = status.get("toolhead") or {}
        pos = th.get("position")
        homed_axes = th.get("homed_axes") if isinstance(th.get("homed_axes"), str) else None
        z_mm = self._r1(pos[2]) if isinstance(pos, (list, tuple)) and len(pos) > 2 else None
        if z_mm is not None:
            z_mm = round(pos[2], 2)
        if wh.get("state") not in (None, "ready"):
            return self._set_klippy_down(wh.get("state"), wh.get("state_message"))
        self._check_exclude_object()                # ==== plate contents ==== (one small GET, then cached)
        raw = (ps.get("state") or "").lower()
        state = self.STATE_MAP.get(raw, "UNKNOWN")
        progress = vs.get("progress")
        if not progress and ds.get("progress"):
            progress = ds.get("progress")           # M73-driven slicers
        pct = round(progress * 100) if isinstance(progress, (int, float)) else None
        if state == "FINISH":
            pct = 100
        left = None
        dur = ps.get("print_duration")
        if state in ("RUNNING", "PAUSE") and isinstance(progress, (int, float)) and progress >= 0.01 \
                and isinstance(dur, (int, float)):
            left = round(dur * (1 - progress) / progress / 60)
        info = ps.get("info") or {}
        cur, tot = info.get("current_layer"), info.get("total_layer")
        layer = f"{cur if cur is not None else '?'}/{tot}" if tot else ""
        name = "" if state in ("IDLE", "UNKNOWN") else _strip_ext(ps.get("filename") or "")
        self._last = {
            "state": state, "raw": raw, "job": name, "percent": pct, "remaining_min": left,
            "layer": layer, "z_mm": z_mm,
            "homed_axes": homed_axes, "homed": (all(a in homed_axes.lower() for a in "xyz") if homed_axes is not None else None),
            "can_extrude": ex.get("can_extrude") if isinstance(ex.get("can_extrude"), bool) else None,
            "nozzle_c": self._r1(ex.get("temperature")), "nozzle_target_c": self._r1(ex.get("target")),
            "bed_c": self._r1(bed.get("temperature")), "bed_target_c": self._r1(bed.get("target")),
            "temps": self._read_temps(status, found),
            "print_error": 1 if raw == "error" else 0,
            "fault": raw == "error",        # a hard fault is not "idle": no heater / filament moves, no start
            "message": ps.get("message") if raw == "error" else None,
        }

    def _read_temps(self, status, found) -> dict:
        """Raw temperature readings out of one status reply (see temps.py): every nozzle, every discovered sensor."""
        noz = []
        for oid in found.get("nozzles") or ["extruder"]:
            o = status.get(oid)
            if isinstance(o, dict):
                noz.append({"c": self._r1(o.get("temperature")), "target": self._r1(o.get("target"))})
        sensors = []
        for oid in found.get("sensors", []):
            o = status.get(oid)
            if isinstance(o, dict) and isinstance(o.get("temperature"), (int, float)):
                kind, _, name = oid.partition(" ")
                sensors.append({"id": oid, "kind": kind, "name": name, "c": self._r1(o["temperature"]),
                                "target": self._r1(o.get("target")) if kind == "heater_generic" else None})
        return {"nozzles": noz, "sensors": sensors}

    def temp_readings(self) -> dict:
        """What the last poll saw, for the fleet temperature cards. No network."""
        s = self._last if self._ok else None
        return dict(s.get("temps") or {}) if isinstance(s, dict) else {}

    def _poll_klippy_down(self):
        """The objects query failed with 5xx: Moonraker is up but Klipper isn't ready."""
        try:
            info = self._call("GET", "/server/info", timeout=4) or {}
        except PrinterError as e:
            self._ok, self._last, self._last_err = False, None, scrub_text(e)
            return
        ks = info.get("klippy_state") or "disconnected"
        if ks == "ready":
            # Moonraker says Klipper is fine but the status query failed (an overloaded Pi, a timeout turned
            # 5xx): that is a hiccup in the answer, NOT a printer that is disconnected. Report "no reading" so
            # nothing offers a connect and the Hub's hold-the-last-state logic treats it as a blip.
            self._ok, self._last, self._last_err = False, None, "Moonraker could not answer the status query just now"
            return
        self._ok, self._last_err = True, None
        self._set_klippy_down(ks)

    def _set_klippy_down(self, klippy_state, message=None):
        self._excl, self._excl_ts = None, 0.0       # ==== plate contents ==== Klipper is restarting: look again when it is back
        self._last = {
            "state": "DISCONNECTED", "raw": f"klippy:{klippy_state}", "job": "", "percent": None,
            "remaining_min": None, "layer": "", "nozzle_c": None, "nozzle_target_c": None,
            "bed_c": None, "bed_target_c": None,
            "print_error": 1 if klippy_state in ("shutdown", "error") else 0,
            "message": message or f"Klipper is {klippy_state}",
        }

    @_controls.with_start_pending
    def snapshot(self) -> dict:
        if time.time() - self._last_ts > self.SNAPSHOT_TTL:
            if self._snap_lock.acquire(blocking=(self._last_ts == 0.0)):
                try:
                    if time.time() - self._last_ts > self.SNAPSHOT_TTL:
                        self._poll()
                        self._last_ts = time.time()
                finally:
                    self._snap_lock.release()
        base = {"printer": self.name, "sdcard": None, "kind": self.kind}
        if not self._ok or not self._last:
            return {**base, "connected": False, "state": "UNKNOWN", "job": "", "percent": None,
                    "remaining_min": None, "layer": "", "nozzle_c": None, "nozzle_target_c": None,
                    "bed_c": None, "bed_target_c": None, "print_error": 0, "age_seconds": None,
                    "raw_state": None, "error": self._last_err}
        s = self._last
        return {**base, "connected": True, "state": s["state"], "job": s["job"],
                "percent": s["percent"], "remaining_min": s["remaining_min"], "layer": s["layer"],
                "z_mm": s.get("z_mm"),
                "homed": s.get("homed"), "homed_axes": s.get("homed_axes"), "can_extrude": s.get("can_extrude"),
                "nozzle_c": s["nozzle_c"], "nozzle_target_c": s["nozzle_target_c"],
                "bed_c": s["bed_c"], "bed_target_c": s["bed_target_c"],
                "print_error": s["print_error"], "fault": bool(s.get("fault")),
                "age_seconds": round(time.time() - self._last_ts),
                "raw_state": s["raw"], "error": s.get("message"),
                # ==== plate contents ==== True / False / None (not looked at yet); the note is only there when it is False
                "exclude_object": self._excl,
                "exclude_object_note": self.EXCLUDE_NOTE if self._excl is False else None}

    def fresh_snapshot(self) -> dict:
        """snapshot() that skips the 3 s cache (safety decisions must not act on an old reading)."""
        self._last_ts = 0.0
        return self.snapshot()

    def ams_trays(self) -> list:
        return []

    # ---- files --------------------------------------------------------------

    def _file_meta(self, name, size, modified):
        key = (name, size, modified)
        if key in self._meta:
            return self._meta[key]
        res = self._call("GET", "/server/files/metadata?" + urllib.parse.urlencode({"filename": name}),
                         timeout=5, what="read file metadata")
        meta = res if isinstance(res, dict) else {}
        if len(self._meta) >= 2000:
            self._meta.clear()         # bounded: old (name, size, modified) keys never accumulate forever
        self._meta[key] = meta
        return meta

    @staticmethod
    def _entry_from_meta(nm, size, mod, meta):
        """One files()-shaped dict from a file's name and its Moonraker metadata (shared by files() and file_facts())."""
        meta = meta if isinstance(meta, dict) else {}
        secs = meta.get("estimated_time")
        secs = int(secs) if isinstance(secs, (int, float)) and secs > 0 else None
        fil = meta.get("filament_total")
        num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None
        ftype = meta.get("filament_type")      # "PETG" or, for several materials, "PETG;PLA"
        mats = [m.strip().upper() for m in re.split(r"[;,]", ftype) if m.strip()] if isinstance(ftype, str) else []
        return {
            "name": nm, "size": size, "modified": mod,
            "print_seconds": secs,
            "print_time": f"{secs // 3600}h{(secs % 3600) // 60:02d}m" if secs else None,
            "filament_mm": float(fil) if isinstance(fil, (int, float)) else None,
            "weight_g": num(meta.get("filament_weight_total")),
            "materials": mats, "filament_type": mats[0] if mats else None,
            "layer_mm": num(meta.get("layer_height")), "nozzle_mm": num(meta.get("nozzle_diameter")),
            "origin": "local",
        }

    def file_facts(self, job, timeout=5):
        """The slicer facts of the file that is printing NOW, asked from the printer (print start; read-only): the running
        file's name from print_stats (it must be the job named), then GET /server/files/metadata?filename= for that one
        file. Returns a files()-shaped dict or {} when the printer is not printing that file. Raises PrinterError on a
        network problem (the caller catches it). Never stored in the listing cache."""
        res = self._call("GET", "/printer/objects/query?print_stats", timeout=timeout, what="read the job state") or {}
        ps = ((res.get("status") if isinstance(res, dict) else None) or {}).get("print_stats") or {}
        fname = ps.get("filename") or ""
        if not fname or _strip_ext(fname).strip().lower() != _strip_ext(str(job or "")).strip().lower():
            return {}
        meta = self._call("GET", "/server/files/metadata?" + urllib.parse.urlencode({"filename": fname}),
                          timeout=timeout, what="read file metadata")
        return self._entry_from_meta(fname, None, None, meta) if isinstance(meta, dict) else {}

    def files(self, with_meta: bool = True) -> list:
        """All G-code files under the `gcodes` root (recursive), OctoPrint-shaped dicts:
        name (path relative to gcodes/), size, modified (epoch s), print_seconds, print_time,
        filament_mm, origin ("local" = downloadable by this driver). Slicer metadata is fetched
        per file (cached) — at most META_LOOKUPS_PER_LISTING new lookups per call, so a first
        listing of a huge library fills in over a few calls rather than stalling."""
        res = self._call("GET", "/server/files/list?root=gcodes", timeout=10, what="list files")
        rows = res if isinstance(res, list) else []
        out, budget = [], self.META_LOOKUPS_PER_LISTING
        for it in rows:
            nm = it.get("path") or it.get("filename") or ""
            if not nm.lower().endswith(_GCODE_EXT):
                continue
            size, mod = it.get("size", 0), it.get("modified")
            meta = {}
            if with_meta:
                key = (nm, size, mod)
                if key in self._meta or budget > 0:
                    if key not in self._meta:
                        budget -= 1
                    try:
                        meta = self._file_meta(nm, size, mod)
                    except PrinterError:
                        meta = {}
            out.append(self._entry_from_meta(nm, size, mod, meta))
        return out

    def open_file(self, filename: str, timeout: float = 30, headers=None):
        """Open a download of `filename` (path relative to gcodes/, as returned by files()).
        Returns the HTTP response — use as a context manager and read() in chunks. This is the
        method backup.py should stream from. Raises PrinterError."""
        try:
            return self._open("GET", self._file_path(filename), headers=headers, timeout=timeout)
        except urllib.error.HTTPError as e:
            try:
                if e.code in (401, 403):
                    raise _perr("Moonraker requires authentication (HTTP %d)." % e.code, e.code) from e
                raise _perr(f"Moonraker refused the file download ({_http_msg(e)}).", e.code) from e
            finally:
                e.close()
        except (urllib.error.URLError, socket.timeout, OSError, http.client.HTTPException) as e:
            raise _perr(f"Could not reach Moonraker at {self.url}: {scrub_text(e)}") from e

    def download_head(self, filename: str, nbytes: int = 1048576) -> bytes:
        """First `nbytes` of a file (thumbnails live in the G-code header). Uses Range; if the
        server ignores it, only nbytes+1 are ever read."""
        with self.open_file(filename, timeout=15, headers={"Range": f"bytes=0-{nbytes - 1}"}) as r:
            return r.read(nbytes + 1)[:nbytes]

    # ==== rename ====
    def download(self, filename: str, max_bytes: int = FILE_MAX_BYTES) -> bytes:
        """The whole file (capped at `max_bytes`; PrinterError beyond it)."""
        with self.open_file(filename, timeout=60) as r:
            try:
                return read_capped(r, max_bytes)
            except (socket.timeout, OSError, http.client.HTTPException) as e:
                raise _perr(f"Could not read the file from Moonraker at {self.url}: {scrub_text(e)}") from e

    def upload(self, filename: str, data, timeout: float = 300):
        """BETA - not yet verified on real hardware. Upload a file to the `gcodes` root:
        POST /server/files/upload (multipart: file, root=gcodes, path=<folder>). `print` is never sent, so the file
        is only stored. Allowed while the printer is printing or paused (it only needs to be connected with no print start
        pending); a 409 / 423 from the printer itself comes back as a plain PrinterBusy. The caller makes sure the name is free."""
        _require_can_receive(self, "uploaded")
        folder, _sep, base = filename.lstrip("/").rpartition("/")
        fields = {"root": "gcodes"}
        if folder:
            fields["path"] = folder
        ctype, body, length = multipart_form(fields, "file", base, data)
        h = {"User-Agent": _UA, "Content-Type": ctype, "Content-Length": str(length)}
        if self.api_key:
            h["X-Api-Key"] = self.api_key
        try:
            req = urllib.request.Request(self.url + "/server/files/upload", data=body, method="POST", headers=h)
        except ValueError as e:
            raise _perr(f"invalid address {self.url!r}") from e
        try:
            with _OPENER.open(req, timeout=timeout) as r:
                r.read(65536)
        except urllib.error.HTTPError as e:
            try:
                if e.code in (401, 403):
                    raise _perr("Moonraker requires authentication (HTTP %d)." % e.code, e.code) from e
                if e.code in (409, 423):
                    raise _perr("Moonraker refused the file because the printer is busy printing "
                                f"({e.code}). Nothing was uploaded.", e.code, PrinterBusy) from e
                raise _perr(f"Moonraker refused to upload the file ({_http_msg(e)}).", e.code) from e
            finally:
                e.close()
        except (urllib.error.URLError, socket.timeout, OSError, http.client.HTTPException) as e:
            raise _perr(f"Could not reach Moonraker at {self.url}: {scrub_text(e)}") from e
    # ==== end rename ====

    # ---- job control --------------------------------------------------------

    def start_print(self, filename, ams_mapping=None, origin="local"):
        q = urllib.parse.urlencode({"filename": filename.lstrip("/")})
        self._call("POST", "/printer/print/start?" + q, what="start the print", timeout=10)
        _controls.mark_start_sent(self)      # N-8: accepted; the auto-off waits until the print shows up
        self.refresh()

    def _job(self, verb):
        self._call("POST", f"/printer/print/{verb}", what=verb, timeout=10)
        self.refresh()

    def stop(self):
        self._job("cancel")
        _controls.clear_start_pending(self)
    def pause(self):  self._job("pause")
    def resume(self): self._job("resume")

    # ---- printer controls (see controls.py) -------------------------------

    CAPS_TTL = 300                 # the object list only changes when Klipper's config does

    def _discover(self):
        """What this Klipper has, from GET /printer/objects/list (cached CAPS_TTL s)."""
        c = self._caps_cache
        if c and time.time() - c[0] < self.CAPS_TTL:
            return c[1]
        res = self._call("GET", "/printer/objects/list", timeout=4, what="list Klipper objects") or {}
        objs = res.get("objects") if isinstance(res, dict) else None
        if not isinstance(objs, list):
            raise _perr("unexpected reply from /printer/objects/list")
        lights, macros = [], {}
        for o in objs:
            kind, _, name = str(o).partition(" ")
            if kind in _LIGHT_KINDS and name and _LIGHT_NAME.search(name):
                lights.append((kind, name))
            elif kind == "gcode_macro" and name:
                macros[name.lower()] = name
        info = {"lights": lights, "macros": macros,
                "extruder": "extruder" in objs, "bed": "heater_bed" in objs}
        self._caps_cache = (time.time(), info)
        return info

    def _light_state(self, lights):
        """'on' / 'off' from the lights' own status objects, None if unreadable."""
        q = "&".join(urllib.parse.quote(f"{k} {n}") for k, n in lights)
        try:
            st = (self._call("GET", "/printer/objects/query?" + q, timeout=4, what="read the lights") or {}
                  ).get("status") or {}
        except PrinterError:
            return None
        known, on = False, False
        for k, n in lights:
            o = st.get(f"{k} {n}")
            if not isinstance(o, dict):
                continue
            if k == "output_pin" and isinstance(o.get("value"), (int, float)):
                known, on = True, on or o["value"] > 0
            elif isinstance(o.get("color_data"), list):
                known = True
                on = on or any(isinstance(px, (list, tuple)) and any(v and v > 0 for v in px)
                               for px in o["color_data"])
        return ("on" if on else "off") if known else None

    def control_caps(self) -> dict:
        down = None
        if not self._last_ts:
            self.snapshot()                  # never polled yet: learn whether Klipper is reachable
        if not self._ok:
            down = f"{self.name} is not reachable ({self._last_err or 'no answer yet'})."
        else:
            try:
                info = self._discover()
            except PrinterError as e:
                down = f"Klipper's object list is not available ({e})."
        if down:
            caps = _controls.all_unsupported(down)
            caps["light"]["transient"] = True          # not an answer about the machine: the profile reason text must not replace it
            return caps
        lights = info["lights"]
        un, ld = self._macro_for(info, "unload"), self._macro_for(info, "load")
        has_ex = info["extruder"]
        no_ex = "Klipper reports no [extruder]."
        gen_u = f"no unload macro: pulls the filament back {self.unload_mm:g} mm with plain G-code (Edit printer > More options sets the length)"
        gen_l = f"no load macro: pushes the filament in {self.load_mm:g} mm with plain G-code (Edit printer > More options sets the length)"
        return {
            "light": ({"supported": True, "state": self._light_state(lights), "verified": False,
                       "note": "drives " + ", ".join(f"{k} {n}" for k, n in lights)} if lights else
                      {"supported": False, "state": None,
                       "reason": "No light found: Klipper has no output_pin / led / neopixel / dotstar "
                                 "whose name contains light, led or lamp."}),
            "heat": ({"supported": True, "note": "M104 / M140 via /printer/gcode/script"}
                     if has_ex else {"supported": False, "reason": no_ex}),
            "unload": ({"supported": True, "verified": False,
                        "note": f"runs your {un} macro after heating the nozzle (and homing if needed)" if un else gen_u}
                       if has_ex else {"supported": False, "reason": no_ex}),
            "load": ({"supported": True, "verified": False,
                      "note": f"runs your {ld} macro after heating the nozzle (and homing if needed)" if ld else gen_l}
                     if has_ex else {"supported": False, "reason": no_ex}),
            "home": {"supported": True, "verified": False, "note": "G28 via /printer/gcode/script"},
            "move": {"supported": True, "verified": False,
                     "note": "relative G1 jogs (G91) in a saved/restored G-code state; refused unless Klipper reports the axes homed"},
            "extrude": ({"supported": True, "verified": False,
                         "note": "M83 + G1 E in a saved/restored G-code state; refused below the nozzle's minimum extrude temperature"}
                        if has_ex else {"supported": False, "reason": no_ex}),
        }

    @staticmethod
    def _macro_for(info, which):
        """The printer's own load / unload macro name (LOAD_FILAMENT / M701 ...), or None."""
        for n in _FILAMENT_MACROS[which]:
            if n in info["macros"]:
                return info["macros"][n]
        return None

    def controls(self) -> dict:
        return _controls.describe(self)

    def extrude_min_c(self):
        """Klipper's own min_extrude_temp for [extruder] (printer.cfg), read once per CAPS_TTL; None when it cannot be read
        (controls.py then uses its 170 C default). A failed read is not repeated for a minute."""
        c = self._extrude_cfg
        now = time.time()
        if c and now - c[0] < (self.CAPS_TTL if c[1] is not None else 60):
            return c[1]
        val = None
        try:
            res = self._call("GET", "/printer/objects/query?configfile=settings", timeout=4, what="read the config") or {}
            st = (res.get("status") or {}).get("configfile") or {}
            v = ((st.get("settings") or {}).get("extruder") or {}).get("min_extrude_temp")
            val = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None
        except (PrinterError, ValueError, AttributeError):
            val = None
        self._extrude_cfg = (now, val)
        return val

    def _script(self, script, what, timeout=15):
        q = urllib.parse.urlencode({"script": script}, quote_via=urllib.parse.quote)
        self._call("POST", "/printer/gcode/script?" + q, what=what, timeout=timeout)
        self.refresh()

    def _long_script(self, script, what, timeout=120):
        """A script that heats / homes / moves slowly: the request can outlive a normal timeout. A timeout means it is
        still running on the printer: accepted."""
        try:
            self._script(script, what, timeout=timeout)
        except PrinterError as e:
            if getattr(e, "status", None) is None and "timed out" in str(e):
                return
            raise

    def _jog_script(self, body, what, timeout=30):
        """Run `body` (G-code lines) between a saved and a restored G-code state, so G91 / M83 never outlive the tap - even
        when Klipper refuses the move (out of range...), the state is put back before the error is passed on."""
        script = "SAVE_GCODE_STATE NAME=fabrica\n" + body + "\nRESTORE_GCODE_STATE NAME=fabrica"
        try:
            self._long_script(script, what, timeout=timeout)
        except PrinterError:
            try:
                self._script("RESTORE_GCODE_STATE NAME=fabrica\nG90", "restore the G-code state", timeout=8)
            except Exception:
                pass
            raise

    def set_light(self, on: bool):
        lights = self._discover()["lights"]
        if not lights:
            raise ControlUnsupported("No light found in Klipper's objects.")
        v = 1 if on else 0
        cmds = [f"SET_PIN PIN={n} VALUE={v}" if k == "output_pin"
                else f"SET_LED LED={n} RED={v} GREEN={v} BLUE={v} WHITE={v}" for k, n in lights]
        self._script("\n".join(cmds), "switch the light")

    def set_temps(self, nozzle=None, bed=None):
        info = self._discover()
        cmds, applied = [], {"nozzle": None, "bed": None}
        if nozzle is not None and info["extruder"]:
            cmds.append(f"M104 S{int(nozzle)}")
            applied["nozzle"] = int(nozzle)
        if bed is not None and info["bed"]:       # a printer without a heated bed just skips it
            cmds.append(f"M140 S{int(bed)}")
            applied["bed"] = int(bed)
        if cmds:
            self._script("\n".join(cmds), "set the temperatures")
        return applied

    def home_all(self):
        self._long_script("G28", "home the printer", timeout=180)

    def move_relative(self, axis, mm):
        axis = str(axis).upper()
        if axis not in JOG_FEED:
            raise ControlUnsupported(f"Unknown axis {axis!r}.")
        self._jog_script(f"G91\nG1 {axis}{float(mm):g} F{JOG_FEED[axis]}", f"move {axis}")

    def extrude(self, mm):
        self._jog_script(f"M83\nG1 E{float(mm):g} F{EXTRUDE_FEED}", "extrude" if mm > 0 else "retract")

    def _filament(self, which, nozzle, what):
        """Unload / load: [home if Klipper says it is not homed] -> [M109 to `nozzle`] -> the printer's own macro (given
        TEMP=, which most filament macros read) or, with no macro, a plain M83 / G1 E sequence. One script, so the order holds
        and a failing step stops the rest."""
        info = self._discover()
        macro = self._macro_for(info, which)
        lines = []
        if self.fresh_snapshot().get("homed") is False:
            lines.append("G28")                    # a macro that moves to an absolute Z ('Must home axis first') needs homed axes
        if nozzle:
            lines.append(f"M109 S{int(nozzle)}")
        if macro:
            lines.append(f"{macro} TEMP={int(nozzle)}" if nozzle else macro)
            self._long_script("\n".join(lines), what, timeout=120)
            return
        if which == "unload":
            move = f"G1 E10 F300\nG1 E-{self.unload_mm:g} F1500"        # push a little (forms a tip), then pull it all the way out
        else:
            move = f"G1 E{self.load_mm:g} F300"
        pre = "\n".join(lines)
        script = (pre + "\n" if pre else "") + "SAVE_GCODE_STATE NAME=fabrica\nM83\n" + move + "\nRESTORE_GCODE_STATE NAME=fabrica"
        try:
            self._long_script(script, what, timeout=120)
        except PrinterError:
            try:
                self._script("RESTORE_GCODE_STATE NAME=fabrica\nG90", "restore the G-code state", timeout=8)
            except Exception:
                pass
            raise

    def unload_filament(self, nozzle=None): self._filament("unload", nozzle, "unload the filament")
    def load_filament(self, tray=None, nozzle=None): self._filament("load", nozzle, "load the filament")

    def sd_delete(self, filename, origin="local"):
        _require_idle_for_delete(self)       # N-12: re-checked at the moment of the delete
        self._call("DELETE", self._file_path(filename), what="delete the file")
        self._meta = {k: v for k, v in self._meta.items() if k[0] != filename}

    # ---- camera -------------------------------------------------------------

    def _web_base(self) -> str:
        """Where relative webcam URLs live: the printer's host on its web port (not 7125)."""
        if self.camera_base_url:
            return self.camera_base_url
        u = urllib.parse.urlsplit(self.url)
        host = u.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if u.port in (None, MOONRAKER_PORT):
            return f"{u.scheme}://{host}"
        return f"{u.scheme}://{u.netloc}"

    def _abs_url(self, u: str) -> str:
        """Make a webcam URL from Moonraker's config usable from here."""
        if not u:
            return ""
        base = self._web_base()
        full = urllib.parse.urljoin(base + "/", u)
        parts = urllib.parse.urlsplit(full)
        mrk_host = (urllib.parse.urlsplit(self.url).hostname or "").lower()
        if (parts.hostname or "").lower() in _LOCAL_HOSTS and mrk_host not in _LOCAL_HOSTS:
            # "localhost" in the webcam config is the printer host itself, not us.
            h = urllib.parse.urlsplit(base).hostname or mrk_host
            h = f"[{h}]" if ":" in h else h
            netloc = h + (f":{parts.port}" if parts.port else "")
            full = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        return full

    @staticmethod
    def _orientation(flip_h, flip_v, rotation) -> dict:
        """Moonraker (flip + clockwise rotation 0/90/180/270) -> the dashboard's OctoPrint-style
        flags (flip_h, flip_v, rotate90 = 90 deg counter-clockwise)."""
        fh, fv, r90 = bool(flip_h), bool(flip_v), False
        try:
            rot = int(rotation or 0) % 360
        except (TypeError, ValueError):
            rot = 0
        if rot == 180:
            fh, fv = not fh, not fv
        elif rot == 90:             # 90 cw == 270 ccw == rotate90 + 180
            r90, fh, fv = True, not fh, not fv
        elif rot == 270:            # 270 cw == 90 ccw
            r90 = True
        return {"flip_h": fh, "flip_v": fv, "rotate90": r90}

    def _discover_camera(self, timeout=5):
        """-> {"snapshot": abs url, "stream": abs url, "flip_h","flip_v","rotate90"} or None.
        Raises PrinterError on transport errors."""
        cams = []
        try:
            res = self._call("GET", "/server/webcams/list", timeout=timeout)
            cams = [c for c in (res or {}).get("webcams", []) if isinstance(c, dict)]
        except PrinterError as e:
            if getattr(e, "status", None) != 404:
                raise
            # Older Moonraker: Mainsail/Fluidd kept webcams in the database.
            try:
                res = self._call("GET", "/server/database/item?namespace=webcams", timeout=timeout)
                val = (res or {}).get("value") or {}
                for c in (val.values() if isinstance(val, dict) else []):
                    if isinstance(c, dict):
                        cams.append({"enabled": c.get("enabled", True),
                                     "snapshot_url": c.get("urlSnapshot"), "stream_url": c.get("urlStream"),
                                     "flip_horizontal": c.get("flipX"), "flip_vertical": c.get("flipY"),
                                     "rotation": c.get("rotation", 0)})
            except PrinterError:
                return None
        for c in cams:
            if c.get("enabled") is False:
                continue
            snap = c.get("snapshot_url") or ""
            stream = c.get("stream_url") or ""
            if not snap and "action=stream" in stream:
                snap = stream.replace("action=stream", "action=snapshot")
            if not snap:
                continue
            o = self._orientation(c.get("flip_horizontal"), c.get("flip_vertical"), c.get("rotation"))
            return {"snapshot": self._abs_url(snap), "stream": self._abs_url(stream), **o}
        return None

    def _fetch_snapshot(self, timeout=8) -> bytes:
        url = (self._cam_info or {}).get("snapshot")
        if not url:
            raise ConnectionError("no webcam snapshot URL")
        # Webcam servers are separate from Moonraker and normally open on the LAN:
        # the API key is deliberately NOT sent to them.
        with _CAM_OPENER.open(urllib.request.Request(url, headers={"User-Agent": _UA}), timeout=timeout) as r:
            data = r.read(8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024 or data[:2] != b"\xff\xd8":
            raise ValueError("webcam snapshot is not a JPEG")
        return data

    def _probe_and_store(self):     # caller holds _cam_lock
        try:
            info = self._discover_camera()
            if info:
                self._cam_info = info
                self._fetch_snapshot(timeout=5)
                self._cam_ok = True
            else:
                self._cam_ok, self._cam_info = False, None
        except Exception:
            if not self._cam_ok:               # keep the last good answer on a transient error
                self._cam_info = None
        self._cam_probed = time.time()
        self._cam_refreshing = False

    def _refresh_webcam(self):
        with self._cam_lock:
            self._probe_and_store()

    @property
    def has_camera(self) -> bool:
        """True when Moonraker lists a usable webcam AND a test frame was fetched. Cached;
        re-checked in the background (same behaviour as OctoPrintPrinter)."""
        if not self._cam_probed:
            with self._cam_lock:
                if not self._cam_probed:
                    self._probe_and_store()
        else:
            ttl = self.WEBCAM_OK_TTL if self._cam_ok else self.WEBCAM_NONE_TTL
            if time.time() - self._cam_probed > ttl and not self._cam_refreshing:
                self._cam_refreshing = True
                threading.Thread(target=self._refresh_webcam, daemon=True).start()
        return self._cam_ok

    def camera_info(self):
        """Orientation flags for the dashboard (None when there is no camera)."""
        info = self._cam_info
        if not (self._cam_ok and info):
            return None
        return {"flip_h": info["flip_h"], "flip_v": info["flip_v"], "rotate90": info["rotate90"]}

    def camera(self) -> PollingCameraStream:
        """The printer's single shared snapshot poller (thread starts on demand)."""
        with self._cam_guard:
            if self._camera is None:
                self._camera = PollingCameraStream(
                    lambda: (self._cam_info or {}).get("snapshot"), label=self.name)
            return self._camera
