"""mac68k.py -- a 68k Macintosh, through a BlueSCSI v2's Wi-Fi."""
import os, re, shutil, struct, subprocess, time

import hda, macfonts, machines, probe
from ui import INK, MID, GREEN, RED, BLUE, Back, Quit
from server import HOME, PORT, REPO, installed, start_server, step_address, step_server, valid_ip

id, NAME, WHAT = "mac68k", "Macintosh", "with a BlueSCSI v2"
SHORT, COLORS = "Mac", "black and white"
PLAY_NEEDS = "It needs the HandWare firmware from the Wi-Fi step, and "
WEB_PAGES = True                                                    # the older web pages, for a Mac whose adapter can't do the live ones
RAIL = ["Your Mac", "Wi-Fi", "MacTCP", "Server", "Address", "Disk", "Hello"]
AGENT = ("com.handware.qdserver", "qdserver.py --port %d" % PORT, PORT)
DISK_FROM = "your Mac's boot disk image (.hda), for its disk driver"
FIRMWARE = os.path.join(REPO, "firmware", "HandWare_BlueSCSI_v2_Pico2W.uf2")


def step_mac(ui, st):
    ui.wait("Your Mac", "Your Mac", [
        ("What you need", INK), "",
        "■ A 68k Macintosh with a SCSI port: Plus, SE, Classic, LC. The SE/30 and the II line should work, but are not tested.",
        "■ System 7 (7.0 to 7.6.1) on its boot disk.",
        "■ At least 2 MB of memory. 2.5 MB or more for films, PlayStation and the live web.",
        "■ A BlueSCSI v2 with a Pico 2 W, and an SD card. (With the older Pico W everything works but the live screen: see firmware/README.md.)",
        "■ A 2.4 GHz Wi-Fi network. The BlueSCSI can't see 5 GHz.", "",
        ("No System 7 disk yet? Infinite Mac (infinitemac.org) can build one in your browser: boot 7.1, drag the System Folder onto 'Saved HD', and save the disk image as a .hda. That becomes your boot disk.", MID)])
    ui.wait("Your Mac", "Your Mac", [
        ("The idea, in one breath", INK), "",
        "Your Mac doesn't run the AI. This computer does all the thinking, and sends your Mac tiny drawing instructions, about 200 bytes a screen. Your Mac just draws.", "",
        "So: this computer runs the HandWare server, your Mac runs the HandWare app, and the BlueSCSI's Wi-Fi connects them."])


def pick_card(ui, st, step):
    while True:
        cards = probe.sd_cards() if not ui.preview else [{"path": "/Volumes/BLUESCSI", "name": "BLUESCSI", "images": ["HD00_512 System 7.1.hda"], "ini": False, "ne": [], "free_mb": 29000, "fs": "msdos"}]
        if not cards:
            ui.wait(step, "Your SD card", ["Put the BlueSCSI's SD card in this computer.", "",
                    ("I'm looking for a FAT32 or exFAT card, or any card that already has .hda disk images on it.", MID), "", "Press Return when it's in."])
            continue
        if len(cards) == 1:
            c = cards[0]
            if ui.yes(step, "Your SD card", ["Found a card:", "", ("  %s   (%d MB free)" % (c["name"], c["free_mb"]), INK),
                     ("  disk images: %s" % (", ".join(c["images"]) or "none yet"), MID), "", "Is this your BlueSCSI card?"]):
                return c
            continue
        i = ui.choose(step, "Your SD card", ["Which one is the BlueSCSI card?"], ["%s  (%s)" % (c["name"], ", ".join(c["images"]) or "empty") for c in cards])
        return cards[i]


def step_wifi(ui, st):
    card = pick_card(ui, st, "Wi-Fi"); st["card"] = card["path"]
    net = probe.network() if not ui.preview else {"ssid": None}
    ssid = ui.text("Wi-Fi", "BlueSCSI Wi-Fi", ["The BlueSCSI joins your Wi-Fi by itself. It reads the network name and password from a small file on the card, bluescsi.ini.", "",
                   ("Remember: 2.4 GHz only. If your router splits bands, use the 2.4 GHz name.", MID)],
                   "Wi-Fi network name", net.get("ssid") or "")
    pw = ui.text("Wi-Fi", "BlueSCSI Wi-Fi", ["And the Wi-Fi password.", "", ("It's saved only on the SD card, in bluescsi.ini. I don't keep it.", MID)], "Wi-Fi password", "", secret=True)
    used = probe.scsi_ids_used(card) if not ui.preview else {0}
    ne = [x for x in card["ne"]]
    ne_id = None if ne else next(i for i in (4, 5, 3, 6, 2) if i not in used)
    plan = ["I'll write these to %s:" % card["name"], "",
            ("  bluescsi.ini   Wi-Fi name + password", INK)]
    if card["ini"]: plan.append(("  (your old one is kept as bluescsi.ini.bak)", MID))
    if ne_id is not None: plan.append(("  NE%d.hda        the network adapter, SCSI ID %d" % (ne_id, ne_id), INK))
    else: plan.append(("  %s already reserves the network adapter" % ne[0], MID))
    if not ui.yes("Wi-Fi", "BlueSCSI Wi-Fi", plan + ["", "Write them now?"]): return
    if not ui.preview:
        ini = os.path.join(card["path"], "bluescsi.ini")
        if os.path.exists(ini): 
            if not os.path.exists(ini + ".bak"): shutil.copy2(ini, ini + ".bak")        # the one from before HandWare, for good
            body = open(ini, errors="replace").read()
        else: body = ""
        body = set_ini(body, "SCSI", {"WiFiSSID": ssid, "WiFiPassword": ('"%s"' % pw) if re.search(r"[;#]", pw) else pw})
        open(ini, "w").write(body)
        if ne_id is not None: open(os.path.join(card["path"], "NE%d.hda" % ne_id), "wb").close()
    st["ne_id"] = ne_id if ne_id is not None else int(re.match(r"(?i)NE(\d)", ne[0]).group(1))
    ui.wait("Wi-Fi", "BlueSCSI Wi-Fi", [("Done.", GREEN), "", "The card is set up for Wi-Fi.", "",
            ("Tip: power the BlueSCSI from a USB wall adapter, not only the Mac's SCSI bus. The radio drops out when it's underpowered.", MID)])


def set_ini(body, section, values):
    """set keys under [section], keeping everything else in the file"""
    lines = body.splitlines(); out = []; in_sec = False; seen = set(); has = False
    for ln in lines:
        m = re.match(r"\s*\[(.+?)\]", ln)
        if m:
            if in_sec:
                gap = 0
                while out and not out[-1].strip(): out.pop(); gap += 1
                out += ["%s=%s" % (k, v) for k, v in values.items() if k not in seen] + [""] * gap
            in_sec = m.group(1).strip().upper() == section.upper(); has = has or in_sec; out.append(ln); continue
        k = ln.split("=", 1)[0].strip()
        if in_sec and k in values: out.append("%s=%s" % (k, values[k])); seen.add(k); continue
        out.append(ln)
    if in_sec: out += ["%s=%s" % (k, v) for k, v in values.items() if k not in seen]
    if not has: out += ["", "[%s]" % section] + ["%s=%s" % (k, v) for k, v in values.items()]
    return "\n".join(out).strip() + "\n"


def step_firmware(ui, st):
    if not ui.yes("Wi-Fi", "The BlueSCSI's firmware", [
            "HandWare has its own version of the BlueSCSI firmware. It lets the adapter fetch films, songs and live pictures by itself, so your Mac only has to show them.", "",
            "■ Films start in a few seconds and play smoothly.",
            "■ The live web browser and PlayStation need it.",
            "■ Everything else works without it.", "",
            "It is for a BlueSCSI v2 with a Pico 2 W, and no other board. Your disks aren't touched, and you can put the official firmware back the same way.", "",
            ("It is tested on one Macintosh SE. Source and license (GPL 3) are in the firmware folder.", MID), "", "Install it now?"],
            yes="y Yes", no="n Not now"):
        st["firmware"] = False; return
    while True:
        drive = probe.bootsel() if not ui.preview else ("/Volumes/RP2350", True)
        if drive and drive[1]: break
        ui.wait("Wi-Fi", "The BlueSCSI's firmware", (["That's a Pico W, the older kind. This firmware is only for the Pico 2 W, so I'll leave it alone.", "", "Press b to go back and choose Not now."] if drive else [
            "1  Switch the Mac off and take the BlueSCSI's USB cable in your hand.",
            "2  Hold down the small BOOTSEL button on the Pico.",
            "3  Plug the cable into this computer, then let go.", "",
            "A disk called RP2350 appears here.", "", "Press Return when you see it."]))
    if not ui.yes("Wi-Fi", "The BlueSCSI's firmware", ["Found a Pico 2.", "", ("  %s  ->  %s" % (os.path.basename(FIRMWARE), drive[0]), INK), "",
                     "From here every Pico 2 looks the same. Is this the BlueSCSI v2, and is it a Pico 2 W?", "", "Copy the firmware onto it?"]):
        st["firmware"] = False; return
    if not ui.preview:
        ui.page("Wi-Fi", "The BlueSCSI's firmware", ["Copying. The disk disappears by itself when it is done."], keys="")
        try: shutil.copyfile(FIRMWARE, os.path.join(drive[0], "HandWare.uf2"))
        except OSError: pass                                        # the Pico restarts as soon as it has everything, and takes the disk with it
        for _ in range(20):
            if not probe.bootsel(): break
            time.sleep(1)
        else:
            ui.wait("Wi-Fi", "The BlueSCSI's firmware", [("The disk is still there, so the copy may not have worked.", RED), "", "Unplug it, and try once more."]); raise Back
    st["firmware"] = True
    ui.wait("Wi-Fi", "The BlueSCSI's firmware", [("Done.", GREEN), "", "Unplug it and put it back in the Mac."])


def step_dayna(ui, st):
    ui.wait("MacTCP", "MacTCP, part 1: the driver disk", [
        "Your Mac needs two small pieces of 1990s software: the DaynaPORT driver (it thinks the BlueSCSI is a network card) and MacTCP (Apple's networking).", "",
        "BlueSCSI hosts a disk image with both. I'll open their Wi-Fi page. Download the DaynaPORT disk image from it.", "",
        ("Then copy it onto the SD card and name it HD10.hda (SCSI ID 1). If ID 1 is taken, use another free digit.", MID)],
        keys="↵ Open the BlueSCSI page    b Back    q Quit")
    if not ui.preview: subprocess.run(["open", "https://bluescsi.com/docs/WiFi-DaynaPORT"])
    ui.wait("MacTCP", "MacTCP, part 1: the driver disk", ["When the driver disk is on the card, eject the card, put it in the BlueSCSI, and start your Mac.", "",
            "On the Mac:", "",
            "1  Open the driver disk. Run the DaynaPORT installer.",
            "   If it finds a SCSI/Link, the Wi-Fi works.",
            "2  Drag MacTCP onto your System Folder. Say OK to put it in Control Panels.",
            "3  Restart.", "",
            ("If the installer finds no DaynaPORT: shut down, put the card back in this computer, and I'll read its log.", MID)])


def step_mactcp(ui, st):
    net = probe.network() if not ui.preview else {"ip": "192.168.1.20", "mask": "255.255.255.0", "router": "192.168.1.1", "dns": "192.168.1.1", "net": None}
    mac_ip = st.get("mac_ip") or (probe.suggest_mac_address(net) if not ui.preview else "192.168.1.240") or ""
    ui.wait("MacTCP", "MacTCP, part 2: settings", [
        "On the Mac, open Control Panels → MacTCP.", "",
        "1  Click the Ethernet Built-In icon (that's the DaynaPORT).",
        "2  Click More…",
        "3  Obtain Address: Manually.",
        "4  Fill in:", "",
        ("     Gateway address   %s" % net["router"], INK),
        ("     Subnet mask       %s" % net["mask"], INK),
        ("     Name server       %s" % net["dns"], INK), "",
        "5  Click OK. Back in the first window, type the Mac's IP address:", "",
        ("     IP address        %s" % mac_ip, BLUE), "",
        "6  Close it and restart the Mac. MacTCP only takes new settings after a restart.", "",
        ("I picked %s because nothing on your network is using it right now, and it sits high in the range where routers rarely hand out addresses." % mac_ip, MID)])
    ip = ui.text("MacTCP", "MacTCP, part 2: settings", ["What IP address did you give the Mac?"], "Mac's IP address", mac_ip, check=valid_ip)
    st["mac_ip"] = ip
    while not ui.preview and not probe.ping(ip):
        if not ui.yes("MacTCP", "Can't reach the Mac yet", [("No answer from %s." % ip, RED), "", "Checklist:",
                      "■ Did you restart the Mac after setting MacTCP?", "■ Is the BlueSCSI on USB power?",
                      "■ Is the Wi-Fi 2.4 GHz?", "■ Did the DaynaPORT installer find the adapter?", "",
                      ("You can also shut down, put the card in this computer, and I'll read its log.txt.", MID)],
                      yes="y Try again", no="n Skip for now"):
            break
    else:
        ui.wait("MacTCP", "MacTCP", [("Your Mac answered from %s." % ip, GREEN), "", "It's on the network. That was the hard part."])


def step_disk(ui, st):
    card = next((c for c in probe.sd_cards() if c["path"] == st.get("card")), None) if not ui.preview else {"path": "/Volumes/BLUESCSI", "name": "BLUESCSI", "images": ["HD00_512 System 7.1.hda", "HD10.hda"], "ne": ["NE4.hda"], "ini": True, "free_mb": 29000}
    while card is None:
        ui.wait("Disk", "Your HandWare disk", ["Put the SD card back in this computer, then press Return."])
        cs = probe.sd_cards(); card = cs[0] if len(cs) == 1 else (pick_card(ui, st, "Disk") if cs else None)
    boots = probe.boot_images(card) if not ui.preview else ["HD00_512 System 7.1.hda"]
    mine = [x for x in card["images"] if "HandWare" in x]; boots = [x for x in boots if x not in mine]
    if mine and ui.yes("Disk", "Your HandWare disk", ["This card already has one, with your downloads on it:", "", ("  %s" % mine[0], INK), "",
            "Keep it? A new version of HandWare gets there by itself: File > Install Update, on the Mac.", "",
            ("If this computer's address changed: hold Option while HandWare opens, and type %s:%d." % (st.get("server_ip") or probe.network()["ip"], PORT), MID)],
            yes="y Keep it", no="n Make another beside it"): return
    if not boots:
        ui.wait("Disk", "Your HandWare disk", [("I don't see your Mac's boot disk image on the card.", RED), "", "I need it to borrow its disk driver. Copy your HD00 image onto the card and try again."]); raise Back
    boot = boots[0] if len(boots) == 1 else boots[ui.choose("Disk", "Your HandWare disk", ["Which image is your Mac's boot disk?"], boots)]
    used = probe.scsi_ids_used(card) if not ui.preview else {0, 1, 4}
    if not ui.preview and not installed(machines.load(id)): start_server(machines.load(id))         # the rest was there already, for another machine
    sid = next(i for i in (2, 3, 5, 6) if i not in used)
    name = "HD%d0 HandWare.hda" % sid
    addr = st.get("server_ip") or probe.network()["ip"]
    if not ui.yes("Disk", "Your HandWare disk", [
            "Last piece: a 256 MB disk for your Mac with HandWare on it, already pointed at this computer.", "",
            ("  %s   SCSI ID %d" % (name, sid), INK),
            ("  holds: HandWare, HW Updater, Read Me", MID),
            ("  server address: %s:%d" % (addr, PORT), MID),
            ("  disk driver borrowed from: %s" % boot, MID), "",
            "From the same boot disk I read the Mac's fonts, for the words this computer paints into pictures. They stay in ~/.handware.", "",
            "Your downloads, music and updates are saved on it too.", "", "Make it?"]):
        raise Back
    if not ui.preview:
        ui.page("Disk", "Your HandWare disk", ["Building the disk…"], keys="")
        try: hda.build(os.path.join(card["path"], boot), os.path.join(card["path"], name), addr, PORT)
        except hda.DiskError as e:
            ui.wait("Disk", "Your HandWare disk", [("Couldn't build it: %s" % e, RED)]); raise Back
        try:                                                         # the Mac's own letters, for words the server paints
            if macfonts.collect(os.path.join(card["path"], boot), os.path.join(HOME, "fonts")): start_server(machines.load(id))
        except (OSError, ValueError, IndexError, struct.error): pass
    ui.wait("Disk", "Your HandWare disk", [("The disk is on your card.", GREEN), "", "Eject the card (drag it to the Trash), put it in the BlueSCSI, and start your Mac.", "",
            ("A new disk called HandWare appears on the desktop.", MID)])


def step_first_light(ui, st):
    ui.page("Hello", "First light", ["On your Mac, open the HandWare disk and double-click HandWare.", "", "I'm listening for it…", "",
            ("(If it never shows up: on the Mac, hold Option while opening HandWare and check the address is %s:%d.)" % (st.get("server_ip", "?"), PORT), MID)], keys="q Quit")
    hello = None if ui.preview else wait_for_hello(ui)
    ui.wait("Hello", "It's alive", [("Your Mac just said hello.", GREEN), "", (hello or "Mac at 192.168.1.240, HandWare client v28", MID), "",
            "Type anything into the box at the bottom of its home screen and press Return. Palmer will build it.", "",
            "Welcome to HandWare. Looking forward to the past."], keys="↵ Finish")


def wait_for_hello(ui):
    log = os.path.join(HOME, "logs", "qdserver.log")
    start = os.path.getsize(log) if os.path.exists(log) else 0
    def look():
        try:
            with open(log, errors="replace") as f:
                f.seek(start); m = re.search(r"(\d+\.\d+\.\d+\.\d+):\d+: hello, protocol v(\d+)", f.read())
                return m and "Mac at %s, HandWare client v%s" % (m.group(1), m.group(2))
        except OSError: return None
    got = ui.until(look)
    if not got: raise Quit
    return got


def disk(out, server, source):
    hda.build(source, out, server, PORT)


def update(st): return "On your Mac: File > Install Update"


FLOW = [("mac", step_mac, "Your Mac"), ("wifi", step_wifi, "Wi-Fi"), ("firmware", step_firmware, "Wi-Fi"), ("dayna", step_dayna, "MacTCP"), ("mactcp", step_mactcp, "MacTCP"),
        ("server", step_server, "Server"), ("address", step_address, "Address"), ("disk", step_disk, "Disk"), ("first", step_first_light, "Hello")]
