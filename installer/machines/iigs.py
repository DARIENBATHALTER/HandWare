"""iigs.py -- an Apple IIGS, through a CoGS card.

The disk is the person's own System Disk with HandWare in the place of the Finder, so the IIGS goes straight into
HandWare. It isn't written to anything: the server offers it on the network, and the card starts from it."""
import os, re, subprocess

import machines, probe, prodos, stamp
from ui import INK, MID, GREEN, RED, Back, Quit
from server import HERE, HOME, folder, installed, start_server, step_address, step_server

id, NAME, WHAT = "iigs", "Apple IIGS", "with a CoGS card"
SHORT, COLORS = "IIGS", "color"
PLAY_NEEDS = "It takes "
WEB_PAGES = False
RAIL = ["Your IIGS", "Server", "Address", "Disk", "Hello"]
PORT, MEDIA_PORT, DISK_PORT = 6511, 6512, 6513
DISKS = os.path.join(HOME, "disks")
AGENT = ("com.handware.gsserver", "gs/gsserver.py --port %d --media-port %d --disk-port %d --disks %s" % (PORT, MEDIA_PORT, DISK_PORT, DISKS), PORT)
DISK_FROM = "an Apple IIGS System Disk image, System 6.0.1 or later (.po or .2mg)"
PROGRAM = os.path.join(HERE, "payload", "HandWare.gs16")
SPLASH = os.path.join(HERE, "payload", "splash.shr")
NAME_ON_CARD = "HandWare IIGS"
ARCHIVE = "https://mirrors.apple2.org.za/ftp.apple.asimov.net/images/gs/os/gsos/"


def step_iigs(ui, st):
    ui.wait("Your IIGS", "Your IIGS", [
        ("What you need", INK), "",
        "■ An Apple IIGS with 2 MB of memory. It is tested on a ROM 3.",
        "■ A CoGS card, on your network. Any firmware from 1.31 on. (a2cogs.com)",
        "■ A System Disk image: Apple's System 6.0.1 or later. I'll help you find one.", "",
        "Is the card new? Switch the IIGS off before you put it in. Slot 7 is a good place. Then, in the Control Panel under Slots, set that slot to Your Card and make it the Startup slot. The card shows its own menu when the IIGS starts, and that is where you give it your Wi-Fi."])
    ui.wait("Your IIGS", "Your IIGS", [
        ("The idea, in one breath", INK), "",
        "Your IIGS doesn't run the AI. This computer does all the thinking and paints each screen in the 16 colors a line that your IIGS can show. The card brings it over, and the IIGS puts it up.", "",
        "There is nothing to copy onto a floppy. This computer offers the HandWare disk on your network, and the IIGS starts from it."])


def is_system(path):
    try:
        if not 700000 < os.path.getsize(path) < 34000000: return False
        with open(path, "rb") as f: v = prodos.Volume(f.read())
        return v.has("ProDOS") and v.has("System/GS.OS") and v.has("System/Start.GS.OS") and v.has("System/Tools/Tool014")
    except (OSError, prodos.DiskError): return False


def found():
    """a System Disk that is lying around already"""
    out = []
    d = os.path.expanduser("~/Downloads")
    for dp, dn, fs in os.walk(d):
        dn[:] = [x for x in dn if not x.startswith(".")] if dp.count(os.sep) - d.count(os.sep) < 2 else []
        out += [os.path.join(dp, f) for f in fs if f.lower().endswith((".po", ".2mg", ".hdv")) and is_system(os.path.join(dp, f))]
    return min(out, key=os.path.getsize) if out else None           # the 800K one before a whole hard disk


def build(source, out, addr, port=PORT):
    """the person's System Disk + HandWare -> a disk that starts into HandWare"""
    with open(source, "rb") as f: v = prodos.Volume(f.read())
    with open(PROGRAM, "rb") as f: program, n = stamp.stamp_bytes(f.read(), addr, port)
    if n != 1: raise prodos.DiskError("the HandWare program has no place for the address")
    if v.has("System/Start"): v.delete("System/Start")              # the Finder
    v.add("System/Start", program, 0xB3)
    with open(SPLASH, "rb") as f: v.add("SPLASH.SHR", f.read(), 0xC1)
    v.check()
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out + ".new", "wb") as f: f.write(v.image())
    os.replace(out + ".new", out)


def step_disk(ui, st):
    source = st.get("system") if os.path.isfile(st.get("system") or "") else (found() if not ui.preview else os.path.expanduser("~/Downloads/System.Disk.po"))
    if source and not ui.yes("Disk", "Your HandWare disk", ["I found a System Disk:", "", ("  " + source.replace(os.path.expanduser("~"), "~"), INK), "", "Make the HandWare disk from it? I work on a copy. This one stays as it is."],
                             yes="y Yes", no="n Another one"): source = None
    if not source:
        if ui.yes("Disk", "Your HandWare disk", ["HandWare starts from Apple's own system software, and that isn't mine to give away. It takes a System Disk, 6.0.1 or later: the 800K disk named System.Disk, as a .po or .2mg file.", "",
                  "If you don't have one, the Apple II archives do. Look for System 6.0.4.", "", "Open the archive in your browser?"], yes="y Open it", no="n I have one") and not ui.preview:
            subprocess.run(["open", ARCHIVE])
        source = folder(ui.text("Disk", "Your HandWare disk", ["Where is it? (Drag the file into this window, or type the path.)"], "System Disk", st.get("system") or "~/Downloads/", check=lambda v: is_system(folder(v))))
    st["system"] = source; addr = st.get("server_ip") or probe.network()["ip"]
    if not ui.preview:
        ui.page("Disk", "Your HandWare disk", ["Building the disk…"], keys="")
        try: build(source, os.path.join(DISKS, NAME_ON_CARD + ".po"), addr)
        except (OSError, prodos.DiskError) as e: ui.wait("Disk", "Your HandWare disk", [("Couldn't build it: %s" % e, RED)]); raise Back
        if not installed(machines.load(id)): start_server(machines.load(id))        # the rest of the server was there already, for another machine
    ui.wait("Disk", "Your HandWare disk", [("The disk is ready, and this computer is offering it on your network.", GREEN), "", "On the IIGS, in the card's own menu:", "",
            ("  7   Image/Audio Source", INK), ("  S   scan. Pick HandWare, then D for disks", INK), "",
            ("If the scan finds nothing, press D and type  http://%s:%d" % (addr, DISK_PORT), MID), "",
            ("The disk itself is ~/.handware/disks/%s.po, if you'd rather put it on a floppy or another drive." % NAME_ON_CARD, MID)])


def step_first_light(ui, st):
    ui.page("Hello", "First light", ["In the card's menu:", "", ("  3   Browse Disks", INK), ("  Y   Your source", INK), "", "Choose %s and press Return. It starts from the network." % NAME_ON_CARD, "", "I'm listening for it…"], keys="q Quit")
    hello = None if ui.preview else wait_for_hello(ui)
    ui.wait("Hello", "It's alive", [("Your IIGS just said hello.", GREEN), "", (hello or "IIGS at 192.168.1.71, card firmware 1.55", MID), "",
            "Type anything into the box on its home screen and press Return. Palmer will build it.", "",
            "Welcome to HandWare. Looking forward to the past."], keys="↵ Finish")


def wait_for_hello(ui):
    log = os.path.join(HOME, "logs", "gsserver.log")
    start = os.path.getsize(log) if os.path.exists(log) else 0
    def look():
        try:
            with open(log, errors="replace") as f:
                f.seek(start); m = re.search(r"(\d+\.\d+\.\d+\.\d+):\d+: hello 5 gs5 .*?fw=(\d+\.\d+)", f.read())
                return m and "IIGS at %s, card firmware %s" % m.groups()
        except OSError: return None
    got = ui.until(look)
    if not got: raise Quit
    return got


def disk(out, server, source): build(source, out, server)


def update(st):
    try: build(st["system"], os.path.join(DISKS, NAME_ON_CARD + ".po"), st.get("server_ip") or probe.network()["ip"])
    except (KeyError, OSError, prodos.DiskError): return "Its disk is still the old one: run ./install and choose Make a new disk."
    return "Its disk is new, too. Start the IIGS from it once more."


FLOW = [("iigs", step_iigs, "Your IIGS"), ("server", step_server, "Server"), ("address", step_address, "Address"), ("gsdisk", step_disk, "Disk"), ("gsfirst", step_first_light, "Hello")]
