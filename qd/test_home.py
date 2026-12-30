"""v23: the Portrait home, the taskbar and the Library cards, clicked like the SE does."""
import time
import unittest
from unittest import mock

import qdserver
import qdslideshow
import qdwm
import shelf

SHELF = [{"name": "e%d" % i, "title": "Entry %d" % i, "mode": "agent", "created_at": time.time() - i * 86400 * 3,
          "spec": {"title": "The Long Title of Entry Number %d" % i, "kicker": "Shelf", "design": {"face": "deco"}, "sections": []}}
         for i in range(14)]


class Screens(unittest.TestCase):
    def setUp(self):
        photo = {"op": "blit", "w": 184, "h": 207, "rows": bytes(24 * 207), "image": 1}
        for p in (mock.patch.object(shelf, "load_manifests", lambda log=None: SHELF), mock.patch.object(qdserver.HomeApp, "WEATHER", False),
                  mock.patch.object(qdslideshow, "home_slide", lambda i: dict(photo)), mock.patch.object(qdslideshow, "slide", lambda i: None)):
            p.start()
            self.addCleanup(p.stop)

        class Stub(qdserver.App):
            chrome = "canvas"

            def __init__(self, n):
                self.name, self.title = n, n.title()

            def start(self):
                return {}

            def render(self, st):
                return [{"op": "clear"}]
        apps = {n: Stub(n) for n in ("music", "chat", "slides", "weather", "e0", "e2", "e6")}
        apps.update(home=qdserver.HomeApp(), open=qdserver.OpenApp())
        s = self.s = qdserver.Session(apps=apps)
        s.handle_line("HELLO 22 macmidi fast\n")
        s.switch("home")
        for _ in range(4):
            s.handle_line("POLL\n")

    def tap(self, x, y):
        self.s.handle_line("CLICK %d %d\n" % (x, y))
        return self.s.focus

    def home(self):
        """Palmer's glove, then Home in the menu it opens."""
        self.tap(20, 311)
        return self.menu("Home")

    def menu(self, word):
        self.assertTrue(self.s.menu_up)
        t = [c for c in self.s.dl if c["op"] == "text" and c["s"] == word and c.get("font") == "chicago"][-1]
        return self.tap(t["x"] + 5, t["y"] - 4)

    def test_start_menu(self):
        s = self.s
        self.assertEqual(s.open, ["home"])
        self.tap(20, 311)                                       # the glove is there with nothing open
        self.assertTrue(s.menu_up)
        self.assertFalse([c for c in s.dl if c["op"] == "field"])       # the Mac would draw its caret over the menu
        first = [h["id"] for h in s.hits][:6]
        self.assertEqual(first, [qdwm.MENU_BASE + i for i in range(6)])  # the Mac takes the first button under a click
        self.assertEqual(self.tap(400, 100), "home")            # elsewhere: only away
        self.assertFalse(s.menu_up)
        self.assertTrue([c for c in s.dl if c["op"] == "field"])
        for word, app in (("Library", "open"), ("Music", "music"), ("Palmer", "chat"), ("Weather", "weather"), ("Photographs", "slides"), ("Home", "home")):
            self.tap(20, 311)
            self.assertEqual(self.menu(word), app)
            self.assertFalse(s.menu_up)
        self.tap(20, 311); self.tap(20, 311)                    # the glove again closes it
        self.assertFalse(s.menu_up)
        self.tap(20, 311); s.handle_line("KEY 97\n")            # so does any key, which goes nowhere else
        self.assertFalse(s.menu_up)
        self.assertFalse(s.states["home"].get("req"))
        self.tap(20, 311); s.handle_line("POLL\n")
        self.assertTrue(s.menu_up)                              # the clock may tick behind it

    def test_home_doors_photo_and_weather(self):
        for (x, y), there in (((320, 275), "open"), ((392, 275), "music"), ((464, 275), "chat"), ((400, 100), "slides"), ((60, 150), "weather")):
            self.assertEqual(self.tap(x, y), there)
            self.assertEqual(self.home(), "home")               # Palmer's glove, then Home

    def test_placeholder_gives_way_to_typing(self):
        said = lambda: [c.get("s") for c in self.s.apps["home"].render(self.s.states["home"]) if c["op"] == "text"]
        self.assertIn("Ask for anything...", said())
        self.tap(100, 260)
        self.s.handle_line("TYPE 0 bees\n")
        self.assertNotIn("Ask for anything...", said())

    def test_close_box_closes_only_its_tab(self):
        self.tap(392, 275)
        self.home()
        self.tap(464, 275)
        self.assertEqual(self.s.open, ["home", "music", "chat"])
        box = [h for h in self.s.hits if h["id"] == qdwm.TAB_CLOSE_BASE + 1][0]
        self.assertEqual(self.tap(box["x"] + 8, box["y"] + 8) if "x" in box else self.tap(box["rect"][0] + 8, box["rect"][1] + 8), "chat")
        self.assertEqual(self.s.open, ["home", "chat"])

    def test_library_cards_open_page_and_manage(self):
        self.tap(320, 275)
        self.assertEqual(self.tap(60, 90), "e0")                # newest first
        self.home(), self.tap(320, 275)
        self.tap(470, 280)                                      # Next
        self.assertEqual(self.tap(60, 90), "e6")
        self.home(), self.tap(320, 275)
        self.tap(140, 280)                                      # List
        self.assertTrue(self.s.state.get("_manage"))
        self.tap(24, 74), self.tap(24, 90)                      # check boxes stay on the list
        self.assertEqual(self.s.state["_checked"], frozenset(["e0", "e1"]))
        self.tap(300, 280)                                      # Delete 2 asks first
        self.assertTrue(self.s.state.get("_confirming"))
        self.tap(350, 284)                                      # Cancel
        self.assertFalse(self.s.state.get("_confirming"))
        self.assertEqual(self.tap(200, 106), "e2")              # a title opens
        self.home(), self.tap(320, 275)
        self.assertTrue(self.s.state.get("_manage"))            # and the list is still a list
        self.tap(140, 280)                                      # Cards
        self.assertFalse(self.s.state.get("_manage"))
        self.assertFalse(self.s.state["_checked"])

    def test_library_view_is_remembered(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            a = qdserver.OpenApp()
            a.VIEW_FILE = d + "/view"
            self.assertFalse(a._kept_view())
            a._keep_view(True)
            self.assertTrue(a._kept_view())
            a._keep_view(False)
            self.assertFalse(a._kept_view())

    def test_taskbar_always_fits(self):
        for n in range(1, 7):
            for t in ("M" * 60, "Tea", ""):
                names = ["home"] + ["a%d" % i for i in range(n - 1)]
                ops = qdwm.taskbar(names, names[-1], [t] * n, {"a0": {"status": "building"}}, True)
                right = max([c["x"] + c["w"] for c in ops if c["op"] == "button" and c["id"] != qdwm.TAB_MODIFY_ID])
                self.assertLessEqual(right, 512 - qdwm.MODIFY_W - 6)
                self.assertEqual(sum(c["op"] == "button" and qdwm.TAB_FOCUS_BASE <= c["id"] < qdwm.TAB_CLOSE_BASE for c in ops), n)


class Links(unittest.TestCase):
    SPEC = {"title": "The Monarch", "dek": "d", "design": {"cover": "quiet", "face": "playful"},
            "pictures": [{"article": "Monarch butterfly", "query": "monarch", "caption": "", "shape": "box"}],
            "sections": [{"head": "One", "body": "Millions lift off from milkweed fields in Canada and rest on oyamel firs far away. " * 9}],
            "links": [["milkweed fields", "Milkweed"], ["oyamel firs", "Abies religiosa"], ["not in the text", "Nowhere"]],
            "sources": "Monarch Watch, University of Kansas; Britannica"}

    def setUp(self):
        import qdagent
        import qdfolio
        self.f, self.spec = qdfolio, qdfolio.validate_spec(self.SPEC)
        app = self.app = qdagent.AgentApp.__new__(qdagent.AgentApp)
        app._client_version, app._client_gs, app._client_dark = 22, False, True
        app._set_pages, app._gallery, app.title = {}, {id(self.spec): [self.spec, []]}, "x"
        self.st = {"_folio": True, "_spec": self.spec, "_pi": 0, "_hist": [], "phase": None}

    def click(self, x, y, ident=None, label="", st=None):
        return self.app.on_event(st or self.st, {"kind": "click", "x": x, "y": y, "id": ident, "hit": {"label": label} if ident else None})

    def test_a_phrase_in_the_text_opens_its_article(self):
        spots = self.f.link_spots(self.app._folio(self.st), self.spec)[0]
        self.assertEqual({s[3] for s in spots}, {self.f.WIKI + "Milkweed", self.f.WIKI + "Abies_religiosa"})
        x, y, w, url = spots[0]
        got = self.click(x + w // 2, y - 3)
        self.assertEqual((got["goto"], got["_url"]), ("web", url))
        self.assertIsNone(self.click(508, 100).get("goto"))

    def test_sources_window(self):
        import qdproto
        up = self.click(0, 0, self.f.SOURCES_ID, "Sources")
        self.assertTrue(up["_src"])
        qdproto.validate(self.app.render(up))
        x, y, w, h = self.f._sources_box(self.spec)
        refs = self.f.references(self.spec)
        self.assertEqual([r[0] for r in refs][-2:], ["Monarch Watch, University of Kansas", "Britannica"])
        for i, r in enumerate(refs):
            self.assertEqual(self.click(x + 40, y + 34 + i * self.f.SRC_ROW, st=up)["_url"], r[2])
        self.assertTrue(self.click(x + 60, y + 8, st=up)["_src"])          # its title bar does nothing
        for px, py in ((x + 12, y + 9), (3, 3)):                            # close box, or anywhere outside
            self.assertFalse(self.click(px, py, st=up)["_src"])

    def test_missing_articles_are_dropped_and_redirects_followed(self):
        import qdresolve
        say = {"query": {"redirects": [{"from": "Milkweed", "to": "Asclepias"}],
                         "pages": {"1": {"title": "Asclepias"}, "2": {"title": "Abies religiosa"}, "-1": {"title": "Nowhere", "missing": ""}}}}
        with mock.patch.object(qdresolve, "_fetch_json", lambda u, t: say):
            self.f.check_links(self.spec)
        self.assertEqual([a for _, a in self.spec["links"]], ["Asclepias", "Abies religiosa"])
        self.assertEqual(self.f.validate_spec(self.spec)["links"], self.spec["links"])

    def test_web_tab_gets_the_address(self):
        import qdbrowser
        web = qdbrowser.BrowserApp(web=mock.Mock())
        web._open = lambda st, text, w=None: dict(st, opened=text)

        class Page(qdserver.App):
            chrome, name, title = "canvas", "page", "Page"
            def start(self): return {}
            def render(self, st): return [{"op": "clear"}]
            def on_event(self, st, ev): return dict(st, goto="web", _url="https://x.org/") if ev["kind"] == "click" else st
        s = qdserver.Session(apps={"home": qdserver.HomeApp(), "page": Page(), "web": web})
        s.handle_line("HELLO 22 macmidi fast\n")
        s.switch("page")
        s.handle_line("CLICK 100 100\n")
        self.assertEqual((s.focus, s.state["opened"]), ("web", "https://x.org/"))
        self.assertNotIn("_url", s.states["page"])


class Voices(unittest.TestCase):
    def test_the_voice_window_is_opaque_and_its_buttons_work(self):
        import qdmusic
        app = qdmusic.MusicApp()
        app._client_version, app._client_macmidi = 22, True
        app._bank_list = lambda: [("a%d.mid" % i, "Ff7 Song %d" % i, 60000) for i in range(12)]
        st = app.on_event(app.start(), {"kind": "click", "id": app.VOICE_ID})
        dl = app.render(st)
        sheet = max(i for i, c in enumerate(dl) if c["op"] == "blit")
        voices = [i for i, c in enumerate(dl) if c["op"] == "button" and app.VOICE_BASE <= c["id"] < app.VOICE_BASE + 6]
        self.assertEqual(len(voices), 6)
        self.assertLess(sheet, min(voices))
        self.assertFalse(any(dl[sheet]["rows"]))
        st = app.on_event(st, {"kind": "click", "id": app.VOICE_BASE + 3})
        self.assertEqual((st["voice"], st["voice_menu"]), (3, False))



class AskBox(unittest.TestCase):
    def test_round_box_only_for_clients_that_draw_it(self):
        import qdproto, qdserver
        for tag, want in (("fast tune grow", (34, 2, 1)), ("fast tune", (58, 4, None))):
            s = qdserver.Session(apps={"home": qdserver.HomeApp()}); s.handle_line("HELLO 23 macmidi %s\n" % tag); s.switch("home")
            f = [c for c in qdproto.decode(s.frame()[2:]) if c["op"] == "field"][0]
            self.assertEqual((f["h"], f["rows"], f.get("grow")), want)

    def test_photo_corners(self):
        import qdskin
        pic = {"w": 208, "h": 234, "rows": b"\x55" * (26 * 234)}
        for dark, ink in ((True, 1), (False, 0)):
            r = qdskin.round_corners(pic, 8, dark); px = lambda x, y: r[y * 26 + (x >> 3)] >> (7 - (x & 7)) & 1
            self.assertEqual([px(x, y) for x, y in ((0, 0), (207, 0), (0, 233), (207, 233))], [ink] * 4)
            self.assertEqual(r[26 * 8:26 * 226], pic["rows"][26 * 8:26 * 226])


if __name__ == "__main__":
    unittest.main()
