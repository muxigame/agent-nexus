#include "anx_media_abi_v1.h"
#include "d3d11_nvenc_slot.inl"
#include <array>
#include <cstdio>
#include <new>

namespace {
using namespace anx_media_nvenc_probe;
constexpr size_t io_count=4;

struct io {
    slot frame;
    HANDLE done=nullptr;
    NV_ENC_OUTPUT_PTR out=nullptr;
    bool event_registered=false;
};
thread_local char last_error[128];

int32_t error(const char *step,int status=0) {
    sprintf_s(last_error,"%s (%d)",step,status);
    return ANX_MEDIA_RESOURCE;
}
template<class T> bool v1(const T *v) {
    return v && v->size==sizeof(T) && v->abi==ANX_MEDIA_ABI_V1;
}
}

struct anx_media_session {
    HMODULE lib=nullptr;
    NV_ENCODE_API_FUNCTION_LIST api{};
    void *enc=nullptr;
    anx_media_cfg_v1 cfg{};
    NV_ENC_INITIALIZE_PARAMS retained_init{};
    NV_ENC_CONFIG retained_config{};
    int dynamic_rate=-1;  // lazily query on the optional call only
    DWORD owner=GetCurrentThreadId();
    std::array<io,io_count> ring{};
    size_t next=0;
    io *inflight=nullptr, *last=nullptr;
    uint64_t id=0, pts=0, lease=0;
    bool requested_idr=false, submitted=false, borrowed=false, broken=false;

    ~anx_media_session() {
        if(enc) {
            for(auto &v:ring) {
                auto &s=v.frame;
                if(s.state==phase::borrowed || s.state==phase::unlock_done)
                    (void)release_complete(api,enc,s);
                if(s.state==phase::reusable) (void)unregister_idle(api,enc,s);
                if(s.state==phase::empty) {
                    if(v.out) (void)api.nvEncDestroyBitstreamBuffer(enc,v.out);
                    if(v.event_registered) {
                        NV_ENC_EVENT_PARAMS e{};
                        e.version=NV_ENC_EVENT_PARAMS_VER; e.completionEvent=v.done;
                        (void)api.nvEncUnregisterAsyncEvent(enc,&e);
                    }
                }
            }
            // If the device/session failed, destroy the encoder while the
            // retained texture and completion-event references still exist.
            (void)api.nvEncDestroyEncoder(enc);
        }
        for(auto &v:ring) if(v.done) CloseHandle(v.done);
        if(lib) FreeLibrary(lib);
    }
};
namespace {
GUID codec(const anx_media_cfg_v1 &cfg) {
    if(cfg.profile==ANX_MEDIA_AV1_420) return NV_ENC_CODEC_AV1_GUID;
    return cfg.profile==ANX_MEDIA_HEVC_420?NV_ENC_CODEC_HEVC_GUID:NV_ENC_CODEC_H264_GUID;
}
bool owner(const anx_media_session *s) { return s && s->owner==GetCurrentThreadId(); }

int32_t init(anx_media_session &s,const anx_media_cfg_v1 &cfg) {
    s.cfg=cfg;
    auto *device=static_cast<ID3D11Device *>(cfg.d3d11_device);
    const LUID luid{static_cast<DWORD>(cfg.adapter_luid), static_cast<LONG>(cfg.adapter_luid>>32)};
    if(!expected_adapter(device,luid)) return ANX_MEDIA_INCOMPATIBLE;
    s.lib=LoadLibraryExW(L"nvEncodeAPI64.dll",nullptr,LOAD_LIBRARY_SEARCH_SYSTEM32);
    if(!s.lib) return error("LoadLibraryExW(nvEncodeAPI64.dll)",static_cast<int>(GetLastError()));
    using make=NVENCSTATUS(NVENCAPI *)(NV_ENCODE_API_FUNCTION_LIST *);
    using maxver=NVENCSTATUS(NVENCAPI *)(uint32_t *);
#pragma warning(suppress:4191)
    const auto create=reinterpret_cast<make>(GetProcAddress(s.lib,"NvEncodeAPICreateInstance"));
#pragma warning(suppress:4191)
    const auto max_api=reinterpret_cast<maxver>(GetProcAddress(s.lib,"NvEncodeAPIGetMaxSupportedVersion"));
    uint32_t max_supported=0;
    if(!create || !max_api || max_api(&max_supported)!=NV_ENC_SUCCESS ||
            max_supported<((NVENCAPI_MAJOR_VERSION<<4)|NVENCAPI_MINOR_VERSION))
        return error("driver NVENC API 12.2 unavailable");
    s.api.version=NV_ENCODE_API_FUNCTION_LIST_VER;
    auto status=create(&s.api);
    if(status!=NV_ENC_SUCCESS) return error("NvEncodeAPICreateInstance",status);
    NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS op{};
    op.version=NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS_VER;
    op.device=device; op.deviceType=NV_ENC_DEVICE_TYPE_DIRECTX; op.apiVersion=NVENCAPI_VERSION;
    status=s.api.nvEncOpenEncodeSessionEx(&op,&s.enc);
    if(status!=NV_ENC_SUCCESS) return error("nvEncOpenEncodeSessionEx",status);
    const GUID encode=codec(cfg);
    NV_ENC_CAPS_PARAM query{};
    query.version=NV_ENC_CAPS_PARAM_VER; query.capsToQuery=NV_ENC_CAPS_ASYNC_ENCODE_SUPPORT;
    int async_supported=0;
    status=s.api.nvEncGetEncodeCaps(s.enc,encode,&query,&async_supported);
    if(status!=NV_ENC_SUCCESS || !async_supported) return error("codec or its asynchronous mode unavailable",status);
    uint32_t format_count=0;
    status=s.api.nvEncGetInputFormatCount(s.enc,encode,&format_count);
    if(status!=NV_ENC_SUCCESS || !format_count || format_count>128) return error("NVENC input format count",status);
    std::array<NV_ENC_BUFFER_FORMAT,128> formats{};
    uint32_t returned=0;
    status=s.api.nvEncGetInputFormats(s.enc,encode,formats.data(),format_count,&returned);
    bool supports_bgra=false;
    if(returned<=formats.size()) for(uint32_t i=0;i<returned;++i) supports_bgra|=formats[i]==NV_ENC_BUFFER_FORMAT_ARGB;
    if(status!=NV_ENC_SUCCESS || !supports_bgra) return error("NVENC BGRA input unavailable",status);
    // The newer codecs are there for the better picture: a better preset (about 0.5 ms more at 1080p) too.
    const GUID speed=cfg.profile==ANX_MEDIA_H264_420?NV_ENC_PRESET_P1_GUID:NV_ENC_PRESET_P4_GUID;
    NV_ENC_PRESET_CONFIG preset{};
    preset.version=NV_ENC_PRESET_CONFIG_VER; preset.presetCfg.version=NV_ENC_CONFIG_VER;
    status=s.api.nvEncGetEncodePresetConfigEx(s.enc,encode,speed,
                                           NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY,&preset);
    if(status!=NV_ENC_SUCCESS) return error("nvEncGetEncodePresetConfigEx",status);
    auto &ec=preset.presetCfg;
    ec.gopLength=NVENC_INFINITE_GOPLENGTH; ec.frameIntervalP=1;
    ec.rcParams.rateControlMode=NV_ENC_PARAMS_RC_CBR; ec.rcParams.averageBitRate=ec.rcParams.maxBitRate=cfg.bitrate;
    const uint64_t vbv_bits=static_cast<uint64_t>(cfg.bitrate)/2;
    ec.rcParams.vbvBufferSize=static_cast<uint32_t>(vbv_bits?vbv_bits:1);
    ec.rcParams.vbvInitialDelay=ec.rcParams.vbvBufferSize;
    ec.rcParams.enableLookahead=0; ec.rcParams.zeroReorderDelay=1;
    if(cfg.profile==ANX_MEDIA_AV1_420) {
        ec.profileGUID=NV_ENC_AV1_PROFILE_MAIN_GUID;
        auto &c=ec.encodeCodecConfig.av1Config;
        c.idrPeriod=NVENC_INFINITE_GOPLENGTH; c.repeatSeqHdr=1; c.chromaFormatIDC=1;
    } else if(cfg.profile==ANX_MEDIA_HEVC_420) {
        ec.profileGUID=NV_ENC_HEVC_PROFILE_MAIN_GUID;
        auto &c=ec.encodeCodecConfig.hevcConfig;
        c.idrPeriod=NVENC_INFINITE_GOPLENGTH; c.repeatSPSPPS=1; c.chromaFormatIDC=1;
    } else {
        ec.profileGUID=NV_ENC_H264_PROFILE_HIGH_GUID;
        auto &c=ec.encodeCodecConfig.h264Config;
        c.idrPeriod=NVENC_INFINITE_GOPLENGTH; c.repeatSPSPPS=1; c.chromaFormatIDC=1;
    }
    NV_ENC_INITIALIZE_PARAMS i{};
    i.version=NV_ENC_INITIALIZE_PARAMS_VER; i.encodeGUID=encode;
    i.presetGUID=speed; i.tuningInfo=NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY;
    i.encodeWidth=i.darWidth=cfg.width; i.encodeHeight=i.darHeight=cfg.height;
    i.frameRateNum=cfg.fps_num; i.frameRateDen=cfg.fps_den;
    i.enableEncodeAsync=1; i.enablePTD=1; i.encodeConfig=&ec;
    status=s.api.nvEncInitializeEncoder(s.enc,&i);
    if(status!=NV_ENC_SUCCESS) return error("nvEncInitializeEncoder",status);
    s.retained_config=ec;
    s.retained_init=i;
    s.retained_init.encodeConfig=&s.retained_config;
    for(auto &v:s.ring) {
        NV_ENC_CREATE_BITSTREAM_BUFFER out{}; out.version=NV_ENC_CREATE_BITSTREAM_BUFFER_VER;
        status=s.api.nvEncCreateBitstreamBuffer(s.enc,&out);
        if(status!=NV_ENC_SUCCESS) return error("nvEncCreateBitstreamBuffer",status);
        v.out=out.bitstreamBuffer;
        v.done=CreateEventW(nullptr,FALSE,FALSE,nullptr);
        if(!v.done) return error("CreateEventW",static_cast<int>(GetLastError()));
        NV_ENC_EVENT_PARAMS event{};
        event.version=NV_ENC_EVENT_PARAMS_VER; event.completionEvent=v.done;
        status=s.api.nvEncRegisterAsyncEvent(s.enc,&event);
        if(status!=NV_ENC_SUCCESS) return error("nvEncRegisterAsyncEvent",status);
        v.event_registered=true;
        D3D11_TEXTURE2D_DESC d{};
        d.Width=cfg.width; d.Height=cfg.height; d.MipLevels=d.ArraySize=d.SampleDesc.Count=1;
        d.Format=DXGI_FORMAT_B8G8R8A8_UNORM; d.Usage=D3D11_USAGE_DEFAULT; d.BindFlags=D3D11_BIND_RENDER_TARGET;
        ComPtr<ID3D11Texture2D> target;
        const auto hr=device->CreateTexture2D(&d,nullptr,target.GetAddressOf());
        if(FAILED(hr)) return error("CreateTexture2D",static_cast<int>(hr));
        const auto r=register_slot(s.api,s.enc,device,luid,target.Get(),v.out,v.done,v.frame);
        if(r!=result::ok) return error("register_slot",static_cast<int>(r));
    }
    return ANX_MEDIA_OK;
}
int32_t bind_input(anx_media_session &s,io &v,uint64_t frame,uint64_t pts,bool idr) {
    v.frame.context->Flush();   // sends copy/query now, without CPU Map
    s.requested_idr=idr || !s.id;
    s.id=frame; s.pts=pts; s.inflight=&v; s.submitted=s.borrowed=false;
    return ANX_MEDIA_OK;
}
}

const char *anx_media_error_v1(void) { return last_error; }
int32_t anx_media_open_v1(const anx_media_cfg_v1 *c,anx_media_session **out) {
    if(!out) return ANX_MEDIA_INVALID;
    *out=nullptr;
    if(!v1(c) || !c->d3d11_device || !c->width || !c->height || c->width>4096 || c->height>4096 ||
       !c->bitrate || c->bitrate>100000000 || !c->fps_num || c->fps_num>240 || c->fps_den!=1 ||
       c->max_inflight!=1) return ANX_MEDIA_INVALID;
    if((c->width&1u) || (c->height&1u) || c->input_format!=ANX_MEDIA_DXGI_BGRA8 ||
       c->profile<ANX_MEDIA_H264_420 || c->profile>ANX_MEDIA_HEVC_420)
        return ANX_MEDIA_INCOMPATIBLE;
    auto *s=new(std::nothrow) anx_media_session{};
    if(!s) return error("alloc media session");
    const int32_t status=init(*s,*c);
    if(status==ANX_MEDIA_OK) *out=s;
    else delete s;
    return status;
}
int32_t anx_media_try_submit_v1(anx_media_session *s,const anx_media_frame_v1 *f) {
    if(!owner(s) || s->broken || !v1(f) || !f->borrowed_texture || f->request_idr>1 ||
       f->frame_id<=s->id || (s->id && f->pts_us<=s->pts)) return ANX_MEDIA_INVALID;
    if(s->inflight) return ANX_MEDIA_AGAIN;
    if(f->adapter_luid!=s->cfg.adapter_luid || f->width!=s->cfg.width || f->height!=s->cfg.height ||
       f->input_format!=s->cfg.input_format) return ANX_MEDIA_INCOMPATIBLE;
    auto &v=s->ring[s->next];
    const auto status=enqueue_copy(static_cast<ID3D11Texture2D *>(f->borrowed_texture),v.frame);
    if(status==result::incompatible) return ANX_MEDIA_INCOMPATIBLE;
    if(status!=result::ok) return error("enqueue_copy",static_cast<int>(status));
    s->next=(s->next+1)%s->ring.size();
    return bind_input(*s,v,f->frame_id,f->pts_us,f->request_idr!=0);
}
int32_t anx_media_repeat_v1(anx_media_session *s,uint64_t id,uint64_t pts,uint32_t idr) {
    if(!owner(s) || s->broken || !s->last || id<=s->id || pts<=s->pts || idr>1) return ANX_MEDIA_INVALID;
    if(s->inflight) return ANX_MEDIA_AGAIN;
    if(reuse_completed(s->last->frame)!=result::ok) return ANX_MEDIA_INVALID;
    return bind_input(*s,*s->last,id,pts,idr!=0);
}
int32_t anx_media_poll_v1(anx_media_session *s,anx_media_au_v1 *out) {
    if(!owner(s) || s->broken || !v1(out) || s->borrowed) return ANX_MEDIA_INVALID;
    if(!s->inflight) return ANX_MEDIA_AGAIN;
    auto &v=s->inflight->frame;
    if(!s->submitted) {
        auto r=submit_after_copy(s->api,s->enc,v,s->pts,s->requested_idr);
        if(r==result::again) return ANX_MEDIA_AGAIN;
        if(r!=result::ok) { s->broken=true; return error("submit_after_copy",static_cast<int>(r)); }
        s->submitted=true;
    }
    borrowed_au au;
    auto r=poll_complete(s->api,s->enc,v,au);
    if(r==result::again) return ANX_MEDIA_AGAIN;
    if(r!=result::ok) { s->broken=true; return error("poll_complete",static_cast<int>(r)); }
    if(!au.data || !au.size || au.pts!=s->pts || (s->requested_idr && !au.idr)) {
        s->broken=true;
        return error("invalid NVENC output AU");
    }
    s->borrowed=true;
    s->lease=s->id;
    out->frame_id=s->id; out->pts_us=au.pts; out->borrowed_bytes=au.data; out->nbytes=au.size;
    out->flags=au.idr?static_cast<uint32_t>(ANX_MEDIA_AU_IDR):0u; out->lease=s->lease;
    return ANX_MEDIA_OK;
}
int32_t anx_media_release_v1(anx_media_session *s,uint64_t lease) {
    if(!owner(s) || !s->borrowed || !lease || lease!=s->lease) return ANX_MEDIA_INVALID;
    const auto r=release_complete(s->api,s->enc,s->inflight->frame);
    if(r!=result::ok) { s->broken=true; return error("release_complete",static_cast<int>(r)); }
    s->last=s->inflight; s->inflight=nullptr; s->borrowed=false;
    return ANX_MEDIA_OK;
}
int32_t anx_media_reconfigure_bitrate_v1(anx_media_session *s,uint32_t rate) {
    if(!owner(s) || s->broken || !rate || rate>100000000u) return ANX_MEDIA_INVALID;
    if(s->inflight || s->borrowed) return ANX_MEDIA_BUSY;
    if(rate==s->cfg.bitrate) return ANX_MEDIA_OK;
    if(!s->api.nvEncReconfigureEncoder) return ANX_MEDIA_INCOMPATIBLE;
    if(s->dynamic_rate<0) {
        NV_ENC_CAPS_PARAM query{};
        query.version=NV_ENC_CAPS_PARAM_VER;
        query.capsToQuery=NV_ENC_CAPS_SUPPORT_DYN_BITRATE_CHANGE;
        int supported=0;
        const auto cap=s->api.nvEncGetEncodeCaps(s->enc,codec(s->cfg),&query,&supported);
        s->dynamic_rate=(cap==NV_ENC_SUCCESS && supported)?1:0;
    }
    if(!s->dynamic_rate) return ANX_MEDIA_INCOMPATIBLE;
    NV_ENC_CONFIG config=s->retained_config;
    config.rcParams.averageBitRate=rate;
    config.rcParams.maxBitRate=rate;
    // Keep the original VBV, profile, geometry, frame rate and reference state.
    NV_ENC_RECONFIGURE_PARAMS p{};
    p.version=NV_ENC_RECONFIGURE_PARAMS_VER;
    p.reInitEncodeParams=s->retained_init;
    p.reInitEncodeParams.encodeConfig=&config;
    p.resetEncoder=0;
    p.forceIDR=0;
    const auto status=s->api.nvEncReconfigureEncoder(s->enc,&p);
    if(status!=NV_ENC_SUCCESS) {
        // Driver state after failure is not assumed valid.
        s->broken=true;
        return error("nvEncReconfigureEncoder",status);
    }
    s->retained_config=config;
    s->retained_init=p.reInitEncodeParams;
    s->retained_init.encodeConfig=&s->retained_config;
    s->cfg.bitrate=rate;
    return ANX_MEDIA_OK;
}
int32_t anx_media_close_v1(anx_media_session *s) {
    if(!owner(s)) return ANX_MEDIA_INVALID;
    delete s;  // caller guarantees no borrowed pointer is used after close
    return ANX_MEDIA_OK;
}
