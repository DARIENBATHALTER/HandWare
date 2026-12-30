"""photos.py FOLDER -- the slideshow out of a folder of photos: dithered here for the Mac, small and in
color for the others. Kept in ~/.handware."""
import os, shutil, subprocess, sys, tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "qd"))
import qdslideshow as s

src = sys.argv[1]; quiet = lambda *a: None
with tempfile.TemporaryDirectory() as d:
    names = sorted(f for f in os.listdir(src) if f.lower().endswith((".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".heic")) and not f.startswith("."))[:20]
    for f in names:                                                 # an iPhone's pictures, too
        if f.lower().endswith(".heic"): subprocess.run(["sips", "-s", "format", "jpeg", os.path.join(src, f), "--out", os.path.join(d, f + ".jpg")], capture_output=True)
        else: shutil.copyfile(os.path.join(src, f), os.path.join(d, f))
    if not names: sys.exit("There are no photos in " + src)
    os.makedirs(os.path.dirname(s.HOME_PATH), exist_ok=True)
    s.build_slides(d, log=quiet)
    s.build_slides(d, out_path=s.FULL_PATH, max_w=s.FULL_MAX_W, max_h=s.FULL_MAX_H, log=quiet)
    s.build_home(d)
    from PIL import Image, ImageOps                                 # and in color, for the machines that have it
    color = os.path.join(os.path.dirname(s.HOME_PATH), "..", "photos"); shutil.rmtree(color, ignore_errors=True); os.makedirs(color)
    for i, f in enumerate(sorted(os.listdir(d))):
        im = ImageOps.exif_transpose(Image.open(os.path.join(d, f))).convert("RGB"); im.thumbnail((1280, 1280)); im.save(os.path.join(color, "%02d.jpg" % i), quality=88)
print("%d photos" % s.count())
