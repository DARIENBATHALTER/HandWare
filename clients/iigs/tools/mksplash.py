#!/usr/bin/env python3
"""Pack splash.png into IIgs SHR, reserving palette entries for stars."""
from pathlib import Path
import os
os.chdir(Path(__file__).resolve().parent.parent)
import numpy as np, struct
from PIL import Image

im = Image.open('splash.png').convert('RGB')
assert im.size == (320, 200), "splash.png must be 320 x 200"
W,H = im.size                                 # 320x200
px = np.asarray(im, dtype=np.int32)           # H x W x 3, 0..255
def snap12(rgb): return (rgb[...,0]//17, rgb[...,1]//17, rgb[...,2]//17)  # 0..15 nibbles

pixels = np.zeros((H, W), dtype=np.uint8)     # palette index per pixel
palettes = []                                 # 16 bands x 16 colors (0x0RGB)
BLACK, WHITE = 0x000, 0xFFF

for band in range(16):
    rows = [y for y in range(H) if (y*16)//H == band]
    if not rows:
        palettes.append([0]*16); continue
    sub = px[rows]                            # rB x W x 3
    flat = sub.reshape(-1,3)
    lum = flat[:,0]*0.30+flat[:,1]*0.59+flat[:,2]*0.11
    is_blk = lum < 40
    is_wht = lum > 220
    mid = flat[~is_blk & ~is_wht]
    # median-cut the mid colours to <=14 via PIL quantize
    cols = [ (0,0,0) ]                        # index 0 = black
    if len(mid) > 0:
        mi = Image.fromarray(mid.reshape(-1,1,3).astype('uint8'),'RGB').quantize(colors=12, method=Image.MEDIANCUT)
        pal = (mi.getpalette() or [])
        for i in range(min(14, len(pal)//3)):
            cols.append((pal[i*3],pal[i*3+1],pal[i*3+2]))
    while len(cols) < 13: cols.append((0,0,0))
    cols = cols[:13] + [(0x66,0x66,0x66),(0xAA,0xAA,0xAA),(0xFF,0xFF,0xFF)]  # 13,14,15 = star fade ramp
    cols12 = [ ((r//17)<<8)|((g//17)<<4)|(b//17) for (r,g,b) in cols ]
    palettes.append(cols12)
    # assign each pixel in this band to nearest palette colour (in snapped 12-bit space)
    pal_rgb = np.array([[ (c>>8)&15, (c>>4)&15, c&15 ] for c in cols12], dtype=np.int32)  # 16x3
    for y in rows:
        row = px[y]                          # W x 3
        r12 = np.stack([row[:,0]//17, row[:,1]//17, row[:,2]//17], axis=1)  # W x 3
        lumy = row[:,0]*0.30+row[:,1]*0.59+row[:,2]*0.11
        d = ((r12[:,None,:]-pal_rgb[None,:,:])**2).sum(2)  # W x 16
        idx = d.argmin(1).astype(np.uint8)
        idx[lumy<40]=0                        # force blacks -> index 0 (star mask)
        idx[lumy>220]=15                       # force whites -> index 15
        pixels[y]=idx

# pack: pixels 4bpp (2/byte, high nibble = left), SCB per row = band, palette LE
out = bytearray(32768)
for y in range(H):
    for x in range(0, W, 2):
        hi = pixels[y,x] & 0xF; lo = pixels[y,x+1] & 0xF
        out[y*160 + x//2] = (hi<<4)|lo
for y in range(H):
    out[0x7D00 + y] = (y*16)//H              # 320-mode SCB = band index (bit7=0)
for band in range(16):
    for i in range(16):
        struct.pack_into("<H", out, 0x7E00 + band*32 + i*2, palettes[band][i] & 0x0FFF)
open('splash.shr','wb').write(out)
# preview PNG
prev = Image.new("RGB",(W,H))
pp = prev.load()
for y in range(H):
    band=(y*16)//H
    for x in range(W):
        c=palettes[band][pixels[y,x]]
        pp[x,y]=(((c>>8)&15)*17,((c>>4)&15)*17,(c&15)*17)
prev.resize((W*2,H*2),Image.NEAREST).save('build/splash-preview.png')
# star-mask preview (index 0 areas = where stars fly)
mask=Image.new("RGB",(W,H))
mp=mask.load()
for y in range(H):
    for x in range(W):
        mp[x,y]=(0,0,80) if pixels[y,x]==0 else (200,200,200)
mask.resize((W*2,H*2),Image.NEAREST).save('build/splash-mask.png')
print("wrote splash.shr; index0(black) pixels:", int((pixels==0).sum()), "of", W*H)
