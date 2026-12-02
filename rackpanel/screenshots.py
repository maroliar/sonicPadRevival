"""Render the panel pages to PNG with real data, page 2 with IPs/carrier masked (for the public README).
usage: python rackpanel/screenshots.py secrets/rackpanel.json docs/img [--raw]
writes <out>/page-1-server.png and <out>/page-2-internet.png"""
import sys, os, types, random
from datetime import datetime, timedelta, timezone
import socket
def pad_ip():
    """No DHCP reservation yet: look the Sonic Pad up by name (for the footer)."""
    try: return socket.gethostbyname("sonicpad.local")
    except OSError: return "sonicpad.local"
PAD_IP = pad_ip()

# GTK is not needed to draw a frame: stub it like live.py does
fake = types.ModuleType("gi"); fake.require_version = lambda *a: None
repo = types.ModuleType("gi.repository")
class _Any:
    def __getattr__(s, k): return _Any()
    def __call__(s, *a, **k): return _Any()
repo.Gtk = types.SimpleNamespace(Window=object); repo.Gdk = _Any(); repo.GLib = _Any()
sys.modules["gi"] = fake; sys.modules["gi.repository"] = repo

cfg, out = os.path.abspath(sys.argv[1]), sys.argv[2]
RAW = "--raw" in sys.argv   # private copies: real data on both pages, no masking
os.environ["RACKPANEL_CFG"] = cfg
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rackpanel as rp

d = rp.Data()
d.poll_pve(); d.poll_ha(); d.poll_energy(); d.poll_pve_extra()
# short history so the sparklines are not empty on a single poll
c, p = (d.hist_cpu[-1] if d.hist_cpu else 10), (d.hist_pow[-1] if d.hist_pow else 50)
for _ in range(200):
    c = max(1, c + random.uniform(-3, 3)); p = max(1, p + random.uniform(-2, 2))
    d.hist_cpu.appendleft(c); d.hist_pow.appendleft(p)
for h, base in ((d.hist_wan, 3.0), (d.hist_4g, 0.05)):   # gentle random walk, like a quiet evening
    v = h[-1] if h and h[-1] else base
    while len(h) < 60:
        v = max(base * 0.2, v + random.uniform(-0.12, 0.12) * base); h.appendleft(v)

# page 1 is shown with real data; page 2 masks what identifies the connection
MASK = "xxx.xxx.xxx.xxx"
def mask_page2():
    if d.ha:
        # IPs, carrier and speedtest server hidden; speedtest shown with typical values for the 1 Gbps plan
        d.ha.update(wan_ip=MASK, lte_ip=MASK, speed_srv="–", lte_op="–", dl="934", ul="104", ping="7",
                    speed_t=(datetime.now(timezone.utc) - timedelta(minutes=25)).isoformat(),
                    wan_rx="3.6", wan_tx="0.4")   # a small download running, so the fiber card is not idle
        d.hist_wan.clear(); v = 3.0
        for _ in range(59):
            v = min(4.5, max(1.8, v + random.uniform(-0.35, 0.35))); d.hist_wan.append(v)
        d.hist_wan.append(3.6)
    rp.CFG["link_names"] = {"wan": "Fiber", "wan4g": "4G"}

os.makedirs(out, exist_ok=True)
files = ("pagina-1-servidor.png", "pagina-2-internet.png") if RAW else ("page-1-server.png", "page-2-internet.png")
for i, name in enumerate(files):
    if i == 1 and not RAW: mask_page2()
    pan = object.__new__(rp.Panel); pan.d = d; pan.ip = PAD_IP if i == 0 or RAW else MASK; pan.page = i
    pan.bl = types.SimpleNamespace(cur=200, dim=1, bright=200, dim_overlay=0.6)
    s = rp.cairo.ImageSurface(rp.cairo.FORMAT_RGB24, rp.W, rp.H)
    pan.draw(None, rp.cairo.Context(s)); s.write_to_png(os.path.join(out, name))
    print(os.path.join(out, name))
