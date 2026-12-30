"""main.py -- the HandWare guided installer. Run it with ./install from the repo root.

Palmer walks you from "I have an old computer" to HandWare on its screen. Every page checks what it can, explains the
fix when a check fails, and changes nothing until you say yes. Progress is saved, so quitting and running ./install
again picks up where it left off. The machines themselves are in machines/, one module each.

  ./install                 the real thing
  ./install --update        after a git pull: refresh the server, the disks, and what your machine is offered
  ./install --playstation   add the PlayStation part, or pair again
  ./install --uninstall     stop the server and take its login items away (your things stay in ~/.handware)
  ./install --disk MACHINE --from IMAGE --server ADDRESS OUT      only make a disk, no questions
  ./install --preview DIR   render every page to PNG with sample answers (changes nothing)
"""
import os, subprocess, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import machines, server
from server import HOME, load_state, save_state
from ui import INK, MID, UI, Back, Quit

SHARED = ("server", "address")


def welcome(ui, st):
    ui.wait(None, "Welcome to HandWare", [
        ("HandWare", INK), ("Looking forward to the past.", MID), "",
        "Hi, I'm Palmer. I'll help you put your old computer on the modern internet.", "",
        "This computer does the thinking. The old one gets a disk with HandWare on it, and shows you what comes back.", "",
        ("About 20 minutes. Nothing changes, here or there, until you say yes.", MID)],
        keys="↵ Let's go    q Quit")


def which(ui, st):
    ms = machines.all()
    while True:
        try: st["machine"] = ms[ui.choose(None, "Which machine?", ["What are we setting up today?"], ["%-11s %s" % (m.NAME, m.WHAT) for m in ms],
                                          ["", ("Coming soon", MID), ""] + [("   " + x, MID) for x in machines.SOON])].id; return
        except Back: welcome(ui, st)


def make_disk(argv):
    """./install --disk iigs --from System.Disk.po --server 192.168.1.20 HandWare.po"""
    import argparse
    p = argparse.ArgumentParser(prog="./install", description="Makes a HandWare disk and nothing else.", formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="--from is\n" + "\n".join("  %-8s %s" % (m.id, m.DISK_FROM) for m in machines.all()))
    p.add_argument("--disk", required=True, choices=machines.HERE, metavar="MACHINE", help=" or ".join(machines.HERE))
    p.add_argument("--from", required=True, dest="source", metavar="IMAGE"); p.add_argument("--server", required=True, metavar="ADDRESS", help="where the HandWare server runs, like 192.168.1.20")
    p.add_argument("out"); a = p.parse_args(argv)
    if not server.valid_ip(a.server): p.error("%s is not an address" % a.server)
    try: machines.load(a.disk).disk(a.out, a.server, a.source)
    except Exception as e: sys.exit("Couldn't make it: %s" % e)
    print("%s is ready. It looks for the server at %s." % (a.out, a.server))


def update():
    if not os.path.exists(os.path.join(HOME, "config.env")): return print("HandWare isn't installed yet. Run ./install")
    st = load_state(); vpy = os.path.join(HOME, "venv", "bin", "python")
    subprocess.run([vpy, "-m", "pip", "install", "-q", "--disable-pip-version-check", "--upgrade"] + server.NEEDS)
    server.server_files(); server.offer_client()
    for m in machines.all():
        if not server.installed(m): continue
        print("%s: the server is running again." % m.NAME if server.start_server(m) else "%s: the server didn't start. See ~/.handware/logs" % m.NAME)
        print(m.update(st))


def uninstall():
    for label in [m.AGENT[0] for m in machines.all()] + ["com.handware.qdwebd"]:
        path = os.path.expanduser("~/Library/LaunchAgents/%s.plist" % label)
        subprocess.run(["launchctl", "bootout", "gui/%d" % os.getuid(), path], capture_output=True)
        if os.path.exists(path): os.remove(path)
    print("The server is stopped and won't start again. Your pages, settings and keys are still in ~/.handware; delete that folder to be rid of everything.")


def run(ui, st, preview):
    m = machines.get(st); ui.rail = m.RAIL; flow = m.FLOW
    i = 0 if preview else next((k for k, (name, _, _) in enumerate(flow) if name not in st["done"]), len(flow))
    if 0 < i < len(flow) and not preview and flow[0][0] in st["done"] and not ui.yes(
            None, "Welcome back", ["%s. You got as far as: %s." % (m.NAME, flow[i][2]), "", "Pick up there?"], yes="y Continue", no="n Start over"):
        i = 0; st["done"] = []
    back = False
    while i < len(flow):
        name, fn, _ = flow[i]
        if name in SHARED and name in st["done"] and not back and not preview: i += 1; continue        # done already, for another machine
        try:
            fn(ui, st)
            if name not in st["done"]: st["done"].append(name)
            if not preview: save_state(st)
            i += 1; back = False
        except Back:
            i = max(0, i - 1); back = True


def main(argv):
    if "--disk" in argv: return make_disk(argv)
    if "--update" in argv: return update()
    if "--uninstall" in argv: return uninstall()
    if "--playstation" in argv:
        ui = UI(); bad = []; server.install_play(ui, bad); sys.stdout.write("\x1b[0m\x1b[2J\x1b[H")
        return print("That didn't work. The story is in ~/.handware/logs/install.log" if bad else "Next: python3 playstation/pair.py")
    preview = argv[argv.index("--preview") + 1] if "--preview" in argv else None
    if preview:
        os.makedirs(preview, exist_ok=True); ui = UI(preview)
        welcome(ui, {}); which(ui, {})
        for m in machines.all(): run(ui, {"done": [], "machine": m.id}, True)
        return
    ui = UI(); st = load_state()
    try:
        ms = machines.all(); mine = [m for m in ms if m.FLOW[-1][0] in st["done"] or m.FLOW[-2][0] in st["done"]]
        if not st.get("machine") and not st["done"]: welcome(ui, st); which(ui, st)
        elif mine and all(n in st["done"] for n, _, _ in machines.get(st).FLOW):
            m = machines.get(st)
            k = ui.choose(None, "Welcome back", ["HandWare is set up for your %s. What would you like to do?" % " and your ".join(x.SHORT for x in mine)],
                          ["Change the server: key, weather, web, Plex, photos", "Make a new disk for the %s" % m.SHORT, "Set up another machine", "Everything, from the start"])
            if k == 3: st = {"done": []}; which(ui, st)
            elif k == 2: which(ui, st); st["done"] = [n for n in st["done"] if n in SHARED or n not in [f[0] for f in machines.get(st).FLOW]]
            else:
                try: dict((n, f) for n, f, _ in m.FLOW)[("server", m.FLOW[-2][0])[k]](ui, st)
                except Back: pass
        run(ui, st, None)
    except (Quit, KeyboardInterrupt):
        save_state(st)
        sys.stdout.write("\x1b[0m\x1b[2J\x1b[HSee you soon. Run ./install to pick up where you left off.\n")
        return
    save_state(st); sys.stdout.write("\x1b[0m\x1b[2J\x1b[H")


if __name__ == "__main__":
    main(sys.argv[1:])
