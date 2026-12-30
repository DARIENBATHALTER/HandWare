/* hwupdater.r -- the HandWare Updater's resources: just a SIZE partition.
 *
 * No menus, no icon family: this app is the frozen rescue bootstrap and every
 * resource it does not carry is a resource that cannot break. The partition
 * is deliberately modest -- the app's whole heap need is one ~100K MacBinary
 * blob plus an 8K receive buffer.
 */

#include "Processes.r"      /* SIZE */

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
    512 * 1024,      /* preferred */
    384 * 1024       /* minimum   */
};

/* Where the server is -- same fixed-width 40-char string as HandWare's 'HWsv'. */
type 'HWsv' as 'STR ';
resource 'HWsv' (128) {
    "HWSRV=192.168.1.50:6510                 "
};
