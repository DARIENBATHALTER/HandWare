#!/usr/bin/env python3
"""nfntdump.py -- pull bitmap fonts (FOND -> NFNT) out of a MacBinary System file.

Writes qd/fonts/<family>-<size>.json: {"family","size","ascent","descent",
"leading","widths":{char:advance}, "glyphs":{char:[rowstrings]}} -- the real
QuickDraw metrics HandWare's typesetter and printer twin need."""
import json, struct, sys, os

def macbinary_forks(data):
    nlen = data[1]; name = data[2:2+nlen].decode("mac_roman", "replace")
    dlen, rlen = struct.unpack(">II", data[83:91])
    doff = 128; roff = 128 + ((dlen + 127) & ~127)
    return name, data[doff:doff+dlen], data[roff:roff+rlen]

def resources(rf):
    """{type: {id: (name, bytes)}} from a raw resource fork."""
    data_off, map_off = struct.unpack(">II", rf[:8])
    m = rf[map_off:]
    type_list_off, name_list_off = struct.unpack(">HH", m[24:28])
    ntypes = struct.unpack(">H", m[type_list_off:type_list_off+2])[0] + 1
    out = {}
    p = type_list_off + 2
    for _ in range(ntypes):
        rtype = m[p:p+4].decode("mac_roman"); n = struct.unpack(">H", m[p+4:p+6])[0] + 1
        ref_off = struct.unpack(">H", m[p+6:p+8])[0]; p += 8
        q = type_list_off + ref_off
        d = {}
        for _ in range(n):
            rid = struct.unpack(">h", m[q:q+2])[0]
            name_off = struct.unpack(">h", m[q+2:q+4])[0]
            doff = struct.unpack(">I", b"\0" + m[q+5:q+8])[0]
            name = ""
            if name_off != -1:
                nl = m[name_list_off+name_off]
                name = m[name_list_off+name_off+1:name_list_off+name_off+1+nl].decode("mac_roman", "replace")
            dlen = struct.unpack(">I", rf[data_off+doff:data_off+doff+4])[0]
            d[rid] = (name, rf[data_off+doff+4:data_off+doff+4+dlen])
            q += 12
        out[rtype] = d
    return out

def parse_nfnt(b):
    (fontType, firstChar, lastChar, widMax, kernMax, nDescent, fRectWidth, fRectHeight,
     owTLoc, ascent, descent, leading, rowWords) = struct.unpack(">HHHhhhHHHhhhH", b[:26])
    rowbytes = rowWords * 2
    bitmap = b[26:26 + rowbytes * fRectHeight]
    n = lastChar - firstChar + 3
    loc_off = 26 + rowbytes * fRectHeight
    loc = struct.unpack(">%dH" % n, b[loc_off:loc_off + 2*n])
    ow_off = loc_off + 2 * n                  # owTable directly follows locTable
    ow = struct.unpack(">%dH" % (n - 1), b[ow_off:ow_off + 2*(n - 1)])  # one fewer than loc
    widths, glyphs = {}, {}
    for i in range(lastChar - firstChar + 1):
        c = firstChar + i
        if ow[i] == 0xFFFF: continue
        width = ow[i] & 0xFF
        x0, x1 = loc[i], loc[i+1]
        rows = []
        for y in range(fRectHeight):
            row = bitmap[y*rowbytes:(y+1)*rowbytes]
            bits = "".join("#" if (row[x >> 3] >> (7 - (x & 7))) & 1 else "." for x in range(x0, x1))
            rows.append(bits)
        ch = bytes([c]).decode("mac_roman", "replace")
        widths[ch] = width
        glyphs[ch] = {"offset": (ow[i] >> 8) + kernMax, "rows": rows}
    return {"ascent": ascent, "descent": descent, "leading": leading,
            "height": fRectHeight, "widMax": widMax, "widths": widths, "glyphs": glyphs}

def strikes(res, want):
    """(family, size, font) for every plain strike in `want` that these resources hold"""
    nfnts = res.get("NFNT", {}); fonts = res.get("FONT", {})
    for fid, (fname, fb) in res.get("FOND", {}).items():
        if fname not in want: continue
        # FOND: header 52 bytes; association table at offset 52: count-1 (word), then (size, style, id) triples
        n = struct.unpack(">h", fb[52:54])[0] + 1
        for i in range(n):
            size, style, rid = struct.unpack(">hhh", fb[54+6*i:60+6*i])
            src = nfnts.get(rid) or fonts.get(rid)
            if style != 0 or size not in want[fname] or not src: continue
            f = parse_nfnt(src[1])
            f.update(family=fname, size=size)
            yield fname, size, f

def main(path, outdir, want):
    _name, _df, rf = macbinary_forks(open(path, "rb").read())
    for fname, size, f in strikes(resources(rf), want):
        out = os.path.join(outdir, "%s-%d.json" % (fname.lower().replace(" ", ""), size))
        json.dump(f, open(out, "w"))
        print("%-10s %2dpt  asc %2d desc %2d lead %d  glyphs %3d -> %s" % (fname, size, f["ascent"], f["descent"], f["leading"], len(f["glyphs"]), out))

WANT = {"Chicago": {12}, "Geneva": {9, 10, 12, 14, 18}, "Monaco": {9, 12},
        "New York": {9, 10, 12, 14, 18, 24}, "Times": {9, 10, 12, 14, 18, 24},
        "Helvetica": {9, 10, 12, 14, 18, 24}, "Courier": {9, 10, 12}, "Palatino": {10, 12, 14, 18}}

if __name__ == "__main__":
    for path in sys.argv[2:]:
        main(path, sys.argv[1], WANT)
