#ifndef ANX_MEDIA_ABI_V1_H
#define ANX_MEDIA_ABI_V1_H

#include <stdint.h>

#ifdef ANX_MEDIA_DLL_EXPORT
#define ANX_MEDIA_API __declspec(dllexport)
#else
#define ANX_MEDIA_API
#endif

#ifdef __cplusplus
extern "C" {
#endif

typedef struct anx_media_session anx_media_session;

/* Windows x64 first. Fixed-width fields and the default C calling convention.
 * Pass size=sizeof(the struct), abi=ANX_MEDIA_ABI_V1. status is int32_t, not enum.
 * All calls on one serialized device-owner thread; caller keeps the device alive
 * through close. The driver backend loads the system NVENC DLL only after explicit opt-in. */
enum { ANX_MEDIA_ABI_V1 = 1 };
enum {
    ANX_MEDIA_OK = 0, ANX_MEDIA_AGAIN = 1, ANX_MEDIA_BUSY = 2,
    ANX_MEDIA_INVALID = -1, ANX_MEDIA_INCOMPATIBLE = -2, ANX_MEDIA_RESOURCE = -3
};
enum { ANX_MEDIA_DXGI_BGRA8 = 1, ANX_MEDIA_DXGI_NV12 = 2 };
/* A card that does not encode one of them: RESOURCE. */
enum { ANX_MEDIA_H264_420 = 1, ANX_MEDIA_AV1_420 = 2, ANX_MEDIA_HEVC_420 = 3 };
enum { ANX_MEDIA_AU_IDR = 1 };

typedef struct {
    uint32_t size, abi;
    uint64_t adapter_luid;
    void *d3d11_device;
    uint32_t width, height, profile, bitrate, fps_num, fps_den, max_inflight;
    uint32_t input_format;
} anx_media_cfg_v1;

typedef struct {
    uint32_t size, abi;
    uint64_t adapter_luid, frame_id, pts_us;
    void *borrowed_texture;
    uint32_t width, height, input_format, request_idr;
} anx_media_frame_v1;

typedef struct {
    uint32_t size, abi;
    uint64_t frame_id, pts_us;
    const uint8_t *borrowed_bytes;
    uint32_t nbytes, flags;
    uint64_t lease;
} anx_media_au_v1;

ANX_MEDIA_API int32_t anx_media_open_v1(const anx_media_cfg_v1 *cfg, anx_media_session **out);

/* Borrow only for this call. Real backend must submit the same-GPU copy (or
 * conversion) to its own surface during the borrow; it never retains the
 * duplication texture itself. Inputs are complete pictures with increasing
 * frame_id/PTS. AGAIN means unchanged state; a newer full picture may replace
 * the rejected one. Frame acceptance is distinct from encode completion. */
ANX_MEDIA_API int32_t anx_media_try_submit_v1(anx_media_session *s, const anx_media_frame_v1 *frame);

/* Success returns oldest completed unit and a nonzero, session-scoped lease.
 * Bytes are borrowed up to release. AGAIN/INVALID leave output unchanged.
 * In the real backend each unit is a complete Annex-B H.264 or HEVC access unit, or an
 * AV1 temporal unit (low-overhead OBUs). */
ANX_MEDIA_API int32_t anx_media_poll_v1(anx_media_session *s, anx_media_au_v1 *out);
ANX_MEDIA_API int32_t anx_media_release_v1(anx_media_session *s, uint64_t lease);

/* BUSY preserves both pending work and borrowed bytes; finish polling and release
 * all leases first. On success the handle is invalid. */
ANX_MEDIA_API int32_t anx_media_close_v1(anx_media_session *s);

/* Optional additive v1 export. Same owner, no in-flight work or borrowed AU.
 * Only bitrate changes; picture references and all other settings are retained.
 * INCOMPATIBLE means unavailable, BUSY means unchanged; RESOURCE means the
 * session must be retired and reopened before any new output is consumed. */
ANX_MEDIA_API int32_t anx_media_reconfigure_bitrate_v1(anx_media_session *s, uint32_t bitrate);

/* Re-encode the last owned image without reading or borrowing another desktop resource. */
ANX_MEDIA_API int32_t anx_media_repeat_v1(anx_media_session *s, uint64_t frame_id,
                                          uint64_t pts_us, uint32_t request_idr);
/* Thread-local last native error; static text, valid until the next call. */
ANX_MEDIA_API const char *anx_media_error_v1(void);
#ifdef __cplusplus
}
#endif
#endif
