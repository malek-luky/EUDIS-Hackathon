#!/usr/bin/env python3
"""
capture_v2.py  —  Pi Camera v3, reads ~/camera-api/settings.json at runtime.
Called by server.py as a subprocess. All controls applied AFTER cam.start().
"""
import argparse, json, os, signal, sys, time, threading
from datetime import datetime
from picamera2 import Picamera2
from picamera2.encoders import H264Encoder, Quality
from picamera2.outputs import FfmpegOutput
from libcamera import controls

PHOTO_DIR     = os.path.expanduser("~/media/photos")
VIDEO_DIR     = os.path.expanduser("~/media/videos")
SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")
os.makedirs(PHOTO_DIR, exist_ok=True)
os.makedirs(VIDEO_DIR, exist_ok=True)

AWB_MAP = {
    "Auto":        controls.AwbModeEnum.Auto,
    "Tungsten":    controls.AwbModeEnum.Tungsten,
    "Fluorescent": controls.AwbModeEnum.Fluorescent,
    "Indoor":      controls.AwbModeEnum.Indoor,
    "Daylight":    controls.AwbModeEnum.Daylight,
    "Cloudy":      controls.AwbModeEnum.Cloudy,
}

DEFAULTS = {
    "af_mode":       "Continuous",  # "Continuous" | "Manual"
    "lens_position": 0.0,           # dioptres: 0=infinity, 1=1m, 2=0.5m, 10=10cm
    "ae_enable":     True,
    "exposure_time": 33333,         # µs (1/30s)
    "analogue_gain": 1.0,
    "awb_enable":    True,
    "awb_mode":      "Auto",
    "brightness":    0.0,
    "contrast":      1.0,
    "saturation":    1.0,
    "sharpness":     1.0,
}

def load():
    try:
        with open(SETTINGS_FILE) as f:
            return {**DEFAULTS, **json.load(f)}
    except Exception:
        return DEFAULTS.copy()

def apply(cam, s):
    """
    Apply ALL controls in ONE set_controls() call, AFTER cam.start().
    The IMX708 VCM silently ignores controls sent before start().
    AfMode and LensPosition must not be mixed — set one or the other.
    """
    c = {
        "AeEnable":   bool(s["ae_enable"]),
        "AwbEnable":  bool(s["awb_enable"]),
        "Brightness": float(s["brightness"]),
        "Contrast":   float(s["contrast"]),
        "Saturation": float(s["saturation"]),
        "Sharpness":  float(s["sharpness"]),
    }
    if s["af_mode"] == "Continuous":
        c["AfMode"] = controls.AfModeEnum.Continuous
        # Do NOT set LensPosition in Continuous mode
    else:
        c["AfMode"]       = controls.AfModeEnum.Manual
        c["LensPosition"] = float(s["lens_position"])

    if not bool(s["ae_enable"]):
        c["ExposureTime"] = int(s["exposure_time"])
        c["AnalogueGain"] = float(s["analogue_gain"])

    if bool(s["awb_enable"]):
        c["AwbMode"] = AWB_MAP.get(s.get("awb_mode", "Auto"), controls.AwbModeEnum.Auto)

    cam.set_controls(c)
    print(f"Controls applied: AF={s['af_mode']}"
          + (f" pos={s['lens_position']}" if s["af_mode"] == "Manual" else "")
          + f" | AE={'auto' if s['ae_enable'] else 'manual'}"
          + f" | AWB={s['awb_mode'] if s['awb_enable'] else 'off'}",
          flush=True)

def ts():
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

# ── State ─────────────────────────────────────────────────────────────────────
_cam      = None
_stop_evt = threading.Event()   # set by SIGTERM to unblock record_video

def _shutdown(*_):
    global _cam
    print("Shutting down cleanly...", flush=True)
    _stop_evt.set()              # unblock any wait() immediately
    if _cam:
        try:    _cam.stop_recording()
        except: pass
        try:    _cam.stop()
        except: pass
        try:    _cam.close()
        except: pass
        _cam = None
    sys.exit(0)

signal.signal(signal.SIGTERM, _shutdown)
signal.signal(signal.SIGINT,  _shutdown)

# ── Photo ─────────────────────────────────────────────────────────────────────
def take_photo():
    global _cam
    s = load()
    _cam = Picamera2()
    _cam.configure(_cam.create_still_configuration(
        main={"size": (4608, 2592)},
        raw={"size": (4608, 2592), "format": "SBGGR10_CSI2P"},
        display=None
    ))
    _cam.start()
    time.sleep(1.0)   # pipeline must be running before controls are accepted
    apply(_cam, s)
    time.sleep(2.0)   # let lens settle + AWB converge

    path = os.path.join(PHOTO_DIR, f"photo_{ts()}.jpg")
    _cam.capture_file(path)
    _cam.stop(); _cam.close(); _cam = None
    print(f"Photo saved → {path}", flush=True)

# ── Video ─────────────────────────────────────────────────────────────────────
def record_video(duration: int):
    global _cam
    _stop_evt.clear()
    s = load()
    _cam = Picamera2()

    # 30fps — IMX708 native mode for 1080p. Higher quality than forced 60fps.
    _cam.configure(_cam.create_video_configuration(
        main={"size": (1920, 1080)},
        controls={"FrameDurationLimits": (33333, 33333)}
    ))
    path = os.path.join(VIDEO_DIR, f"video_{ts()}.ts")
    enc  = H264Encoder(bitrate=20_000_000, repeat=True, iperiod=15)
    _cam.start_recording(enc, FfmpegOutput(path), quality=Quality.HIGH)

    time.sleep(1.0)   # wait for pipeline before applying controls
    apply(_cam, s)
    time.sleep(1.5)   # let lens physically settle

    indefinite = (duration >= 86400)
    print(f"Recording → {path}  "
          f"[1920×1080 @ 30fps, 20Mbps, {'indefinite' if indefinite else str(duration)+'s'}]",
          flush=True)

    if indefinite:
        # Block cleanly until SIGTERM arrives — no loop, no pipe spam
        _stop_evt.wait()
        print("Stop signal received.", flush=True)
    else:
        # Timed: check every 0.5s, print only at start and every 10s to keep pipe quiet
        deadline   = time.monotonic() + duration
        last_print = time.monotonic()
        while not _stop_evt.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if time.monotonic() - last_print >= 10:
                print(f"  {int(remaining)}s remaining", flush=True)
                last_print = time.monotonic()
            time.sleep(0.5)

    _cam.stop_recording(); _cam.close(); _cam = None
    print(f"Video saved → {path}", flush=True)

# ── CLI ───────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    p = argparse.ArgumentParser()
    s = p.add_subparsers(dest="mode", required=True)
    s.add_parser("photo")
    v = s.add_parser("video")
    v.add_argument("-d", "--duration", type=int, default=10)
    a = p.parse_args()
    if a.mode == "photo":  take_photo()
    else:                  record_video(a.duration)
