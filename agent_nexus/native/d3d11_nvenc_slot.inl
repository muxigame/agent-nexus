// Same-adapter resource primitives proven in the standalone d3d11/NVENC tests.
// The outer NVENC session is owned and serialized by the caller.
#include <cstdint>
#include <windows.h>
#include <d3d11.h>
#include <dxgi.h>
#include <wrl/client.h>
#include <nvEncodeAPI.h>

static_assert(NVENCAPI_MAJOR_VERSION == 12 && NVENCAPI_MINOR_VERSION == 2,
              "This contract uses the reviewed NVENC API 12.2 header.");

namespace anx_media_nvenc_probe {
using Microsoft::WRL::ComPtr;

enum class phase { empty, reusable, copying, ready_to_map, mapped, submitted, signaled, borrowed, unlock_done };
enum class result { ok, again, bad_state, incompatible, device_error, encoder_error };

struct slot {
    phase state = phase::empty;
    ComPtr<ID3D11Texture2D> target;
    ComPtr<ID3D11Query> copied;
    ComPtr<ID3D11DeviceContext> context;
    NV_ENC_REGISTERED_PTR registered = nullptr;
    NV_ENC_INPUT_PTR mapped = nullptr;
    NV_ENC_OUTPUT_PTR bitstream = nullptr;  // created and retained by caller
    HANDLE done = nullptr;                // per-slot registered auto-reset event
    NV_ENC_BUFFER_FORMAT format = NV_ENC_BUFFER_FORMAT_UNDEFINED;
    uint32_t width = 0, height = 0;
};

struct borrowed_au {
    const uint8_t *data = nullptr;
    uint32_t size = 0;
    uint64_t pts = 0;
    bool idr = false;
};

static bool same_device(ID3D11Device *expected, ID3D11Device *actual) {
    if (!expected || !actual) return false;
    ComPtr<IUnknown> left, right;
    return SUCCEEDED(expected->QueryInterface(IID_PPV_ARGS(left.GetAddressOf()))) &&
           SUCCEEDED(actual->QueryInterface(IID_PPV_ARGS(right.GetAddressOf()))) &&
           left.Get() == right.Get();
}

static bool expected_adapter(ID3D11Device *device, LUID expected) {
    if (!device) return false;
    ComPtr<IDXGIDevice> dxgi;
    ComPtr<IDXGIAdapter> adapter;
    DXGI_ADAPTER_DESC desc{};
    if (FAILED(device->QueryInterface(IID_PPV_ARGS(dxgi.GetAddressOf()))) ||
        FAILED(dxgi->GetAdapter(adapter.GetAddressOf())) ||
        FAILED(adapter->GetDesc(&desc))) return false;
    return desc.AdapterLuid.HighPart == expected.HighPart &&
           desc.AdapterLuid.LowPart == expected.LowPart;
}

// Session and output event are already live and verified by the future
// device-owner. Caller must explicitly retire the slot before tearing down
// those objects. The accepted BGRA path is single-sample and unscaled.
result register_slot(const NV_ENCODE_API_FUNCTION_LIST &api, void *encoder, ID3D11Device *session_device,
                     LUID expected, ID3D11Texture2D *owned, NV_ENC_OUTPUT_PTR output,
                     HANDLE completion, slot &s) {
    if (s.state != phase::empty || !encoder || !owned || !output || !completion || !api.nvEncRegisterResource)
        return result::bad_state;
    ComPtr<ID3D11Device> owner;
    owned->GetDevice(owner.GetAddressOf());
    if (!same_device(session_device, owner.Get()) || !expected_adapter(session_device, expected))
        return result::incompatible;
    D3D11_TEXTURE2D_DESC desc{};
    owned->GetDesc(&desc);
    if (desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM || desc.Usage != D3D11_USAGE_DEFAULT ||
        desc.CPUAccessFlags || desc.SampleDesc.Count != 1 || desc.SampleDesc.Quality ||
        desc.ArraySize != 1 || desc.MipLevels != 1 || (desc.Width & 1u) || (desc.Height & 1u))
        return result::incompatible;
    ComPtr<ID3D11DeviceContext> ctx;
    session_device->GetImmediateContext(ctx.GetAddressOf());
    ComPtr<ID3D11Query> query;
    const D3D11_QUERY_DESC qdesc{D3D11_QUERY_EVENT, 0};
    if (!ctx.Get() || FAILED(session_device->CreateQuery(&qdesc, query.GetAddressOf())))
        return result::device_error;
    NV_ENC_REGISTER_RESOURCE r{};
    r.version = NV_ENC_REGISTER_RESOURCE_VER;
    r.resourceType = NV_ENC_INPUT_RESOURCE_TYPE_DIRECTX;
    r.resourceToRegister = owned;
    r.width = desc.Width;
    r.height = desc.Height;
    r.bufferFormat = NV_ENC_BUFFER_FORMAT_ARGB;
    r.bufferUsage = NV_ENC_INPUT_IMAGE;
    if (api.nvEncRegisterResource(encoder, &r) != NV_ENC_SUCCESS || !r.registeredResource)
        return result::encoder_error;
    s.target = owned;
    s.context = ctx;
    s.copied = query;
    s.registered = r.registeredResource;
    s.bitstream = output;
    s.done = completion;
    s.width = desc.Width;
    s.height = desc.Height;
    s.format = r.bufferFormat;
    s.state = phase::reusable;
    return result::ok;
}

// A D3D11 event query is the conservative dependency used here. The eventual
// caller must ensure submission/progress while polling with DONOTFLUSH.
// Queue this operation during the borrowed DXGI lifetime; retain only our slot.
result enqueue_copy(ID3D11Texture2D *source, slot &s) {
    if (s.state != phase::reusable || !source || source == s.target.Get())
        return result::bad_state;
    ComPtr<ID3D11Device> a, b;
    source->GetDevice(a.GetAddressOf());
    s.target->GetDevice(b.GetAddressOf());
    D3D11_TEXTURE2D_DESC f{};
    source->GetDesc(&f);
    if (!same_device(a.Get(), b.Get()) || f.Width != s.width || f.Height != s.height ||
        f.Format != DXGI_FORMAT_B8G8R8A8_UNORM || f.MipLevels != 1 || f.ArraySize != 1 ||
        f.SampleDesc.Count != 1 || f.SampleDesc.Quality)
        return result::incompatible;
    s.context->CopyResource(s.target.Get(), source);
    s.context->End(s.copied.Get());
    s.state = phase::copying;
    return result::ok;
}

// A retained picture belongs to the last completed private slot, not a borrowed DXGI texture.
// Release completed its encoder use and no GPU write targets this slot between uses.
// Do not enqueue an event query for work that does not exist.
result reuse_completed(slot &s) {
    if (s.state != phase::reusable || !s.target || !s.registered || s.mapped)
        return result::bad_state;
    s.state = phase::ready_to_map;
    return result::ok;
}

result submit_after_copy(const NV_ENCODE_API_FUNCTION_LIST &api, void *encoder, slot &s,
                         uint64_t pts, bool force_idr) {
    if (!encoder || !api.nvEncMapInputResource || !api.nvEncEncodePicture ||
        (s.state != phase::copying && s.state != phase::ready_to_map && s.state != phase::mapped))
        return result::bad_state;
    if (s.state == phase::copying) {
        BOOL ready = FALSE;
        const HRESULT hr = s.context->GetData(s.copied.Get(), &ready, sizeof(ready),
                                              D3D11_ASYNC_GETDATA_DONOTFLUSH);
        if (FAILED(hr)) return result::device_error;
        if (hr == S_FALSE || !ready) return result::again;
        s.state = phase::ready_to_map;
    }
    if (s.state == phase::ready_to_map) {
        NV_ENC_MAP_INPUT_RESOURCE map{};
        map.version = NV_ENC_MAP_INPUT_RESOURCE_VER;
        map.registeredResource = s.registered;
        if (api.nvEncMapInputResource(encoder, &map) != NV_ENC_SUCCESS || !map.mappedResource)
            return result::encoder_error;
        s.mapped = map.mappedResource;
        s.state = phase::mapped;
    }
    NV_ENC_PIC_PARAMS pic{};
    pic.version = NV_ENC_PIC_PARAMS_VER;
    pic.inputBuffer = s.mapped;
    pic.bufferFmt = s.format;
    pic.inputWidth = s.width;
    pic.inputHeight = s.height;
    pic.inputTimeStamp = pts;
    pic.outputBitstream = s.bitstream;
    pic.completionEvent = s.done;
    pic.pictureStruct = NV_ENC_PIC_STRUCT_FRAME;
    if (force_idr) pic.encodePicFlags = NV_ENC_PIC_FLAG_FORCEIDR | NV_ENC_PIC_FLAG_OUTPUT_SPSPPS;
    const NVENCSTATUS status = api.nvEncEncodePicture(encoder, &pic);
    if (status == NV_ENC_ERR_ENCODER_BUSY) return result::again;
    if (status != NV_ENC_SUCCESS && status != NV_ENC_ERR_NEED_MORE_INPUT)
        return result::encoder_error;   // caller's failure recovery must retire the mapped slot
    s.state = phase::submitted;
    return result::ok;
}

// Event observer and lock/unlock must run through the same serialized owner.
// Poll in frame submission order. A signaled auto-reset event is consumed at
// most once; holding signaled state allows safe LockBitstream retry.
result poll_complete(const NV_ENCODE_API_FUNCTION_LIST &api, void *encoder, slot &s, borrowed_au &au) {
    if (!encoder || !api.nvEncLockBitstream ||
        (s.state != phase::submitted && s.state != phase::signaled)) return result::bad_state;
    if (s.state == phase::submitted) {
        const DWORD event = WaitForSingleObject(s.done, 0);
        if (event == WAIT_TIMEOUT) return result::again;
        if (event != WAIT_OBJECT_0) return result::device_error;
        s.state = phase::signaled;
    }
    NV_ENC_LOCK_BITSTREAM lock{};
    lock.version = NV_ENC_LOCK_BITSTREAM_VER;
    lock.outputBitstream = s.bitstream;
    lock.doNotWait = 0;  // NVIDIA desktop-duplication guidance; only after event
    if (api.nvEncLockBitstream(encoder, &lock) != NV_ENC_SUCCESS)
        return result::encoder_error;
    au.data = static_cast<const uint8_t *>(lock.bitstreamBufferPtr);
    au.size = lock.bitstreamSizeInBytes;
    au.pts = lock.outputTimeStamp;
    au.idr = lock.pictureType == NV_ENC_PIC_TYPE_IDR;
    s.state = phase::borrowed;
    return result::ok;
}

result release_complete(const NV_ENCODE_API_FUNCTION_LIST &api, void *encoder, slot &s) {
    if (!encoder || !api.nvEncUnlockBitstream || !api.nvEncUnmapInputResource ||
        (s.state != phase::borrowed && s.state != phase::unlock_done)) return result::bad_state;
    if (s.state == phase::borrowed) {
        if (api.nvEncUnlockBitstream(encoder, s.bitstream) != NV_ENC_SUCCESS)
            return result::encoder_error;
        s.state = phase::unlock_done;  // retrying unmap must never unlock twice
    }
    if (api.nvEncUnmapInputResource(encoder, s.mapped) != NV_ENC_SUCCESS)
        return result::encoder_error;
    s.mapped = nullptr;
    s.state = phase::reusable;
    return result::ok;
}

result unregister_idle(const NV_ENCODE_API_FUNCTION_LIST &api, void *encoder, slot &s) {
    if (!encoder || !api.nvEncUnregisterResource || s.state != phase::reusable)
        return result::bad_state;
    if (api.nvEncUnregisterResource(encoder, s.registered) != NV_ENC_SUCCESS)
        return result::encoder_error;
    s = slot{};
    return result::ok;
}
}
