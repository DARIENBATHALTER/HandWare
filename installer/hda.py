"""hda.py -- build the user's HandWare disk for the BlueSCSI card.

Real Macs need a DEVICE image: a partition map and a SCSI driver in front of the HFS
volume. We don't ship Apple's driver. We borrow the front of the user's own boot disk
image (everything before its HFS partition: driver descriptor, partition map, driver),
append our HandWare volume (payload/handware_volume.hfs.gz), and patch the sizes.
Then the server address is stamped into the copy of HandWare inside it."""
import gzip, os, shutil, struct

import stamp

HERE = os.path.dirname(os.path.abspath(__file__))
PAYLOAD = os.path.join(HERE, "payload", "handware_volume.hfs.gz")
BS = 512


class DiskError(Exception):
    pass


def read_map(path):
    """-> (header_bytes, hfs_entry_block, hfs_start_block) from a device image"""
    with open(path, "rb") as f:
        ddr = f.read(BS)
        if ddr[:2] != b"ER":
            raise DiskError("%s isn't a device image (no driver descriptor). Pick your working boot disk." % os.path.basename(path))
        if struct.unpack(">H", ddr[2:4])[0] != BS:
            raise DiskError("unexpected block size in %s" % os.path.basename(path))
        entries = []
        b = 1
        while True:
            f.seek(b * BS); e = f.read(BS)
            if e[:2] != b"PM": break
            n, start, count = struct.unpack(">III", e[4:16])
            typ = e[48:80].split(b"\0")[0]
            entries.append((b, start, count, typ))
            b += 1
            if b > n: break
        hfs = [x for x in entries if x[3] == b"Apple_HFS"]
        if not hfs:
            raise DiskError("no Mac volume found in %s" % os.path.basename(path))
        drivers = [x for x in entries if x[3].startswith(b"Apple_Driver")]
        if not drivers:
            raise DiskError("%s has no SCSI driver partition to borrow" % os.path.basename(path))
        entry_block, start = hfs[0][0], hfs[0][1]
        if any(d[1] + d[2] > start for d in drivers):
            raise DiskError("unusual layout in %s (driver after the volume)" % os.path.basename(path))
        f.seek(0); header = bytearray(f.read(start * BS))
    return header, entry_block, start, entries


def build(boot_image, out_path, addr, port=6510, payload=PAYLOAD):
    """write out_path; returns a short summary dict"""
    header, entry_block, start, entries = read_map(boot_image)
    tmp = out_path + ".part"
    with open(tmp, "wb") as out:
        out.write(header)
        with gzip.open(payload, "rb") as vol:
            shutil.copyfileobj(vol, out, 1 << 20)
        vol_bytes = out.tell() - len(header)
    if vol_bytes % BS:
        os.remove(tmp); raise DiskError("volume payload isn't block-aligned")
    vol_blocks = vol_bytes // BS; total = start + vol_blocks
    with open(tmp, "r+b") as f:
        f.seek(4); f.write(struct.pack(">I", total))                      # DDR sbBlkCount
        for blk, pstart, count, typ in entries:
            f.seek(blk * BS)
            if blk == entry_block:
                f.seek(blk * BS + 12); f.write(struct.pack(">I", vol_blocks))   # pmPartBlkCnt
                f.seek(blk * BS + 84); f.write(struct.pack(">I", vol_blocks))   # pmDataCnt
            elif pstart >= start:
                # anything that lived after the old volume now points past the end: make it an empty free slot
                f.seek(blk * BS + 8); f.write(struct.pack(">II", total, 0))
                f.seek(blk * BS + 16); f.write(b"Extra".ljust(32, b"\0") + b"Apple_Free".ljust(32, b"\0"))
                f.seek(blk * BS + 84); f.write(struct.pack(">I", 0))
    n = stamp.stamp_file(tmp, addr, port)
    if n < 2:
        os.remove(tmp); raise DiskError("couldn't find HandWare's address slot (found %d)" % n)
    os.replace(tmp, out_path)
    return {"blocks": total, "mb": total * BS // (1 << 20), "stamped": n, "driver_from": os.path.basename(boot_image)}


if __name__ == "__main__":
    import sys
    print(build(sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]) if len(sys.argv) > 4 else 6510))
