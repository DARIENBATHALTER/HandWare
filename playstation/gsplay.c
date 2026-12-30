/* gsplay.c -- the line to a PlayStation 5, for HandWare. Built on libchiaki (chiaki-ng, AGPL: github.com/chiaki-ng/chiaki-ng).
 *
 *   gsplay find [ADDRESS]                     is there one, and is it awake?
 *   gsplay pair KEYFILE ACCOUNT < pin         ACCOUNT = PSN account id in base64; the 8 digits from the PS5's screen come in on stdin
 *   gsplay stream KEYFILE W H                 stdout: 'V' w(2) h(2) n(4) rgb..  'A' 0 0 n(4) 8-bit mono at 13160 Hz (never 0)
 *                                             stdin: "pad buttons l2 r2 lx ly rx ry", "size w h", "stop"; its end is a stop too
 *   gsplay rehearse FILE.h264 W H             the same, but the pictures are a file's, 60 a second, and the sound a tone: no PlayStation
 * stderr is for people, and goes into a log: nothing from the key file is ever written there. */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <netdb.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

#include <chiaki/base64.h>
#include <chiaki/discovery.h>
#include <chiaki/ffmpegdecoder.h>
#include <chiaki/opusdecoder.h>
#include <chiaki/regist.h>
#include <chiaki/session.h>
#include <chiaki/time.h>
#include <json-c/json.h>
#include <libavutil/channel_layout.h>
#include <libswresample/swresample.h>
#include <libswscale/swscale.h>

#define RATE 13160
#define FORBID "macOS keeps the server off the local network: System Settings, Privacy & Security, Local Network."      /* background jobs need your leave */
#define SAY(...) (fprintf(stderr, __VA_ARGS__), fputc('\n', stderr), fflush(stderr))

typedef struct { char host[64], name[32], regist[16]; uint8_t key[16]; } Keys;

static void quiet(ChiakiLogLevel level, const char *msg, void *user) { (void)level; (void)msg; (void)user; }     /* its log can hold keys */

/* --- finding it --- */
static int find(char *host, size_t n, int wait_ms)                        /* -1 macOS forbids it, 0 nobody, 1 asleep, 2 awake */
{
    static const char ask[] = "SRCH * HTTP/1.1\ndevice-discovery-protocol-version:00030010\n";
    int s = socket(AF_INET, SOCK_DGRAM, 0), yes = 1, r = 0; char b[2048]; struct sockaddr_in a = {0}, f; socklen_t l; char known[64];
    struct timeval tv = { 0, 300000 };                                     /* asked again and again: Wi-Fi loses broadcasts */
    setsockopt(s, SOL_SOCKET, SO_BROADCAST, &yes, sizeof yes); setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    a.sin_family = AF_INET; a.sin_port = htons(9302); snprintf(known, sizeof known, "%s", host);
    for (; wait_ms > 0; wait_ms -= 300) {
        ssize_t k; l = sizeof f;
        a.sin_addr.s_addr = htonl(INADDR_BROADCAST);
        if (sendto(s, ask, sizeof ask - 1, 0, (struct sockaddr *)&a, sizeof a) < 0 && errno == EHOSTUNREACH) { r = -1; break; }
        if (known[0] && inet_pton(AF_INET, known, &a.sin_addr) == 1) sendto(s, ask, sizeof ask - 1, 0, (struct sockaddr *)&a, sizeof a);
        k = recvfrom(s, b, sizeof b - 1, 0, (struct sockaddr *)&f, &l);
        if (k <= 0) continue;
        b[k] = 0;
        if (!strstr(b, "PS5")) continue;
        inet_ntop(AF_INET, &f.sin_addr, host, (socklen_t)n);
        r = strncmp(b, "HTTP/1.1 200", 12) ? 1 : 2;
        break;
    }
    close(s);
    return r;
}

/* --- the key file --- */
static void hex(const uint8_t *p, int n, char *o) { for (int i = 0; i < n; i++) sprintf(o + i * 2, "%02x", p[i]); }
static int unhex(const char *s, uint8_t *p, int n)
{
    if (!s || strlen(s) != (size_t)n * 2) return 0;
    for (int i = 0; i < n; i++) { unsigned v; if (sscanf(s + i * 2, "%2x", &v) != 1) return 0; p[i] = (uint8_t)v; }
    return 1;
}
static int load(const char *path, Keys *k)
{
    struct json_object *j = json_object_from_file(path), *v; int ok = 1;
    memset(k, 0, sizeof *k);
    if (!j) return 0;
#define GET(name) (json_object_object_get_ex(j, name, &v) ? json_object_get_string(v) : "")
    snprintf(k->host, sizeof k->host, "%s", GET("host")); snprintf(k->name, sizeof k->name, "%s", GET("name"));
    ok = unhex(GET("regist"), (uint8_t *)k->regist, 16); ok = ok && unhex(GET("key"), k->key, 16);
    json_object_put(j);
    return ok;
}
static int save(const char *path, const Keys *k)
{
    char a[33], b[33]; struct json_object *j = json_object_new_object(); int fd, ok; const char *t;
    hex((const uint8_t *)k->regist, 16, a); hex(k->key, 16, b);
    json_object_object_add(j, "host", json_object_new_string(k->host)); json_object_object_add(j, "name", json_object_new_string(k->name));
    json_object_object_add(j, "regist", json_object_new_string(a)); json_object_object_add(j, "key", json_object_new_string(b));
    t = json_object_to_json_string(j);
    unlink(path);
    fd = open(path, O_CREAT | O_EXCL | O_WRONLY, 0600);
    ok = fd >= 0 && write(fd, t, strlen(t)) == (ssize_t)strlen(t);
    if (fd >= 0) close(fd);
    json_object_put(j);
    return ok;
}

/* --- pairing --- */
static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER; static pthread_cond_t cv = PTHREAD_COND_INITIALIZER;
static int regDone; static ChiakiRegisteredHost regHost;
static void registered(ChiakiRegistEvent *e, void *user)
{
    (void)user;
    pthread_mutex_lock(&mu);
    regDone = e->type == CHIAKI_REGIST_EVENT_TYPE_FINISHED_SUCCESS ? 1 : -1;
    if (regDone == 1) regHost = *e->registered_host;
    pthread_cond_signal(&cv); pthread_mutex_unlock(&mu);
}
static int doPair(const char *path, const char *account)
{
    ChiakiLog log; ChiakiRegist reg; ChiakiRegistInfo info = {0}; Keys k = {0}; char pin[32] = ""; size_t n = CHIAKI_PSN_ACCOUNT_ID_SIZE; int r;
    chiaki_log_init(&log, 0, quiet, NULL);
    r = find(k.host, sizeof k.host, 3000);
    if (r < 0) { SAY(FORBID); return 1; }
    if (r != 2) { SAY(r ? "The PS5 is asleep. Turn it on, all the way." : "No PS5 answered. Is it on, and is Remote Play enabled?"); return 1; }
    if (chiaki_base64_decode(account, strlen(account), info.psn_account_id, &n) != CHIAKI_ERR_SUCCESS || n != CHIAKI_PSN_ACCOUNT_ID_SIZE) { SAY("That is not a PSN account id."); return 1; }
    if (!fgets(pin, sizeof pin, stdin)) return 1;
    { char *q = pin, *o = pin; for (; *q; q++) if (*q >= '0' && *q <= '9') *o++ = *q; *o = 0; }
    if (strlen(pin) != 8) { SAY("The code on the PS5 has eight digits."); return 1; }
    info.target = CHIAKI_TARGET_PS5_1; info.host = k.host; info.pin = (uint32_t)strtoul(pin, NULL, 10);
    if (chiaki_regist_start(&reg, &log, &info, registered, NULL) != CHIAKI_ERR_SUCCESS) { SAY("Pairing could not begin."); return 1; }
    pthread_mutex_lock(&mu); while (!regDone) pthread_cond_wait(&cv, &mu); pthread_mutex_unlock(&mu);
    chiaki_regist_stop(&reg); chiaki_regist_fini(&reg);
    if (regDone != 1) { SAY("The PS5 said no. The code runs out after five minutes, and the account must be the one signed in on it."); return 1; }
    snprintf(k.name, sizeof k.name, "%s", regHost.server_nickname);
    memcpy(k.regist, regHost.rp_regist_key, 16); memcpy(k.key, regHost.rp_key, 16);
    if (!save(path, &k)) { SAY("The keys could not be written."); return 1; }
    SAY("Paired with %s.", k.name);
    return 0;
}

/* --- streaming --- */
static ChiakiSession session; static ChiakiFfmpegDecoder dec; static ChiakiOpusDecoder opus;
static struct SwsContext *sws; static SwrContext *swr; static int outW, outH; static uint8_t *pic; static size_t picN;
static pthread_mutex_t outMu = PTHREAD_MUTEX_INITIALIZER, sizeMu = PTHREAD_MUTEX_INITIALIZER;
static int ended, connected; static unsigned seed = 1;

static void put(char kind, unsigned w, unsigned h, const uint8_t *d, uint32_t n)
{
    uint8_t hd[9] = { (uint8_t)kind, (uint8_t)w, (uint8_t)(w >> 8), (uint8_t)h, (uint8_t)(h >> 8), (uint8_t)n, (uint8_t)(n >> 8), (uint8_t)(n >> 16), (uint8_t)(n >> 24) };
    pthread_mutex_lock(&outMu);
    fwrite(hd, 1, 9, stdout); fwrite(d, 1, n, stdout); fflush(stdout);
    pthread_mutex_unlock(&outMu);
}
static void picture(ChiakiFfmpegDecoder *d, void *user)
{
    int32_t lost; ChiakiFfmpegFrame ff = chiaki_ffmpeg_decoder_pull_frame(d, &lost); AVFrame *f = ff.frame; int w, h;
    (void)user;
    if (!f) return;
    pthread_mutex_lock(&sizeMu); w = outW; h = outH; pthread_mutex_unlock(&sizeMu);
    if (picN != (size_t)w * h * 3) { picN = (size_t)w * h * 3; free(pic); pic = malloc(picN); }
    sws = sws_getCachedContext(sws, f->width, f->height, f->format, w, h, AV_PIX_FMT_RGB24, SWS_AREA, NULL, NULL, NULL);
    if (sws && pic) {
        uint8_t *dst[1] = { pic }; int ls[1] = { w * 3 };
        sws_scale(sws, (const uint8_t *const *)f->data, f->linesize, 0, f->height, dst, ls);
        put('V', (unsigned)w, (unsigned)h, pic, (uint32_t)picN);
    }
    av_frame_free(&f);
}
static void soundIs(uint32_t channels, uint32_t rate, void *user)
{
    AVChannelLayout in, mono = AV_CHANNEL_LAYOUT_MONO;
    (void)user;
    av_channel_layout_default(&in, (int)channels);
    swr_free(&swr);
    if (swr_alloc_set_opts2(&swr, &mono, AV_SAMPLE_FMT_FLT, RATE, &in, AV_SAMPLE_FMT_S16, (int)rate, 0, NULL) || swr_init(swr)) swr_free(&swr);
}
static void soundCame(int16_t *buf, size_t n, void *user)
{
    static float x[8192]; static uint8_t o[8192]; const uint8_t *in[1] = { (const uint8_t *)buf }; uint8_t *out[1] = { (uint8_t *)x }; int k, i;
    (void)user;
    if (!swr) return;
    k = swr_convert(swr, out, 8192, in, (int)n);
    for (i = 0; i < k; i++) {
        float v = x[i] * 1.8f, d = (float)(rand_r(&seed) & 1023) / 1024.f + (float)(rand_r(&seed) & 1023) / 1024.f - 1.f; int q;
        v = v / (1.f + (v < 0 ? -v : v) * .35f);                              /* a small speaker: louder, and round at the top */
        q = (int)(128.5f + v * 127.f + d * .5f);
        o[i] = (uint8_t)(q < 1 ? 1 : q > 255 ? 255 : q);
    }
    if (k > 0) put('A', 0, 0, o, (uint32_t)k);
}
static void event(ChiakiEvent *e, void *user)
{
    (void)user;
    switch (e->type) {
    case CHIAKI_EVENT_CONNECTED: connected = 1; SAY("Connected."); break;
    case CHIAKI_EVENT_LOGIN_PIN_REQUEST: SAY("This PlayStation account asks for its login passcode. Turn that off on the PS5, or sign in there first."); ended = 1; close(0); break;
    case CHIAKI_EVENT_QUIT:
        if (chiaki_quit_reason_is_error(e->quit.reason)) SAY("%s", e->quit.reason == CHIAKI_QUIT_REASON_SESSION_REQUEST_RP_IN_USE ? "Somebody else is on Remote Play." : chiaki_quit_reason_string(e->quit.reason));
        else SAY("The PlayStation session is over.");
        ended = 1;
        break;
    default: break;
    }
}
static void *watch(void *p) { (void)p; while (!ended) usleep(50000); usleep(300000); _exit(0); }    /* it is over while we wait for a line */

static int doStream(const char *path, int w, int h)
{
    ChiakiLog log; Keys k; ChiakiConnectInfo ci = {0}; ChiakiAudioSink sink; ChiakiControllerState st; char ln[256]; int r, i; pthread_t t;
    chiaki_log_init(&log, 0, quiet, NULL);
    if (!load(path, &k)) { SAY("Not paired with a PlayStation yet."); return 1; }
    outW = w; outH = h;
    r = find(k.host, sizeof k.host, 1500);
    if (r < 0) { SAY(FORBID); return 1; }
    if (r != 2) {
        SAY(r ? "Waking the PlayStation." : "Looking for the PlayStation.");
        for (i = 0; i < 25 && r != 2; i++) {
            char key[17] = {0}; memcpy(key, k.regist, 16);
            if (i % 5 == 0) chiaki_discovery_wakeup(&log, NULL, k.host, strtoull(key, NULL, 16), true);
            r = find(k.host, sizeof k.host, 1500);
            if (r != 2) usleep(500000);
        }
        if (r != 2) { SAY("The PlayStation did not answer. Is it switched off?"); return 1; }
        sleep(3);
    }
    ci.ps5 = true; ci.host = k.host; memcpy(ci.regist_key, k.regist, 16); memcpy(ci.morning, k.key, 16);
    chiaki_connect_video_profile_preset(&ci.video_profile, CHIAKI_VIDEO_RESOLUTION_PRESET_360p, CHIAKI_VIDEO_FPS_PRESET_60);
    ci.video_profile.codec = CHIAKI_CODEC_H264; ci.video_profile_auto_downgrade = true; ci.enable_dualsense = true;
    ci.packet_loss_max = .05; ci.enable_idr_on_fec_failure = true;
    if (chiaki_ffmpeg_decoder_init(&dec, &log, CHIAKI_CODEC_H264, 60, NULL, NULL, picture, NULL) != CHIAKI_ERR_SUCCESS) { SAY("No video decoder."); return 1; }
    dec.codec_context->flags |= AV_CODEC_FLAG_LOW_DELAY;
    if (chiaki_session_init(&session, &ci, &log) != CHIAKI_ERR_SUCCESS) { SAY("The session could not be made."); return 1; }
    chiaki_opus_decoder_init(&opus, &log);
    chiaki_opus_decoder_set_cb(&opus, soundIs, soundCame, NULL);
    chiaki_opus_decoder_get_sink(&opus, &sink);
    chiaki_session_set_audio_sink(&session, &sink);
    chiaki_session_set_video_sample_cb(&session, chiaki_ffmpeg_decoder_video_sample_cb, &dec);
    chiaki_session_set_event_cb(&session, event, NULL);
    if (chiaki_session_start(&session) != CHIAKI_ERR_SUCCESS) { SAY("The session could not begin."); return 1; }
    pthread_create(&t, NULL, watch, NULL);
    chiaki_controller_state_set_idle(&st);
    while (fgets(ln, sizeof ln, stdin)) {
        unsigned b, l2, r2; int lx, ly, rx, ry;
        if (sscanf(ln, "pad %u %u %u %d %d %d %d", &b, &l2, &r2, &lx, &ly, &rx, &ry) == 7) {
            st.buttons = b & 0xFFFF; st.l2_state = (uint8_t)l2; st.r2_state = (uint8_t)r2;
            st.left_x = (int16_t)lx; st.left_y = (int16_t)ly; st.right_x = (int16_t)rx; st.right_y = (int16_t)ry;
            chiaki_session_set_controller_state(&session, &st);
        } else if (sscanf(ln, "size %d %d", &w, &h) == 2 && w > 0 && h > 0 && w <= 640 && h <= 400) {
            pthread_mutex_lock(&sizeMu); outW = w; outH = h; pthread_mutex_unlock(&sizeMu);
        } else if (!strncmp(ln, "stop", 4)) break;
    }
    chiaki_controller_state_set_idle(&st); chiaki_session_set_controller_state(&session, &st);
    chiaki_session_stop(&session); chiaki_session_join(&session);
    return 0;
}

/* the way of a picture and of the sound, from the decoder on, exactly as in doStream */
static void *orders(void *p)
{
    char ln[256]; int w, h;
    (void)p;
    while (fgets(ln, sizeof ln, stdin)) {
        if (sscanf(ln, "size %d %d", &w, &h) == 2) { pthread_mutex_lock(&sizeMu); outW = w; outH = h; pthread_mutex_unlock(&sizeMu); }
        else if (!strncmp(ln, "stop", 4)) break;
    }
    _exit(0);
}
static int doRehearse(const char *path, int w, int h)
{
    ChiakiLog log; FILE *f = fopen(path, "rb"); AVCodecParserContext *ps; AVCodecContext *cc; uint8_t *d, *o; long n, at = 0; int on, k, i; pthread_t t;
    int16_t tone[960]; double ph = 0; uint64_t t0, no = 0;
    chiaki_log_init(&log, 0, quiet, NULL);
    if (!f) return 1;
    fseek(f, 0, SEEK_END); n = ftell(f); rewind(f); d = calloc(1, (size_t)n + 64); if (fread(d, 1, (size_t)n, f) != (size_t)n) return 1;
    outW = w; outH = h;
    if (chiaki_ffmpeg_decoder_init(&dec, &log, CHIAKI_CODEC_H264, 60, NULL, NULL, picture, NULL) != CHIAKI_ERR_SUCCESS) return 1;
    dec.codec_context->flags |= AV_CODEC_FLAG_LOW_DELAY;
    ps = av_parser_init(AV_CODEC_ID_H264); cc = avcodec_alloc_context3(avcodec_find_decoder(AV_CODEC_ID_H264));
    soundIs(2, 48000, NULL);
    pthread_create(&t, NULL, orders, NULL);
    SAY("Rehearsing.");
    t0 = chiaki_time_now_monotonic_us();
    while (at < n) {
        k = av_parser_parse2(ps, cc, &o, &on, d + at, (int)(n - at), AV_NOPTS_VALUE, AV_NOPTS_VALUE, 0);
        at += k;
        if (!on) continue;
        { uint8_t *b = calloc(1, (size_t)on + 64); memcpy(b, o, (size_t)on); chiaki_ffmpeg_decoder_video_sample_cb(b, (size_t)on, 0, false, &dec); free(b); }
        for (k = 0; k < (no % 3 ? 2 : 1); k++) {                           /* 100 pieces a second to 60 pictures */
            for (i = 0; i < 480; i++, ph += 2 * 3.14159265 * 440 / 48000) tone[i * 2] = tone[i * 2 + 1] = (int16_t)(8000 * sin(ph));
            soundCame(tone, 480, NULL);
        }
        no++;
        { int64_t left = (int64_t)(t0 + no * 1000000 / 60 - chiaki_time_now_monotonic_us()); if (left > 0) usleep((useconds_t)left); }
    }
    SAY("The rehearsal is over.");
    return 0;
}

int main(int n, char **a)
{
    char host[64] = "";
    signal(SIGPIPE, SIG_IGN);
    if (chiaki_lib_init() != CHIAKI_ERR_SUCCESS) return 1;
    if (n >= 2 && !strcmp(a[1], "find")) { if (n == 3) snprintf(host, sizeof host, "%s", a[2]); int r = find(host, sizeof host, 3000); SAY(r == 2 ? "on" : r < 0 ? "forbidden" : r ? "asleep" : "away"); return r != 2; }
    if (n == 4 && !strcmp(a[1], "pair")) return doPair(a[2], a[3]);
    if (n == 5 && !strcmp(a[1], "stream")) return doStream(a[2], atoi(a[3]), atoi(a[4]));
    if (n == 5 && !strcmp(a[1], "rehearse")) return doRehearse(a[2], atoi(a[3]), atoi(a[4]));
    SAY("gsplay find | pair KEYFILE ACCOUNT | stream KEYFILE W H");
    return 2;
}
