"""VGMusic browsing and background jobs, shared by the GS and Macintosh UI."""
import os
import qdgen_async
import qdvgmusic

FIND = 46
LIBRARY = 47
BACK = 48
SEARCH = 49
QUERY = 50
DOWNLOAD = 51
GET_PLAY = 52
SORT = 53
BROWSE_VIEWS = ('platforms', 'games', 'tracks', 'detail', 'working')


def button(x, y, w, label, ident):
    return dict(op='button', x=x, y=y, w=w, h=24, label=label, id=ident)


def text(y, s, x=40):
    return dict(op='text', x=x, y=y, s=s, font='geneva')


class BrowserMixin:
    live = True

    def _job(self, state, action, worker, message):
        old = state.get('_job')
        holder, _ = qdgen_async.arm(None, lambda _: worker(), prev=old)
        return dict(state, view='working', _job=holder, job_action=action,
                    job_message=message, err=None, streaming=False, voice_menu=False)

    def _browser_rows(self, state):
        view = state.get('view')
        query = state.get('query', '').casefold()
        if view == 'platforms':
            return [(name, key) for name, key in qdvgmusic.PLATFORMS if query in name.casefold()]
        tracks = getattr(self, '_catalog', [])
        if view == 'games':
            games = sorted({t['game'] for t in tracks if query in t['game'].casefold() or query in t['title'].casefold() or query in t['arranger'].casefold()}, key=str.casefold)
            return [(g, g) for g in games]
        rows = [t for t in tracks if t['game'] == state.get('game') and (not query or query in (t['title']+' '+t['arranger']).casefold())]
        rows.sort(key=lambda t: ((t['arranger'] if state.get('sort_arranger') else t['title']).casefold(), t['title'].casefold()))
        return [(t['title'], t) for t in rows]

    def _render_browser(self, state, dl):
        view = state['view']
        dl.append(button(352, 44, 120, 'My Library', LIBRARY))
        if view == 'working':
            dl.extend([text(105, state.get('job_message', 'Working...')), text(135, 'Please wait...'), button(40,270,80,'Cancel',BACK)])
            return dl
        if view == 'detail':
            t = state['selected']
            dl.extend([text(83, t['game'][:52]), text(112, t['title'][:52]),
                       text(144, 'Sequenced by: '+(t['arranger'] or 'Uncredited')[:35]),
                       text(174, 'VGMusic  /  %d KB' % ((t['size']+1023)//1024))])
            if state.get('saved'): dl.append(text(207, 'Saved to your library.'))
            if state.get('err'): dl.append(text(232, state['err'][:55]))
            dl.extend([button(40,270,76,'Back',BACK), button(126,270,140,'Download',DOWNLOAD), button(280,270,192,'Download & Play',GET_PLAY)])
            return dl
        label = {'platforms':'VGMusic / Choose a platform', 'games': state.get('platform_name','')+' / Games', 'tracks':state.get('game','')}[view]
        dl.append(text(82,label[:55]))
        dl.append(dict(op='field', x=40,y=91,w=300,h=22,id=QUERY,s=state.get('query',''),focus=1,maxlen=60))
        dl.append(button(350,90,122,'Search',SEARCH))
        rows = self._browser_rows(state)
        page = min(state.get('browse_page',0), max(0,(len(rows)-1)//8))
        if rows:
            dl.append(dict(op='list',x=40,y=120,w=432,items=[label[:54] for label,_ in rows[page*8:page*8+8]]))
        else: dl.append(text(150,'No matches. Try another search.'))
        dl.append(text(261,'Page %d of %d  /  %d results' % (page+1,max(1,(len(rows)+7)//8),len(rows))))
        dl.extend([button(40,270,76,'Back',BACK),button(126,270,86,'Previous',self.PREV_ID),button(222,270,76,'Next',self.NEXT_ID)])
        if view == 'tracks': dl.append(button(308,270,164,'By title' if state.get('sort_arranger') else 'By arranger',SORT))
        return dl

    def _browser_event(self, state, event):
        kind, ident = event.get('kind'), event.get('id')
        view = state.get('view')
        if kind == 'click' and ident in (FIND, LIBRARY):
            qdgen_async.abandon(state.get('_job'))
            self._bank = None
            return dict(state, view='platforms' if ident == FIND else 'list', query='',browse_page=0,err=None,_job=None,voice_menu=False)
        if view not in BROWSE_VIEWS: return None
        if kind == 'key' and event.get('code') == 27: ident, kind = BACK, 'click'
        if kind == 'click' and ident == BACK:
            qdgen_async.abandon(state.get('_job'))
            dest = {'platforms':'list','games':'platforms','tracks':'games','detail':'tracks','working':'platforms'}[view]
            return dict(state,view=dest,query='',browse_page=0,_job=None,err=None)
        if view == 'working':
            if kind != 'poll': return state
            status, result = qdgen_async.poll(state.get('_job'), cap=180)
            if status == 'running': return state
            if status != 'done':
                qdgen_async.abandon(state.get('_job'))
                return dict(state,view='detail' if state.get('selected') else 'list',_job=None,err='Could not finish. Please try again.')
            action = state['job_action']
            state = dict(state,_job=None)
            if action == 'catalog':
                self._catalog = result
                return dict(state,view='games',query='',browse_page=0)
            self._bank = None
            if action == 'download_play': return self._begin(state,result)
            return dict(state,view='detail',saved=True)
        if view == 'detail':
            if kind == 'click' and ident in (DOWNLOAD, GET_PLAY):
                return self._job(state,'download_play' if ident == GET_PLAY else 'download',
                                 lambda: qdvgmusic.download(state['selected'],self._midi_dir()),'Downloading MIDI to the server...')
            return state
        if kind == 'key':
            code = event.get('code',0)
            query = state.get('query','')
            if code in (8,127): query=query[:-1]
            elif 32 <= code < 127 and len(query)<60: query+=chr(code)
            return dict(state,query=query,browse_page=0)
        if kind != 'click': return state
        if ident == QUERY or ident == SEARCH: return dict(state,browse_page=0)
        if ident == SORT: return dict(state,sort_arranger=not state.get('sort_arranger'),browse_page=0)
        rows=self._browser_rows(state)
        if ident in (self.PREV_ID,self.NEXT_ID):
            return dict(state,browse_page=max(0,min(max(0,(len(rows)-1)//8),state.get('browse_page',0)+(1 if ident==self.NEXT_ID else -1))))
        hit=event.get('hit') or {}
        if hit.get('kind') == 'list-row':
            index=hit.get('id',1000)-1000+state.get('browse_page',0)*8
            if not 0 <= index < len(rows): return state
            label,value=rows[index]
            if view == 'platforms':
                base=dict(state,platform=value,platform_name=label,selected=None)
                return self._job(base,'catalog',lambda: qdvgmusic.catalog(value),'Loading '+label+' catalog...')
            if view == 'games': return dict(state,view='tracks',game=value,query='',browse_page=0)
            return dict(state,view='detail',selected=value,saved=False,err=None)
        return state
