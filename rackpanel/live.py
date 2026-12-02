"""Live preview of rackpanel in a browser (PC, no GTK), with real data.
Re-renders every few seconds and reloads rackpanel.py whenever the file changes.
usage: python rackpanel/live.py secrets/rackpanel.json [port]   ->  http://localhost:8765"""
import sys, types, os, json, time, threading, importlib.util, io, random, traceback
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import socket
def pad_ip():
    """No DHCP reservation yet: look the Sonic Pad up by name (for the footer)."""
    try: return socket.gethostbyname("sonicpad.local")
    except OSError: return "sonicpad.local"
PAD_IP = pad_ip()

fake = types.ModuleType("gi"); fake.require_version = lambda *a: None
repo = types.ModuleType("gi.repository")
class _Any:
    def __getattr__(s, k): return _Any()
    def __call__(s, *a, **k): return _Any()
repo.Gtk = types.SimpleNamespace(Window=object); repo.Gdk = _Any(); repo.GLib = _Any()
sys.modules["gi"] = fake; sys.modules["gi.repository"] = repo

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.abspath(os.environ.get("RACKPANEL_SRC", os.path.join(HERE, "rackpanel.py")))
CFG = os.path.abspath(sys.argv[1]); PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8765
os.environ["RACKPANEL_CFG"] = CFG

state = {"png": {}, "err": "", "mtime": 0, "ver": 0}
mod = data = None

def load():
    global mod, data
    spec = importlib.util.spec_from_file_location("rp", SRC)
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    old = data; d = m.Data()
    if old:  # keep history across code reloads
        d.hist_cpu.extend(old.hist_cpu)
    d.poll_pve(); d.poll_ha(); d.poll_energy(); getattr(d, "poll_pve_extra", lambda: None)()
    if len(d.hist_cpu) < 50 or len(d.hist_pow) < 50:  # fake history so sparklines show
        c = d.hist_cpu[-1] if d.hist_cpu else 10; p = d.hist_pow[-1] if d.hist_pow else 50
        for _ in range(200):
            c = max(1, c + random.uniform(-3, 3)); p = max(1, p + random.uniform(-2, 2))
            d.hist_cpu.appendleft(c); d.hist_pow.appendleft(p)
    mod, data = m, d

def render(mode, page=0):
    cfg = json.load(open(CFG, encoding="utf-8")).get("backlight", {})
    p = object.__new__(mod.Panel); p.d = data; p.ip = PAD_IP; p.page = page
    p.bl = types.SimpleNamespace(cur={"bright": cfg.get("bright", 200), "dim": cfg.get("dim", 1), "off": 0}[mode],
                                 dim=cfg.get("dim", 1), bright=cfg.get("bright", 200), dim_overlay=cfg.get("dim_overlay", 0.6))
    s = mod.cairo.ImageSurface(mod.cairo.FORMAT_RGB24, mod.W, mod.H); cr = mod.cairo.Context(s)
    p.draw(None, cr); b = io.BytesIO(); s.write_to_png(b); return b.getvalue()

def loop():
    n = 0
    while True:
        try:
            mt = (os.path.getmtime(SRC), os.path.getmtime(CFG))
            if mt != state["mtime"] or mod is None:
                load(); state["mtime"] = mt
            else:
                data.poll_pve()
                if n % 2 == 0: data.poll_ha()
                if n % 120 == 0: data.poll_energy(); getattr(data, "poll_pve_extra", lambda: None)()
            npages = len(getattr(mod, "PAGES", [None]))
            state["png"] = {(m, pg): render(m, pg) for m in ("bright", "dim") for pg in range(npages)}
            state["npages"] = npages
            state["err"] = ""; state["ver"] += 1
        except Exception:
            state["err"] = traceback.format_exc()
        n += 1; time.sleep(5)

PAGE = """<!doctype html><meta charset=utf-8><title>rackpanel live</title>
<style>body{background:#111;color:#aaa;font:14px system-ui;margin:20px}
img{display:block;width:1024px;height:600px;border:12px solid #000;border-radius:10px}
button{background:#222;color:#ddd;border:1px solid #444;padding:6px 12px;border-radius:6px;cursor:pointer}
button.on{background:#2a5;color:#fff}pre{color:#f66;white-space:pre-wrap}</style>
<div style="margin-bottom:10px">Mode: <button data-m=bright class=on>bright (after a tap)</button>
<button data-m=dim>dim (daytime)</button>
<span style="margin-left:24px">Page: <button id=prev>◀</button> <span id=pg>1</span> <button id=next>▶</button></span>
<span id=t style="margin-left:16px"></span><div style="margin-top:6px;font-size:12px">click the left/right half of the screen = swipe sideways (changes page)</div></div>
<img id=i><pre id=e></pre>
<script>let m='bright',p=0,n=1;document.querySelectorAll('button[data-m]').forEach(b=>b.onclick=()=>{m=b.dataset.m;
document.querySelectorAll('button[data-m]').forEach(x=>x.classList.toggle('on',x==b));up()});
function go(d){p=(p+d+n)%n;up()}document.getElementById('prev').onclick=()=>go(-1);document.getElementById('next').onclick=()=>go(1);
document.getElementById('i').onclick=e=>go(e.offsetX<512?-1:1);
async function up(){const s=await (await fetch('/state')).json();document.getElementById('e').textContent=s.err;
n=s.npages;if(p>=n)p=0;document.getElementById('pg').textContent=(p+1)+' of '+n;document.getElementById('i').src='/frame.png?m='+m+'&p='+p+'&v='+s.ver;document.getElementById('t').textContent='updated '+new Date().toLocaleTimeString()}
up();setInterval(up,5000)</script>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, body, ctype):
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        if self.path.startswith("/frame.png"):
            from urllib.parse import urlparse, parse_qs
            q = parse_qs(urlparse(self.path).query)
            m = q.get("m", ["bright"])[0]; pg = int(q.get("p", ["0"])[0])
            self.send(state["png"].get((m, pg), b""), "image/png")
        elif self.path.startswith("/state"):
            self.send(json.dumps({"err": state["err"], "ver": state["ver"], "npages": state.get("npages", 1)}).encode(), "application/json")
        else:
            self.send(PAGE.encode(), "text/html; charset=utf-8")

threading.Thread(target=loop, daemon=True).start()
print(f"http://localhost:{PORT}", flush=True)
ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
