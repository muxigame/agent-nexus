/* Android-only audio preview worker: the framework codecs read one private fd. */
#include <errno.h>
#include <limits.h>
#ifdef ANX_AUDIO_SMOKE_TRACE
#include <inttypes.h>
#endif
#include <media/NdkMediaCodec.h>
#include <media/NdkMediaExtractor.h>
#include <media/NdkMediaFormat.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

enum { INPUT_MAX = 8 * 1024 * 1024, RATE = 16000, MAX_SAMPLES = 8 * RATE };
enum { MP3 = 1, M4A, OGG };

static bool number(const char *text, long max, long *out) {
    char *end = NULL;
    if (!text || !*text || strspn(text, "0123456789") != strlen(text)) return false;
    errno = 0;
    long n = strtol(text, &end, 10);
    if (errno || *end || n < 0 || n > max) return false;
    *out = n;
    return true;
}

static bool container(int fd, int kind) {
    unsigned char b[12];
    if (pread(fd, b, sizeof(b), 0) != (ssize_t)sizeof(b)) return false;
    switch (kind) {
        case MP3: return !memcmp(b, "ID3", 3) || (b[0] == 0xff && (b[1] & 0xe0) == 0xe0);
        case M4A: return !memcmp(b + 4, "ftyp", 4);
        case OGG: return !memcmp(b, "OggS", 4);
        default: return false;
    }
}

static bool expected_mime(int kind, const char *mime) {
    return mime && ((kind == MP3 && !strcmp(mime, "audio/mpeg"))
        || (kind == M4A && !strcmp(mime, "audio/mp4a-latm"))
        || (kind == OGG && (!strcmp(mime, "audio/vorbis") || !strcmp(mime, "audio/opus"))));
}

static int64_t micros(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return -1;
    return (int64_t)ts.tv_sec * 1000000 + ts.tv_nsec / 1000;
}

static bool format_pcm(AMediaCodec *codec, int32_t *rate, int32_t *channels) {
    AMediaFormat *f = AMediaCodec_getOutputFormat(codec);
    if (!f) return false;
    int32_t encoding = 2;  // Android decoder default PCM 16-bit when the key is absent.
    AMediaFormat_getInt32(f, "pcm-encoding", &encoding);
    bool okay = AMediaFormat_getInt32(f, AMEDIAFORMAT_KEY_SAMPLE_RATE, rate)
        && AMediaFormat_getInt32(f, AMEDIAFORMAT_KEY_CHANNEL_COUNT, channels)
        && encoding == 2 && *rate >= 8000 && *rate <= 192000 && *channels >= 1 && *channels <= 8;
    AMediaFormat_delete(f);
    return okay;
}

static int32_t mono(const uint8_t *frame, int32_t channels) {
    int32_t sum = 0;
    for (int32_t c = 0; c < channels; ++c) {
        unsigned n = (unsigned)frame[2*c] | (unsigned)frame[2*c+1] << 8;
        sum += n >= 32768 ? (int32_t)n - 65536 : (int32_t)n;
    }
    return sum / channels;
}

static int reject_input(int stage, int error) {
#ifdef ANX_AUDIO_SMOKE_TRACE
    fprintf(stderr, "ANX_AUDIO_INPUT_REJECT stage=%d errno=%d\n", stage, error);
#else
    (void)stage;
    (void)error;
#endif
    return 2;
}

int main(int argc, char **argv) {
    long fd, kind, start, count;
    if (argc != 5 || !number(argv[1], INT_MAX, &fd) || !number(argv[2], OGG, &kind)
        || !number(argv[3], 120 * RATE, &start) || !number(argv[4], MAX_SAMPLES, &count) || !count)
        return reject_input(1, 0);
    struct stat st;
    if (fstat((int)fd, &st)) return reject_input(2, errno);
    if (!S_ISREG(st.st_mode) || st.st_size <= 0 || st.st_size > INPUT_MAX) return reject_input(3, 0);
    if (!container((int)fd, (int)kind)) return reject_input(4, 0);
    AMediaExtractor *x = AMediaExtractor_new();
    AMediaCodec *codec = NULL;
    AMediaFormat *track = NULL;
    bool started = false, input_done = false, output_done = false, more = false;
    uint8_t output[MAX_SAMPLES * 2];
    long written = 0;
    int32_t rate = 0, channels = 0;
    int result = 3;
#ifdef ANX_AUDIO_SMOKE_TRACE
    int64_t trace_origin = -1, trace_seek_pts = -1, trace_first_pts = -1, trace_last_pts = -1;
    int64_t trace_frames = 0;
    size_t trace_cap = 0;
    int32_t trace_offset = -1, trace_size = -1;
#endif
    if (!x || AMediaExtractor_setDataSourceFd(x, (int)fd, 0, st.st_size) != AMEDIA_OK) goto cleanup;
    size_t tracks = AMediaExtractor_getTrackCount(x);
    if (!tracks || tracks > 32) goto cleanup;
    for (size_t i = 0; i < tracks; ++i) {
        track = AMediaExtractor_getTrackFormat(x, i);
        const char *mime = NULL;
        if (track && AMediaFormat_getString(track, AMEDIAFORMAT_KEY_MIME, &mime)
            && expected_mime((int)kind, mime)) {
            codec = AMediaCodec_createDecoderByType(mime);
            if (!codec || AMediaExtractor_selectTrack(x, i) != AMEDIA_OK) goto cleanup;
            break;
        }
        if (track) AMediaFormat_delete(track);
        track = NULL;
    }
    if (!codec || !track) goto cleanup;
    const int64_t origin = AMediaExtractor_getSampleTime(x);
    if (origin < 0 || origin > 24LL * 60 * 60 * 1000000) goto cleanup;
    if (start && AMediaExtractor_seekTo(x, origin + (int64_t)start * 1000000 / RATE,
                                      AMEDIAEXTRACTOR_SEEK_PREVIOUS_SYNC) != AMEDIA_OK) goto cleanup;
#ifdef ANX_AUDIO_SMOKE_TRACE
    trace_origin = origin;
    trace_seek_pts = AMediaExtractor_getSampleTime(x);
#endif
    if (AMediaCodec_configure(codec, track, NULL, NULL, 0) != AMEDIA_OK || AMediaCodec_start(codec) != AMEDIA_OK)
        goto cleanup;
    started = true;

    const int64_t begin = micros();
    if (begin < 0) goto cleanup;
    /* Both the child's polling loop and the parent's process timeout are bounded.
       Time spent inside a stuck platform codec callback is covered by the parent. */
    while (!output_done && !more) {
        int64_t now = micros();
        if (now < begin || now - begin >= 4500000) goto cleanup;
        if (!input_done) {
            ssize_t id = AMediaCodec_dequeueInputBuffer(codec, 1000);
            if (id >= 0) {
                size_t cap = 0;
                uint8_t *p = AMediaCodec_getInputBuffer(codec, (size_t)id, &cap);
                ssize_t want = AMediaExtractor_getSampleSize(x);
                if (want < 0) {
                    if (AMediaCodec_queueInputBuffer(codec, (size_t)id, 0, 0, 0,
                                                     AMEDIACODEC_BUFFER_FLAG_END_OF_STREAM) != AMEDIA_OK) goto cleanup;
                    input_done = true;
                } else {
                    int64_t pts = AMediaExtractor_getSampleTime(x);
                    if (!p || !want || (size_t)want > cap || pts < 0 || pts > 24LL * 60 * 60 * 1000000)
                        goto cleanup;
                    if (AMediaExtractor_readSampleData(x, p, cap) != want
                        || AMediaCodec_queueInputBuffer(codec, (size_t)id, 0, (size_t)want, (uint64_t)pts, 0) != AMEDIA_OK)
                        goto cleanup;
                    AMediaExtractor_advance(x);
                }
            } else if (id != AMEDIACODEC_INFO_TRY_AGAIN_LATER) goto cleanup;
        }
        AMediaCodecBufferInfo info = {0};
        ssize_t id = AMediaCodec_dequeueOutputBuffer(codec, &info, 2000);
        if (id == AMEDIACODEC_INFO_OUTPUT_FORMAT_CHANGED) {
            if (!format_pcm(codec, &rate, &channels)) goto cleanup;
            continue;
        }
        if (id == AMEDIACODEC_INFO_TRY_AGAIN_LATER || id == AMEDIACODEC_INFO_OUTPUT_BUFFERS_CHANGED) continue;
        if (id < 0) goto cleanup;
        if (info.size > 0 && !(info.flags & AMEDIACODEC_BUFFER_FLAG_CODEC_CONFIG)) {
            if (!rate && !format_pcm(codec, &rate, &channels)) goto cleanup;
            size_t cap = 0;
            uint8_t *p = AMediaCodec_getOutputBuffer(codec, (size_t)id, &cap);
#ifdef ANX_AUDIO_SMOKE_TRACE
            if (trace_first_pts < 0) trace_first_pts = info.presentationTimeUs;
            trace_last_pts = info.presentationTimeUs;
            trace_cap = cap;
            trace_offset = info.offset;
            trace_size = info.size;
#endif
            if (!p || info.offset < 0 || (size_t)info.offset > cap
                || (size_t)info.size > cap - (size_t)info.offset || info.size % (2 * channels)) goto cleanup;
            p += info.offset;
            size_t frames = (size_t)info.size / (size_t)(2 * channels);
#ifdef ANX_AUDIO_SMOKE_TRACE
            trace_frames += (int64_t)frames;
#endif
            int64_t pts = info.presentationTimeUs;
            if (pts < 0 || pts > 24LL * 60 * 60 * 1000000) goto cleanup;
            for (;;) {
                int64_t target = origin + ((int64_t)start + written) * 1000000 / RATE;
                int64_t delta = target - pts;
                if (delta > 10000000 || (delta > 0 && (uint64_t)(delta * rate / 1000000) >= frames)) break;
                if (written == count) { more = true; break; }
                int32_t sample = 0;
                if (delta >= 0) {
                    int64_t scaled = delta * rate;
                    size_t i = (size_t)(scaled / 1000000);
                    int32_t a = mono(p + i * (size_t)(2 * channels), channels);
                    int32_t b = i + 1 < frames ? mono(p + (i + 1) * (size_t)(2 * channels), channels) : a;
                    sample = a + (int32_t)(((int64_t)(b - a) * (scaled % 1000000)) / 1000000);
                } else if (delta < -100000) {
                    /* Refuse a large sparse timeline instead of synthesizing a fake preview. */
                    goto cleanup;
                }
                output[2 * written] = (uint8_t)sample;
                output[2 * written + 1] = (uint8_t)((uint16_t)sample >> 8);
                ++written;
            }
        }
        output_done = (info.flags & AMEDIACODEC_BUFFER_FLAG_END_OF_STREAM) != 0;
        if (AMediaCodec_releaseOutputBuffer(codec, (size_t)id, false) != AMEDIA_OK) goto cleanup;
    }
    if (written > 0 && fputc(more, stdout) != EOF
        && fwrite(output, 2, (size_t)written, stdout) == (size_t)written && fflush(stdout) == 0) result = 0;
cleanup:
#ifdef ANX_AUDIO_SMOKE_TRACE
    fprintf(stderr, "ANX_AUDIO_TRACE kind=%ld result=%d origin=%" PRId64 " seek_pts=%" PRId64
            " first_pts=%" PRId64 " last_pts=%" PRId64 " pcm_frames=%" PRId64 " rate=%d channels=%d"
            " last_cap=%zu last_offset=%d last_size=%d output_done=%d written=%ld more=%d\n",
            kind, result, trace_origin, trace_seek_pts, trace_first_pts, trace_last_pts, trace_frames,
            rate, channels, trace_cap, trace_offset, trace_size, output_done, written, more);
#endif
    if (started) AMediaCodec_stop(codec);
    if (codec) AMediaCodec_delete(codec);
    if (track) AMediaFormat_delete(track);
    if (x) AMediaExtractor_delete(x);
    return result;
}
