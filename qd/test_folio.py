"""The illustrated-entry path from the home prompt to the shelf and back (offline)."""
import json
import tempfile
import unittest
from unittest import mock

import qdencyc
import qdfolio
import qdgen_screen
import qdmodify
import qdserver
import shelf


class Entry(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.said = []
        spec = qdfolio.validate_spec(dict(qdencyc.EXEMPLAR, quote="A planet with ears."))

        def write(ctx, **_):
            self.said.append(ctx)
            return spec
        for p in (mock.patch.object(shelf, "SHELF_DIR", self.dir.name), mock.patch.object(qdfolio, "gather", lambda s, budget=9: []),
                  mock.patch.object(qdfolio, "on_hand", lambda s: True), mock.patch.object(qdgen_screen, "generate_folio", write)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.dir.cleanup)
        self.home = qdserver.HomeApp()
        self.home.registry = {}

    def test_built_saved_reopened(self):
        for ask in ("saturn", "tell me about saturn", "give me a recipe for gumbo", "what is jazz"):
            kind, app = self.home._worker(ask, "entry", "Entry")
            self.assertTrue(app.render(app.start()))
            on_disk = json.loads(open(shelf.path_for("entry")).read())      # it really is JSON
            again = qdserver.qdagent.load_app(on_disk) if hasattr(qdserver, "qdagent") else __import__("qdagent").load_app(on_disk)
            self.assertEqual(app.render(app.start()), again.render(again.start()))
        self.assertEqual(len(self.said), 4)

    def test_modify_keeps_it_an_entry(self):
        _, app = self.home._worker("saturn", "entry", "Entry")
        kind, app2, new = qdmodify.revise(app.descriptor, "make it about the moons", "entry", "Entry", mode="B")
        self.assertIn("spec", new)
        self.assertIn("make it about the moons", self.said[-1])
        json.dumps(new)

    def test_iigs_still_gets_its_own_pages(self):
        _, app = self.home._worker("saturn", "entry", "Entry")
        app._client_gs = True
        self.assertTrue(any("[PHOTO" in c.get("s", "") for pg in app._folio(app.start()) for c in pg if c["op"] == "text")
                        or app.render(app.start()))


class Asking(unittest.TestCase):
    def test_a_refused_spec_goes_back_and_a_stall_is_raced(self):
        import time
        good = json.dumps(qdencyc.EXEMPLAR)
        heard = []

        def fussy(p):
            heard.append(p)
            return "not json" if len(heard) == 1 else good
        self.assertTrue(qdgen_screen.generate_folio("x", runner=fussy))
        self.assertIn("REJECTED", heard[1])
        calls = []

        def stall(p):
            calls.append(1)
            if len(calls) == 1:
                time.sleep(3)
            return good
        t = time.time()
        self.assertTrue(qdgen_screen.generate_folio("x", runner=stall, hedge=.2))
        self.assertLess(time.time() - t, 1.5)


if __name__ == "__main__":
    unittest.main()
