"""Regression checks for the GS MIDI player; no network or MIDI bank required."""
import struct
import unittest
from unittest.mock import patch

import qdmusic
import qdproto


class MusicTests(unittest.TestCase):
    def setUp(self):
        self.app = qdmusic.MusicApp()
        self.app._bank = [(str(i) + '.mid', 'Track ' + str(i), 10000) for i in range(15)]
        self.app._client_music2 = True
        self.app._loaded = '0.mid'
        self.app._dur = 10000
        self.app._events = [(0, 1, 60, 100, 0), (500, 0, 60, 0, 0), (5000, 1, 64, 90, 0)]

    def begin(self):
        with patch('qdmusic.time.time', return_value=100):
            return self.app._begin(self.app.start(), '0.mid')

    def test_voice_selection_preserves_playhead_and_roundtrips(self):
        self.app._client_voices = True
        state = self.begin()
        state = self.app.on_event(state, {'kind': 'click', 'id': self.app.VOICE_ID})
        self.assertTrue(state['voice_menu'])
        notes = next(c for c in self.app.render(state) if c['op'] == 'notes')
        self.assertEqual(notes['duration'], 0)
        state = self.app.on_event(state, {'kind': 'click', 'id': self.app.VOICE_BASE + 5})
        self.assertEqual(state['voice'], 5)
        self.assertEqual(state['pidx'], 3)
        notes = next(c for c in qdproto.decode(qdproto.encode(self.app.render(state), qdproto.MODE_STREAM)) if c['op'] == 'notes')
        self.assertEqual(notes['voice'], 5)
        self.assertEqual(notes['data'], b'')
        self.assertEqual(notes['start'], 0)
        self.assertEqual(notes['duration'], 10000)

    def test_voice_popup_uses_client_supported_text(self):
        for gs in (False, True):
            self.app._client_gs = gs
            dl = []
            self.app._voice_selector({'voice_menu': True, 'voice': 2}, dl)
            decoded = qdproto.decode(qdproto.encode(dl))
            heading = next(op for op in decoded if op.get('s') == 'Choose a voice')
            self.assertEqual(heading['op'], 'itext' if gs else 'text')
            self.assertEqual(len([op for op in dl if self.app.VOICE_BASE <= op.get('id', 0) < self.app.VOICE_BASE + 6]), 6)

    def test_taskbar_fits_se_below_menu_bar(self):
        import qdwm
        for gs in (False, True):
            for status in ('building', 'failed', 'ready'):
                ops = qdwm.tabstrip(['home', 'music'], 'music', ['Home', 'MIDI'],
                    builds={'music': {'status': status}}, modifiable=True, gs=gs)
                self.assertEqual(ops[0]['y'], 318 if gs else 300)
                for op in ops:
                    self.assertLessEqual(op['y'] + op.get('h', 0) + (0 if gs else 20), 342)
                self.assertTrue(any(op.get('id') == qdwm.TAB_MODIFY_ID for op in ops))

    def test_weather_recovers_after_failed_initial_request(self):
        import qdserver
        home = qdserver.HomeApp()
        failed = {'error': RuntimeError('offline')}
        good = {'result': {'temp': 82, 'icon': 'wi:day-sunny'}}
        with patch('qdserver.time.time', return_value=100), patch('qdserver.qdslideshow.count', return_value=0):
            home._weather_arm = lambda _: failed
            state = home._tick(home.start())
            self.assertIsNone(state['_wx_job'])
            self.assertEqual(state['_wx_next'], 130)
            self.assertTrue(failed['abandoned'])
        with patch('qdserver.time.time', return_value=131), patch('qdserver.qdslideshow.count', return_value=0):
            home._weather_arm = lambda _: good
            state = home._tick(state)
            state = home._tick(state)
            self.assertEqual(state['wx']['temp'], 82)
            self.assertEqual(state['_wx_next'], 731)
            state['_wx_job'] = {'error': RuntimeError('offline again')}
            self.assertEqual(home._tick(state)['wx']['temp'], 82)

    def test_timed_batch_and_poll(self):
        state = self.begin()
        self.assertEqual(state['_emit_data'], struct.pack('>HBBHBBHBB', 0, 188, 100, 500, 60, 0, 4500, 192, 90))
        self.assertEqual(state['_emit_start'], 1)
        qdproto.encode(self.app.render(state), qdproto.MODE_STREAM)
        with patch('qdmusic.time.time', return_value=102):
            state = self.app.on_event(state, {'kind': 'poll'})
        self.assertEqual(state['_emit_start'], 0)
        self.assertEqual(state['_emit_data'], b'')

    def test_loop_does_not_replay_notes(self):
        state = self.app.on_event(self.begin(), {'kind': 'click', 'id': self.app.LOOP_ID})
        self.assertTrue(state['loop'])
        self.assertFalse(next(c for c in self.app.render(state) if c['op'] == 'notes')['data'])

    def test_stop_and_end_clear_streaming(self):
        state = self.app.on_event(self.begin(), {'kind': 'click', 'id': self.app.STOP_ID})
        self.assertFalse(state['streaming'])
        self.assertEqual(state['view'], 'list')
        with patch('qdmusic.time.time', return_value=111):
            state = self.app.on_event(self.begin(), {'kind': 'poll', 'music_ms': 11000})
        self.assertFalse(state['streaming'])
        notes = [c for c in self.app.render(state) if c["op"] == "notes"]
        self.assertEqual(notes[0]["last"], 1)

    def test_pages_fit_and_select_correct_track(self):
        state = self.app.on_event(self.app.start(), {'kind': 'click', 'id': self.app.NEXT_ID})
        self.assertEqual(state['page'], 1)
        rows = next(c for c in self.app.render(state) if c['op'] == 'list')
        self.assertEqual(len(rows['items']), 7)
        self.assertLess(rows['y'] + 16 * len(rows['items']) + 2, qdmusic.BTN_Y)
        with patch.object(self.app, '_begin', return_value={}) as begin:
            self.app.on_event(state, {'kind': 'click', 'hit': {'kind': 'list-row', 'id': 1000}})
        self.assertEqual(begin.call_args.args[1], '8.mid')

    def test_dense_batch_is_bounded_without_losing_cursor(self):
        self.app._events = [(0, 1, 60, 100, 0)] * 400
        state = self.begin()
        self.assertEqual(state['pidx'], qdmusic.MAX_BATCH)
        self.assertEqual(len(state['_emit_data']), 4 * qdmusic.MAX_BATCH)


    def test_packets_keep_the_player_structure_stable(self):
        import qdserver
        state = self.begin()
        first = self.app.render(state)
        state = self.app.on_event(state, {'kind': 'poll', 'music_ms': 1234})
        second = self.app.render(state)
        self.assertTrue(qdserver.same_structure(first, second))
        self.assertFalse(any(c['op'] == 'window' for c in second))
        self.assertEqual(self.app.chrome, 'canvas')
        self.assertEqual(qdserver.parse_event('POLL 1234')['music_ms'], 1234)
        encoded = qdproto.encode(second, qdproto.MODE_STREAM)
        decoded = qdproto.decode(encoded)
        self.assertEqual(next(c for c in decoded if c["op"] == "notes")["duration"], 10000)

    def test_older_client_gets_no_extended_notes_header(self):
        self.app._client_music2 = False
        self.assertNotIn('duration', next(c for c in self.app.render(self.begin()) if c['op'] == 'notes'))

    def test_home_icon_uses_the_home_palette_and_face_slot(self):
        import qdserver, qdgs
        class Home:
            name = 'home'
            title = 'Home'
            chrome = 'canvas'
            _home_rainbow = False
            _home_theme = qdgs.theme_palette(qdgs.APPLE_COLORS[0]) * 4
            def start(self): return {}
            def enter(self, state): return state
            def render(self, state): return [{'op': 'clear'}]
        session = qdserver.Session(apps={'home': Home(), 'music': self.app})
        session.open.append('music')
        session.handle_line('HELLO 4 gs music2')
        wire = qdproto.decode(session.wire)
        icon = next(c for c in wire if c['op'] == 'cblit' and c['x'] > 0 and c['y'] >= 184)
        self.assertEqual(icon['palette'], Home._home_theme)
        pixels = [(b >> shift) & 3 for b in icon['rows'] for shift in (6, 4, 2, 0)]
        self.assertIn(2, pixels)
        self.assertNotIn(3, pixels)

    def test_wall_clock_cannot_run_ahead_of_client(self):
        self.app._events = [(i * 1000, 1, 60, 80, 0) for i in range(60)]
        state = self.begin()
        cursor = state['pidx']
        with patch('qdmusic.time.time', return_value=10000):
            state = self.app.on_event(state, {'kind': 'poll', 'music_ms': 0})
        self.assertEqual(state['pidx'], cursor)
        self.assertEqual(state['elapsed_ms'], 0)

if __name__ == '__main__':
    unittest.main()
