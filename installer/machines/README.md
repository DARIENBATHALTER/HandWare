# Adding a machine

Each machine HandWare runs on is one module in this folder. `__init__.py` lists what a module has, and the names in `HERE` are the ones on the "Which machine?" page. Names in `SOON` are shown there as coming.

A new machine needs three things:

1. **A client** in `clients/`, for that machine. It draws what it is sent and reports the mouse and the keys. Keep the server's address in a string of fixed width with a mark in front (`HWSRV=`), so that `stamp.py` can write the real address into the finished program.
2. **A server** in `qd/`, if the machine can't speak to one that is there. `qdserver.py` sends drawing instructions, for a machine that can draw by itself. `gs/gsserver.py` sends pictures, for one that can't. Both have the same apps and the same Library behind them.
3. **A module** here: a few pages that say what is needed, and a `disk()` that makes the disk. The pages about the server and its address are shared.

`disk()` never ships anyone else's software. It starts from the person's own system disk, and works on a copy. `hda.py` knows Macintosh hard disks, and `prodos.py` knows Apple II disks.

To see every page without changing anything: `./install --preview somewhere`
