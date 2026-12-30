import json
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import patch
import qdvgmusic as vg
import qdmusic
import qdproto
import qdserver
from qdmusicbrowser import FIND, GET_PLAY

HTML = '''<table><tr class="gameheader"><td colspan="5">Final Fantasy &amp; Friends</td></tr>
<tr><td><a href="theme.mid">Theme (2)</a><td>43 bytes<td>Arranger A<td><a href="/file/x.html">Comments</a></tr>
<tr><td><a href="https://evil.invalid/bad.mid">Bad</a><td>5<td>Bad</tr>
<tr class="gameheader"><td>Ys</td></tr><tr><td><a href="ys.mid">Town</a><td>99 bytes<td>Arranger B</tr></table>'''

def midi():
    track=b'\0\x90\x3c\x64\x60\x80\x3c\0\0\xff\x2f\0'
    return b'MThd'+struct.pack('>IHHH',6,0,1,96)+b'MTrk'+struct.pack('>I',len(track))+track

class VGTests(unittest.TestCase):
    def test_html_implicit_cells_and_attribution(self):
        p=vg.IndexParser(vg.ROOT+'music/console/nintendo/snes/');p.feed(HTML)
        self.assertEqual(len(p.tracks),2)
        self.assertEqual(p.tracks[0]['game'],'Final Fantasy & Friends')
        self.assertEqual(p.tracks[0]['arranger'],'Arranger A')
        self.assertEqual(p.tracks[1]['game'],'Ys')

    def test_cache_and_stale_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(vg,'CACHE',Path(tmp)):
            called=[]
            def fetch(url,limit):called.append(url);return HTML.encode()
            first=vg.catalog('console/nintendo/snes',fetch)
            self.assertEqual(first,vg.catalog('console/nintendo/snes',fetch))
            self.assertEqual(len(called),1)
            with patch.object(vg,'TTL',-1):
                def fail(*a):raise OSError('offline')
                self.assertEqual(first,vg.catalog('console/nintendo/snes',fail))

    def test_url_boundary(self):
        for url in ['https://evil.test/a.mid','https://www.vgmusic.com:99/music/a.mid','file:///etc/passwd','https://www.vgmusic.com/music/%2e%2e/x','https://user@www.vgmusic.com/music/a.mid']:
            with self.assertRaises(ValueError):vg.safe_url(url)

    def test_download_validate_atomic_duplicate_and_metadata(self):
        t=dict(url=vg.ROOT+'music/console/nintendo/snes/a.mid',game='Game',title='Theme',arranger='Person',size=40)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):vg.download(t,tmp,lambda *a:b'<html>Error</html>')
            self.assertEqual(list(Path(tmp).iterdir()),[])
            fn=vg.download(t,tmp,lambda *a:midi())
            self.assertEqual(Path(tmp,fn).read_bytes(),midi())
            self.assertEqual(vg.metadata(tmp,fn)['arranger'],'Person')
            self.assertEqual(vg.download(t,tmp,lambda *a: self.fail('downloaded twice')),fn)

    def test_browser_search_paging_and_all_views_validate(self):
        a=qdmusic.MusicApp();a._catalog=[dict(game='Game %02d'%i,title='Song',arranger='Person',size=99,url=vg.ROOT+'music/a.mid') for i in range(20)]
        st=a.on_event(a.start(),dict(kind='click',id=FIND))
        self.assertEqual(st['view'],'platforms')
        st=dict(st,view='games',query='Game 1')
        self.assertEqual(len(a._browser_rows(st)),10)
        st=a.on_event(st,dict(kind='click',id=a.NEXT_ID))
        self.assertEqual(st['browse_page'],1)
        st=a.on_event(st,dict(kind='click',hit={'kind':'list-row','id':1000}))
        self.assertEqual(st['game'],'Game 18')
        for view in ['platforms','games','tracks','detail','working']:
            qdproto.encode(a.render(dict(st,view=view,selected=a._catalog[0])))

    def test_se_full_buffer_not_wallclock_and_end_loop(self):
        a=qdmusic.MusicApp();a._client_macmidi=True;a._client_gs=False
        a._bank=[('a.mid','Theme',120000)];a._loaded='a.mid';a._dur=120000
        a._events=[(i*1000,1 if i%2==0 else 0,60,100,0) for i in range(120)]
        st=a._begin(a.start(),'a.mid')
        self.assertEqual(st['pidx'],120) # beyond the GS's 10 second lookahead
        self.assertFalse(st['streaming']);self.assertTrue(st['playing'])
        n=next(o for o in a.render(st) if o['op']=='notes')
        self.assertEqual(n['last'],1);self.assertEqual(n['duration'],120000)
        self.assertEqual(n['voice'],0)
        st=a.on_event(st,dict(kind='adone'));self.assertEqual(st['view'],'list')

    def test_long_rest_is_preserved(self):
        a=qdmusic.MusicApp();a._client_macmidi=True;a._loaded='a.mid';a._dur=120000
        a._events=[(120000,1,60,100,0)];a._bank=[]
        st=a._begin(a.start(),'a.mid')
        data=st['_emit_data'];self.assertEqual(sum(struct.unpack_from('>H',data,i)[0] for i in range(0,len(data),4)),120000)

    def test_capability_gates_notes(self):
        for hello,expected in [('HELLO 13 macmidi',True),('HELLO 13',False)]:
            a=qdmusic.MusicApp();a._bank=[]
            s=qdserver.Session(apps={'home':qdserver.HomeApp(),'music':a})
            s.handle_line(hello);s.handle_line('OPEN music')
            self.assertEqual(a._client_macmidi,expected)
            self.assertEqual(s.rejects,0)

if __name__=='__main__':unittest.main()
