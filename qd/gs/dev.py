"""dev.py PORT [MEDIAPORT] [FILE] -- the H5 server on canned data, for the emulated IIgs (emu/run5.sh). Nothing real is
reached. With a media port, every song and every film is FILE (songs and films then really play)."""
import sys
import try_ as T
import gsserver

if len(sys.argv) > 3:
    import gsmedia
    st = gsmedia.Media(port=int(sys.argv[2]), public="192.168.1.50", bind="127.0.0.1").start()
    seen = lambda u: u.replace(":%s/" % sys.argv[2], ":6512/")            # as the IIgs sees it
    song, movie = st.song, st.movie
    st.song = lambda i, start=0: seen(song(sys.argv[3], start))
    gsserver.STATION = st
    gsserver.gsfilms.movie_url = lambda i: seen(movie(sys.argv[3]))
gsserver.serve(int(sys.argv[1]), "127.0.0.1", T.apps)
