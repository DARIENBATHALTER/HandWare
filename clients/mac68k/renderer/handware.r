/*
 * handware.r  --  resources for HandWare (the networked client).
 *
 * Everything qdclient.r carries (SIZE, the Apple/File menu bar loaded via
 * GetNewMBar(128)) PLUS the Finder identity that makes the app show up as
 * "HandWare" with Darien's glove icon: a creator signature ('HWre'), a BNDL
 * binding it to the icon family, and the ICN#/ics# bitmaps themselves (packed
 * 1-bit data + a filled silhouette mask so the white palm stays white on the
 * desktop, not see-through). Built with CREATOR "HWre" in CMakeLists so the
 * file's creator matches the signature and the Finder binds the icon.
 *
 * The icon bitmaps are generated from Darien's handware32.png / handware16.png
 * by ../../ (see clients/mac68k/renderer/mk handware icons); data = his exact ink,
 * mask = the flood-filled silhouette.
 */

#include "Processes.r"      /* SIZE                     */
#include "Menus.r"          /* MENU, MBAR               */
#include "Finder.r"         /* BNDL, FREF               */
#include "Icons.r"          /* ICN#, ics#               */
#include "Dialogs.r"        /* ALRT, DITL (About box)   */

/* ---- Menu bar: same IDs the client loads (GetNewMBar(128)) ---- */

resource 'MENU' (128) {
    128, textMenuProc,
    0x7FFFFFFB,                 /* item 1 (About) + menu enabled */
    enabled, apple,
    {
        "About HandWare\0xC9",  noicon, nokey, nomark, plain;
        "-",                     noicon, nokey, nomark, plain;
    }
};

resource 'MENU' (129) {
    129, textMenuProc, allEnabled, enabled, "File",
    {
        "Open Recent...",      noicon, nokey, nomark, plain; /* item 1 -> OPEN open  */
        "Chat with Palmer...", noicon, nokey, nomark, plain; /* item 2 -> OPEN chat  */
        "-",                   noicon, nokey, nomark, plain; /* item 3  separator    */
        "Media Player",        noicon, nokey, nomark, plain; /* item 4 -> OPEN media */
        "Native Build",        noicon, nokey, nomark, plain; /* item 5 -> OPEN forge  */
        "Install Update...",   noicon, nokey, nomark, plain; /* item 6 -> OPEN update */
        "-",                   noicon, nokey, nomark, plain; /* item 7  separator     */
        "MIDI Library...",     noicon, nokey, nomark, plain; /* item 8 -> OPEN music */
        "Quit",                noicon, "Q",   nomark, plain; /* item 9                */
    }
};

resource 'MBAR' (128) {
    { 128, 129 }
};

/* ---- About box (NoteAlert(128); the client fills ^0 via ParamText) ---- */

resource 'DITL' (128) {
    {
        {124, 248, 144, 308}, Button    { enabled,  "OK" };
        {12,  16,  44,  48}, Icon      { disabled, 128 };
        {12,  64,  76, 316}, StaticText{ disabled, "^0" };
        {82,  64, 116, 316}, StaticText{ disabled, "^1" };
    }
};

resource 'ALRT' (128) {
    {60, 60, 216, 396},
    128,
    {
        OK, visible, silent;
        OK, visible, silent;
        OK, visible, silent;
        OK, visible, silent;
    },
    alertPositionMainScreen
};

/* ---- v18: where the server is. Fixed-width 40-char Pascal string: the tag,
 *      '=', then "a.b.c.d:port" space-padded. The release installer stamps it
 *      into disk images, the server stamps OTA payloads, and holding Option at
 *      launch edits it (DLOG 129). Keep the width at exactly 40. ---- */

type 'HWsv' as 'STR ';
resource 'HWsv' (128) {
    "HWSRV=192.168.1.50:6510                 "
};

resource 'DLOG' (129) {
    {80, 96, 196, 416},
    dBoxProc, visible, noGoAway, 0, 129, "",
    alertPositionMainScreen
};

resource 'DITL' (129) {
    {
        {84, 222, 104, 302}, Button    { enabled,  "OK" };
        {84, 128, 104, 208}, Button    { enabled,  "Cancel" };
        {48,  20,  64, 300}, EditText  { enabled,  "" };
        {12,  20,  40, 300}, StaticText{ disabled, "Where is the HandWare server?  (address:port)" };
    }
};

/* ---- Finder identity: signature + bundle + file reference ---- */

type 'HWre' as 'STR ';
resource 'HWre' (0) {
    "HandWare 68k 1.0 -- old dog, new tricks.  (c) 2026 Darien Bathalter"
};

resource 'BNDL' (128) {
    'HWre', 0,
    {
        'ICN#', { 0, 128 };
        'FREF', { 0, 128 };
    }
};

resource 'FREF' (128) {
    'APPL', 0, ""
};

/* ---- The glove, 32x32 (ICN#) : data then filled-silhouette mask ---- */

resource 'ICN#' (128) {
    {
        $"00 00 00 00 00 03 80 00 00 67 C0 00 00 F7 CC 00"
        $"00 F7 DE 00 00 F7 DE C0 00 F7 DD 20 00 F7 D9 10"
        $"00 F7 E1 10 00 FF E1 10 00 FF C1 10 1C FF C1 10"
        $"3E FF 80 10 3F E7 98 10 3F E7 18 10 3F E7 18 10"
        $"3F FE 00 20 1F FE 00 20 0F FE 00 20 0F FF 00 20"
        $"07 FF 00 20 07 CF 0C 20 07 E0 F8 40 03 FF 00 40"
        $"03 FF 00 40 01 FF 00 40 00 7F 80 C0 00 7F C0 80"
        $"00 7F C0 80 00 7F E0 80 00 7F F0 80 00 7F FF 80",
        $"00 00 00 00 00 03 80 00 00 7F C0 00 00 FF FC 00"
        $"00 FF FE 00 00 FF FF C0 00 FF FF E0 00 FF FF F0"
        $"00 FF FF F0 00 FF FF F0 00 FF FF F0 1F FF FF F0"
        $"3F FF FF F0 3F FF FF F0 3F FF FF F0 3F FF FF F0"
        $"3F FF FF E0 1F FF FF E0 0F FF FF E0 0F FF FF E0"
        $"07 FF FF E0 07 FF FF E0 07 FF FF C0 03 FF FF C0"
        $"03 FF FF C0 01 FF FF C0 00 7F FF C0 00 7F FF 80"
        $"00 7F FF 80 00 7F FF 80 00 7F FF 80 00 7F FF 80"
    }
};

/* ---- The glove, 16x16 (ics#) ---- */

resource 'ics#' (128) {
    {
        $"01 80 0D B0 1F F0 1F F4 1F FA 1F C2 1F 82 DF 82"
        $"FB 22 FB 22 FF 04 7F 04 7B 24 38 E4 3F 04 1F 88",
        $"01 80 0F F0 1F F0 1F FC 1F FE 1F FE 1F FE FF FE"
        $"FF FE FF FE FF FC 7F FC 7F FC 3F FC 3F 8C 1F 88"
    }
};

/* ---- Heap partition + event flags (mirrors qdclient.r) ---- */

resource 'SIZE' (-1) {
    reserved,
    acceptSuspendResumeEvents,
    reserved,
    canBackground,
    doesActivateOnFGSwitch,
    backgroundAndForeground,
    dontGetFrontClicks,
    ignoreChildDiedEvents,
    is32BitCompatible,
    notHighLevelEventAware,
    onlyLocalHLEvents,
    notStationeryAware,
    dontUseTextEditServices,
    reserved,
    reserved,
    reserved,
    1024 * 1024,     /* preferred: PROVEN on the real SE (v8/v9.1) -- the v9.2 bump hung at splash; do not resize casually. */
    512 * 1024       /* a Mac with 2 MB has about 600K left. No films there: see small() in qdclient_net.c */
};
