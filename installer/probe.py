"""probe.py -- read-only facts about this computer and its network, for the installer.
Nothing here changes a setting; every function degrades to None instead of raising."""
import glob, ipaddress, os, re, shutil, socket, subprocess, sys


def run(*cmd, timeout=6):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except Exception:
        return ""


# ---------------------------------------------------------------- network
def default_iface():
    m = re.search(r"interface:\s*(\S+)", run("route", "-n", "get", "default"))
    return m.group(1) if m else None


def network():
    """{iface, ip, mask, router, dns, ssid, prefix} for the interface with the default route"""
    iface = default_iface() or "en0"
    ip = run("ipconfig", "getifaddr", iface) or None
    mask = run("ipconfig", "getoption", iface, "subnet_mask") or None
    router = run("ipconfig", "getoption", iface, "router") or None
    dns = run("ipconfig", "getoption", iface, "domain_name_server") or router
    ssid = None
    summ = run("ipconfig", "getsummary", iface)
    m = re.search(r"\n\s*SSID\s*:\s*(.+)", summ)
    if m and "redacted" not in m.group(1): ssid = m.group(1).strip()   # macOS hides it without Location access
    dhcp = "dhcp" in run("networksetup", "-getinfo", service_for(iface) or "Wi-Fi").lower()
    net = None
    if ip and mask:
        try: net = ipaddress.IPv4Network("%s/%s" % (ip, mask), strict=False)
        except ValueError: pass
    return {"iface": iface, "ip": ip, "mask": mask, "router": router, "dns": dns, "ssid": ssid, "dhcp": dhcp, "net": net}


def service_for(iface):
    """the networksetup service name ('Wi-Fi', 'Ethernet'...) for a BSD interface"""
    out = run("networksetup", "-listallhardwareports")
    for block in out.split("\n\n"):
        if re.search(r"Device:\s*%s\b" % re.escape(iface or ""), block):
            m = re.search(r"Hardware Port:\s*(.+)", block)
            if m: return m.group(1).strip()
    return None


def ping(host, count=2, wait_ms=1500):
    if not host: return False
    return subprocess.run(["ping", "-c", str(count), "-W", str(wait_ms), host], capture_output=True).returncode == 0


def suggest_mac_address(n):
    """a free-looking address high in the subnet for the Mac (outside most DHCP pools)"""
    if not n or not n["net"]: return None
    net = n["net"]; hosts = list(net.hosts())
    arp = run("arp", "-an")
    taken = set(re.findall(r"\((\d+\.\d+\.\d+\.\d+)\)", arp)) | {n["ip"], n["router"]}
    for cand in reversed(hosts[-40:-10] if len(hosts) > 60 else hosts[len(hosts) // 2:]):
        c = str(cand)
        if c not in taken and not ping(c, 1, 400): return c
    return None


# ---------------------------------------------------------------- SD card
def sd_cards():
    """mounted volumes that look like a BlueSCSI card: FAT/exFAT and removable, or holding .hda / bluescsi.ini"""
    cards = []
    for vol in sorted(glob.glob("/Volumes/*")):
        if not os.path.ismount(vol): continue
        info = dict(re.findall(r"^\s*([^:\n]+?):\s+(.+?)\s*$", run("diskutil", "info", vol), re.M))   # text, not plist
        fs = (info.get("Type (Bundle)", "") + " " + info.get("File System Personality", "")).lower()
        internal = info.get("Device Location", "").lower() == "internal" or info.get("Internal", "").lower() == "yes"
        names = [x for x in os.listdir(vol) if not x.startswith(".")] if os.access(vol, os.R_OK) else []   # macOS leaves ._ shadows
        hda = sorted(x for x in names if x.lower().endswith((".hda", ".img", ".hdd")))
        looks = any(x.lower() == "bluescsi.ini" for x in names) or bool(hda)
        small = shutil.disk_usage(vol).total < 300 * (1 << 30)          # SD cards, not big external drives
        if (not internal and small and ("fat" in fs or "msdos" in fs)) or looks:
            cards.append({"path": vol, "name": os.path.basename(vol), "fs": fs, "images": hda,
                          "ini": os.path.exists(os.path.join(vol, "bluescsi.ini")),
                          "ne": [x for x in names if re.match(r"(?i)NE\d", x)],
                          "free_mb": shutil.disk_usage(vol).free // (1 << 20)})
    return cards


def scsi_ids_used(card):
    used = set()
    for n in card["images"] + card["ne"]:
        m = re.match(r"(?i)(?:HD|CD|NE|RE|TP|MO|FD)(\d)", n)
        used.add(int(m.group(1)) if m else 1)
    return used


def boot_images(card):
    """device images on the card, boot disk (HD0x) first"""
    return sorted((x for x in card["images"] if x.lower().startswith("hd")), key=lambda x: (not x.lower().startswith("hd0"), x))


def wifi_log(card):
    """what the card's log.txt says about Wi-Fi: ('ok', ssid) / ('fail', line) / (None, None)"""
    p = os.path.join(card["path"], "log.txt")
    try: txt = open(p, errors="replace").read()[-20000:]
    except OSError: return None, None
    m = re.findall(r"Successfully connected to WiFi SSID\s*(.+)", txt)
    if m: return "ok", m[-1].strip()
    bad = [l for l in txt.splitlines() if "wifi" in l.lower() and ("fail" in l.lower() or "error" in l.lower())]
    return ("fail", bad[-1].strip()) if bad else (None, None)


# ---------------------------------------------------------------- software
PLAY_NEEDS = ["cmake", "ffmpeg", "openssl@3", "json-c", "opus", "libevent", "pkgconf"]


def deps():
    claude = next((p for p in [shutil.which("claude"), os.path.expanduser("~/.local/bin/claude")] if p and os.path.exists(p)), None)
    try: cc = subprocess.run(["xcode-select", "-p"], capture_output=True).returncode == 0
    except OSError: cc = False
    return {
        "macos": run("sw_vers", "-productVersion") or None,
        "python": "%d.%d" % sys.version_info[:2], "python_ok": sys.version_info >= (3, 9),
        "ffmpeg": shutil.which("ffmpeg"), "brew": shutil.which("brew"), "cc": cc, "claude": claude,
    }


def missing(formulas):
    have = set(run("brew", "list", "--formula", "-1", timeout=30).split())
    return [f for f in formulas if f not in have]


def bootsel():
    """a Pico waiting for firmware: (its disk, is it a Pico 2) or None"""
    for vol in glob.glob("/Volumes/*"):
        try: info = open(os.path.join(vol, "INFO_UF2.TXT"), errors="replace").read()
        except OSError: continue
        if "RP2350" in info or "RP2" in info: return vol, "RP2350" in info
    return None


def port_free(port):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try: s.bind(("0.0.0.0", port)); return True
    except OSError: return False
    finally: s.close()


def openrouter_key_ok(key):
    """cheap, free check: GET /api/v1/key answers 200 for a live key"""
    import urllib.request
    try:
        rq = urllib.request.Request("https://openrouter.ai/api/v1/key", headers={"Authorization": "Bearer " + key})
        return urllib.request.urlopen(rq, timeout=10).status == 200
    except Exception:
        return False
