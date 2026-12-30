"""server.py -- everything about this computer: the pages that set up the server, and what they do.
Every machine shares it. A machine that needs more of the server says so in its own module."""
import json, os, re, shlex, shutil, subprocess, sys, time, urllib.parse, urllib.request

import machines, probe
from ui import INK, MID, GREEN, ORANGE, RED, BLUE, Back

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
HOME = os.path.expanduser("~/.handware")
STATE_PATH = os.path.join(HOME, "install.json")
SERVER = os.path.join(HOME, "server")
PORT = 6510
MODEL, PROVIDERS = "deepseek/deepseek-v4.1-flash", "deepseek,alibaba,fireworks"
CLAUDE = "cli:claude-sonnet-5-6"
NEEDS = ["pillow", "numpy", "freetype-py"]
CLIENT = os.path.join(HERE, "payload", "HandWare.macbin")


def load_state():
    try: return json.load(open(STATE_PATH))
    except Exception: return {"done": []}


def save_state(st):
    os.makedirs(HOME, exist_ok=True)
    tmp = STATE_PATH + ".tmp"; json.dump({k: v for k, v in st.items() if k not in ("key", "plex")}, open(tmp, "w"), indent=1); os.replace(tmp, STATE_PATH)


def valid_ip(s):
    try: import ipaddress; ipaddress.IPv4Address(s); return True
    except ValueError: return False


def step_server(ui, st):
    m = machines.get(st)
    d = probe.deps() if not ui.preview else {"macos": "15.2", "python": "3.12", "python_ok": True, "ffmpeg": "/opt/homebrew/bin/ffmpeg", "cc": True, "claude": "/usr/local/bin/claude", "brew": "/opt/homebrew/bin/brew"}
    ok = lambda b: ("✓", GREEN) if b else ("✗", RED)
    rows = [("macOS %s" % d["macos"], True), ("Python %s" % d["python"], d["python_ok"]),
            ("Apple's command line tools", d["cc"]), ("ffmpeg (music and films)", bool(d["ffmpeg"]))]
    lines = ["This computer will run the HandWare server. Checking what's here:", ""]
    for label, good in rows: mark, col = ok(good); lines.append(("  %s  %s" % (mark, label), col))
    if not d["ffmpeg"]: lines += ["", ("ffmpeg is missing. With Homebrew: brew install ffmpeg. Music and films need it; everything else works without.", MID)]
    if not d["cc"]: lines += ["", ("Apple's tools are missing. In a Terminal: xcode-select --install", MID)]
    ui.wait("Server", "The server", lines)
    key = ui.text("Server", "The server: the AI", ["HandWare's AI runs through OpenRouter, one account for many models. It's pay-as-you-go and cheap: building an app costs a fraction of a cent.", "",
                  "Make a key at openrouter.ai/keys and paste it here.", "", ("It's saved in ~/.handware/config.env, readable only by you.", MID)],
                  "OpenRouter API key", config().get("OPENROUTER_API_KEY", "") if not ui.preview else "", secret=True)
    if not ui.preview and not probe.openrouter_key_ok(key):
        if not ui.yes("Server", "The server: the AI", [("OpenRouter didn't accept that key.", RED), "", "Use it anyway? (You can fix it later in ~/.handware/config.env.)"]):
            raise Back
    st["key"] = key
    st["claude"] = bool(d["claude"]) and ui.yes("Server", "The server: the AI", ["The claude command is on this computer.", "",
                   "When you ask for a tool, like a metronome or a game, HandWare can let Claude write it, on your own Claude plan. The results are better. Without it, the OpenRouter model writes them.", "",
                   "Use Claude for tools?"])
    city = ui.text("Server", "The server: weather", ["The home screen shows your local weather.", "", "Which city?"], "City", (st.get("weather") or ["Cupertino"])[0])
    geo = geocode(city) if not ui.preview else ("Cupertino", 37.32, -122.03)
    if geo: st["weather"] = geo
    st["web"] = ui.yes("Server", "The server: the web", ["HandWare can browse the real web: a hidden Chromium on this computer opens each page, and your %s shows it in %s." % (m.SHORT, m.COLORS) + "", "",
                       "That needs Playwright's Chromium, about 150 MB. Install it?"])
    known = not ui.preview and os.path.exists(os.path.join(HOME, "plex.json"))
    st["plex"] = ask_plex(ui) if ui.yes("Server", "The server: Plex", ["Your Plex server is connected. Connect it again, or another one?" if known else
                                        "Do you have a Plex server? HandWare plays its music and films on your %s." % m.SHORT, "",
                                        ("Optional. You can run ./install again later.", MID)]) else None
    st["play"] = ui.yes("Server", "The server: PlayStation", ["Do you have a PlayStation 5? HandWare can show it on your %s, with its keys and mouse or a controller paired to this computer." % m.SHORT, "",
                        m.PLAY_NEEDS + "a few minutes to build. It is an experiment, and a delightful one.", "",
                        ("Optional. Later: ./install --playstation", MID)]) if m.id != "mac68k" or st.get("firmware", True) else False
    st["photos"] = None
    if ui.yes("Server", "The server: photos", ["The home screen can show a slideshow of your own photos.", "", "Pick a folder of photos?", "",
                                         ("Up to 20 pictures. They're converted here and never leave this computer. Without a folder, I'll hang a few paintings.", MID)]):
        st["photos"] = ui.text("Server", "The server: photos", ["Which folder? (Drag it into this window, or type the path.)"], "Photo folder", "~/Pictures",
                               check=lambda v: os.path.isdir(folder(v)))
    plan = ["Here's what I'll set up. Everything stays in one folder, ~/.handware:", "",
            ("  ~/.handware/config.env   key + settings", INK),
            ("  ~/.handware/venv         HandWare's own Python", INK),
            ("  a launchd login item     runs the server", INK)]
    if st["web"]: plan.append(("  + Chromium               for the web (~150 MB)", INK))
    if st.get("play"): plan.append(("  + the PlayStation part   built with Homebrew", INK))
    if st.get("photos"): plan.append(("  ~/.handware/slideshow    your slideshow", INK))
    if st["plex"]: plan.append(("  ~/.handware/plex.json    Plex address + token", INK))
    plan += ["", "First I run the server's own self-test. Go ahead?"]
    if not ui.yes("Server", "The server", plan): raise Back
    if not ui.preview: install_server(ui, st)
    ui.wait("Server", "The server", [("The server is running.", GREEN), "", "It starts by itself whenever you log in."])


def folder(v):
    """a path as typed, or as Terminal writes one that was dragged in: My\\ Photos, or in quotes"""
    v = v.strip()
    if not os.path.isdir(os.path.expanduser(v)): v = re.sub(r"\\(.)", r"\1", v.strip("'\""))
    return os.path.expanduser(v)


def geocode(city):
    try:
        u = "https://geocoding-api.open-meteo.com/v1/search?" + urllib.parse.urlencode({"name": city, "count": 1})
        r = json.load(urllib.request.urlopen(u, timeout=10))["results"][0]
        return (r["name"], round(r["latitude"], 2), round(r["longitude"], 2))
    except Exception:
        return None


def ask_plex(ui):
    """-> {url, token} or None. Plex's own four-letter code; a token typed by hand is the other way."""
    if ui.preview or ui.yes("Server", "The server: Plex", ["I can ask Plex for a four-letter code that you type in at plex.tv/link. Then I look up your server's address myself.", "", "Do that?"],
                            yes="y Yes", no="n I'll type a token"):
        try:
            pin = plex("https://plex.tv/api/v2/pins", b"") if not ui.preview else {"id": 1, "code": "H4ND"}
            if not ui.preview: subprocess.run(["open", "https://plex.tv/link"])
            ui.page("Server", "The server: Plex", ["Type this code at plex.tv/link:", "", ("     %s" % pin["code"].upper(), BLUE), "", "I'm waiting for Plex to say yes\u2026"], keys="q Stop waiting")
            if ui.preview: return {"url": "http://192.168.1.10:32400", "token": "sample"}
            token = ui.until(lambda: plex("https://plex.tv/api/v2/pins/%d" % pin["id"]).get("authToken"), every=2, limit=600)
            if token:
                found = plex_servers(plex("https://clients.plex.tv/api/v2/resources?includeHttps=1", token=token))
                if found:
                    return found[0][1] if len(found) == 1 else found[ui.choose("Server", "The server: Plex", ["Which server?"], [n for n, _ in found])][1]
        except Exception: pass
        ui.wait("Server", "The server: Plex", [("That didn't work out.", RED), "", "Let's do it by hand."])
    url = ui.text("Server", "The server: Plex", ["Your Plex server's address, like http://192.168.1.10:32400"], "Plex URL", "http://")
    tok = ui.text("Server", "The server: Plex", ["And your Plex token. (Plex support: 'Finding an authentication token'.)"], "Plex token", "", secret=True)
    return {"url": url, "token": tok}


def plex(url, body=None, token=None):
    ident = os.path.join(HOME, "plex-id")
    if not os.path.exists(ident):
        import uuid
        os.makedirs(HOME, exist_ok=True); open(ident, "w").write(uuid.uuid4().hex)
    h = {"Accept": "application/json", "X-Plex-Product": "HandWare", "X-Plex-Client-Identifier": open(ident).read()}
    if token: h["X-Plex-Token"] = token
    with urllib.request.urlopen(urllib.request.Request(url, body, h), timeout=10) as f: return json.load(f)


def plex_servers(rows):
    """[(name, {url, token})] of the servers on this network, the ones that are yours first"""
    out = []
    for d in sorted(rows, key=lambda d: not d.get("owned")):
        if "server" not in (d.get("provides") or "").split(","): continue
        near = [c for c in d.get("connections") or [] if c.get("local") and not c.get("relay") and ":" not in c.get("address", ":")]
        if near: out.append((d.get("name", "Plex"), {"url": "http://%s:%s" % (near[0]["address"], near[0]["port"]), "token": d.get("accessToken")}))
    return out


class Failed(Exception): pass


def do(ui, what, argv, **kw):
    """one step of the installation: said on the page, kept in the log, and explained if it fails"""
    ui.page("Server", "The server", [what], keys="")
    os.makedirs(os.path.join(HOME, "logs"), exist_ok=True); log = os.path.join(HOME, "logs", "install.log")
    r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", **kw)
    with open(log, "a") as f: f.write("== %s\n%s\n" % (what, r.stdout))
    if r.returncode: raise Failed(what, r.stdout.strip()[-500:])
    return r.stdout


def install_server(ui, st):
    qd = os.path.join(REPO, "qd"); venv = os.path.join(HOME, "venv"); vpy = os.path.join(venv, "bin", "python")
    try:
        if not os.path.exists(vpy): do(ui, "Making HandWare's own Python\u2026", [sys.executable, "-m", "venv", venv])
        do(ui, "Fetching what the server needs\u2026", [vpy, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--upgrade"] + NEEDS + (["playwright"] if st.get("web") else []))
        do(ui, "Running the self-test\u2026", [vpy, "qdserver.py", "--test"], cwd=qd)
    except Failed as e:
        ui.wait("Server", "The server", [("This step failed: " + e.args[0], RED), "", e.args[1], "", ("The whole story is in ~/.handware/logs/install.log. The server is not installed.", MID)]); raise Back
    n = probe.network()
    env = dict({"HW_MODEL": MODEL, "HW_PROVIDERS": PROVIDERS, "HW_REASONING": "off"}, **config())       # what was changed by hand stays
    env.update({"OPENROUTER_API_KEY": st.get("key", ""), "HW_SERVER_ADDR": "%s:%d" % (n["ip"], PORT)})
    if st.get("claude"): env["HW_TOOL_MODEL"] = CLAUDE
    elif env.get("HW_TOOL_MODEL", CLAUDE) == CLAUDE: env["HW_TOOL_MODEL"] = env["HW_MODEL"]
    if st.get("weather"): env.update(HW_WEATHER_NAME=st["weather"][0], HW_WEATHER_LAT=str(st["weather"][1]), HW_WEATHER_LON=str(st["weather"][2]))
    env.pop("HW_WEB", None)
    if not st.get("web"): env["HW_WEB"] = "0"
    write_config(env)
    if st.get("plex"): private(os.path.join(HOME, "plex.json"), json.dumps({"base_url": st["plex"]["url"], "token": st["plex"]["token"]}))
    server_files(); offer_client()
    trouble = []
    def extra(what, *a, **kw):                                      # none of these is worth losing the server for
        try: do(ui, what, *a, **kw); return True
        except (Failed, OSError): trouble.append(what); return False
    extra("Drawing the weather icons\u2026", [vpy, "qdweathericons.py", "--build"], cwd=qd)
    if st.get("web"): extra("Installing Chromium for the web (about 150 MB)\u2026", [vpy, "-m", "playwright", "install", "chromium"])
    pics = folder(st["photos"]) if st.get("photos") else None if os.path.isdir(os.path.join(HOME, "photos")) else os.path.join(HERE, "pictures")
    if pics: extra("Getting the pictures ready\u2026", [vpy, os.path.join(HERE, "photos.py"), pics])       # none chosen: a few to begin with
    for x in machines.all():                                        # another machine that is set up here runs on the same files
        if x.id == st.get("machine", "mac68k") or installed(x): start_server(x)
    if st.get("play"): install_play(ui, trouble)
    if trouble: ui.wait("Server", "The server", [("The server is installed, but not everything went well:", ORANGE), ""] + ["\u25a0 " + x.rstrip("\u2026") for x in trouble] +
                        ["", ("The story is in ~/.handware/logs/install.log. Run ./install again to retry.", MID)])


def install_play(ui, trouble):
    try:
        miss = probe.missing(probe.PLAY_NEEDS)
        if miss: do(ui, "Homebrew is fetching what the PlayStation part needs\u2026", ["brew", "install"] + miss)
        do(ui, "Building the PlayStation part. This takes a while\u2026", ["/bin/bash", os.path.join(REPO, "playstation", "build.sh")])
    except (Failed, OSError):
        trouble.append("The PlayStation part"); return
    ui.wait("Server", "The PlayStation", [("The PlayStation part is built.", GREEN), "", "It still has to be introduced to your PS5. When you have a minute, and the PS5 is on, run this in a Terminal:", "",
                                   ("  python3 playstation/pair.py", INK), "", "Until then, Test Drive on the PlayStation page works without a PS5."])


def config():
    """the settings as they are now, {} before the first time"""
    out = {}
    try:
        for ln in open(os.path.join(HOME, "config.env")):
            m = re.match(r"\s*(?:export\s+)?([A-Z][A-Z0-9_]*)=(.*)", ln)
            if m: out[m.group(1)] = "".join(shlex.split(m.group(2)))
    except (OSError, ValueError): pass
    return out


def write_config(env):
    private(os.path.join(HOME, "config.env"), "# HandWare server settings, written by ./install. After a change: ./install --update\n" +
            "".join("export %s=%s\n" % (k, shquote(v)) for k, v in env.items()))


def private(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f: f.write(text)
    os.chmod(path, 0o600)


def server_files():
    """the server runs from a copy of qd/ in ~/.handware: macOS keeps background programs out of folders
    like Desktop and Documents, and this repo may live there, or move"""
    new = os.path.join(HOME, "server.new"); shutil.rmtree(new, ignore_errors=True)
    shutil.copytree(os.path.join(REPO, "qd"), new, ignore=shutil.ignore_patterns("__pycache__", "test_out", "._*", ".DS_Store"))
    shutil.rmtree(SERVER, ignore_errors=True); os.rename(new, SERVER)


def offer_client():
    """the client your Mac gets from File > Install Update"""
    d = os.path.join(HOME, "ota"); os.makedirs(d, exist_ok=True); shutil.copyfile(CLIENT, os.path.join(d, "HandWare.macbin"))


def start_server(m):
    """the server of this machine, now and at every login"""
    label, what, port = m.AGENT
    cfg, vpy = os.path.join(HOME, "config.env"), os.path.join(HOME, "venv", "bin", "python")
    if m.WEB_PAGES and config().get("HW_WEB") != "0": launch_agent("com.handware.qdwebd", [vpy, "qdwebd.py", "--port", "6520"], SERVER)
    launch_agent(label, ["/bin/bash", "-c", "source %s; exec %s %s" % (shquote(cfg), shquote(vpy), what)], SERVER)
    for _ in range(40):
        if not probe.port_free(port): return True
        time.sleep(0.25)
    return False


def installed(m): return os.path.exists(os.path.expanduser("~/Library/LaunchAgents/%s.plist" % m.AGENT[0]))


def launch_agent(label, argv, cwd):
    la = os.path.expanduser("~/Library/LaunchAgents"); os.makedirs(la, exist_ok=True)
    path = os.path.join(la, label + ".plist"); log = os.path.join(HOME, "logs", label.split(".")[-1] + ".log")
    esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    args = "".join("<string>%s</string>" % esc(a) for a in argv)
    open(path, "w").write('''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>%s</string>
  <key>ProgramArguments</key><array>%s</array>
  <key>WorkingDirectory</key><string>%s</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>%s</string>
  <key>StandardErrorPath</key><string>%s</string>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
</dict></plist>
''' % (label, args, esc(cwd), esc(log), esc(log)))
    uid = str(os.getuid())
    subprocess.run(["launchctl", "bootout", "gui/" + uid, path], capture_output=True)
    for _ in range(10):                                             # the old one needs a moment to go
        if subprocess.run(["launchctl", "bootstrap", "gui/" + uid, path], capture_output=True).returncode == 0: break
        time.sleep(0.5)


def shquote(s): return "'" + str(s).replace("'", "'\\''") + "'"


def step_address(ui, st):
    m = machines.get(st)
    n = probe.network() if not ui.preview else {"ip": "192.168.1.20", "router": "192.168.1.1", "mask": "255.255.255.0", "iface": "en0", "dhcp": True}
    st["server_ip"] = n["ip"]
    ui.wait("Address", "A fixed address", [
        ("This computer is at %s." % n["ip"], INK), "",
        "Your %s will look for the server at that address, so it shouldn't change. Most routers can promise it:" % m.SHORT, "",
        "Open your router's app or admin page (often http://%s) and look for DHCP reservation, Address reservation, or Fixed IP. Reserve %s for this computer." % (n["router"], n["ip"]), "",
        ("This is the sturdy way: nothing on this computer changes, and it survives reboots and router restarts.", MID)])
    if n.get("dhcp") and ui.yes("Address", "A fixed address", ["No router access? I can set this computer's own network settings to a manual address instead.", "",
                       ("  address  %s" % n["ip"], INK), ("  mask     %s" % n["mask"], INK), ("  router   %s" % n["router"], INK), "",
                       "This changes a macOS network setting (you'll be asked for your password). Most people should say no and use the router.", "", "Set it manually?"],
                       yes="y Set it", no="n I'll use the router"):
        svc = probe.service_for(n["iface"]) or "Wi-Fi"
        if not ui.preview:
            subprocess.run(["osascript", "-e", 'do shell script "networksetup -setmanualwithdhcprouter %s %s" with administrator privileges' % (shquote(svc).replace('"', '\\"'), n["ip"])])
        ui.wait("Address", "A fixed address", [("Done. This computer keeps %s." % n["ip"], GREEN)])
