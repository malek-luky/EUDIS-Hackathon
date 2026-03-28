#!/usr/bin/env python3
"""
server.py  —  Pi Camera v3 web control server.
http://<pi-ip>:8080  or  http://picam.local:8080
"""
import io, json, os, glob, time, threading, subprocess
from collections import deque
from datetime import datetime
from flask import Flask, jsonify, request, send_file, Response

app = Flask(__name__)

BASE          = os.path.dirname(os.path.abspath(__file__))
PHOTO_DIR     = os.path.expanduser("~/media/photos")
VIDEO_DIR     = os.path.expanduser("~/media/videos")
SETTINGS_FILE = os.path.join(BASE, "settings.json")
SCRIPT        = os.path.join(BASE, "capture_v2.py")
os.makedirs(PHOTO_DIR, exist_ok=True)
os.makedirs(VIDEO_DIR, exist_ok=True)

# ── Settings ──────────────────────────────────────────────────────────────────
AWB_MODES = ["Auto","Tungsten","Fluorescent","Indoor","Daylight","Cloudy"]
AWB_MAP_LC = None  # lazily imported

DEFAULTS = {
    "af_mode":       "Continuous",
    "lens_position": 0.0,
    "ae_enable":     True,
    "exposure_time": 33333,
    "analogue_gain": 1.0,
    "awb_enable":    True,
    "awb_mode":      "Auto",
    "brightness":    0.0,
    "contrast":      1.0,
    "saturation":    1.0,
    "sharpness":     1.0,
}

def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            return {**DEFAULTS, **json.load(f)}
    except Exception:
        return DEFAULTS.copy()

def save_settings(s):
    with open(SETTINGS_FILE, "w") as f:
        json.dump(s, f, indent=2)

def _build_controls(s):
    """Build the libcamera controls dict from settings. Import lazily (only in stream thread)."""
    from libcamera import controls as lc
    awb_map = {
        "Auto": lc.AwbModeEnum.Auto, "Tungsten": lc.AwbModeEnum.Tungsten,
        "Fluorescent": lc.AwbModeEnum.Fluorescent, "Indoor": lc.AwbModeEnum.Indoor,
        "Daylight": lc.AwbModeEnum.Daylight, "Cloudy": lc.AwbModeEnum.Cloudy,
    }
    c = {
        "AeEnable":   bool(s["ae_enable"]),
        "AwbEnable":  bool(s["awb_enable"]),
        "Brightness": float(s["brightness"]),
        "Contrast":   float(s["contrast"]),
        "Saturation": float(s["saturation"]),
        "Sharpness":  float(s["sharpness"]),
    }
    if s["af_mode"] == "Continuous":
        c["AfMode"] = lc.AfModeEnum.Continuous
    else:
        c["AfMode"]       = lc.AfModeEnum.Manual
        c["LensPosition"] = float(s["lens_position"])
    if not bool(s["ae_enable"]):
        c["ExposureTime"] = int(s["exposure_time"])
        c["AnalogueGain"] = float(s["analogue_gain"])
    if bool(s["awb_enable"]):
        c["AwbMode"] = awb_map.get(s.get("awb_mode","Auto"), lc.AwbModeEnum.Auto)
    return c

# ── Logging ───────────────────────────────────────────────────────────────────
_log_lock   = threading.Lock()
_log_buffer = deque(maxlen=200)

def _log(msg):
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    with _log_lock:
        _log_buffer.append(line)
    print(line, flush=True)

def _pipe_to_log(proc, label):
    try:
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode(errors="replace").rstrip()
            if line: _log(f"{label}: {line}")
    except Exception:
        pass

# ── Camera state ──────────────────────────────────────────────────────────────
_lock         = threading.Lock()
current_proc  = None
current_mode  = None   # "photo"|"video"|"stream"|None
stream_active = False
latest_frame  = None
_frame_ready  = threading.Event()
_stream_cam   = None   # live camera ref for real-time control updates

# ── Stream worker ─────────────────────────────────────────────────────────────
def _stream_worker():
    global latest_frame, stream_active, current_mode, _stream_cam
    from picamera2 import Picamera2
    from PIL import Image

    _log("Stream: starting camera...")
    cam = Picamera2()
    cam.configure(cam.create_video_configuration(
        main={"size": (1280, 720), "format": "RGB888"},
        controls={"FrameDurationLimits": (33333, 33333)}
    ))
    cam.start()
    # *** Controls MUST come after start() — VCM ignores them before pipeline runs ***
    time.sleep(1.0)
    s = load_settings()
    cam.set_controls(_build_controls(s))
    _stream_cam = cam   # expose for live settings updates
    _log(f"Stream: live — AF={s['af_mode']} AE={'auto' if s['ae_enable'] else 'manual'} AWB={s['awb_mode']}")

    try:
        while stream_active:
            arr = cam.capture_array("main")
            buf = io.BytesIO()
            Image.fromarray(arr).save(buf, format="JPEG", quality=75)
            latest_frame = buf.getvalue()
            _frame_ready.set()
            _frame_ready.clear()
            time.sleep(0.05)   # 20fps — comfortable for Zero 2W
    finally:
        _stream_cam = None
        stream_active = False
        cam.stop()
        cam.close()
        with _lock:
            if current_mode == "stream":
                current_mode = None
        _log("Stream: stopped")

def _mjpeg_gen():
    while stream_active:
        _frame_ready.wait(timeout=1.0)
        f = latest_frame
        if f:
            yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + f + b"\r\n"

def _watch(proc, label):
    proc.wait()
    _log(f"{label}: finished (exit {proc.returncode})")
    global current_mode, current_proc
    with _lock:
        if current_proc is proc:
            current_mode = None
            current_proc = None

# ── API ───────────────────────────────────────────────────────────────────────

@app.route("/status")
def status():
    with _lock:
        alive = (current_proc and current_proc.poll() is None) or stream_active
        mode  = current_mode if alive else None
        pid   = current_proc.pid if (current_proc and mode and mode != "stream") else None
    return jsonify({"mode": mode, "pid": pid})

@app.route("/logs")
def logs():
    n = int(request.args.get("n", 80))
    with _log_lock:
        lines = list(_log_buffer)[-n:]
    return jsonify({"lines": lines})

@app.route("/settings", methods=["GET"])
def settings_get():
    return jsonify(load_settings())

@app.route("/settings", methods=["POST"])
def settings_post():
    data = request.get_json(silent=True) or {}
    s = load_settings()
    for k, v in data.items():
        if k in DEFAULTS:
            s[k] = v
    save_settings(s)
    cam = _stream_cam
    if cam is not None:
        try:
            cam.set_controls(_build_controls(s))
            _log(f"Settings applied live: AF={s['af_mode']}"
                 + (f" pos={s['lens_position']}" if s['af_mode']=='Manual' else "")
                 + f" AE={'auto' if s['ae_enable'] else 'manual'} AWB={s['awb_mode']}")
        except Exception as e:
            _log(f"Settings: live apply failed — {e}")
    else:
        _log("Settings saved — applies on next stream/recording start")
    return jsonify({"ok": True, "settings": s})

@app.route("/photo", methods=["POST"])
def photo():
    global current_proc, current_mode
    with _lock:
        if current_mode:
            return jsonify({"message": f"Camera busy ({current_mode}) — stop it first."}), 409
        p = subprocess.Popen(["python3", SCRIPT, "photo"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        current_proc, current_mode = p, "photo"
    _log("Photo: started")
    threading.Thread(target=_pipe_to_log, args=(p,"photo"), daemon=True).start()
    threading.Thread(target=_watch,       args=(p,"photo"), daemon=True).start()
    return jsonify({"message": "Photo capture started."})

@app.route("/video/start", methods=["POST"])
def video_start():
    global current_proc, current_mode
    data       = request.get_json(silent=True) or {}
    indefinite = bool(data.get("indefinite", False))
    duration   = 86400 if indefinite else int(data.get("duration", 10))
    with _lock:
        if current_mode:
            return jsonify({"message": f"Camera busy ({current_mode}) — stop it first."}), 409
        p = subprocess.Popen(["python3", SCRIPT, "video", "-d", str(duration)],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        current_proc, current_mode = p, "video"
    label = "indefinitely" if indefinite else f"{duration}s"
    _log(f"Video: recording {label}")
    threading.Thread(target=_pipe_to_log, args=(p,"video"), daemon=True).start()
    threading.Thread(target=_watch,       args=(p,"video"), daemon=True).start()
    return jsonify({"message": f"Recording started ({label})."})

@app.route("/video/stop", methods=["POST"])
def video_stop():
    global current_proc, current_mode
    with _lock:
        if current_mode != "video" or not current_proc:
            return jsonify({"message": "No active recording."}), 400
        p = current_proc
        current_mode, current_proc = None, None
    _log("Video: sending SIGTERM for clean stop...")
    p.terminate()
    p.wait(timeout=12)
    _log("Video: file finalised")
    return jsonify({"message": "Recording stopped."})

@app.route("/stream/start", methods=["POST"])
def stream_start():
    global stream_active, current_mode
    with _lock:
        if current_mode:
            return jsonify({"ok": False, "message": f"Camera busy ({current_mode}) — stop it first."}), 409
        stream_active = True
        current_mode  = "stream"
    threading.Thread(target=_stream_worker, daemon=True).start()
    return jsonify({"ok": True, "message": "Stream started."})

@app.route("/stream/stop", methods=["POST"])
def stream_stop():
    global stream_active, current_mode
    with _lock:
        stream_active = False
        if current_mode == "stream":
            current_mode = None
    return jsonify({"message": "Stream stopped."})

@app.route("/stream/feed")
def stream_feed():
    if not stream_active:
        return "Stream not active", 404
    return Response(_mjpeg_gen(), mimetype="multipart/x-mixed-replace; boundary=frame")

@app.route("/shutdown", methods=["POST"])
def shutdown():
    _log("Shutdown requested — running sudo shutdown now")
    subprocess.Popen(["sudo", "shutdown", "now"])
    return jsonify({"message": "Shutting down. You can remove power in ~10 seconds."})

@app.route("/files")
def list_files():
    photos = sorted(glob.glob(os.path.join(PHOTO_DIR,"*.jpg")), reverse=True)
    videos = sorted(glob.glob(os.path.join(VIDEO_DIR,"*.ts")),  reverse=True)
    def fmt(paths, kind):
        return [{"name": os.path.basename(p), "size_mb": round(os.path.getsize(p)/1e6,1), "kind": kind}
                for p in paths]
    return jsonify({"files": fmt(photos,"photo") + fmt(videos,"video")})

@app.route("/download/<kind>/<filename>")
def download(kind, filename):
    base = PHOTO_DIR if kind=="photo" else VIDEO_DIR if kind=="video" else None
    if not base: return "Invalid type", 400
    path = os.path.join(base, os.path.basename(filename))
    if not os.path.isfile(path): return "Not found", 404
    return send_file(path, as_attachment=True)

# ── UI ────────────────────────────────────────────────────────────────────────
PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>Pi Camera</title>
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg:#0c0c0c;--s1:#141414;--s2:#1c1c1c;--border:#262626;
  --t1:#efefef;--t2:#888;--t3:#444;
  --blue:#4f8ef7;--green:#3ecf6a;--red:#f25757;--yellow:#e8a020;
  --r:10px;--pad:18px;
}
body{background:var(--bg);color:var(--t1);font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;font-size:15px;line-height:1.4;min-height:100vh}
/* Header */
.hdr{display:flex;align-items:center;justify-content:space-between;padding:14px 20px;border-bottom:1px solid var(--border);position:sticky;top:0;background:var(--bg);z-index:50}
.hdr-title{font-size:11px;font-weight:700;letter-spacing:.14em;text-transform:uppercase}
.status{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--t2)}
.dot{width:7px;height:7px;border-radius:50%;background:var(--t3);flex-shrink:0;transition:background .3s,box-shadow .3s}
.dot.on{background:var(--green);box-shadow:0 0 8px var(--green)}
.dot.err{background:var(--red);box-shadow:0 0 8px var(--red)}
/* Layout */
main{max-width:560px;margin:0 auto;padding:16px 16px 80px}
.card{background:var(--s1);border:1px solid var(--border);border-radius:var(--r);padding:var(--pad);margin-bottom:12px}
.card-lbl{font-size:10px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:var(--t3);margin-bottom:14px}
/* Buttons */
.btn{display:flex;align-items:center;justify-content:center;gap:7px;width:100%;padding:14px;border:none;border-radius:8px;font-size:14px;font-weight:600;cursor:pointer;-webkit-tap-highlight-color:transparent;transition:filter .12s,transform .1s}
.btn:active{transform:scale(.97);filter:brightness(.75)}
.btn-white{background:#e8e8e8;color:#111}
.btn-green{background:var(--green);color:#111}
.btn-red{background:var(--red);color:#fff}
.btn-blue{background:var(--blue);color:#fff}
.btn-ghost{background:transparent;color:var(--t2);border:1px solid var(--border)}
.btn-row{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}
/* Form */
.field{margin-bottom:12px}
.field label{display:block;font-size:12px;color:var(--t2);margin-bottom:5px}
.field input[type=number]{width:100%;padding:10px 12px;background:var(--s2);border:1px solid var(--border);border-radius:8px;color:var(--t1);font-size:14px;outline:none}
.field input:disabled{opacity:.3}
.row{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}
.row-lbl{font-size:14px;color:var(--t2)}
/* Toggle switch */
.sw{position:relative;display:inline-block;width:44px;height:26px;flex-shrink:0}
.sw input{opacity:0;width:0;height:0;position:absolute}
.sl{position:absolute;inset:0;background:var(--border);border-radius:26px;cursor:pointer;transition:.2s}
.sl::before{content:'';position:absolute;width:20px;height:20px;left:3px;top:3px;background:#fff;border-radius:50%;transition:.2s}
input:checked+.sl{background:var(--green)}
input:checked+.sl::before{transform:translateX(18px)}
/* Segment buttons */
.seg{display:flex;flex-wrap:wrap;gap:5px;margin-top:6px}
.sb{flex:1;min-width:48px;padding:8px 6px;background:var(--s2);border:1px solid var(--border);border-radius:7px;font-size:12px;font-weight:600;color:var(--t2);text-align:center;cursor:pointer;transition:background .15s,color .15s,border-color .15s;-webkit-tap-highlight-color:transparent}
.sb.active{background:var(--blue);border-color:var(--blue);color:#fff}
/* Sliders */
.slider-row{margin-bottom:14px}
.slider-head{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:6px}
.slider-lbl{font-size:12px;color:var(--t2)}
.slider-val{font-size:12px;font-family:'SF Mono',Consolas,monospace;color:var(--t1)}
input[type=range]{-webkit-appearance:none;width:100%;height:4px;background:var(--border);border-radius:2px;outline:none;cursor:pointer;display:block}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:22px;height:22px;border-radius:50%;background:var(--t1);cursor:pointer;box-shadow:0 1px 4px rgba(0,0,0,.4)}
input[type=range]::-moz-range-thumb{width:22px;height:22px;border:none;border-radius:50%;background:var(--t1);cursor:pointer}
.divider{height:1px;background:var(--border);margin:16px 0}
.save-row{display:flex;gap:10px;margin-top:16px}
.save-row .btn{padding:12px}
/* Sub-section (shown/hidden) */
.sub{margin-top:12px}
.sub.hidden{display:none}
/* Stream */
.stream-box{display:none;margin-top:14px;background:#000;border-radius:8px;overflow:hidden;aspect-ratio:16/9}
.stream-box.on{display:block}
.stream-box img{width:100%;height:100%;object-fit:contain;display:block}
.stream-actions{display:none;justify-content:flex-end;margin-top:8px}
.stream-actions.on{display:flex}
.btn-sm{padding:8px 16px;font-size:13px;border:1px solid var(--border);background:var(--s2);color:var(--t1);border-radius:7px;cursor:pointer;-webkit-tap-highlight-color:transparent}
.btn-sm:active{filter:brightness(.7)}
/* Fullscreen overlay */
.fs{display:none;position:fixed;inset:0;background:#000;z-index:100;flex-direction:column}
.fs.on{display:flex}
.fs img{flex:1;width:100%;object-fit:contain;min-height:0}
.fs-close{position:absolute;top:12px;right:12px;z-index:110;background:rgba(0,0,0,.7);border:1px solid var(--border);color:var(--t1);border-radius:8px;padding:8px 16px;font-size:13px;font-weight:600;cursor:pointer}
/* Log */
.logbox{height:180px;overflow-y:auto;background:var(--s2);border-radius:8px;padding:10px 12px;font-family:'SF Mono',Consolas,monospace;font-size:11px;line-height:1.7;color:var(--t2)}
.logbox .ok{color:var(--green)}
.logbox .er{color:var(--red)}
.log-bar{display:flex;align-items:center;justify-content:space-between;margin-bottom:10px}
.log-bar span{font-size:10px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:var(--t3)}
.log-auto{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--t2);cursor:pointer}
/* Files */
.file-row{display:flex;align-items:center;gap:10px;padding:10px 0;border-bottom:1px solid var(--border)}
.file-row:last-child{border-bottom:none}
.badge{font-size:10px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;padding:3px 7px;border-radius:5px;flex-shrink:0}
.ph{background:#271900;color:var(--yellow)}
.vi{background:#09193a;color:var(--blue)}
.fi{flex:1;min-width:0}
.fn{font-size:12px;font-family:'SF Mono',Consolas,monospace;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.fs2{font-size:11px;color:var(--t3);margin-top:2px}
.dl{font-size:12px;font-weight:600;color:var(--blue);text-decoration:none;border:1px solid rgba(79,142,247,.3);border-radius:6px;padding:5px 10px;white-space:nowrap;flex-shrink:0}
.empty{font-size:13px;color:var(--t3);text-align:center;padding:24px 0}
/* Toast */
.toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%) translateY(80px);background:var(--s2);border:1px solid var(--border);border-radius:10px;padding:10px 20px;font-size:13px;transition:transform .25s;z-index:200;max-width:320px;text-align:center;pointer-events:none;white-space:nowrap}
.toast.show{transform:translateX(-50%) translateY(0)}
</style>
</head>
<body>

<!-- Fullscreen stream overlay -->
<div class="fs" id="fs">
  <button class="fs-close" onclick="closeFs()">Close</button>
  <img id="fs-img" src="" alt="">
</div>

<header class="hdr">
  <span class="hdr-title">Pi Camera</span>
  <div class="status"><span class="dot" id="dot"></span><span id="stxt">—</span></div>
</header>

<main>

<!-- ── Capture ──────────────────────────────────────────────────────────── -->
<div class="card">
  <div class="card-lbl">Capture</div>
  <button class="btn btn-white" onclick="takePhoto()" style="margin-bottom:10px">Take Photo</button>
  <div class="row"><span class="row-lbl">Record indefinitely</span>
    <label class="sw"><input type="checkbox" id="indef" onchange="toggleIndef()"><span class="sl"></span></label>
  </div>
  <div class="field" id="dur-wrap">
    <label>Duration (seconds)</label>
    <input type="number" id="dur" value="10" min="1">
  </div>
  <div class="btn-row">
    <button class="btn btn-green" onclick="startVideo()">Start Recording</button>
    <button class="btn btn-red"   onclick="stopVideo()">Stop</button>
  </div>
</div>

<!-- ── Live stream ──────────────────────────────────────────────────────── -->
<div class="card">
  <div class="card-lbl">Live Stream</div>
  <div class="row" style="margin-bottom:0">
    <span class="row-lbl">Stream</span>
    <label class="sw"><input type="checkbox" id="stream-sw" onchange="toggleStream()"><span class="sl"></span></label>
  </div>
  <div class="stream-box" id="stream-box">
    <img id="stream-img" src="" alt="stream">
  </div>
  <div class="stream-actions" id="stream-actions">
    <button class="btn-sm" onclick="openFs()">Fullscreen</button>
  </div>
</div>

<!-- ── Camera settings ──────────────────────────────────────────────────── -->
<div class="card">
  <div class="card-lbl">Camera Settings</div>

  <!-- Focus -->
  <div class="slider-head"><span class="slider-lbl">Focus Mode</span></div>
  <div class="seg" id="af-seg">
    <div class="sb" data-af="Continuous" onclick="selectAf('Continuous')">Continuous AF</div>
    <div class="sb" data-af="Manual"     onclick="selectAf('Manual')">Manual</div>
  </div>
  <div class="sub" id="lens-sub">
    <div style="height:12px"></div>
    <div class="slider-row">
      <div class="slider-head">
        <span class="slider-lbl">Lens Position</span>
        <span class="slider-val" id="v-lens">0.0 (∞)</span>
      </div>
      <input type="range" id="s-lens" min="0" max="10" step="0.1" value="0"
             oninput="syncVal('v-lens',this.value,fmtLens)">
    </div>
  </div>

  <div class="divider"></div>

  <!-- Exposure -->
  <div class="slider-head"><span class="slider-lbl">Exposure</span></div>
  <div class="seg" id="ae-seg">
    <div class="sb" data-ae="true"  onclick="selectAe(true)">Auto</div>
    <div class="sb" data-ae="false" onclick="selectAe(false)">Manual</div>
  </div>
  <div class="sub" id="exp-sub">
    <div style="height:12px"></div>
    <div class="slider-row">
      <div class="slider-head">
        <span class="slider-lbl">Shutter Speed</span>
        <span class="slider-val" id="v-exp">1/30s</span>
      </div>
      <input type="range" id="s-exp" min="1000" max="66666" step="500" value="33333"
             oninput="syncVal('v-exp',this.value,fmtExp)">
    </div>
    <div class="slider-row">
      <div class="slider-head">
        <span class="slider-lbl">Gain (ISO)</span>
        <span class="slider-val" id="v-gain">1.0×</span>
      </div>
      <input type="range" id="s-gain" min="1" max="16" step="0.5" value="1"
             oninput="syncVal('v-gain',this.value,fmtGain)">
    </div>
  </div>

  <div class="divider"></div>

  <!-- White balance -->
  <div class="row" style="margin-bottom:8px">
    <span class="slider-lbl">Auto White Balance</span>
    <label class="sw"><input type="checkbox" id="s-awb" checked onchange="toggleAwb()"><span class="sl"></span></label>
  </div>
  <div id="awb-modes-sub">
    <div class="seg" id="awb-seg"></div>
  </div>

  <div class="divider"></div>

  <!-- Image adjustments -->
  <div class="slider-row">
    <div class="slider-head"><span class="slider-lbl">Brightness</span><span class="slider-val" id="v-bright">0.00</span></div>
    <input type="range" id="s-bright" min="-1" max="1" step="0.05" value="0" oninput="syncVal('v-bright',this.value,fmtF)">
  </div>
  <div class="slider-row">
    <div class="slider-head"><span class="slider-lbl">Contrast</span><span class="slider-val" id="v-contrast">1.00</span></div>
    <input type="range" id="s-contrast" min="0" max="4" step="0.1" value="1" oninput="syncVal('v-contrast',this.value,fmtF)">
  </div>
  <div class="slider-row">
    <div class="slider-head"><span class="slider-lbl">Saturation</span><span class="slider-val" id="v-sat">1.00</span></div>
    <input type="range" id="s-sat" min="0" max="4" step="0.1" value="1" oninput="syncVal('v-sat',this.value,fmtF)">
  </div>
  <div class="slider-row">
    <div class="slider-head"><span class="slider-lbl">Sharpness</span><span class="slider-val" id="v-sharp">1.00</span></div>
    <input type="range" id="s-sharp" min="0" max="16" step="0.5" value="1" oninput="syncVal('v-sharp',this.value,fmtF)">
  </div>

  <div class="save-row">
    <button class="btn btn-blue" onclick="applySettings()">Apply &amp; Save</button>
    <button class="btn btn-ghost" onclick="resetSettings()">Reset</button>
  </div>
</div>

<!-- ── Log ──────────────────────────────────────────────────────────────── -->
<div class="card">
  <div class="log-bar">
    <span>System Log</span>
    <label class="log-auto"><input type="checkbox" id="log-auto" checked> Auto-scroll</label>
  </div>
  <div class="logbox" id="logbox"><span>Waiting…</span></div>
</div>

<!-- ── Files ────────────────────────────────────────────────────────────── -->
<div class="card">
  <div class="card-lbl">File Library</div>
  <button class="btn btn-ghost" onclick="loadFiles()" style="margin-bottom:14px">Refresh Files</button>
  <div id="filelist"><p class="empty">Press Refresh to load</p></div>
</div>

<!-- ── Shutdown ──────────────────────────────────────────────────────────── -->
<div class="card">
  <div class="card-lbl">System</div>
  <button class="btn btn-red" onclick="confirmShutdown()">Shutdown Pi</button>
</div>

</main>
<div class="toast" id="toast"></div>

<script>
// ── Formatters ─────────────────────────────────────────────────────────────
const fmtLens = v => {
  const d = parseFloat(v);
  return d === 0 ? '0.0 (∞)' : `${d.toFixed(1)} D · ${(1/d).toFixed(2)}m`;
};
const fmtExp  = v => { const f=Math.round(1e6/v); return f>1000?`${(f/1000).toFixed(1)}s`:`1/${f}s`; };
const fmtGain = v => `${parseFloat(v).toFixed(1)}×`;
const fmtF    = v => parseFloat(v).toFixed(2);
const AWB_MODES = ["Auto","Tungsten","Fluorescent","Indoor","Daylight","Cloudy"];

// ── Toast ──────────────────────────────────────────────────────────────────
let _tt;
function toast(m){
  const e=document.getElementById('toast');
  e.textContent=m; e.classList.add('show');
  clearTimeout(_tt); _tt=setTimeout(()=>e.classList.remove('show'),3000);
}

// ── API ────────────────────────────────────────────────────────────────────
async function api(path, body){
  try{
    const r = await fetch(path, body!==undefined
      ? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}
      : {method:'GET'});
    const d = await r.json();
    if(d.message) toast(d.message);
    return d;
  }catch(e){ toast('Connection error'); return null; }
}

// ── Status ─────────────────────────────────────────────────────────────────
const $dot=document.getElementById('dot'), $stxt=document.getElementById('stxt');
async function pollStatus(){
  const d = await api('/status');
  if(!d){ $dot.className='dot err'; $stxt.textContent='Offline'; return d; }
  if(d.mode){
    $dot.className='dot on';
    $stxt.textContent = d.mode==='stream' ? 'Streaming'
      : d.mode[0].toUpperCase()+d.mode.slice(1)+' active';
  } else {
    $dot.className='dot'; $stxt.textContent='Idle';
  }
  return d;
}
setInterval(pollStatus, 3000);

// ── Log ────────────────────────────────────────────────────────────────────
let _lastLogN = 0;
async function pollLog(){
  try{
    const d = await fetch('/logs?n=80').then(r=>r.json());
    if(!d.lines || d.lines.length===_lastLogN) return;
    _lastLogN = d.lines.length;
    const box = document.getElementById('logbox');
    box.innerHTML = d.lines.map(l=>{
      const cls = l.includes('saved')||l.includes('started')||l.includes('applied') ? 'ok'
                : l.toLowerCase().includes('fail')||l.toLowerCase().includes('error') ? 'er' : '';
      return `<div class="${cls}">${escHtml(l)}</div>`;
    }).join('');
    if(document.getElementById('log-auto').checked) box.scrollTop=box.scrollHeight;
  }catch(e){}
}
setInterval(pollLog, 2000);
function escHtml(s){ return s.replace(/&/g,'&amp;').replace(/</g,'&lt;'); }

// ── Capture ────────────────────────────────────────────────────────────────
async function takePhoto(){ await api('/photo',{}); setTimeout(loadFiles,6000); }
function toggleIndef(){
  document.getElementById('dur').disabled = document.getElementById('indef').checked;
}
async function startVideo(){
  const indef = document.getElementById('indef').checked;
  await api('/video/start',{indefinite:indef, duration:parseInt(document.getElementById('dur').value)||10});
}
async function stopVideo(){ await api('/video/stop',{}); setTimeout(loadFiles,2000); }

// ── Stream ─────────────────────────────────────────────────────────────────
function _attachStream(){
  const box = document.getElementById('stream-box');
  const img = document.getElementById('stream-img');
  const act = document.getElementById('stream-actions');
  box.classList.add('on'); act.classList.add('on');
  img.src = '/stream/feed?t='+Date.now();
}
function _detachStream(){
  document.getElementById('stream-box').classList.remove('on');
  document.getElementById('stream-actions').classList.remove('on');
  document.getElementById('stream-img').src='';
  closeFs();
}

async function toggleStream(){
  const on = document.getElementById('stream-sw').checked;
  if(on){
    const d = await api('/stream/start',{});
    if(d&&d.ok) _attachStream();
    else document.getElementById('stream-sw').checked=false;
  }else{
    await api('/stream/stop',{});
    _detachStream();
  }
}

function openFs(){
  const ov=document.getElementById('fs'), img=document.getElementById('fs-img');
  img.src='/stream/feed?t='+Date.now();
  ov.classList.add('on');
  document.body.style.overflow='hidden';
  if(ov.requestFullscreen) ov.requestFullscreen().catch(()=>{});
}
function closeFs(){
  document.getElementById('fs').classList.remove('on');
  document.getElementById('fs-img').src='';
  document.body.style.overflow='';
  if(document.fullscreenElement) document.exitFullscreen().catch(()=>{});
}
document.addEventListener('fullscreenchange',()=>{ if(!document.fullscreenElement) closeFs(); });

// ── Settings UI ────────────────────────────────────────────────────────────
// sync a slider value display immediately on drag
function syncVal(id, val, fmt){ document.getElementById(id).textContent = fmt(val); }

// AF mode
let _afMode = 'Continuous';
function selectAf(m){
  _afMode = m;
  document.querySelectorAll('#af-seg .sb').forEach(b=>b.classList.toggle('active', b.dataset.af===m));
  document.getElementById('lens-sub').classList.toggle('hidden', m!=='Manual');
}

// AE mode
let _aeEnable = true;
function selectAe(auto){
  _aeEnable = auto;
  document.querySelectorAll('#ae-seg .sb').forEach(b=>b.classList.toggle('active', String(b.dataset.ae)===String(auto)));
  document.getElementById('exp-sub').classList.toggle('hidden', auto);
}

// AWB
let _awbMode = 'Auto';
function buildAwbSeg(active){
  document.getElementById('awb-seg').innerHTML = AWB_MODES.map(m=>
    `<div class="sb${m===active?' active':''}" onclick="selectAwb('${m}')">${m}</div>`
  ).join('');
}
function selectAwb(m){
  _awbMode = m;
  document.querySelectorAll('#awb-seg .sb').forEach(b=>b.classList.toggle('active',b.textContent===m));
}
function toggleAwb(){
  const on = document.getElementById('s-awb').checked;
  document.getElementById('awb-modes-sub').style.opacity = on?'1':'0.3';
  document.getElementById('awb-modes-sub').style.pointerEvents = on?'auto':'none';
}

function getSliders(){
  return {
    af_mode:       _afMode,
    lens_position: parseFloat(document.getElementById('s-lens').value),
    ae_enable:     _aeEnable,
    exposure_time: parseInt(document.getElementById('s-exp').value),
    analogue_gain: parseFloat(document.getElementById('s-gain').value),
    awb_enable:    document.getElementById('s-awb').checked,
    awb_mode:      _awbMode,
    brightness:    parseFloat(document.getElementById('s-bright').value),
    contrast:      parseFloat(document.getElementById('s-contrast').value),
    saturation:    parseFloat(document.getElementById('s-sat').value),
    sharpness:     parseFloat(document.getElementById('s-sharp').value),
  };
}

function applyFromObj(s){
  selectAf(s.af_mode||'Continuous');
  selectAe(s.ae_enable!==false);
  _awbMode = s.awb_mode||'Auto';
  buildAwbSeg(_awbMode);
  document.getElementById('s-awb').checked = s.awb_enable!==false;
  toggleAwb();
  const set = (id,val,vid,fmt) => {
    const el=document.getElementById(id); if(!el) return;
    el.value=val;
    if(vid) document.getElementById(vid).textContent=fmt(val);
  };
  set('s-lens', s.lens_position, 'v-lens', fmtLens);
  set('s-exp',  s.exposure_time, 'v-exp',  fmtExp);
  set('s-gain', s.analogue_gain, 'v-gain', fmtGain);
  set('s-bright',  s.brightness,   'v-bright',   fmtF);
  set('s-contrast',s.contrast,     'v-contrast',  fmtF);
  set('s-sat',     s.saturation,   'v-sat',       fmtF);
  set('s-sharp',   s.sharpness,    'v-sharp',     fmtF);
}

async function applySettings(){
  const s = getSliders();
  await api('/settings', s);
}
async function resetSettings(){
  const DEFS = {af_mode:'Continuous',lens_position:0,ae_enable:true,exposure_time:33333,
    analogue_gain:1,awb_enable:true,awb_mode:'Auto',brightness:0,contrast:1,saturation:1,sharpness:1};
  applyFromObj(DEFS);
  await api('/settings', DEFS);
}

async function loadSettings(){
  const d = await fetch('/settings').then(r=>r.json()).catch(()=>null);
  if(d) applyFromObj(d);
}

async function confirmShutdown(){
  if(!confirm('Shut down the Pi? Wait ~10s before removing power.')) return;
  await api('/shutdown', {});
}

// ── Files ──────────────────────────────────────────────────────────────────
async function loadFiles(){
  const d = await fetch('/files').then(r=>r.json()).catch(()=>null);
  const el = document.getElementById('filelist');
  if(!d||!d.files.length){ el.innerHTML='<p class="empty">No files yet</p>'; return; }
  el.innerHTML = d.files.map(f=>`
    <div class="file-row">
      <span class="badge ${f.kind==='photo'?'ph':'vi'}">${f.kind}</span>
      <div class="fi"><div class="fn">${f.name}</div><div class="fs2">${f.size_mb} MB</div></div>
      <a class="dl" href="/download/${f.kind}/${f.name}" download>Save</a>
    </div>`).join('');
}

// ── Init — runs once on page load ──────────────────────────────────────────
// Build initial UI state from defaults first, then overwrite from server
buildAwbSeg('Auto');
selectAf('Continuous');
selectAe(true);

async function initPage(){
  await loadSettings();   // load saved settings first
  const d = await pollStatus();
  pollLog();
  // If stream was running before page refresh, reconnect without re-starting
  if(d && d.mode==='stream'){
    document.getElementById('stream-sw').checked = true;
    _attachStream();
    toast('Reconnected to existing stream');
  }
}
initPage();
</script>
</body>
</html>"""

@app.route("/")
def index():
    return PAGE

if __name__ == "__main__":
    _log("Server starting on :8080")
    app.run(host="0.0.0.0", port=8080, debug=False, threaded=True)
