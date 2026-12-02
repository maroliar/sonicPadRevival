#!/usr/bin/env python3
"""Rack panel for the Creality Sonic Pad (1024x600, software rendering).

Native GTK3 + Cairo, no browser. Pulls:
  - Proxmox API (/cluster/resources): host + guests CPU/RAM, storage
  - Home Assistant (/api/template, one call): power plugs, temps, WAN, speedtest
  - local /sys: Sonic Pad own temperature
Config: /etc/rackpanel.json (see config.example.json).
"""
import json, math, os, ssl, socket, threading, time, urllib.request, urllib.error
from collections import deque
from datetime import datetime, timedelta

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk, Gdk, GLib
import cairo

CFG_PATH = os.environ.get("RACKPANEL_CFG", "/etc/rackpanel.json")
CFG = json.load(open(CFG_PATH))
W, H = 1024, 600
CTX = ssl.create_default_context(); CTX.check_hostname = False; CTX.verify_mode = ssl.CERT_NONE

# ---------- palette ----------
BG      = (0.055, 0.063, 0.078)
PANEL   = (0.098, 0.110, 0.133)
LINE    = (0.18, 0.20, 0.24)
TXT     = (0.92, 0.93, 0.95)
DIM     = (0.55, 0.58, 0.64)
OK      = (0.30, 0.78, 0.47)
WARN    = (0.96, 0.70, 0.20)
BAD     = (0.93, 0.33, 0.31)
ACC     = (0.33, 0.62, 0.98)   # cpu
ACC2    = (0.98, 0.62, 0.25)   # power
ACC3    = (0.62, 0.50, 0.98)   # ram
FONT = "DejaVu Sans"
REFRESH = [(1, 1, 1), (0, 0, 0), (.5, .5, .5), (1, 0, 0), (0, 1, 0), (0, 0, 1)]
ORBIT = [(0, 0), (2, 1), (3, -1), (1, -3), (-2, -2), (-3, 1), (-1, 3), (2, 3)]
DIAS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MESES = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()

def gib(b):
    g = b / 2**30
    return f"{g:.1f}G" if g < 1 else f"{g:.0f}G"

def level(v, warn, bad):
    if v is None: return DIM
    return BAD if v >= bad else WARN if v >= warn else OK

def fnum(v):
    try: return float(v)
    except (TypeError, ValueError): return None

# ---------- data ----------
class Data:
    def __init__(s):
        s.lock = threading.Lock()
        s.pve = None; s.pve_err = None; s.pve_t = 0
        s.ha = None;  s.ha_err = None;  s.ha_t = 0
        s.kwh_today = None
        s.pvex = {}                      # backups, version, pending updates (slow poll)
        s.net_prev = None; s.net_rate = (0.0, 0.0)
        s.hist_cpu = deque(maxlen=360)   # 30 min @ 5 s
        s.hist_pow = deque(maxlen=360)
        s.hist_wan = deque(maxlen=60)    # 10 min @ 10 s, download Mbps per link
        s.hist_4g = deque(maxlen=60)

    def _get(s, url, headers, data=None, timeout=8):
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            return json.load(r) if "json" in r.headers.get("Content-Type", "") else r.read().decode()

    def poll_pve(s):
        c = CFG["proxmox"]
        try:
            j = s._get(c["url"] + "/api2/json/cluster/resources",
                       {"Authorization": "PVEAPIToken=" + c["token"]})["data"]
            node = next((r for r in j if r["type"] == "node"), None)
            guests = sorted([r for r in j if r["type"] in ("qemu", "lxc")], key=lambda r: r.get("vmid", 0))
            stor = [r for r in j if r["type"] == "storage" and r.get("maxdisk")]
            with s.lock:
                s.pve = {"node": node, "guests": guests, "storage": stor}
                s.pve_err = None; s.pve_t = time.time()
                if node: s.hist_cpu.append(node.get("cpu", 0) * 100)
                # pvestatd refreshes the counters every ~10 s: rate between two *changes*
                tot = (sum(g.get("netin", 0) for g in guests), sum(g.get("netout", 0) for g in guests))
                now = time.time()
                if s.net_prev is None: s.net_prev = (now, tot)
                elif tot != s.net_prev[1]:
                    dt = now - s.net_prev[0]
                    if tot[0] >= s.net_prev[1][0] and tot[1] >= s.net_prev[1][1] and dt > 0:
                        s.net_rate = ((tot[0] - s.net_prev[1][0]) / dt, (tot[1] - s.net_prev[1][1]) / dt)
                    s.net_prev = (now, tot)
        except Exception as e:
            with s.lock: s.pve_err = str(e)[:60]

    def poll_pve_extra(s):
        c = CFG["proxmox"]; h = {"Authorization": "PVEAPIToken=" + c["token"]}
        get = lambda path: s._get(c["url"] + "/api2/json" + path, h, timeout=15)["data"]
        x = {}
        try:
            node = s.pve["node"]["node"]
            dumps = [t for t in get("/cluster/tasks") if t["type"] == "vzdump"]
            if dumps: x["last"] = max(dumps, key=lambda t: t["starttime"])
            jobs = [j for j in get("/cluster/backup") if j.get("enabled", 1)]
            if jobs:
                x["next"] = min(j.get("next-run", 0) for j in jobs) or None
                x["keep"] = jobs[0].get("prune-backups", {}).get("keep-last")
            x["version"] = get(f"/nodes/{node}/version").get("version")
            x["updates"] = len(get(f"/nodes/{node}/apt/update"))
        except Exception:
            pass
        with s.lock: s.pvex.update(x)

    def poll_ha(s):
        c = CFG["homeassistant"]
        def expr(e):
            if "|" not in e: return f"states('{e}')"
            e, a = e.split("|", 1)
            if a == "last_changed": return f"(states['{e}'].last_changed | string) if states['{e}'] else none"
            return f"state_attr('{e}', '{a}')"
        tpl = "{{ {" + ",".join(f"'{k}': {expr(e)}" for k, e in c["entities"].items()) + "} | tojson }}"
        try:
            r = s._get(c["url"] + "/api/template",
                       {"Authorization": "Bearer " + c["token"], "Content-Type": "application/json"},
                       json.dumps({"template": tpl}).encode())
            d = json.loads(r) if isinstance(r, str) else r
            with s.lock:
                s.ha = d; s.ha_err = None; s.ha_t = time.time()
                p = sum(x for x in (fnum(d.get(k)) for k in CFG["power_keys"]) if x is not None)
                s.hist_pow.append(p)
                s.hist_wan.append(fnum(d.get("wan_rx")) or 0); s.hist_4g.append(fnum(d.get("wan4g_rx")) or 0)
        except Exception as e:
            with s.lock: s.ha_err = str(e)[:60]

    def poll_energy(s):
        """kWh since local midnight, from HA history of the energy counters."""
        c = CFG["homeassistant"]
        midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        ents = ",".join(c["entities"][k] for k in CFG["energy_keys"])
        try:
            url = (c["url"] + "/api/history/period/" + urllib.request.quote(midnight.isoformat())
                   + "?minimal_response&no_attributes&filter_entity_id=" + ents)
            hist = s._get(url, {"Authorization": "Bearer " + c["token"]}, timeout=20)
            tot = 0.0
            for series in hist:
                vals = [fnum(x["state"]) for x in series]; vals = [v for v in vals if v is not None]
                if len(vals) >= 2: tot += max(0.0, vals[-1] - vals[0])
            with s.lock: s.kwh_today = tot
        except Exception:
            pass

    def loop(s):
        n = 0
        while True:
            s.poll_pve()
            if n % 2 == 0: s.poll_ha()
            if n % 120 == 0: s.poll_energy(); s.poll_pve_extra()
            n += 1
            time.sleep(5)

def local_temp():
    try: return int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000
    except Exception: return None

def local_ip():
    try:
        sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); sk.connect(("1.1.1.1", 80))   # no packet is sent: only picks the outgoing interface
        ip = sk.getsockname()[0]; sk.close(); return ip
    except Exception: return "?"

# ---------- backlight ----------
class Backlight:
    """Raw backlight 0-255 via `brightness -d`; 0 = backlight switched off.
    Day: `dim` all the time. Night (off_from..off_to): off.
    A touch raises it to `bright` for `wake_seconds`, then it falls back."""
    def __init__(s):
        s.cur = None; s.wake_until = 0; s.on_change = None; s.on_swipe = None
        threading.Thread(target=s.watch_touch, daemon=True).start()
    def set(s, v):
        if v == s.cur: return
        was_off = s.cur in (None, 0)
        s.cur = v
        try: open("/tmp/rackpanel.backlight", "w").write(f"{v}\n")   # for debugging: current level
        except OSError: pass
        if v <= 0:
            os.system("brightness -s 0 >/dev/null 2>&1")
        else:
            os.system(("brightness -s 1 >/dev/null 2>&1; " if was_off else "")
                      + f"brightness -d {v} >/dev/null 2>&1")
    def target(s):
        b = CFG["backlight"]
        if time.time() < s.wake_until: return b["bright"]
        h = datetime.now().hour
        f, t = b["off_from"], b["off_to"]
        night = (f <= h < t) if f < t else (h >= f or h < t)
        return 0 if night else b["dim"]
    def tick(s): s.set(s.target())
    def wake(s):
        s.wake_until = time.time() + CFG["backlight"]["wake_seconds"]
        GLib.idle_add(s.tick)
        if s.on_change: GLib.idle_add(s.on_change)
    def gesture(s, a, b):
        """Swipe left/right (or tap near the left/right edge) to change page."""
        dx, dy = b[0] - a[0], b[1] - a[1]
        if CFG["backlight"].get("touch_flip_x"): dx = -dx; a = (W - a[0], a[1])
        step = 0
        if abs(dx) > 120 and abs(dx) > 2 * abs(dy): step = 1 if dx < 0 else -1
        elif abs(dx) < 25 and abs(dy) < 25 and (a[0] < 90 or a[0] > W - 90): step = -1 if a[0] < 90 else 1
        if step and s.on_swipe: GLib.idle_add(s.on_swipe, step)
    def watch_touch(s):
        """Read the touchscreen directly (works with the backlight off, X-independent)."""
        dev = CFG["backlight"].get("touch_dev", "/dev/input/event2")
        evsize = 16  # armhf struct input_event: 2x long, u16, u16, s32
        while True:
            try:
                with open(dev, "rb", buffering=0) as f:
                    x = y = None; start = None; down = False; was_bright = False
                    while True:
                        ev = f.read(evsize)
                        if len(ev) < evsize: break
                        typ, code, val = int.from_bytes(ev[8:10], "little"), int.from_bytes(ev[10:12], "little"), \
                            int.from_bytes(ev[12:16], "little", signed=True)
                        if typ == 3 and code == 53: x = val          # ABS_MT_POSITION_X (0..1024)
                        elif typ == 3 and code == 54: y = val        # ABS_MT_POSITION_Y (0..600)
                        elif typ == 1 and code == 330 and val == 1:  # EV_KEY BTN_TOUCH down
                            # a touch on a dim/dark screen only wakes it; gestures only when already bright
                            was_bright = s.cur == CFG["backlight"]["bright"]
                            down = True; start = None
                            s.wake()
                        elif typ == 0 and down and start is None and x is not None:  # first frame of this touch
                            start = (x, y)
                        elif typ == 1 and code == 330 and val == 0:  # finger lifted
                            down = False
                            if was_bright and start and x is not None:
                                s.gesture(start, (x, y))
            except OSError:
                pass
            time.sleep(2)

# ---------- drawing helpers ----------
def rrect(cr, x, y, w, h, r=10):
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0); cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi); cr.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    cr.close_path()

ARROW_COL = {"↓": (0.33, 0.62, 0.98), "↑": (0.98, 0.62, 0.25)}   # download blue, upload orange

def arrow(cr, x, y, size, ch):
    """Arrow icon sitting on the text baseline y; returns its advance."""
    w, h = size * 0.62, size * 0.74; cx = x + w / 2; sw = max(1.6, size * 0.15); hh = h * 0.48
    top, bot = y - h, y
    cr.set_source_rgb(*ARROW_COL[ch])
    if ch == "↓":
        cr.rectangle(cx - sw / 2, top, sw, h - hh + 1); cr.fill()
        cr.move_to(cx - w / 2, bot - hh); cr.line_to(cx + w / 2, bot - hh); cr.line_to(cx, bot)
    else:
        cr.rectangle(cx - sw / 2, top + hh - 1, sw, h - hh + 1); cr.fill()
        cr.move_to(cx - w / 2, top + hh); cr.line_to(cx + w / 2, top + hh); cr.line_to(cx, top)
    cr.close_path(); cr.fill()
    return w + size * 0.12

def text(cr, x, y, s, size, color=TXT, bold=False, align="l"):
    cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(size)
    parts, cur = [], ""
    for ch in s:
        if ch in ARROW_COL:
            if cur: parts.append(cur); cur = ""
            parts.append(ch)
        else: cur += ch
    if cur: parts.append(cur)
    widths = [size * 0.74 if p in ARROW_COL else cr.text_extents(p).x_advance for p in parts]
    total = sum(widths)
    if align == "r": x -= total
    elif align == "c": x -= total / 2
    for p, w in zip(parts, widths):
        if p in ARROW_COL: arrow(cr, x, y, size, p)
        else:
            cr.set_source_rgb(*color); cr.move_to(x, y); cr.show_text(p)
        x += w
    return total

def textw(cr, s, size, bold=False):
    """Width text() would use."""
    cr.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
    cr.set_font_size(size)
    return sum(size * 0.74 if ch in ARROW_COL else 0 for ch in s) + cr.text_extents("".join(c for c in s if c not in ARROW_COL)).x_advance

def bar(cr, x, y, w, h, frac, color):
    rrect(cr, x, y, w, h, h / 2); cr.set_source_rgb(*LINE); cr.fill()
    f = max(0.0, min(1.0, frac or 0))
    if f > 0:
        rrect(cr, x, y, max(h, w * f), h, h / 2); cr.set_source_rgb(*color); cr.fill()

def spark(cr, x, y, w, h, vals, color, vmax=None, points=360):
    vals = list(vals)
    if len(vals) < 2: return
    top = vmax or max(max(vals) * 1.15, 1)
    n = vals.__len__(); step = w / (points - 1)
    x0 = x + w - step * (n - 1)
    cr.move_to(x0, y + h)
    for i, v in enumerate(vals): cr.line_to(x0 + i * step, y + h - h * min(v / top, 1))
    cr.line_to(x0 + (n - 1) * step, y + h); cr.close_path()
    cr.set_source_rgba(*color, 0.18); cr.fill()
    for i, v in enumerate(vals):
        (cr.move_to if i == 0 else cr.line_to)(x0 + i * step, y + h - h * min(v / top, 1))
    cr.set_source_rgb(*color); cr.set_line_width(2); cr.stroke()

def card(cr, x, y, w, h):
    rrect(cr, x, y, w, h, 12); cr.set_source_rgb(*PANEL); cr.fill()

def human_rate(bps):
    for u in ("B/s", "KB/s", "MB/s", "GB/s"):
        if bps < 1024: return f"{bps:.0f} {u}" if u == "B/s" else f"{bps:.1f} {u}"
        bps /= 1024
    return f"{bps:.1f} TB/s"

def since(iso):
    """'3d 11h' / '5h 20min' since an ISO timestamp from HA."""
    try: sec = int(time.time() - datetime.fromisoformat(iso).timestamp())
    except (TypeError, ValueError): return None
    if sec < 0: return None
    if sec >= 86400: return f"{sec // 86400}d {sec % 86400 // 3600}h"
    return f"{sec // 3600}h {sec % 3600 // 60}min" if sec >= 3600 else f"{sec // 60}min"

def fmt_dur(sec):
    sec = int(sec)
    if sec >= 86400: return f"{sec // 86400}d {sec % 86400 // 3600}h"
    return f"{sec // 3600}h {sec % 3600 // 60}min" if sec >= 3600 else f"{sec // 60}min"

def link_state(ha, k, pol):
    """(colour, label) for an mwan3 interface: active / standby / down."""
    st = ha.get(k)
    if not ha: return DIM, "NO DATA"
    if st == "online": return (OK, "ACTIVE") if pol == k else (ACC, "STANDBY")
    return BAD, {"offline": "DOWN", "connecting": "CONNECTING", "disconnecting": "DROPPING"}.get(st, "DOWN")

def load_fix(v):
    """The OpenWrt integration sometimes reports the raw kernel load (x65536)."""
    v = fnum(v)
    if v is None: return None
    if v > 64: v /= 65536
    return f"{v:.2f}"

def mbps(v):
    v = fnum(v)
    return "–" if v is None else f"{v:.1f}" if v < 10 else f"{v:.0f}"

def ago(ts):
    s = int(time.time() - ts)
    return f"{s}s" if s < 120 else f"{s // 60}min"

# ---------- main window ----------
class Panel(Gtk.Window):
    def __init__(s, data, bl):
        super().__init__(title="rackpanel")
        s.d, s.bl = data, bl
        s.page = 0
        bl.on_change = lambda: s.da.queue_draw()
        bl.on_swipe = s.go
        s.ip = local_ip(); s.ip_t = time.time()
        s.set_default_size(W, H)
        da = Gtk.DrawingArea(); da.connect("draw", s.draw); s.add(da); s.da = da
        s.connect("destroy", Gtk.main_quit)
        s.fullscreen()
        GLib.timeout_add(1000, s.tick)

    def go(s, step):
        s.page = (s.page + step) % len(PAGES); s.da.queue_draw()

    def tick(s):
        s.bl.tick()
        if s.bl.cur != CFG["backlight"]["bright"]: s.page = 0   # dimmed/off: always back to the overview
        if time.time() - s.ip_t > 60: s.ip, s.ip_t = local_ip(), time.time()
        s.da.queue_draw()   # also while off: the off-screen refresh pattern must keep changing
        return True

    def draw(s, w, cr):
        with s.d.lock:
            pve, ha = s.d.pve, s.d.ha or {}
            pve_err, ha_err = s.d.pve_err, s.d.ha_err
            pve_t, ha_t = s.d.pve_t, s.d.ha_t
            hc, hp = list(s.d.hist_cpu), list(s.d.hist_pow)
            kwh = s.d.kwh_today
            rin, rout = s.d.net_rate
            pvex = dict(s.d.pvex)
        # Backlight off: show uniform colours that change every minute instead of leaving
        # the last frame on the LCD for hours (avoids image retention / ghost borders).
        if s.bl.cur == 0:
            cr.set_source_rgb(*REFRESH[int(time.time() // 60) % len(REFRESH)]); cr.paint()
            return
        cr.set_source_rgb(*BG); cr.paint()
        # Pixel shift: move the whole layout a few px every 2 min so edges never sit on the same pixels.
        dx, dy = ORBIT[int(time.time() // 120) % len(ORBIT)]
        cr.translate(dx, dy)
        now = datetime.now()

        # ---- header ----
        cw = text(cr, 24, 44, now.strftime("%H:%M"), 38, TXT, True)
        text(cr, 40 + cw, 30, DIAS[now.weekday()], 15, DIM)
        text(cr, 40 + cw, 50, f"{now.day} {MESES[now.month-1]} {now.year}", 15, DIM)
        wan_ok = ha.get("wan") == "online"; wan4_ok = ha.get("wan4g") == "online"
        pol = ha.get("policy", "?")
        x = W - 24
        def pill(x, label, ok, sub):
            wtxt = 0
            wtxt = max(textw(cr, label, 14, True), textw(cr, sub, 12)) + 40
            x0 = x - wtxt
            rrect(cr, x0, 14, wtxt, 46, 10); cr.set_source_rgb(*PANEL); cr.fill()
            cr.arc(x0 + 16, 37, 6, 0, 2 * math.pi); cr.set_source_rgb(*(DIM if ok is None else OK if ok else BAD)); cr.fill()
            text(cr, x0 + 30, 33, label, 14, TXT, True)
            text(cr, x0 + 30, 51, sub, 12, DIM)
            return x0 - 10
        page = s.page % len(PAGES)
        title, sub, subcol = PAGES[page][2](s, pve, ha, pol, pvex)
        tw_ = max(textw(cr, title, 18, True), textw(cr, sub, 12))
        text(cr, W - 24, 34, title, 18, TXT, True, align="r")
        text(cr, W - 24, 54, sub, 12, subcol, align="r")
        x = W - 24 - tw_ - 20
        # alert: internet off the main link (the dimmed screen always shows page 1)
        names = CFG.get("link_names", {"wan": "Fiber", "wan4g": "4G"})
        if ha and not wan_ok and page != 1:
            if wan4_ok: pill(x, f"Internet via {names.get('wan4g', '4G')}", False, f"{names.get('wan', 'fiber')} is down")
            else: pill(x, "Internet down", False, "fiber and 4G both down")
        PAGES[page][1](s, cr, pve, ha, hc, hp, kwh, rin, rout, pol, pvex)

        # ---- footer ----
        fy = H - 16
        def status(x, name, err, t):
            ok = err is None and t and time.time() - t < 60
            cr.arc(x + 4, fy - 4, 4, 0, 2 * math.pi); cr.set_source_rgb(*(OK if ok else BAD)); cr.fill()
            msg = f"{name} {ago(t)}" if ok else f"{name}: {err or 'no data'}"
            return x + 16 + text(cr, x + 12, fy, msg, 11, DIM) + 16
        x = status(24, "proxmox", pve_err, pve_t)
        x = status(x, "home assistant", ha_err, ha_t)
        text(cr, W - 24, fy, f"sonicpad {s.ip}", 11, DIM, align="r")
        n = len(PAGES); px = W / 2 - (n - 1) * 8
        for i in range(n):
            cr.arc(px + i * 16, fy - 4, 4, 0, 2 * math.pi); cr.set_source_rgb(*(TXT if i == page else LINE)); cr.fill()
        text(cr, px + (n - 1) * 16 + 12, fy, PAGES[page][0], 11, DIM)

        # ---- software dimming: the backlight PWM has a floor, so darken the image too ----
        b = CFG["backlight"]
        if s.bl.cur == b["dim"] and b.get("dim_overlay", 0) > 0:
            cr.set_source_rgba(0, 0, 0, b["dim_overlay"]); cr.paint()

    def page_overview(s, cr, pve, ha, hc, hp, kwh, rin, rout, pol, pvex):
        # ---- top tiles ----
        node = (pve or {}).get("node") or {}
        cpu = node.get("cpu", 0) * 100 if node else None
        mem = node["mem"] / node["maxmem"] * 100 if node.get("maxmem") else None
        tcpu = fnum(ha.get("pve_temp"))
        pw = [fnum(ha.get(k)) for k in CFG["power_keys"]]
        ptot = sum(p for p in pw if p is not None) if any(p is not None for p in pw) else None

        ty, th, gap = 76, 150, 12
        tw = (W - 48 - 3 * gap) / 4
        tiles = [
            ("POWER", f"{ptot:.0f}" if ptot is not None else "–", "W", ACC2, hp, None,
             " · ".join([f"{n} {p:.0f}W" for n, p in zip(CFG["power_names"], pw) if p is not None and len(pw) > 1]
                        + ([f"today {kwh:.2f} kWh"] if kwh is not None else []) + ["last 30 min"])),
            ("CPU", f"{cpu:.0f}" if cpu is not None else "–", "%", level(cpu, 60, 85), hc, 100,
             f"{node.get('maxcpu','?')} threads · last 30 min"),
            ("MEMORY", f"{mem:.0f}" if mem is not None else "–", "%", level(mem, 75, 90), None, None,
             f"{node.get('mem',0)/2**30:.1f} / {node.get('maxmem',0)/2**30:.0f} GiB" if node else ""),
            ("CPU TEMPERATURE", f"{tcpu:.0f}" if tcpu is not None else "–", "°C", level(tcpu, 65, 80), None, None,
             "warning 65°C · critical 80°C"),
        ]
        for i, (lbl, val, unit, col, hist, vmax, sub) in enumerate(tiles):
            x = 24 + i * (tw + gap)
            card(cr, x, ty, tw, th)
            if hist: spark(cr, x + 8, ty + 70, tw - 16, th - 104, hist, col if i else ACC2, vmax)
            text(cr, x + 16, ty + 26, lbl, 12, DIM, True)
            adv = text(cr, x + 16, ty + 84, val, 52, TXT, True)
            text(cr, x + 22 + adv, ty + 84, unit, 20, DIM)
            if i == 2 and mem is not None: bar(cr, x + 16, ty + 102, tw - 32, 8, mem / 100, col)
            if i == 3 and tcpu is not None: bar(cr, x + 16, ty + 102, tw - 32, 8, tcpu / 100, col)
            # subtitle, shrink to fit
            size = 12
            cr.select_font_face(FONT); cr.set_font_size(size)
            while cr.text_extents(sub).x_advance > tw - 32 and size > 8:
                size -= 0.5; cr.set_font_size(size)
            text(cr, x + 16, ty + th - 14, sub, size, DIM)

        # ---- guests ----
        gy, gx, gw = ty + th + 12, 24, 620
        gh = H - gy - 46
        card(cr, gx, gy, gw, gh)
        text(cr, gx + 16, gy + 26, "VMs & CONTAINERS", 12, DIM, True)
        def mem_pct(g):
            # Linux guests: Proxmox counts the page cache as used; prefer the guest's own reading when configured
            gm = fnum(ha.get(CFG.get("guest_mem", {}).get(g.get("name"), ""))) if ha else None
            if gm is not None: return min(gm, 100)
            return min(g.get("mem", 0) / g["maxmem"] * 100, 100) if g.get("maxmem") else 0
        # highest memory use first; stopped guests at the bottom
        guests = sorted((pve or {}).get("guests", []),
                        key=lambda g: (g.get("status") != "running", -mem_pct(g)))
        text(cr, gx + gw - 16, gy + 26, f"network ↓{human_rate(rin)}  ↑{human_rate(rout)}", 12, DIM, align="r")
        cols = (gx + 16, gx + 200, gx + 250, gx + 410)
        text(cr, cols[1], gy + 50, "", 11, DIM)
        text(cr, cols[2], gy + 50, "CPU", 11, DIM, True)
        text(cr, cols[3], gy + 50, "RAM", 11, DIM, True)
        rows = max(len(guests), 1)
        rh = min(34, (gh - 64) / rows)
        for i, g in enumerate(guests):
            y = gy + 64 + i * rh
            run = g.get("status") == "running"
            cr.arc(cols[0] + 5, y + rh / 2 - 4, 5, 0, 2 * math.pi); cr.set_source_rgb(*(OK if run else BAD)); cr.fill()
            text(cr, cols[0] + 18, y + rh / 2 + 1, g.get("name", str(g.get("vmid"))), 15, TXT if run else DIM, True)
            text(cr, cols[1] - 8, y + rh / 2 + 1, ("VM " if g["type"] == "qemu" else "CT ") + str(g.get("vmid")), 11, DIM, align="l")
            if run:
                c = g.get("cpu", 0) * 100
                m = mem_pct(g)
                bar(cr, cols[2], y + rh / 2 - 9, 110, 8, c / 100, level(c, 60, 85) if c >= 60 else ACC)
                text(cr, cols[2] + 118, y + rh / 2, f"{c:.0f}%", 12, TXT)
                bar(cr, cols[3], y + rh / 2 - 9, 110, 8, m / 100, level(m, 90, 98 if g['type'] == 'lxc' else 101) if m >= 90 else ACC3)
                text(cr, cols[3] + 118, y + rh / 2, f"{m:.0f}% · {gib(g.get('maxmem',0))}", 12, TXT)
            else:
                text(cr, cols[2], y + rh / 2, g.get("status", "?"), 12, BAD)

        # ---- storage + backup/system ----
        sx, sw = gx + gw + 12, W - (gx + gw + 12) - 24
        card(cr, sx, gy, sw, gh)
        text(cr, sx + 16, gy + 26, "STORAGE", 12, DIM, True)
        stor = sorted((pve or {}).get("storage", []), key=lambda r: -r.get("maxdisk", 0))
        for i, st in enumerate(stor[:3]):
            y = gy + 52 + i * 38
            f = st["disk"] / st["maxdisk"]
            text(cr, sx + 16, y, st.get("storage", "?"), 14, TXT, True)
            text(cr, sx + sw - 16, y, f"{st['disk']/2**30:.0f} / {st['maxdisk']/2**30:.0f} GiB", 12, DIM, align="r")
            bar(cr, sx + 16, y + 10, sw - 32, 8, f, level(f * 100, 80, 92) if f >= .8 else ACC)
        y = gy + 52 + min(len(stor), 3) * 38 + 2
        cr.set_source_rgb(*LINE); cr.rectangle(sx + 16, y, sw - 32, 1); cr.fill()
        text(cr, sx + 16, y + 24, "BACKUP", 12, DIM, True)
        def when(ts):
            if not ts: return None
            d = datetime.fromtimestamp(ts); today = datetime.now().date()
            day = "today" if d.date() == today else "yesterday" if d.date() == today - timedelta(days=1) \
                else "tomorrow" if d.date() == today + timedelta(days=1) else d.strftime("%d/%m")
            return f"{day} {d:%H:%M}"
        last = pvex.get("last") or {}
        ok = last.get("status") == "OK"
        dur = round((last["endtime"] - last["starttime"]) / 60) if last.get("endtime") else None
        upd = pvex.get("updates")
        kv = [("Last backup", (f"{when(last.get('starttime'))} · " + ("OK" if ok else last.get("status") or "running")
                                 + (f" · {dur} min" if dur is not None else "")) if last else None,
               OK if ok else (BAD if last.get("status") else TXT)),
              ("Next", when(pvex.get("next")), TXT),
              ("Copies kept", f"last {pvex['keep']}" if pvex.get("keep") else None, TXT)]
        for i, (k, v, col) in enumerate(kv):
            yy = y + 48 + i * 22
            text(cr, sx + 16, yy, k, 12, DIM); text(cr, sx + sw - 16, yy, v or "–", 12, col if v else DIM, align="r")
        yy = y + 48 + len(kv) * 22 + 2
        cr.set_source_rgb(*LINE); cr.rectangle(sx + 16, yy - 14, sw - 32, 1); cr.fill()
        text(cr, sx + 16, yy + 8, "UPDATES", 12, DIM, True)
        text(cr, sx + sw - 16, yy + 8, (f"{upd} pending" if upd else "up to date") if upd is not None else "–", 12,
             (WARN if upd else OK) if upd is not None else DIM, True, align="r")

    def page_net(s, cr, pve, ha, hc, hp, kwh, rin, rout, pol, pvex):
        """Page 2: both internet links in detail + router + speedtest."""
        names = CFG.get("link_names", {"wan": "Fiber", "wan4g": "4G"})
        ty, bh = 76, H - 76 - 46
        cols = [(24, 320), (356, 320), (688, 312)]
        def kv(x, w, y, k, v, col=TXT):
            text(cr, x + 16, y, k, 12, DIM)
            text(cr, x + w - 16, y, "–" if v in (None, "", "None", "unknown", "unavailable") else str(v), 12, col, align="r")
        for (x, w), k, hist in ((cols[0], "wan", s.d.hist_wan), (cols[1], "wan4g", s.d.hist_4g)):
            col, lab = link_state(ha, k, pol)
            card(cr, x, ty, w, bh)
            rrect(cr, x + 1, ty + 1, w - 2, bh - 2, 12); cr.set_source_rgb(*col); cr.set_line_width(2); cr.stroke()
            text(cr, x + 16, ty + 28, names.get(k, k), 16, TXT, True)
            text(cr, x + w - 16, ty + 28, lab, 12, col, True, align="r")
            text(cr, x + 16, ty + 54, "TRAFFIC NOW", 11, DIM, True)
            tx = x + 16
            tx += text(cr, tx, ty + 92, "↓", 30) + 4
            tx += text(cr, tx, ty + 92, mbps(ha.get(k + "_rx")), 34, TXT, True) + 18
            tx += text(cr, tx, ty + 92, "↑", 20) + 3
            tx += text(cr, tx, ty + 92, mbps(ha.get(k + "_tx")), 22, TXT, True) + 8
            text(cr, tx, ty + 92, "Mbps", 12, DIM)
            rrect(cr, x + 12, ty + 104, w - 24, 84, 8); cr.set_source_rgb(*BG); cr.fill()
            spark(cr, x + 14, ty + 110, w - 28, 76, hist, col, None, 60)
            text(cr, x + w - 18, ty + 120, "last 10 min", 10, DIM, align="r")
            lat, loss = fnum(ha.get(k + "_lat")), fnum(ha.get(k + "_loss"))
            if k == "wan":
                fib = ha.get("virgin_fibre")
                rx, txp, vt = fnum(ha.get("virgin_rx_dbm")), fnum(ha.get("virgin_tx_dbm")), fnum(ha.get("virgin_temp"))
                conn = [("Status", "connected" if fib == "on" else "no signal" if fib == "off" else None, OK if fib == "on" else BAD),
                        ("Up for", since(ha.get("virgin_up")), TXT),
                        ("Public IP", ha.get("wan_ip"), TXT)]
                sig = [("Optical RX / TX", f"{rx:.1f} / {txp:.1f} dBm" if rx is not None and txp is not None else None, TXT),
                       ("Temperature", f"{vt:.0f}°C" if vt is not None else None, TXT)]
            else:
                up = fnum(ha.get("lte_up"))
                conn = [("Status", ("connected" if ha.get("wan4g") == "online" else "disconnected") if ha else None,
                         OK if ha.get("wan4g") == "online" else BAD),
                        ("Up for", fmt_dur(up) if up is not None else None, TXT),
                        ("Modem IP", ha.get("lte_ip"), TXT)]
                sig = [("RSRP / SINR", f"{ha.get('lte_rsrp')} dBm / {ha.get('lte_sinr')} dB"
                        if ha.get("lte_rsrp") not in (None, "None") else None, TXT),
                       ("Carrier · SMS", " · ".join(v for v in ((ha.get("lte_op") or "").replace(" IE", "").title(),
                                                                 str(ha.get("lte_sms") or "").split(" ")[0] + " SMS") if v.strip()), TXT)]
                bars = int(fnum(ha.get("lte_bars")) or 0)
                for j in range(5):
                    hh = 5 + j * 3
                    cr.rectangle(x + w - 130 + j * 8, ty + 27 - hh, 5, hh)
                    cr.set_source_rgb(*(col if j < bars else LINE)); cr.fill()
            qual = [("Latency", f"{lat:.0f} ms" if lat is not None else None, TXT),
                    ("Packet loss", f"{loss:.0f}%" if loss is not None else None, BAD if (loss or 0) >= 20 else TXT)]
            av = fnum(ha.get(k + "_avail"))
            if av is not None:
                try:
                    sd = datetime.fromisoformat(ha.get("avail_since")).astimezone()
                    since_d = f" since {sd.day} {MESES[sd.month - 1]}"
                except (TypeError, ValueError): since_d = ""
                qual.append(("Availability", (f"{av:.0f}%" if av >= 99.995 else f"{av:.2f}%") + since_d,
                             TXT if av >= 99.5 else WARN if av >= 98 else BAD))
            yy = ty + 212
            for sec, rows in (("CONNECTION", conn), ("QUALITY", qual), ("SIGNAL" if k == "wan4g" else "FIBER SIGNAL", sig)):
                text(cr, x + 16, yy, sec, 10, DIM, True); yy += 20
                for kk, vv, cc in rows:
                    kv(x, w, yy, kk, vv, cc); yy += 21
                yy += 8

        # router + speedtest
        x, w = cols[2]
        rh = 214
        card(cr, x, ty, w, rh)
        text(cr, x + 16, ty + 28, "NanoPi Router", 16, TXT, True)
        cw = (w - 32) / 3
        for i, (lab, v, unit, warn, bad, vmax) in enumerate((
                ("CPU", fnum(ha.get("owrt_cpu")), "%", 60, 85, 100),
                ("MEMORY", fnum(ha.get("owrt_mem")), "%", 80, 92, 100),
                ("TEMP.", fnum(ha.get("owrt_temp")), "°C", 65, 80, 100))):
            mx = x + 16 + i * cw
            text(cr, mx, ty + 56, lab, 10, DIM, True)
            adv = text(cr, mx, ty + 90, f"{v:.0f}" if v is not None else "–", 28, TXT, True)
            text(cr, mx + adv + 3, ty + 90, unit, 12, DIM)
            if v is not None: bar(cr, mx, ty + 102, cw - 14, 6, min(v / vmax, 1), level(v, warn, bad))
        for i, (kk, vv, cc) in enumerate((("Uptime", since(ha.get("owrt_up")), TXT),
                                          ("Load (1 min)", load_fix(ha.get("owrt_load")), TXT),
                                          ("Reboot pending", {"on": "yes", "off": "no"}.get(ha.get("owrt_reboot")), WARN if ha.get("owrt_reboot") == "on" else TXT))):
            kv(x, w, ty + 140 + i * 25, kk, vv, cc)
        sy = ty + rh + 12; sh = bh - rh - 12
        card(cr, x, sy, w, sh)
        text(cr, x + 16, sy + 28, "Speedtest", 16, TXT, True)
        dl, ul = fnum(ha.get("dl")), fnum(ha.get("ul"))
        tx = x + 16
        tx += text(cr, tx, sy + 76, "↓", 26) + 4
        tx += text(cr, tx, sy + 76, f"{dl:.0f}" if dl is not None else "–", 30, TXT, True) + 16
        tx += text(cr, tx, sy + 76, "↑", 20) + 3
        tx += text(cr, tx, sy + 76, f"{ul:.0f}" if ul is not None else "–", 22, TXT, True) + 8
        text(cr, tx, sy + 76, "Mbps", 12, DIM)
        ping = ha.get("ping")
        for i, (kk, vv) in enumerate((("Ping", f"{ping} ms" if ping not in (None, "unknown", "unavailable") else None),
                                      ("Server", ha.get("speed_srv")),
                                      ("Last run", f"{since(ha.get('speed_t'))} ago" if since(ha.get("speed_t")) else None))):
            kv(x, w, sy + 112 + i * 26, kk, vv)

def title_server(s, pve, ha, pol, pvex):
    node = (pve or {}).get("node") or {}
    up = node.get("uptime")
    bits = [f"Proxmox {pvex['version']}" if pvex.get("version") else "Proxmox",
            f"up {fmt_dur(up)}" if up else None]
    return CFG.get("server_name", "Server"), " · ".join(b for b in bits if b), DIM

def title_net(s, pve, ha, pol, pvex):
    names = CFG.get("link_names", {"wan": "Fiber", "wan4g": "4G"})
    if not ha: return "Internet", "no data", DIM
    if ha.get("wan") != "online" and ha.get("wan4g") != "online": return "Internet", "down", BAD
    return "Internet", f"now via: {names.get(pol, pol)}", OK if pol == "wan" else WARN

PAGES = [("server", Panel.page_overview, title_server), ("internet", Panel.page_net, title_net)]

def main():
    d = Data(); threading.Thread(target=d.loop, daemon=True).start()
    bl = Backlight()
    css = Gtk.CssProvider(); css.load_from_data(b"window{background:#0e1014}")
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, 600)
    Panel(d, bl).show_all()
    Gtk.main()

if __name__ == "__main__":
    main()
