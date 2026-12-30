/* gspad.m -- a controller paired to this computer, for HandWare's games. Its own program, so that gsplay, which you have allowed on
 * the local network, stays as it is.
 *   gspad          stdout: "here NAME" when one is there, "gone" when none is, "pad buttons l2 r2 lx ly rx ry" on every change
 *                  (the same line gsplay reads). Ends when its stdin does.
 *   gspad check    the way of every button through Apple's own controller object, without a controller */
#import <AppKit/AppKit.h>
#import <GameController/GameController.h>

enum { CROSS = 1, MOON = 2, BOX = 4, PYRAMID = 8, LEFT = 16, RIGHT = 32, UP = 64, DOWN = 128, L1 = 256, R1 = 512, L3 = 1024, R3 = 2048,
       OPTIONS = 4096, SHARE = 8192, TOUCH = 16384, PS = 32768 };
typedef struct { int b, l2, r2, lx, ly, rx, ry; } State;

static int stick(float v)                                   /* a resting thumb is nothing; steps of 1/128, so that noise says nothing */
{
    if (fabsf(v) < .05f) return 0;
    v = roundf(v * 128) / 128;
    return (int)(MAX(-1.f, MIN(1.f, v)) * 32767);
}
static State read_pad(GCExtendedGamepad *g)
{
    State s = {0}; GCControllerButtonInput *touch = nil, *share = nil; BOOL sony = NO;
    if ([g isKindOfClass:GCDualSenseGamepad.class]) { touch = ((GCDualSenseGamepad *)g).touchpadButton; sony = YES; }
    else if ([g isKindOfClass:GCDualShockGamepad.class]) { touch = ((GCDualShockGamepad *)g).touchpadButton; sony = YES; }
    else share = g.buttons[GCInputButtonShare];
#define ON(e, bit) if ((e).isPressed) s.b |= bit
    ON(g.buttonA, CROSS); ON(g.buttonB, MOON); ON(g.buttonX, BOX); ON(g.buttonY, PYRAMID);
    ON(g.dpad.left, LEFT); ON(g.dpad.right, RIGHT); ON(g.dpad.up, UP); ON(g.dpad.down, DOWN);
    ON(g.leftShoulder, L1); ON(g.rightShoulder, R1); ON(g.leftThumbstickButton, L3); ON(g.rightThumbstickButton, R3);
    ON(g.buttonMenu, OPTIONS); ON(g.buttonHome, PS); ON(touch, TOUCH); ON(share, SHARE);
    ON(g.buttonOptions, sony ? SHARE : TOUCH);              /* an Xbox pad has no touch pad, and games need that one more */
    s.l2 = (int)roundf(g.leftTrigger.value * 255); s.r2 = (int)roundf(g.rightTrigger.value * 255);
    s.lx = stick(g.leftThumbstick.xAxis.value); s.ly = -stick(g.leftThumbstick.yAxis.value);      /* Apple's up is plus, Sony's is minus */
    s.rx = stick(g.rightThumbstick.xAxis.value); s.ry = -stick(g.rightThumbstick.yAxis.value);
    return s;
}
static void say(State s) { printf("pad %d %d %d %d %d %d %d\n", s.b, s.l2, s.r2, s.lx, s.ly, s.rx, s.ry); fflush(stdout); }

static State told; static BOOL waiting; static GCExtendedGamepad *hand;
static void moved(void)                                     /* at once, and then no more than every 4 ms */
{
    State s;
    if (waiting) return;
    s = hand ? read_pad(hand) : (State){0};
    if (!memcmp(&s, &told, sizeof s)) return;
    told = s; say(s); waiting = YES;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 4 * NSEC_PER_MSEC), dispatch_get_main_queue(), ^{ waiting = NO; moved(); });
}
static void who(void)
{
    static NSString *was; NSString *name = nil;
    for (GCController *c in GCController.controllers) {
        GCExtendedGamepad *g = c.extendedGamepad;
        if (!g) continue;
        name = c.vendorName ?: @"Controller";
        if (!hand) hand = g;
        if (g.valueChangedHandler) continue;
        c.handlerQueue = dispatch_get_main_queue();
        for (GCControllerElement *e in c.physicalInputProfile.allElements)      /* the PS button is the PlayStation's, not the Mac's */
            if (e.isBoundToSystemGesture) e.preferredSystemGestureState = GCSystemGestureStateDisabled;
        g.valueChangedHandler = ^(GCExtendedGamepad *p, GCControllerElement *e) { (void)e; hand = p; moved(); };
    }
    if (!name) { hand = nil; moved(); }                     /* gone with a button down: let everything go */
    if (name != was && ![name isEqualToString:was]) {
        if (name) printf("here %s\n", [name stringByReplacingOccurrencesOfString:@"\n" withString:@" "].UTF8String); else puts("gone");
        fflush(stdout);
    }
    was = name;
}

static int check(void)
{
    GCExtendedGamepad *g = [GCController controllerWithExtendedGamepad].extendedGamepad; int bad = 0;
    struct { const char *name; GCControllerButtonInput *e; int b, l2, r2; } t[] = {
        { "A", g.buttonA, CROSS }, { "B", g.buttonB, MOON }, { "X", g.buttonX, BOX }, { "Y", g.buttonY, PYRAMID }, { "L1", g.leftShoulder, L1 }, { "R1", g.rightShoulder, R1 },
        { "L3", g.leftThumbstickButton, L3 }, { "R3", g.rightThumbstickButton, R3 }, { "menu", g.buttonMenu, OPTIONS }, { "options", g.buttonOptions, TOUCH }, { "home", g.buttonHome, PS },
        { "L2", g.leftTrigger, 0, 255, 0 }, { "R2", g.rightTrigger, 0, 0, 255 } };
    struct { const char *name; GCControllerDirectionPad *d; float x, y; State want; } m[] = {
        { "d-pad up", g.dpad, 0, 1, { UP } }, { "d-pad left", g.dpad, -1, 0, { LEFT } }, { "d-pad down right", g.dpad, 1, -1, { DOWN | RIGHT } },
        { "left stick up", g.leftThumbstick, 0, 1, { .ly = -32767 } }, { "left stick right", g.leftThumbstick, 1, 0, { .lx = 32767 } }, { "right stick half left", g.rightThumbstick, -.5f, 0, { .rx = -16383 } },
        { "right stick down", g.rightThumbstick, 0, -1, { .ry = 32767 } }, { "a resting thumb", g.leftThumbstick, .03f, -.04f, { 0 } } };
    for (size_t i = 0; i < sizeof t / sizeof *t; i++) {
        State s, w = { t[i].b, t[i].l2, t[i].r2 };
        if (!t[i].e) { printf("--   %s: not on this kind\n", t[i].name); continue; }
        [t[i].e setValue:1]; s = read_pad(g); [t[i].e setValue:0];
        if (memcmp(&s, &w, sizeof s)) { bad++; printf("FAIL %s: ", t[i].name); say(s); } else printf("ok   %s\n", t[i].name);
    }
    for (size_t i = 0; i < sizeof m / sizeof *m; i++) {
        State s;
        [m[i].d setValueForXAxis:m[i].x yAxis:m[i].y]; s = read_pad(g); [m[i].d setValueForXAxis:0 yAxis:0];
        if (memcmp(&s, &m[i].want, sizeof s)) { bad++; printf("FAIL %s: ", m[i].name); say(s); } else printf("ok   %s\n", m[i].name);
    }
    return bad != 0;
}

int main(int n, char **a)
{
    @autoreleasepool {
        if (n == 2 && !strcmp(a[1], "check")) return check();
        [NSApplication.sharedApplication setActivationPolicy:NSApplicationActivationPolicyProhibited];
        id awake = [NSProcessInfo.processInfo beginActivityWithOptions:NSActivityUserInitiatedAllowingIdleSystemSleep | NSActivityLatencyCritical reason:@"a game"];
        GCController.shouldMonitorBackgroundEvents = YES;    /* it never has the Mac's attention */
        for (NSNotificationName k in @[GCControllerDidConnectNotification, GCControllerDidDisconnectNotification])
            [NSNotificationCenter.defaultCenter addObserverForName:k object:nil queue:NSOperationQueue.mainQueue usingBlock:^(NSNotification *x) {
                if (k == GCControllerDidDisconnectNotification && ((GCController *)x.object).extendedGamepad == hand) { hand = nil; moved(); }
                dispatch_async(dispatch_get_main_queue(), ^{ who(); });
            }];
        dispatch_source_t in = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, 0, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(in, ^{ char b[64]; if (read(0, b, sizeof b) <= 0) exit(0); });
        dispatch_resume(in);
        dispatch_async(dispatch_get_main_queue(), ^{ who(); });
        [NSApp run];
        (void)awake;
    }
    return 0;
}
