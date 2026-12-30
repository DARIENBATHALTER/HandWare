"""VGMusic catalog adapter: cached HTML indexes, attributed on-demand downloads.

All network work runs in app worker threads. No LLM is needed to parse a table.
Only VGMusic HTTPS URLs are accepted, including every redirect.
"""
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from urllib.parse import urljoin, urlsplit, quote, unquote
from urllib.request import Request, build_opener, HTTPRedirectHandler

import qdmidi

ROOT = 'https://www.vgmusic.com/'
CACHE = Path(os.environ.get('SE_VGMUSIC_CACHE', '~/.handware/midi/.vgmusic')).expanduser()
TTL = 86400
MAX_INDEX = 8 * 1024 * 1024
MAX_MIDI = 2 * 1024 * 1024
_lock = threading.Lock()
# Platform paths from VGMusic's section menu (September 2026).
PLATFORMS = [('Super Nintendo', 'console/nintendo/snes'), ('3DO', 'console/3do/3do'), ('Amiga Computer', 'computer/commodore/amiga'), ('Amstrad CPC', 'computer/amstrad/amstradcpc'), ('Apple II', 'computer/apple/appleii'), ('Apple Macintosh', 'computer/apple/macintosh'), ('Arcade', 'other/miscellaneous/arcade'), ('Atari 2600', 'console/atari/2600'), ('Atari 7800', 'console/atari/7800'), ('Atari Computers', 'computer/atari/atari'), ('Atari Lynx', 'console/atari/lynx'), ('Colecovision', 'console/coleco/colecovision'), ('Commodore 64/128', 'computer/commodore/commodore'), ('Game Boy', 'console/nintendo/gameboy'), ('Gameboy Advance', 'console/nintendo/gba'), ('GameCube', 'console/nintendo/gamecube'), ('Magnavox Odyssey2', 'console/magnavox/odyssey2'), ('Mattel Intellivision', 'console/mattel/intellivision'), ('Medleys', 'other/miscellaneous/medley'), ('Microsoft DOS/Windows', 'computer/microsoft/windows'), ('MSX Computer', 'computer/miscellaneous/msx'), ('NEC PC-88', 'computer/nec/pc-88'), ('NEC PC-98', 'computer/nec/pc-98'), ('Nintendo', 'console/nintendo/nes'), ('Nintendo 3DS', 'console/nintendo/3ds'), ('Nintendo 64', 'console/nintendo/n64'), ('Nintendo DS', 'console/nintendo/ds'), ('Nintendo Switch', 'console/nintendo/switch'), ('Nintendo Wii', 'console/nintendo/wii'), ('Nintendo Wii U', 'console/nintendo/wiiu'), ('PC-FX', 'console/nec/pcfx'), ('Philips CD-i', 'console/philips/cd-i'), ('Piano Only', 'other/miscellaneous/piano'), ('Sega 32x', 'console/sega/32x'), ('Sega CD', 'console/sega/segacd'), ('Sega Dreamcast', 'console/sega/dreamcast'), ('Sega Game Gear', 'console/sega/gamegear'), ('Sega Genesis', 'console/sega/genesis'), ('Sega Master System', 'console/sega/master'), ('Sega Saturn', 'console/sega/saturn'), ('Sharp X68000', 'computer/sharp/x68000'), ('Sinclair Spectrum', 'computer/sinclair/spectrum'), ('Sony PlayStation', 'console/sony/ps1'), ('Sony PlayStation 2', 'console/sony/ps2'), ('Sony PlayStation 3', 'console/sony/ps3'), ('Sony PlayStation 4', 'console/sony/ps4'), ('Sony PlayStation Portable', 'console/sony/psp'), ('SuperGrafx', 'console/nec/sgx'), ('Tomy Tutor', 'computer/tomy/tutor'), ('Turbo Duo', 'console/nec/tduo'), ('TurboGrafx-16', 'console/nec/tg16'), ('VirtualBoy', 'console/nintendo/virtualboy'), ('Xbox', 'console/microsoft/xbox'), ('Xbox 360', 'console/microsoft/xbox360'), ('Xbox One', 'console/microsoft/xboxone')]


def safe_url(url):
    u = urlsplit(url)
    if u.scheme not in ('http', 'https') or u.hostname not in ('vgmusic.com', 'www.vgmusic.com') or u.port not in (None, 80, 443) or u.username or u.password:
        raise ValueError('Not a VGMusic URL')
    if not u.path.startswith('/music/') or '..' in unquote(u.path).split('/'):
        raise ValueError('Not a VGMusic archive path')
    return 'https://www.vgmusic.com' + quote(unquote(u.path), safe='/()_-.,~')


class Redirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, safe_url(newurl))


def fetch(url, limit):
    req = Request(safe_url(url), headers={'User-Agent': 'HandWare-MIDI/1.0 (personal catalog browser)'})
    with build_opener(Redirects()).open(req, timeout=20) as response:
        safe_url(response.url)
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError('Archive response is too large')
    return data


class IndexParser(HTMLParser):
    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base = base
        self.game = ''
        self.cells = None
        self.header = False
        self.href = None
        self.tracks = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'tr':
            self.cells, self.href = [], None
            self.header = 'gameheader' in a.get('class', '').split()
        elif tag in ('td', 'th') and self.cells is not None:
            self.cells.append('')  # old HTML intentionally omits closing td tags
        elif tag == 'a' and self.cells:
            href = a.get('href', '')
            if urlsplit(href).path.lower().endswith(('.mid', '.midi')):
                try: self.href = safe_url(urljoin(self.base, href))
                except ValueError: pass

    def handle_data(self, data):
        if self.cells:
            self.cells[-1] += data

    def handle_endtag(self, tag):
        if tag != 'tr' or self.cells is None:
            return
        cells = [' '.join(c.split()) for c in self.cells]
        if self.header and cells:
            self.game = cells[0]
        elif self.href and self.game and cells:
            size = re.search(r'\d+', cells[1] if len(cells) > 1 else '')
            self.tracks.append(dict(game=self.game, title=cells[0],
                                    arranger=cells[2] if len(cells) > 2 else '',
                                    size=int(size[0]) if size else 0, url=self.href))
        self.cells = None


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.tmp-')
    try:
        with os.fdopen(fd, 'w') as f: json.dump(value, f, ensure_ascii=True)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


def catalog(platform, fetcher=fetch):
    if platform not in dict((key, name) for name, key in PLATFORMS):
        raise ValueError('Unknown platform')
    url = ROOT + 'music/' + platform + '/'
    path = CACHE / (hashlib.sha256(url.encode()).hexdigest()[:20] + '.json')
    with _lock:  # coalesce concurrent sessions' first request
        saved = None
        try:
            saved = json.loads(path.read_text())
            if time.time() - saved['time'] < TTL: return saved['tracks']
        except (OSError, ValueError, KeyError): pass
        try:
            p = IndexParser(url)
            p.feed(fetcher(url, MAX_INDEX).decode('utf-8', 'replace'))
            if not p.tracks: raise ValueError('No tracks found in this archive')
            atomic_json(path, dict(time=time.time(), tracks=p.tracks))
            return p.tracks
        except Exception:
            if saved and saved.get('tracks'): return saved['tracks']
            raise


def download(track, directory, fetcher=fetch):
    url = safe_url(track['url'])
    key = hashlib.sha256(url.encode()).hexdigest()[:20]
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / ('vg-' + key + '.mid')
    if not dest.exists():
        data = fetcher(url, MAX_MIDI)
        if not data.startswith(b'MThd'): raise ValueError('Download is not a MIDI file')
        fd, tmp = tempfile.mkstemp(dir=directory, prefix='.midi-')
        try:
            with os.fdopen(fd, 'wb') as f: f.write(data)
            info = qdmidi.parse(tmp)
            if not info['events'] or not 0 < info['duration_ms'] <= 1800000:
                raise ValueError('MIDI has no playable notes or exceeds 30 minutes')
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)
    # Separate provenance from the MIDI's often-unhelpful embedded track name.
    atomic_json(dest.with_suffix('.json'), dict(track, source='VGMusic', filename=dest.name))
    return dest.name


def metadata(directory, filename):
    try: return json.loads((Path(directory) / filename).with_suffix('.json').read_text())
    except (OSError, ValueError): return {}
