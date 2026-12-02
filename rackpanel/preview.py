"""Render one frame of rackpanel to PNG on a PC (no GTK), using live data.
usage: python preview.py <config.json> <out.png> [ha_token_json]"""
import sys, types, os, json, time, importlib.util
import socket
def pad_ip():
    """No DHCP reservation yet: look the Sonic Pad up by name (for the footer)."""
    try: return socket.gethostbyname("sonicpad.local")
    except OSError: return "sonicpad.local"
fake = types.ModuleType("gi"); fake.require_version = lambda *a: None
repo = types.ModuleType("gi.repository")
class _Any:
    def __getattr__(s, k): return _Any()
    def __call__(s, *a, **k): return _Any()
repo.Gtk = types.SimpleNamespace(Window=object); repo.Gdk = _Any(); repo.GLib = _Any()
sys.modules["gi"] = fake; sys.modules["gi.repository"] = repo
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
if len(sys.argv) > 3:
    cfg["homeassistant"]["token"] = json.load(open(sys.argv[3]))["token"]
tmp = sys.argv[2] + ".cfg.json"; json.dump(cfg, open(tmp, "w")); os.environ["RACKPANEL_CFG"] = tmp
spec = importlib.util.spec_from_file_location("rp", os.path.join(os.path.dirname(__file__), "rackpanel.py"))
rp = importlib.util.module_from_spec(spec); spec.loader.exec_module(rp)
os.remove(tmp)
d = rp.Data()
d.poll_pve(); d.poll_ha(); d.poll_energy()
import random
for i in range(200):  # fake history so sparklines show
    d.hist_cpu.appendleft(max(1, d.hist_cpu[0] + random.uniform(-3, 3)) if d.hist_cpu else 10)
    d.hist_pow.appendleft(max(1, d.hist_pow[0] + random.uniform(-2, 2)) if d.hist_pow else 50)
p = object.__new__(rp.Panel); p.d = d; p.ip = pad_ip(); p.bl = types.SimpleNamespace(cur=200)
s = rp.cairo.ImageSurface(rp.cairo.FORMAT_RGB24, rp.W, rp.H); cr = rp.cairo.Context(s)
p.draw(None, cr); s.write_to_png(sys.argv[2])
print("pve_err", d.pve_err, "ha_err", d.ha_err, "kwh", d.kwh_today)
