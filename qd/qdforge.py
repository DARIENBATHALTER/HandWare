#!/usr/bin/env python3
"""qdforge.py -- the Native Build forge: compile model-written C into a real,
bootable 68k Macintosh application.

Darien wanted a "Native Build Mode" launched from the File menu: it works like
the old Code function used to, but instead of composing a display-list screen it
writes genuine C for a 1987 Mac, compiles it with the Retro68 cross-toolchain,
and hands back a runnable disk image. This module is the FORGE half -- the
compiler behind that chat. It:

  * writes the model's C into a sandboxed work dir under ~/.handware/forge/<app>/,
  * drives Retro68 (cmake + make, the m68k-apple-macos-gcc cross-toolchain) to
    build an APPL with a resource fork and an 800K bootable .dsk,
  * captures compiler diagnostics on failure so the chat can feed them back to
    the model -- the compile-fix loop, exactly like the drive-tester feeds a bad
    manifest back for another pass.

Guardrails: the app name is sanitised to a safe slug, the build runs under a
wall-clock timeout, everything lives beneath ~/.handware/forge (never the repo or the
home root), and a missing toolchain fails soft with a clear reason rather than
raising. The generate/compile side never blocks the SE -- the chat drives this
on its async daemon.

The toolchain sits at ~/Retro68-build/toolchain on BOTH the MacBook (where this
is unit-tested) and the server (where it runs for real): the same relative home
path, so `~` resolves correctly on each machine.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess

# Retro68 lives under your home folder unless RETRO68_TOOLCHAIN says otherwise.
TOOLCHAIN = os.path.expanduser(
    os.environ.get("RETRO68_TOOLCHAIN", "~/Retro68-build/toolchain"))
CMAKE_TOOLCHAIN_FILE = os.path.join(
    TOOLCHAIN, "m68k-apple-macos", "cmake", "retro68.toolchain.cmake")
GCC = os.path.join(TOOLCHAIN, "bin", "m68k-apple-macos-gcc")
WORK_ROOT = os.path.expanduser("~/.handware/forge")

BUILD_TIMEOUT = 120                 # wall-clock cap per cmake / make invocation
MAX_C_BYTES = 96 * 1024             # a single app's source, not a repo
_EXTRA_PATH = ["/opt/homebrew/bin", "/usr/local/bin",
               os.path.join(TOOLCHAIN, "bin")]


# -- toolchain discovery ------------------------------------------------------

def _find_cmake():
    """Locate a cmake executable -- PATH first, then the usual Homebrew spots,
    since the server's PATH may not carry /opt/homebrew/bin."""
    found = shutil.which("cmake")
    if found:
        return found
    for d in ("/opt/homebrew/bin", "/usr/local/bin"):
        cand = os.path.join(d, "cmake")
        if os.access(cand, os.X_OK):
            return cand
    return None


def available():
    """(ok, reason). True only when the whole forge can actually build: the
    cross-gcc, the Retro68 cmake toolchain file, and a cmake executable."""
    if not os.access(GCC, os.X_OK):
        return False, "the Retro68 cross-compiler is not installed (%s)" % GCC
    if not os.path.exists(CMAKE_TOOLCHAIN_FILE):
        return False, "the Retro68 cmake toolchain file is missing"
    if not _find_cmake():
        return False, "cmake is not installed"
    return True, "ready"


# -- helpers (pure) -----------------------------------------------------------

def safe_name(name):
    """A user/model name -> a filesystem- and identifier-safe slug. Lowercased,
    only [a-z0-9_-], collapsed, capped; never empty, never a path."""
    s = re.sub(r"[^a-z0-9]+", "_", str(name or "").strip().lower())
    s = re.sub(r"_+", "_", s).strip("_-")
    s = s[:40].strip("_-")
    return s or "app"


_FENCE = re.compile(r"```[ \t]*([A-Za-z0-9_+#-]*)[ \t]*\r?\n(.*?)```", re.DOTALL)


def extract_c(text):
    """Pull the C source out of a model reply. Prefers a fenced ```c block (the
    largest, if several); falls back to the whole text when it plainly looks like
    C. Returns the source string, or None when there's no code to compile."""
    if not text:
        return None
    blocks = _FENCE.findall(str(text))            # [(lang, code), ...]
    if blocks:
        cish = [b for b in blocks
                if b[0].lower() in ("c", "cpp", "c++", "objc", "")]
        pick = cish or blocks
        code = max((b[1] for b in pick), key=len).strip()
        return _unfence(code) or None
    t = str(text).strip()
    # An UNCLOSED fence (a reply that opens ```c and never closes it, or
    # closes with stray text) matched nothing above; the fallback used to hand
    # the compiler a first line of backticks -- "stray '`' in program", the
    # 2026-09-03 recipe-book failure. Strip fence lines wherever they sit.
    t = _unfence(t)
    if "#include" in t or "int main" in t:
        return t
    return None


def _unfence(code):
    """Drop any line that is a markdown fence (``` with an optional language
    tag), then trim. Idempotent on clean C."""
    lines = [ln for ln in str(code).replace("\r", "").split("\n")
             if not re.match(r"^\s*```[\w+#-]*\s*$", ln)]
    return "\n".join(lines).strip()


_ERR_HINT = ("error:", "error ", "undefined", "fatal", "no such file",
             "cannot find", "expected", "implicit declaration", "ld returned",
             "recipe for target", "*** ")


def distill_errors(text, limit=1800):
    """Boil raw cmake/make output down to the lines that matter for a fix: the
    diagnostics themselves. Falls back to the tail if nothing matched. Capped so
    the model gets signal, not a wall of build chatter."""
    if not text:
        return ""
    keep, lines = [], str(text).splitlines()
    for ln in lines:
        low = ln.lower()
        if any(h in low for h in _ERR_HINT):
            keep.append(ln.rstrip())
    if not keep:
        keep = [ln.rstrip() for ln in lines[-24:] if ln.strip()]
    # de-dup consecutive repeats, then cap length
    out, prev = [], None
    for ln in keep:
        if ln != prev:
            out.append(ln)
        prev = ln
    return "\n".join(out)[:limit]


CMAKELISTS = (
    "cmake_minimum_required(VERSION 3.10)\n"
    "project({slug} C)\n"
    "add_application({slug} {slug}.c)\n")


# -- the build ----------------------------------------------------------------

def _run(cmd, cwd, env, timeout):
    """subprocess.run wrapper that never raises: returns (rc, combined_output)."""
    try:
        p = subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as e:
        got = e.output.decode("utf-8", "replace") if e.output else ""
        return 124, got + "\n*** build timed out after %ss" % timeout
    except Exception as e:                        # pragma: no cover
        return 1, "*** could not run build: %s" % e


def compile_app(name, c_source, timeout=BUILD_TIMEOUT, keep_build=True):
    """Compile+link one C source into a bootable 68k app.

    Returns a dict, never raises:
      ok=True  -> {ok, name, slug, dir, c, dsk, bin, size_k, log}
      ok=False -> {ok:False, name, slug, dir, c, stage, errors, log}
    `errors` is the distilled diagnostics for the compile-fix loop; `dsk`/`bin`
    are absolute paths to the artifacts; `size_k` is the .dsk size in KiB.
    """
    ok, reason = available()
    slug = safe_name(name)
    workdir = os.path.join(WORK_ROOT, slug)
    if not ok:
        return {"ok": False, "name": name, "slug": slug, "dir": workdir,
                "stage": "toolchain", "errors": reason, "log": reason}

    src = str(c_source or "")
    if len(src.encode("utf-8", "replace")) > MAX_C_BYTES:
        return {"ok": False, "name": name, "slug": slug, "dir": workdir,
                "stage": "source", "errors": "source too large (> %d bytes)"
                % MAX_C_BYTES, "log": ""}
    if not extract_c(src) and "int main" not in src:
        return {"ok": False, "name": name, "slug": slug, "dir": workdir,
                "stage": "source", "errors": "no C source / no main() to build",
                "log": ""}

    build = os.path.join(workdir, "build")
    os.makedirs(build, exist_ok=True)
    cfile = os.path.join(workdir, slug + ".c")
    with open(cfile, "w", encoding="utf-8") as f:
        f.write(src)
    with open(os.path.join(workdir, "CMakeLists.txt"), "w", encoding="utf-8") as f:
        f.write(CMAKELISTS.format(slug=slug))

    env = dict(os.environ)
    env["PATH"] = os.pathsep.join(_EXTRA_PATH + [env.get("PATH", "")])
    cmake = _find_cmake()

    log = []
    # Configure only when there's no Makefile yet -- so the fix-loop's later
    # rounds are a fast `make` over the same tree, not a full re-configure.
    if not os.path.exists(os.path.join(build, "Makefile")):
        rc, out = _run([cmake,
                        "-DCMAKE_TOOLCHAIN_FILE=" + CMAKE_TOOLCHAIN_FILE,
                        ".."], build, env, timeout)
        log.append("$ cmake\n" + out)
        if rc != 0:
            return {"ok": False, "name": name, "slug": slug, "dir": workdir,
                    "c": cfile, "stage": "configure",
                    "errors": distill_errors(out), "log": "\n".join(log)}

    rc, out = _run([cmake, "--build", "."], build, env, timeout)
    log.append("$ make\n" + out)
    if rc != 0:
        return {"ok": False, "name": name, "slug": slug, "dir": workdir,
                "c": cfile, "stage": "compile",
                "errors": distill_errors(out), "log": "\n".join(log)}

    dsks = sorted(glob.glob(os.path.join(build, "*.dsk")))
    bins = sorted(glob.glob(os.path.join(build, "*.bin")))
    if not dsks:
        return {"ok": False, "name": name, "slug": slug, "dir": workdir,
                "c": cfile, "stage": "link",
                "errors": distill_errors(out) or "built, but no .dsk was produced",
                "log": "\n".join(log)}
    dsk = dsks[0]
    size_k = max(1, os.path.getsize(dsk) // 1024)
    return {"ok": True, "name": name, "slug": slug, "dir": workdir, "c": cfile,
            "dsk": dsk, "bin": (bins[0] if bins else None),
            "size_k": size_k, "log": "\n".join(log)}


# -- self test ----------------------------------------------------------------

_GOOD_C = r"""
#include <Quickdraw.h>
#include <Fonts.h>
#include <Windows.h>
int main(void) {
    InitGraf(&qd.thePort);
    InitFonts(); InitWindows();
    Rect r; SetRect(&r, 40, 40, 300, 160);
    WindowPtr w = NewWindow(0, &r, "\pForge Test", 1, 0, (WindowPtr)-1, 0, 0);
    SetPort(w);
    MoveTo(20, 40); DrawString("\pBuilt by the forge.");
    return 0;
}
"""

_BAD_C = r"""
#include <Quickdraw.h>
int main(void) {
    ThisSymbolDoesNotExist(42);      /* deliberate error for the fix-loop test */
    return 0
}
"""


def selftest(outdir=None):
    results = []

    def check(name, ok, detail=""):
        results.append((name, bool(ok)))
        print("  %-58s %s%s" % (name, "ok" if ok else "FAIL",
                                 "" if ok else "  <- " + str(detail)))
        return bool(ok)

    # pure helpers -- always run, no toolchain needed
    check("safe_name slugs a messy title",
          safe_name("My Cool App!! v2") == "my_cool_app_v2", safe_name("My Cool App!! v2"))
    check("safe_name never empty / never a path",
          safe_name("../../etc") not in ("", "..") and "/" not in safe_name("../../etc"),
          safe_name("../../etc"))
    check("extract_c pulls a fenced ```c block",
          extract_c("blah\n```c\nint main(){return 0;}\n```\nok")
          == "int main(){return 0;}")
    check("extract_c strips an UNCLOSED ```c fence (the recipe-book failure)",
          (extract_c("```c\n#include <Quickdraw.h>\nint main(){return 0;}") or "").startswith("#include"))
    check("extract_c drops a stray trailing fence line",
          not (extract_c("#include <Quickdraw.h>\nint main(){return 0;}\n```") or "").rstrip().endswith("```"))
    check("extract_c takes bare C when unfenced",
          extract_c("#include <X.h>\nint main(){}").startswith("#include"))
    check("extract_c returns None on prose",
          extract_c("I think we should build a clock.") is None)
    check("distill_errors keeps the error line",
          "undefined reference" in distill_errors(
              "gcc foo.c\nfoo.c:3: undefined reference to `bar'\nmake: *** [all]"))
    check("distill_errors falls back to the tail when no error word",
          distill_errors("line1\nline2\nline3").strip() != "")

    ok, reason = available()
    print("  toolchain available: %s (%s)" % (ok, reason))
    if not ok:
        print("  (live compile skipped -- no toolchain on this machine)")
    else:
        # a real, deliberately-unique app name so we don't collide with a prior run
        good = compile_app("forge_selftest_ok", _GOOD_C, timeout=180, keep_build=False)
        check("a good app compiles to a bootable .dsk",
              good.get("ok") and good.get("dsk") and os.path.exists(good["dsk"]),
              good.get("errors") or good.get("stage"))
        if good.get("ok"):
            check("the .dsk is a real ~800K floppy image",
                  good.get("size_k", 0) >= 700, good.get("size_k"))
            check("a MacBinary .bin was produced too", bool(good.get("bin")))

        # a broken app fails soft with distilled diagnostics for the fix-loop
        bad = compile_app("forge_selftest_bad", _BAD_C, timeout=180)
        check("a broken app fails (ok=False), no crash", bad.get("ok") is False)
        check("the failure carries compiler diagnostics to feed back",
              bool(bad.get("errors")) and bad.get("stage") == "compile",
              (bad.get("stage"), (bad.get("errors") or "")[:80]))

        # clean up the selftest work dirs
        for slug in ("forge_selftest_ok", "forge_selftest_bad"):
            shutil.rmtree(os.path.join(WORK_ROOT, slug), ignore_errors=True)

    failed = [n for n, ok in results if not ok]
    print("%s: qdforge, %d/%d checks"
          % ("PASS" if not failed else "FAIL",
             len(results) - len(failed), len(results)))
    if failed:
        print("failed: " + ", ".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    import argparse
    import sys
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--build", metavar="NAME", help="compile a C file into a .dsk")
    ap.add_argument("--src", help="path to the C source for --build")
    args = ap.parse_args()
    if args.test:
        sys.exit(selftest())
    elif args.build and args.src:
        with open(args.src) as f:
            r = compile_app(args.build, f.read())
        if r.get("ok"):
            print("built: %s (%dK)" % (r["dsk"], r["size_k"]))
        else:
            print("FAILED at %s:\n%s" % (r.get("stage"), r.get("errors")))
    else:
        ok, reason = available()
        print("qdforge: the Native Build forge. toolchain %s (%s). --test or --build."
              % ("ready" if ok else "MISSING", reason))
