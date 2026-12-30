"""The machines HandWare can be put on. Each is a module in this folder:

    id, NAME, WHAT      "iigs", "Apple IIGS", and a few words for the list
    SHORT, COLORS       how the shared pages speak of it: "your IIGS", "in color"
    PLAY_NEEDS          what PlayStation needs there, or ""
    RAIL                the steps along the top of the window
    FLOW                [(name, function(ui, st), step on the rail)]. "server" and "address" are the shared ones
    AGENT               its server: (label, command after the python, port to wait for)
    WEB_PAGES           True if it needs qdwebd.py for its web pages
    update(st)          after ./install --update: does what is left to do, and says what the person does
    disk(out, server, source)     makes its disk without asking anything: ./install --disk
    DISK_FROM           what `source` is, in a few words

A new machine is a new module and a name in HERE. Until then it stands in SOON."""
import importlib

HERE = ["mac68k", "iigs"]
SOON = ["Apple ][ and ][+", "Apple //e", "Apple //c", "IBM PC 286"]


def load(ident): return importlib.import_module("machines." + ident)
def all(): return [load(i) for i in HERE]
def get(st): return load(st.get("machine") or HERE[0])
