"""qdupdate.py -- v9.3 OTA self-update: HandWare streams its own successor.

The File menu's "Install Update..." opens this app. If the server holds a newer
client at ~/.handware/ota/HandWare.macbin, one click spools it to the SE's Flims
volume as an 'MBIN'-typed file; the v9.3+ client decodes the MacBinary onto
that volume's root after the close (forks + Finder info), and the Restart
button hands the machine to the fresh build via the launch op. Resume,
progress, and cancel all reuse the spool machinery the movie downloads proved.
"""
from __future__ import annotations

import binascii
import io
import os
import time

OTA_PATH = os.path.expanduser("~/.handware/ota/HandWare.macbin")
# v18 clients keep their server address in resource 'HWsv' (fixed width, see
# installer/stamp.py). When HW_SERVER_ADDR ("a.b.c.d" or "a.b.c.d:port") is set,
# every payload we hand out is stamped with it, so an update can never reset a
# Mac back to the build's default address. Unset = the file goes out untouched.
TAG, WIDTH = b"HWSRV=", 40


def _stamped(data):
    addr = os.environ.get("HW_SERVER_ADDR", "").strip()
    if not addr:
        return data
    host, _, port = addr.partition(":")
    body = ("%s:%s" % (host, port or "6510")).encode()
    new = TAG + body.ljust(WIDTH - len(TAG))
    if len(new) != WIDTH:
        return data
    buf = bytearray(data); i = buf.find(TAG)
    while i > 0:
        if buf[i - 1] == WIDTH and i + WIDTH <= len(buf):
            buf[i:i + WIDTH] = new
        i = buf.find(TAG, i + 1)
    return bytes(buf)


# v26: such a client is installed beside the running one, which cannot be replaced while it runs, and
# takes the name "HandWare" when it first starts (takeItsPlace in qdclient_net.c). Older ones cannot.
NEW_NAME = b"HandWare new"


def _named(data):
    if len(data) < 128 or bytes([len(NEW_NAME)]) + NEW_NAME not in data[128:]:
        return data
    h = bytearray(data[:128])
    h[1:65] = bytes([len(NEW_NAME)]) + NEW_NAME.ljust(63, b"\0")
    h[124:126] = binascii.crc_hqx(bytes(h[:124]), 0).to_bytes(2, "big")
    return bytes(h) + data[128:]


def payload():
    with open(OTA_PATH, "rb") as f:
        return _named(_stamped(f.read()))


def open_payload():
    """the staged client as a readable binary file object"""
    return io.BytesIO(payload())


def installed_name():
    """what the Mac is to start: the name in the payload's own header"""
    try:
        d = payload()
        return d[2:2 + d[1]].decode("mac_roman")
    except OSError:
        return "HandWare"


SPOOL_CHUNK = 14336
BACK_ID, INSTALL_ID, CANCEL_ID, LAUNCH_ID = 1, 2, 3, 4


class UpdateApp:
    name = "update"
    title = "Update"
    chrome = "canvas"
    live = False

    def start(self):
        return {"phase": "idle"}

    def close(self, state):
        f = (state or {}).get("_f")
        if f is not None:
            try:
                f.close()
            except Exception:
                pass
        return None

    # -- events ---------------------------------------------------------
    def on_event(self, state, event):
        kind = event.get("kind")
        phase = state.get("phase")
        if kind == "click":
            ident = event.get("id")
            if ident == BACK_ID:
                self.close(state)
                return dict(state, phase="idle", streaming=False, _f=None,
                            goto="home")
            if ident == INSTALL_ID and phase in ("idle", "done", "err"):
                try:
                    total = os.path.getsize(OTA_PATH)
                except Exception:
                    return dict(state, phase="err",
                                err="No update payload on the server.")
                return dict(state, phase="open", streaming=True, total=total,
                            sent=0, chunk=None, close_op=0, do_launch=0,
                            _f=None, err=None)
            if ident == CANCEL_ID and phase in ("open", "data"):
                self.close(state)
                return dict(state, phase="idle", streaming=False,
                            chunk=None, close_op=1, _f=None)
            if ident == LAUNCH_ID and phase == "done":
                return dict(state, do_launch=1)
            return state
        if kind == "spool":
            if phase != "open":
                return state
            total = int(state.get("total", 0))
            have = min(int(event.get("have", 0)), total)
            # an UPDATE must never trust a stale partial from an older payload:
            # only resume when the size still fits; otherwise restart from 0.
            if have >= total and total > 0:
                return dict(state, phase="done", streaming=False,
                            sent=have, close_op=1, _f=None)
            try:
                f = open_payload()
                f.seek(have)
            except Exception:
                return dict(state, phase="err", streaming=False,
                            err="Can't read the payload.", _f=None)
            return dict(state, phase="data", _f=f, sent=have,
                        chunk=None, close_op=0)
        if kind == "spoolerr":
            self.close(state)
            if phase == "done":               # v26: it all arrived, but could not take the old one's place
                return dict(state, phase="err", streaming=False, chunk=None, _f=None,
                            err="There was no room to install it.")
            return dict(state, phase="err", streaming=False, chunk=None,
                        _f=None, err="SE disk error -- update stopped.")
        if kind != "poll":
            return state
        if phase != "data":
            return dict(state, chunk=None)
        f = state.get("_f")
        if f is None:
            return dict(state, chunk=None)
        off = int(state.get("sent", 0))
        chunk = f.read(SPOOL_CHUNK)
        if not chunk:
            self.close(state)
            return dict(state, phase="done", streaming=False,
                        chunk=None, close_op=1, _f=None)
        sent = off + len(chunk)
        if sent >= int(state.get("total", 0)):
            self.close(state)
            return dict(state, phase="done", streaming=False,
                        chunk=chunk, dl_off=off, sent=sent,
                        close_op=1, _f=None)
        return dict(state, chunk=chunk, dl_off=off, sent=sent, close_op=0)

    # -- render (PURE) --------------------------------------------------
    def render(self, state):
        phase = state.get("phase")
        dl = [{"op": "clear"},
              {"op": "text", "x": 12, "y": 14, "s": "Software Update",
               "font": "chicago"},
              {"op": "invert", "x": 0, "y": 0, "w": 512, "h": 20}]
        y = 60
        if phase == "idle" or phase == "err":
            if os.path.exists(OTA_PATH):
                sz = os.path.getsize(OTA_PATH)
                when = time.strftime("%Y-%m-%d %H:%M",
                                     time.localtime(os.path.getmtime(OTA_PATH)))
                dl.append({"op": "text", "x": 24, "y": y, "font": "chicago",
                           "s": "A new HandWare is on the server."})
                dl.append({"op": "text", "x": 24, "y": y + 24, "font": "geneva",
                           "s": "%d KB, built %s" % (sz // 1024, when)})
                dl.append({"op": "button", "x": 24, "y": y + 48, "w": 130,
                           "h": 22, "label": "Install Update", "id": INSTALL_ID})
            else:
                dl.append({"op": "text", "x": 24, "y": y, "font": "chicago",
                           "s": "You're up to date."})
            if state.get("err"):
                dl.append({"op": "text", "x": 24, "y": y + 84,
                           "s": str(state["err"])[:50], "font": "geneva"})
        elif phase in ("open", "data"):
            total = max(1, int(state.get("total", 1)))
            sent = int(state.get("sent", 0))
            pct = min(100, sent * 100 // total)
            dl.append({"op": "text", "x": 24, "y": y, "font": "chicago",
                       "s": "Streaming the new HandWare..."})
            dl.append({"op": "text", "x": 24, "y": y + 24, "font": "geneva",
                       "s": "%d%%   (%d of %d KB)" % (pct, sent // 1024,
                                                      total // 1024)})
            dl.append({"op": "rect", "x": 24, "y": y + 44, "w": 464, "h": 14})
            if pct > 0:
                dl.append({"op": "invert", "x": 26, "y": y + 46,
                           "w": max(1, 460 * pct // 100), "h": 10})
            dl.append({"op": "button", "x": 24, "y": y + 76, "w": 74, "h": 22,
                       "label": "Cancel", "id": CANCEL_ID})
        elif phase == "done":
            dl.append({"op": "text", "x": 24, "y": y, "font": "chicago",
                       "s": "The new HandWare is on your disk."})
            dl.append({"op": "text", "x": 24, "y": y + 24, "font": "geneva",
                       "s": "Restart hands the Mac to the new build."})
            dl.append({"op": "button", "x": 24, "y": y + 48, "w": 204, "h": 22,
                       "label": "Restart into new HandWare", "id": LAUNCH_ID})
        dl.append({"op": "line", "x": 0, "y": 268, "x2": 511, "y2": 268})
        dl.append({"op": "button", "x": 16, "y": 272, "w": 60, "h": 22,
                   "label": "Back", "id": BACK_ID})
        # wire ops, transition-safe order: chunk -> close -> open
        chunk = state.get("chunk")
        if chunk:
            dl.append({"op": "spool", "phase": 1, "name": "",
                       "total": int(state.get("dl_off", 0)), "data": chunk})
        if state.get("close_op"):
            dl.append({"op": "spool", "phase": 2, "name": ""})
        if phase == "open":
            dl.append({"op": "spool", "phase": 0, "name": "HandWare.macbin",
                       "ftype": "MBIN", "creator": "HWre",
                       "total": int(state.get("total", 0))})
        if state.get("do_launch"):
            dl.append({"op": "launch", "name": installed_name(), "creator": "HWre"})
        return dl
