import unittest
import qdvoices as V


def on(t, n, c=0, v=100): return (t, "on", n, v, c)
def off(t, n, c=0): return (t, "off", n, 0, c)


class Voices(unittest.TestCase):
    def spans(self, ev):
        held, out = {}, []
        for t, o, n, _v, _p in V.arrange(sorted(ev, key=lambda e: (e[0], e[1] == "on"))):
            if o:
                self.assertNotIn(n, held)
                held[n] = t
                self.assertLessEqual(len(held), 4)
            else:
                out.append((held.pop(n), t, n))
        self.assertEqual(held, {})
        return out

    def test_held_melody_and_bass_survive_busy_accompaniment(self):
        ev = [on(0, 84, 0), off(4000, 84, 0), on(0, 36, 1), off(4000, 36, 1)]
        for t in range(0, 4000, 100):
            for n in (55, 60, 64, 67):
                ev += [on(t, n, 2), off(t + 90, n, 2)]
        got = self.spans(ev)
        self.assertIn((0, 4000, 84), got)
        self.assertIn((0, 4000, 36), got)
        self.assertGreater(len(got), 60)

    def test_drums_are_left_out(self):
        self.assertEqual(V.arrange([on(0, 38, 9), off(90, 38, 9)]), [])

    def test_unison_and_unfinished_notes(self):
        got = self.spans([on(0, 60, 0), on(100, 60, 1), off(200, 60, 1), off(900, 60, 0), on(1000, 62, 0)])
        self.assertIn((0, 900, 60), got)
        self.assertEqual(len(got), 2)


if __name__ == "__main__":
    unittest.main()
