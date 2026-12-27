#define PY_SSIZE_T_CLEAN
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX

#include <Python.h>
#include <windows.h>
#include <objbase.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <wincodec.h>
#include <mmdeviceapi.h>
#include <audioclient.h>
#include <mfapi.h>
#include <mfidl.h>
#include <mftransform.h>
#include <mferror.h>
#include <strmif.h>
#include <codecapi.h>
#include <propvarutil.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

// ---------------------------------------------------------------------------
// Constants & Explicit GUIDs (MinGW64 & MSVC portable, 0 external SDKs)
// ---------------------------------------------------------------------------

static constexpr int CODEC_H264 = 1;
static constexpr int CODEC_JPEG = 2;
static constexpr int FLAG_KEYFRAME = 1;

static const char *CAP_CAPSULE = "ginkgo.screen.capturer";
static const char *DEC_CAPSULE = "ginkgo.screen.decoder";
static const char *AUD_CAPSULE = "ginkgo.screen.audio_capturer";
static const char *SCHED_CAPSULE = "ginkgo.screen.scheduler";

static const GUID kCLSID_CMSH264EncoderMFT = {
    0x6CA50344, 0x051A, 0x4DED, {0x97, 0x79, 0xA4, 0x33, 0x05, 0x16, 0x5E, 0x35}
};
static const GUID kCLSID_CMSH264DecoderMFT = {
    0x62CE7E72, 0x4C71, 0x4D20, {0xB1, 0x5D, 0x45, 0x28, 0x31, 0xA8, 0x7D, 0x9D}
};
static const GUID kMFMediaType_Video = {
    0x73646976, 0x0000, 0x0010, {0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71}
};
static const GUID kMFVideoFormat_H264 = {
    0x34363248, 0x0000, 0x0010, {0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71}
};
static const GUID kMFVideoFormat_NV12 = {
    0x3231564E, 0x0000, 0x0010, {0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71}
};
static const GUID kMF_MT_MAJOR_TYPE = {
    0x48EBA18E, 0xF8C9, 0x4687, {0xBF, 0x11, 0x0A, 0x74, 0xC9, 0xF9, 0x6A, 0x8F}
};
static const GUID kMF_MT_SUBTYPE = {
    0xF7E34C9A, 0x42E8, 0x4714, {0xB7, 0x4B, 0xCB, 0x29, 0xD7, 0x2C, 0x35, 0xE5}
};
static const GUID kMF_MT_AVG_BITRATE = {
    0x20332624, 0xFB0D, 0x4D9E, {0xBD, 0x0D, 0xCB, 0xF6, 0x78, 0x6C, 0x10, 0x2E}
};
static const GUID kMF_MT_INTERLACE_MODE = {
    0xE2724BB8, 0xE676, 0x4806, {0xB4, 0xB2, 0xA8, 0xD6, 0xEF, 0xB4, 0x4C, 0xCD}
};
static const GUID kMF_MT_FRAME_SIZE = {
    0x1652C33D, 0xD6B2, 0x4012, {0xB8, 0x34, 0x72, 0x03, 0x08, 0x49, 0xA3, 0x7D}
};
static const GUID kMF_MT_FRAME_RATE = {
    0xC459A2E8, 0x3D2C, 0x4E44, {0xB1, 0x32, 0xFE, 0xE5, 0x15, 0x6C, 0x7B, 0xB0}
};
static const GUID kMF_MT_PIXEL_ASPECT_RATIO = {
    0xC6376A1E, 0x8D0A, 0x4027, {0xBE, 0x45, 0x6D, 0x9A, 0x0A, 0xD3, 0x9B, 0xB6}
};
static const GUID kMF_MT_MPEG2_PROFILE = {
    0xAD76A80B, 0x2D5C, 0x4E0B, {0xB3, 0x75, 0x64, 0xE5, 0x20, 0x13, 0x70, 0x36}
};
static const GUID kMF_MT_DEFAULT_STRIDE = {
    0x644B4E48, 0x1E02, 0x4516, {0xB0, 0xEB, 0xC0, 0x1C, 0xA9, 0xD4, 0x9A, 0xC6}
};
static const GUID kMF_MT_MINIMUM_DISPLAY_APERTURE = {
    0xD7388766, 0x18FE, 0x48C6, {0xA1, 0x77, 0xEE, 0x89, 0x48, 0x67, 0xC8, 0xC4}
};
static const GUID kCODECAPI_AVLowLatencyMode = {
    0x9C27891A, 0xED7A, 0x40E1, {0x88, 0xE8, 0xB2, 0x27, 0x27, 0xA0, 0x24, 0xEE}
};
static const GUID kCODECAPI_AVEncCommonRateControlMode = {
    0x1C0608E9, 0x370C, 0x4710, {0x8A, 0x58, 0xCB, 0x61, 0x81, 0xC8, 0x0B, 0xBE}
};
static const GUID kCODECAPI_AVEncCommonMeanBitRate = {
    0xF7222374, 0x2144, 0x4815, {0xB5, 0x50, 0xA3, 0x7F, 0x8E, 0x12, 0xEE, 0x52}
};
static const GUID kCODECAPI_AVEncMPVGOPSize = {
    0x95F31B26, 0x95A4, 0x41AA, {0x93, 0x03, 0x24, 0x6A, 0x7F, 0xC6, 0xEE, 0xF1}
};
static const GUID kCODECAPI_AVEncVideoForceKeyFrame = {
    0x398C1B98, 0x8353, 0x475A, {0x9E, 0xF2, 0x8F, 0x26, 0x5D, 0x26, 0x03, 0x45}
};
static const GUID kCODECAPI_AVEncMPVDefaultBPictureCount = {
    0x8D390AAC, 0xDC5C, 0x4200, {0xB5, 0x7F, 0x81, 0x4D, 0x04, 0xBA, 0xBA, 0xB2}
};
static const GUID kMFT_CATEGORY_VIDEO_ENCODER = {
    0xF79EAC7D, 0xE545, 0x4387, {0xBD, 0xEE, 0xD6, 0x47, 0xD7, 0xBD, 0xE4, 0x2A}
};
static const GUID kMF_TRANSFORM_ASYNC = {
    0xF81A699A, 0x649A, 0x497D, {0x8C, 0x73, 0x29, 0xF8, 0xFE, 0xD6, 0xAD, 0x7A}
};
static const GUID kMF_TRANSFORM_ASYNC_UNLOCK = {
    0xE5666D6B, 0x3422, 0x4EB6, {0xA4, 0x21, 0xDA, 0x7D, 0xB1, 0xF8, 0xE2, 0x07}
};
static const GUID kMFT_FRIENDLY_NAME_Attribute = {
    0x314FFBAE, 0x5B41, 0x4C95, {0x9C, 0x19, 0x4E, 0x7D, 0x58, 0x6F, 0xAC, 0xE3}
};
static const GUID kIID_IMFMediaEventGenerator = {
    0x2CD0BD52, 0xBCD5, 0x4B89, {0xB6, 0x2C, 0xEA, 0xDC, 0x0C, 0x03, 0x1E, 0x7D}
};
static constexpr MediaEventType kMETransformNeedInput = 601;   // METransformNeedInput (600 is METransformUnknown)
static constexpr MediaEventType kMETransformHaveOutput = 602;  // METransformHaveOutput
static constexpr DWORD kMF_EVENT_FLAG_NO_WAIT = 0x00000001u;
static constexpr HRESULT kMF_E_NO_EVENTS_AVAILABLE = static_cast<HRESULT>(0xC00D3E80L);
static const GUID kIID_ICodecAPI = {
    0x901DB4C7, 0x31CE, 0x41A2, {0x85, 0xDC, 0x8F, 0xA0, 0xBF, 0x41, 0xB8, 0xDA}
};
static const GUID kIID_IMFTransform = {
    0xBF94C121, 0x5B05, 0x4E6F, {0x80, 0x00, 0xBA, 0x59, 0x89, 0x61, 0x41, 0x4D}
};
static const GUID kCLSID_MMDeviceEnumerator = {
    0xBCDE0395, 0xE52F, 0x467C, {0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E}
};
static const GUID kIID_IMMDeviceEnumerator = {
    0xA95664D2, 0x9614, 0x4F35, {0xA7, 0x46, 0xDE, 0x8D, 0xB6, 0x36, 0x17, 0xE6}
};
static const GUID kIID_IAudioClient = {
    0x1CB9AD4C, 0xDBFA, 0x4C32, {0xB1, 0x78, 0xC2, 0xF5, 0x68, 0xA7, 0x03, 0xB2}
};
static const GUID kIID_IAudioCaptureClient = {
    0xC8ADBD64, 0xE71E, 0x48A0, {0xA4, 0xDE, 0x18, 0x5C, 0x39, 0x5C, 0xD3, 0x17}
};
static const GUID kKSDATAFORMAT_SUBTYPE_IEEE_FLOAT = {
    0x00000003, 0x0000, 0x0010, {0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71}
};
static const GUID kKSDATAFORMAT_SUBTYPE_PCM = {
    0x00000001, 0x0000, 0x0010, {0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71}
};
static const GUID kCLSID_WICImagingFactory = {
    0xCACAF262, 0x9370, 0x4615, {0xA1, 0x3B, 0x9F, 0x55, 0x39, 0xDA, 0x4C, 0x0A}
};
static const GUID kIID_IWICImagingFactory = {
    0xEC5EC8A9, 0xC395, 0x4314, {0x9C, 0x77, 0x54, 0xD7, 0xA9, 0x35, 0xFF, 0x70}
};
static const GUID kGUID_ContainerFormatJpeg = {
    0x19E4A5AA, 0x5662, 0x4FC5, {0xA0, 0xC0, 0x17, 0x58, 0x02, 0x8E, 0x10, 0x57}
};
static const GUID kGUID_WICPixelFormat32bppBGRA = {
    0x6FDDC324, 0x4E03, 0x4BFE, {0xB1, 0x85, 0x3D, 0x77, 0x76, 0x8D, 0xC9, 0x0F}
};
static const GUID kGUID_WICPixelFormat24bppBGR = {
    0x6FDDC324, 0x4E03, 0x4BFE, {0xB1, 0x85, 0x3D, 0x77, 0x76, 0x8D, 0xC9, 0x0C}
};
static const GUID kIID_IDXGIDevice = {
    0x54EC77FA, 0x1377, 0x44E6, {0x8C, 0x32, 0x88, 0xFD, 0x5F, 0x44, 0xC8, 0x4C}
};
static const GUID kIID_IDXGIOutput1 = {
    0x00CDDEA8, 0x939B, 0x4B83, {0xA3, 0x40, 0xA6, 0x85, 0x22, 0x66, 0x66, 0xCC}
};
static const GUID kIID_ID3D11Texture2D = {
    0x6F15AAF2, 0xD208, 0x4E89, {0x9A, 0xB4, 0x48, 0x95, 0x35, 0xD3, 0x4F, 0x9C}
};

// Process-tree exclude loopback structs (Windows 10 Build 20348+ / Windows 11)
static constexpr DWORD kAUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1;
static constexpr DWORD kPROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE = 1;
static const wchar_t *kVIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK = L"VAD\\Process_Loopback";

struct GinkgoProcessLoopbackParams {
    DWORD targetProcessId;
    DWORD processLoopbackMode;
};

struct GinkgoAudioClientActivationParams {
    DWORD activationType;
    GinkgoProcessLoopbackParams processLoopbackParams;
};

// ---------------------------------------------------------------------------
// Minimal RAII COM helpers
// ---------------------------------------------------------------------------

template <typename T>
class ComPtr {
public:
    ComPtr() : ptr_(nullptr) {}
    ~ComPtr() { reset(); }
    ComPtr(const ComPtr &) = delete;
    ComPtr &operator=(const ComPtr &) = delete;
    ComPtr(ComPtr &&other) noexcept : ptr_(other.ptr_) { other.ptr_ = nullptr; }
    ComPtr &operator=(ComPtr &&other) noexcept {
        if (this != &other) {
            reset();
            ptr_ = other.ptr_;
            other.ptr_ = nullptr;
        }
        return *this;
    }

    void reset(T *p = nullptr) {
        if (ptr_) ptr_->Release();
        ptr_ = p;
    }
    T *get() const { return ptr_; }
    T **put() {
        reset();
        return &ptr_;
    }
    T *operator->() const { return ptr_; }
    explicit operator bool() const { return ptr_ != nullptr; }

private:
    T *ptr_;
};

class ScopedComInit {
public:
    explicit ScopedComInit(DWORD flags = COINIT_MULTITHREADED) {
        HRESULT hr = CoInitializeEx(nullptr, flags);
        should_uninit_ = (hr == S_OK || hr == S_FALSE);
    }
    ~ScopedComInit() {
        if (should_uninit_) CoUninitialize();
    }
    ScopedComInit(const ScopedComInit &) = delete;
    ScopedComInit &operator=(const ScopedComInit &) = delete;

private:
    bool should_uninit_ = false;
};

// ---------------------------------------------------------------------------
// Dynamic Media Foundation loader (gracefully absent on Windows N Edition)
// ---------------------------------------------------------------------------

struct MfApi {
    HMODULE dll = nullptr;
    HRESULT (WINAPI *MFStartup)(ULONG, DWORD) = nullptr;
    HRESULT (WINAPI *MFShutdown)() = nullptr;
    HRESULT (WINAPI *MFCreateMediaType)(IMFMediaType **) = nullptr;
    HRESULT (WINAPI *MFCreateSample)(IMFSample **) = nullptr;
    HRESULT (WINAPI *MFCreateMemoryBuffer)(DWORD, IMFMediaBuffer **) = nullptr;
    HRESULT (WINAPI *MFTEnumEx)(GUID, UINT32, const MFT_REGISTER_TYPE_INFO *,
                                const MFT_REGISTER_TYPE_INFO *, IMFActivate ***, UINT32 *) = nullptr;
    bool loaded = false;
    bool started = false;
    std::mutex mu;

    bool ensure_started() {
        std::lock_guard<std::mutex> lock(mu);
        if (started) return true;
        if (!loaded) {
            loaded = true;
            dll = LoadLibraryW(L"mfplat.dll");
            if (!dll) return false;
            MFStartup = reinterpret_cast<decltype(MFStartup)>(reinterpret_cast<void *>(GetProcAddress(dll, "MFStartup")));
            MFShutdown = reinterpret_cast<decltype(MFShutdown)>(reinterpret_cast<void *>(GetProcAddress(dll, "MFShutdown")));
            MFCreateMediaType = reinterpret_cast<decltype(MFCreateMediaType)>(reinterpret_cast<void *>(GetProcAddress(dll, "MFCreateMediaType")));
            MFCreateSample = reinterpret_cast<decltype(MFCreateSample)>(reinterpret_cast<void *>(GetProcAddress(dll, "MFCreateSample")));
            MFCreateMemoryBuffer = reinterpret_cast<decltype(MFCreateMemoryBuffer)>(reinterpret_cast<void *>(GetProcAddress(dll, "MFCreateMemoryBuffer")));
            MFTEnumEx = reinterpret_cast<decltype(MFTEnumEx)>(reinterpret_cast<void *>(GetProcAddress(dll, "MFTEnumEx")));
        }
        if (!MFStartup || !MFCreateMediaType || !MFCreateSample || !MFCreateMemoryBuffer) {
            return false;
        }
        // MF_VERSION = 0x00020070 (Windows 7+), MFSTARTUP_LITE = 0x1
        HRESULT hr = MFStartup(0x00020070u, 1u);
        if (FAILED(hr)) {
            hr = MFStartup(0x00010070u, 1u);
        }
        if (SUCCEEDED(hr)) {
            started = true;
        }
        return started;
    }
};

static MfApi g_mf;

static inline uint64_t pack_u32_pair(uint32_t hi, uint32_t lo) {
    return (static_cast<uint64_t>(hi) << 32) | static_cast<uint64_t>(lo);
}

// ---------------------------------------------------------------------------
// Monitor enumeration
// ---------------------------------------------------------------------------

struct MonitorInfoItem {
    int index = 0;
    HMONITOR hmon = nullptr;
    std::wstring device_name;
    int left = 0;
    int top = 0;
    int width = 0;
    int height = 0;
    bool is_primary = false;
};

static BOOL CALLBACK enum_monitors_proc(HMONITOR hmon, HDC, LPRECT, LPARAM lparam) {
    auto *out = reinterpret_cast<std::vector<MonitorInfoItem> *>(lparam);
    MONITORINFOEXW mi{};
    mi.cbSize = sizeof(mi);
    if (!GetMonitorInfoW(hmon, &mi)) {
        return TRUE;
    }
    MonitorInfoItem item;
    item.index = static_cast<int>(out->size());
    item.hmon = hmon;
    item.device_name = mi.szDevice;
    item.left = mi.rcMonitor.left;
    item.top = mi.rcMonitor.top;
    item.width = mi.rcMonitor.right - mi.rcMonitor.left;
    item.height = mi.rcMonitor.bottom - mi.rcMonitor.top;
    item.is_primary = (mi.dwFlags & MONITORINFOF_PRIMARY) != 0;
    if (item.width > 0 && item.height > 0) {
        out->push_back(std::move(item));
    }
    return TRUE;
}

static std::vector<MonitorInfoItem> enumerate_monitors() {
    std::vector<MonitorInfoItem> list;
    EnumDisplayMonitors(nullptr, nullptr, enum_monitors_proc, reinterpret_cast<LPARAM>(&list));
    return list;
}

// ---------------------------------------------------------------------------
// Image scaling & color conversion (BGRA <-> NV12)
// ---------------------------------------------------------------------------

static void compute_target_size(int src_w, int src_h, int max_w, int max_h, int &out_w, int &out_h) {
    if (src_w <= 0 || src_h <= 0) {
        out_w = 2;
        out_h = 2;
        return;
    }
    double sx = (max_w > 0 && src_w > max_w) ? static_cast<double>(max_w) / src_w : 1.0;
    double sy = (max_h > 0 && src_h > max_h) ? static_cast<double>(max_h) / src_h : 1.0;
    double s = std::min(sx, sy);
    out_w = std::max(2, static_cast<int>(std::lround(src_w * s)) & ~1);
    out_h = std::max(2, static_cast<int>(std::lround(src_h * s)) & ~1);
}

static void downscale_bgra(
    const uint8_t *src, int src_w, int src_h, int src_stride,
    uint8_t *dst, int dst_w, int dst_h
) {
    if (src_w == dst_w && src_h == dst_h) {
        for (int y = 0; y < dst_h; ++y) {
            std::memcpy(dst + static_cast<size_t>(y) * dst_w * 4,
                        src + static_cast<size_t>(y) * src_stride,
                        static_cast<size_t>(dst_w) * 4);
        }
        return;
    }
    // Fast bilinear / box-friendly fixed-point scaler (16.16)
    const uint32_t x_step = static_cast<uint32_t>((static_cast<uint64_t>(src_w) << 16) / dst_w);
    const uint32_t y_step = static_cast<uint32_t>((static_cast<uint64_t>(src_h) << 16) / dst_h);
    uint32_t sy_fp = y_step >> 1;
    for (int y = 0; y < dst_h; ++y) {
        int sy0 = std::min(static_cast<int>(sy_fp >> 16), src_h - 1);
        int sy1 = std::min(sy0 + 1, src_h - 1);
        uint32_t fy = (sy_fp >> 8) & 0xFF;
        uint32_t iy = 256 - fy;
        const uint8_t *row0 = src + static_cast<size_t>(sy0) * src_stride;
        const uint8_t *row1 = src + static_cast<size_t>(sy1) * src_stride;
        uint8_t *out_row = dst + static_cast<size_t>(y) * dst_w * 4;
        uint32_t sx_fp = x_step >> 1;
        for (int x = 0; x < dst_w; ++x) {
            int sx0 = std::min(static_cast<int>(sx_fp >> 16), src_w - 1);
            int sx1 = std::min(sx0 + 1, src_w - 1);
            uint32_t fx = (sx_fp >> 8) & 0xFF;
            uint32_t ix = 256 - fx;
            const uint8_t *p00 = row0 + sx0 * 4;
            const uint8_t *p10 = row0 + sx1 * 4;
            const uint8_t *p01 = row1 + sx0 * 4;
            const uint8_t *p11 = row1 + sx1 * 4;
            uint32_t w00 = ix * iy;
            uint32_t w10 = fx * iy;
            uint32_t w01 = ix * fy;
            uint32_t w11 = fx * fy;
            out_row[x * 4 + 0] = static_cast<uint8_t>((p00[0] * w00 + p10[0] * w10 + p01[0] * w01 + p11[0] * w11) >> 16);
            out_row[x * 4 + 1] = static_cast<uint8_t>((p00[1] * w00 + p10[1] * w10 + p01[1] * w01 + p11[1] * w11) >> 16);
            out_row[x * 4 + 2] = static_cast<uint8_t>((p00[2] * w00 + p10[2] * w10 + p01[2] * w01 + p11[2] * w11) >> 16);
            out_row[x * 4 + 3] = 255;
            sx_fp += x_step;
        }
        sy_fp += y_step;
    }
}

static inline uint8_t clamp_u8(int v) {
    return static_cast<uint8_t>(v < 0 ? 0 : (v > 255 ? 255 : v));
}

static void bgra_to_nv12(const uint8_t *bgra, int w, int h, uint8_t *nv12) {
    uint8_t *y_plane = nv12;
    uint8_t *uv_plane = nv12 + static_cast<size_t>(w) * h;

    for (int y = 0; y < h; y += 2) {
        const uint8_t *row0 = bgra + static_cast<size_t>(y) * w * 4;
        const uint8_t *row1 = bgra + static_cast<size_t>(y + 1) * w * 4;
        uint8_t *y0 = y_plane + static_cast<size_t>(y) * w;
        uint8_t *y1 = y_plane + static_cast<size_t>(y + 1) * w;
        uint8_t *uv = uv_plane + static_cast<size_t>(y / 2) * w;

        for (int x = 0; x < w; x += 2) {
            const uint8_t *p00 = row0 + x * 4;
            const uint8_t *p01 = row0 + (x + 1) * 4;
            const uint8_t *p10 = row1 + x * 4;
            const uint8_t *p11 = row1 + (x + 1) * 4;

            y0[x]     = clamp_u8(((66 * p00[2] + 129 * p00[1] + 25 * p00[0] + 128) >> 8) + 16);
            y0[x + 1] = clamp_u8(((66 * p01[2] + 129 * p01[1] + 25 * p01[0] + 128) >> 8) + 16);
            y1[x]     = clamp_u8(((66 * p10[2] + 129 * p10[1] + 25 * p10[0] + 128) >> 8) + 16);
            y1[x + 1] = clamp_u8(((66 * p11[2] + 129 * p11[1] + 25 * p11[0] + 128) >> 8) + 16);

            int r = (p00[2] + p01[2] + p10[2] + p11[2] + 2) >> 2;
            int g = (p00[1] + p01[1] + p10[1] + p11[1] + 2) >> 2;
            int b = (p00[0] + p01[0] + p10[0] + p11[0] + 2) >> 2;
            uv[x]     = clamp_u8(((-38 * r - 74 * g + 112 * b + 128) >> 8) + 128);
            uv[x + 1] = clamp_u8(((112 * r - 94 * g - 18 * b + 128) >> 8) + 128);
        }
    }
}

static void nv12_to_bgra(const uint8_t *nv12, int disp_w, int disp_h, int stride, int plane_h, uint8_t *bgra) {
    const uint8_t *y_plane = nv12;
    const uint8_t *uv_plane = nv12 + static_cast<size_t>(stride) * plane_h;

    for (int y = 0; y < disp_h; ++y) {
        const uint8_t *y_row = y_plane + static_cast<size_t>(y) * stride;
        const uint8_t *uv_row = uv_plane + static_cast<size_t>(y / 2) * stride;
        uint8_t *out = bgra + static_cast<size_t>(y) * disp_w * 4;
        for (int x = 0; x < disp_w; ++x) {
            int c = static_cast<int>(y_row[x]) - 16;
            int d = static_cast<int>(uv_row[(x & ~1)]) - 128;
            int e = static_cast<int>(uv_row[(x & ~1) + 1]) - 128;
            int c298 = 298 * c;
            out[x * 4 + 2] = clamp_u8((c298 + 409 * e + 128) >> 8);
            out[x * 4 + 1] = clamp_u8((c298 - 100 * d - 208 * e + 128) >> 8);
            out[x * 4 + 0] = clamp_u8((c298 + 516 * d + 128) >> 8);
            out[x * 4 + 3] = 255;
        }
    }
}

// ---------------------------------------------------------------------------
// WIC JPEG Encoder / Decoder (Built-in Windows fallback, 0 external DLLs)
// ---------------------------------------------------------------------------

static bool wic_encode_jpeg(
    const uint8_t *bgra, int w, int h, float quality, std::vector<uint8_t> &out,
    bool subsampling_444 = false
) {
    ScopedComInit com;
    ComPtr<IWICImagingFactory> factory;
    if (FAILED(CoCreateInstance(kCLSID_WICImagingFactory, nullptr, CLSCTX_INPROC_SERVER,
                                kIID_IWICImagingFactory, reinterpret_cast<void **>(factory.put())))) {
        return false;
    }
    ComPtr<IStream> stream;
    if (FAILED(CreateStreamOnHGlobal(nullptr, TRUE, stream.put()))) {
        return false;
    }
    ComPtr<IWICBitmapEncoder> encoder;
    if (FAILED(factory->CreateEncoder(kGUID_ContainerFormatJpeg, nullptr, encoder.put()))) {
        return false;
    }
    if (FAILED(encoder->Initialize(stream.get(), WICBitmapEncoderNoCache))) {
        return false;
    }
    ComPtr<IWICBitmapFrameEncode> frame;
    ComPtr<IPropertyBag2> props;
    if (FAILED(encoder->CreateNewFrame(frame.put(), props.put()))) {
        return false;
    }
    if (props) {
        PROPBAG2 opt{};
        wchar_t qname[] = L"ImageQuality";
        opt.pstrName = qname;
        VARIANT val;
        VariantInit(&val);
        val.vt = VT_R4;
        val.fltVal = std::max(0.25f, std::min(0.95f, quality));
        props->Write(1, &opt, &val);

        if (subsampling_444) {
            // WICJpegYCrCbSubsampling444 (3) preserves full 4:4:4 chroma accuracy
            PROPBAG2 ss_opt{};
            wchar_t ss_name[] = L"JpegYCrCbSubsampling";
            ss_opt.pstrName = ss_name;
            VARIANT ss_val;
            VariantInit(&ss_val);
            ss_val.vt = VT_UI1;
            ss_val.bVal = 3;
            props->Write(1, &ss_opt, &ss_val);
        }
    }
    if (FAILED(frame->Initialize(props.get()))) {
        return false;
    }
    if (FAILED(frame->SetSize(static_cast<UINT>(w), static_cast<UINT>(h)))) {
        return false;
    }
    WICPixelFormatGUID fmt = kGUID_WICPixelFormat24bppBGR;
    if (FAILED(frame->SetPixelFormat(&fmt))) {
        return false;
    }

    // Convert BGRA -> 24bpp BGR compactly for JPEG
    const size_t stride24 = (static_cast<size_t>(w) * 3 + 3) & ~static_cast<size_t>(3);
    std::vector<uint8_t> bgr(stride24 * h, 0);
    for (int y = 0; y < h; ++y) {
        const uint8_t *s = bgra + static_cast<size_t>(y) * w * 4;
        uint8_t *d = bgr.data() + static_cast<size_t>(y) * stride24;
        for (int x = 0; x < w; ++x) {
            d[x * 3 + 0] = s[x * 4 + 0];
            d[x * 3 + 1] = s[x * 4 + 1];
            d[x * 3 + 2] = s[x * 4 + 2];
        }
    }
    if (FAILED(frame->WritePixels(static_cast<UINT>(h), static_cast<UINT>(stride24),
                                  static_cast<UINT>(bgr.size()), bgr.data()))) {
        return false;
    }
    if (FAILED(frame->Commit()) || FAILED(encoder->Commit())) {
        return false;
    }
    STATSTG st{};
    if (FAILED(stream->Stat(&st, STATFLAG_NONAME)) || st.cbSize.QuadPart == 0 ||
        st.cbSize.QuadPart > 8 * 1024 * 1024) {
        return false;
    }
    LARGE_INTEGER zero{};
    stream->Seek(zero, STREAM_SEEK_SET, nullptr);
    out.resize(static_cast<size_t>(st.cbSize.QuadPart));
    ULONG read_bytes = 0;
    if (FAILED(stream->Read(out.data(), static_cast<ULONG>(out.size()), &read_bytes))) {
        return false;
    }
    out.resize(read_bytes);
    return !out.empty();
}

static bool wic_decode_jpeg(
    const uint8_t *jpeg, size_t len, int &out_w, int &out_h, std::vector<uint8_t> &bgra
) {
    if (!jpeg || len == 0 || len > 8 * 1024 * 1024) return false;
    ScopedComInit com;
    ComPtr<IWICImagingFactory> factory;
    if (FAILED(CoCreateInstance(kCLSID_WICImagingFactory, nullptr, CLSCTX_INPROC_SERVER,
                                kIID_IWICImagingFactory, reinterpret_cast<void **>(factory.put())))) {
        return false;
    }
    HGLOBAL hmem = GlobalAlloc(GMEM_MOVEABLE, len);
    if (!hmem) return false;
    void *mem_ptr = GlobalLock(hmem);
    if (!mem_ptr) {
        GlobalFree(hmem);
        return false;
    }
    std::memcpy(mem_ptr, jpeg, len);
    GlobalUnlock(hmem);

    ComPtr<IStream> stream;
    if (FAILED(CreateStreamOnHGlobal(hmem, TRUE, stream.put()))) {
        GlobalFree(hmem);
        return false;
    }
    ComPtr<IWICBitmapDecoder> decoder;
    if (FAILED(factory->CreateDecoderFromStream(
            stream.get(), nullptr, WICDecodeMetadataCacheOnDemand, decoder.put()))) {
        return false;
    }
    ComPtr<IWICBitmapFrameDecode> frame;
    if (FAILED(decoder->GetFrame(0, frame.put()))) {
        return false;
    }
    UINT w = 0, h = 0;
    if (FAILED(frame->GetSize(&w, &h)) || w == 0 || h == 0 || w > 7680 || h > 4320) {
        return false;
    }
    ComPtr<IWICFormatConverter> conv;
    if (FAILED(factory->CreateFormatConverter(conv.put()))) {
        return false;
    }
    if (FAILED(conv->Initialize(frame.get(), kGUID_WICPixelFormat32bppBGRA,
                                WICBitmapDitherTypeNone, nullptr, 0.0, WICBitmapPaletteTypeCustom))) {
        return false;
    }
    out_w = static_cast<int>(w);
    out_h = static_cast<int>(h);
    bgra.resize(static_cast<size_t>(out_w) * out_h * 4);
    return SUCCEEDED(conv->CopyPixels(nullptr, static_cast<UINT>(out_w * 4),
                                      static_cast<UINT>(bgra.size()), bgra.data()));
}

// ---------------------------------------------------------------------------
// Media Foundation H.264 MFT Encoder & Decoder
// ---------------------------------------------------------------------------

static bool h264_has_idr(const uint8_t *data, size_t len) {
    for (size_t i = 0; i + 4 < len; ++i) {
        if (data[i] == 0 && data[i + 1] == 0) {
            size_t nal_off = 0;
            if (data[i + 2] == 1) {
                nal_off = i + 3;
            } else if (data[i + 2] == 0 && data[i + 3] == 1) {
                nal_off = i + 4;
            }
            if (nal_off > 0 && nal_off < len) {
                uint8_t nal_type = data[nal_off] & 0x1F;
                if (nal_type == 5) return true;  // IDR slice
            }
        }
    }
    return false;
}

static std::string wide_to_utf8(const wchar_t *ws) {
    if (!ws || !*ws) return {};
    int needed = WideCharToMultiByte(CP_UTF8, 0, ws, -1, nullptr, 0, nullptr, nullptr);
    if (needed <= 1) return {};
    std::string out(static_cast<size_t>(needed - 1), '\0');
    WideCharToMultiByte(CP_UTF8, 0, ws, -1, out.data(), needed, nullptr, nullptr);
    return out;
}

class MfH264Encoder {
public:
    bool init(int w, int h, int fps, int bitrate_kbps, bool allow_hw = true) {
        close();
        if (!g_mf.ensure_started()) return false;
        w_ = std::max(2, w & ~1);
        h_ = std::max(2, h & ~1);
        fps_ = std::max(1, std::min(60, fps));
        bitrate_ = std::max(300, std::min(12000, bitrate_kbps)) * 1000;
        frame_dur_ = 10000000LL / fps_;
        frame_idx_ = 0;

        // 1. Try Hardware H.264 MFT (NVENC / Intel Quick Sync / AMD AMF) first
        if (allow_hw && g_mf.MFTEnumEx && try_init_hardware()) {
            nv12_buf_.resize(static_cast<size_t>(w_) * h_ * 3 / 2);
            ready_ = true;
            return true;
        }

        // 2. Automatic fallback to CPU H.264 MFT (CMSH264EncoderMFT)
        ComPtr<IMFTransform> sw_mft;
        HRESULT hr = CoCreateInstance(
            kCLSID_CMSH264EncoderMFT, nullptr, CLSCTX_INPROC_SERVER,
            kIID_IMFTransform, reinterpret_cast<void **>(sw_mft.put()));
        if (FAILED(hr) || !sw_mft) return false;
        if (!configure_mft(sw_mft.get(), nullptr, false, "CPU H.264 MFT")) {
            close();
            return false;
        }
        nv12_buf_.resize(static_cast<size_t>(w_) * h_ * 3 / 2);
        ready_ = true;
        return true;
    }

    bool encode_bgra(const uint8_t *bgra, bool force_keyframe, std::vector<uint8_t> &out, bool &is_keyframe) {
        if (!ready_) return false;
        bool ok = encode_bgra_impl(bgra, force_keyframe, out, is_keyframe);
        if (!ok && hw_error_ && is_hw_) {
            // Mid-stream GPU driver error / TDR -> seamlessly fall back to CPU H.264 MFT
            int sw_w = w_, sw_h = h_, sw_fps = fps_, sw_br = bitrate_ / 1000;
            if (init(sw_w, sw_h, sw_fps, sw_br, /*allow_hw=*/false)) {
                return encode_bgra_impl(bgra, true, out, is_keyframe);
            }
        }
        return ok;
    }

    void close() {
        if (mft_) {
            mft_->ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0);
            mft_->ProcessMessage(MFT_MESSAGE_COMMAND_FLUSH, 0);
        }
        ev_gen_.reset();
        codec_api_.reset();
        mft_.reset();
        if (hw_activate_) {
            hw_activate_->ShutdownObject();
            hw_activate_.reset();
        }
        nv12_buf_.clear();
        ready_ = false;
        is_hw_ = false;
        is_async_ = false;
        hw_error_ = false;
        pending_need_input_ = 0;
        in_stream_id_ = 0;
        out_stream_id_ = 0;
        encoder_name_.clear();
    }

    int width() const { return w_; }
    int height() const { return h_; }
    bool ready() const { return ready_; }
    bool is_hardware() const { return is_hw_; }
    const std::string &encoder_name() const { return encoder_name_; }

private:
    bool try_init_hardware() {
        MFT_REGISTER_TYPE_INFO in_reg{kMFMediaType_Video, kMFVideoFormat_NV12};
        MFT_REGISTER_TYPE_INFO out_reg{kMFMediaType_Video, kMFVideoFormat_H264};
        IMFActivate **activates = nullptr;
        UINT32 count = 0;
        HRESULT hr = g_mf.MFTEnumEx(
            kMFT_CATEGORY_VIDEO_ENCODER,
            MFT_ENUM_FLAG_HARDWARE | MFT_ENUM_FLAG_SORTANDFILTER,
            &in_reg, &out_reg, &activates, &count);
        if (FAILED(hr) || !activates || count == 0) {
            if (activates) CoTaskMemFree(activates);
            return false;
        }

        bool found = false;
        for (UINT32 i = 0; i < count; ++i) {
            if (!activates[i] || found) continue;
            LPWSTR wname = nullptr;
            UINT32 wlen = 0;
            std::string name = "HW H.264 MFT";
            if (SUCCEEDED(activates[i]->GetAllocatedString(kMFT_FRIENDLY_NAME_Attribute, &wname, &wlen)) && wname) {
                std::string conv = wide_to_utf8(wname);
                if (!conv.empty()) name = conv;
                CoTaskMemFree(wname);
            }
            ComPtr<IMFTransform> cand;
            if (SUCCEEDED(activates[i]->ActivateObject(kIID_IMFTransform, reinterpret_cast<void **>(cand.put()))) && cand) {
                if (configure_mft(cand.get(), activates[i], true, name)) {
                    found = true;
                } else {
                    cand.reset();
                    activates[i]->ShutdownObject();
                }
            }
        }
        for (UINT32 i = 0; i < count; ++i) {
            if (activates[i]) activates[i]->Release();
        }
        CoTaskMemFree(activates);
        return found;
    }

    bool configure_mft(IMFTransform *mft, IMFActivate *activate, bool hw, const std::string &name) {
        bool async_mode = false;
        ComPtr<IMFAttributes> attrs;
        if (SUCCEEDED(mft->GetAttributes(attrs.put())) && attrs) {
            UINT32 is_async = 0;
            if (SUCCEEDED(attrs->GetUINT32(kMF_TRANSFORM_ASYNC, &is_async)) && is_async != 0) {
                if (FAILED(attrs->SetUINT32(kMF_TRANSFORM_ASYNC_UNLOCK, 1))) {
                    return false;
                }
                async_mode = true;
            }
        }

        ComPtr<IMFMediaEventGenerator> ev_gen;
        if (async_mode) {
            if (FAILED(mft->QueryInterface(kIID_IMFMediaEventGenerator, reinterpret_cast<void **>(ev_gen.put()))) || !ev_gen) {
                return false;
            }
        }

        DWORD in_id = 0, out_id = 0;
        if (FAILED(mft->GetStreamIDs(1, &in_id, 1, &out_id))) {
            in_id = 0;
            out_id = 0;
        }

        // Low-latency + 0 B-frames + CBR + GOP configuration via ICodecAPI
        ComPtr<ICodecAPI> codec_api;
        mft->QueryInterface(kIID_ICodecAPI, reinterpret_cast<void **>(codec_api.put()));
        if (codec_api) {
            VARIANT v;
            VariantInit(&v);
            v.vt = VT_BOOL;
            v.boolVal = VARIANT_TRUE;
            codec_api->SetValue(&kCODECAPI_AVLowLatencyMode, &v);

            VariantInit(&v);
            v.vt = VT_UI4;
            v.ulVal = 0;  // 0 B-frames for zero reordering delay
            codec_api->SetValue(&kCODECAPI_AVEncMPVDefaultBPictureCount, &v);

            VariantInit(&v);
            v.vt = VT_UI4;
            v.ulVal = 0;  // eAVEncCommonRateControlMode_CBR
            codec_api->SetValue(&kCODECAPI_AVEncCommonRateControlMode, &v);

            VariantInit(&v);
            v.vt = VT_UI4;
            v.ulVal = static_cast<ULONG>(bitrate_);
            codec_api->SetValue(&kCODECAPI_AVEncCommonMeanBitRate, &v);

            VariantInit(&v);
            v.vt = VT_UI4;
            v.ulVal = static_cast<ULONG>(fps_ * 2);
            codec_api->SetValue(&kCODECAPI_AVEncMPVGOPSize, &v);
        }

        ComPtr<IMFMediaType> out_type;
        if (FAILED(g_mf.MFCreateMediaType(out_type.put()))) return false;
        out_type->SetGUID(kMF_MT_MAJOR_TYPE, kMFMediaType_Video);
        out_type->SetGUID(kMF_MT_SUBTYPE, kMFVideoFormat_H264);
        out_type->SetUINT32(kMF_MT_AVG_BITRATE, static_cast<UINT32>(bitrate_));
        out_type->SetUINT32(kMF_MT_INTERLACE_MODE, 2);  // MFVideoInterlace_Progressive
        out_type->SetUINT64(kMF_MT_FRAME_SIZE, pack_u32_pair(static_cast<uint32_t>(w_), static_cast<uint32_t>(h_)));
        out_type->SetUINT64(kMF_MT_FRAME_RATE, pack_u32_pair(static_cast<uint32_t>(fps_), 1));
        out_type->SetUINT64(kMF_MT_PIXEL_ASPECT_RATIO, pack_u32_pair(1, 1));
        out_type->SetUINT32(kMF_MT_MPEG2_PROFILE, 66);  // eAVEncH264VProfile_Base (no B-frames)
        if (FAILED(mft->SetOutputType(out_id, out_type.get(), 0))) {
            return false;
        }

        ComPtr<IMFMediaType> in_type;
        if (FAILED(g_mf.MFCreateMediaType(in_type.put()))) return false;
        in_type->SetGUID(kMF_MT_MAJOR_TYPE, kMFMediaType_Video);
        in_type->SetGUID(kMF_MT_SUBTYPE, kMFVideoFormat_NV12);
        in_type->SetUINT32(kMF_MT_INTERLACE_MODE, 2);
        in_type->SetUINT64(kMF_MT_FRAME_SIZE, pack_u32_pair(static_cast<uint32_t>(w_), static_cast<uint32_t>(h_)));
        in_type->SetUINT64(kMF_MT_FRAME_RATE, pack_u32_pair(static_cast<uint32_t>(fps_), 1));
        in_type->SetUINT64(kMF_MT_PIXEL_ASPECT_RATIO, pack_u32_pair(1, 1));
        in_type->SetUINT32(kMF_MT_DEFAULT_STRIDE, static_cast<UINT32>(w_));
        if (FAILED(mft->SetInputType(in_id, in_type.get(), 0))) {
            // Some HW MFTs reject explicit MF_MT_DEFAULT_STRIDE; retry without it
            in_type->DeleteItem(kMF_MT_DEFAULT_STRIDE);
            if (FAILED(mft->SetInputType(in_id, in_type.get(), 0))) {
                return false;
            }
        }

        MFT_OUTPUT_STREAM_INFO info{};
        mft->GetOutputStreamInfo(out_id, &info);
        if (FAILED(mft->ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)) ||
            FAILED(mft->ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0))) {
            return false;
        }

        int initial_need_input = 0;
        if (async_mode && ev_gen) {
            // Verify async HW MFT actually responds with METransformNeedInput within 150 ms
            ComPtr<IMFMediaEvent> ev;
            if (!poll_event(ev_gen.get(), ev, 150)) {
                mft->ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0);
                return false;
            }
            MediaEventType et = 0;
            ev->GetType(&et);
            if (et == kMETransformNeedInput) {
                initial_need_input = 1;
            } else {
                mft->ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0);
                return false;
            }
        }

        mft->AddRef();
        mft_.reset(mft);
        codec_api_ = std::move(codec_api);
        ev_gen_ = std::move(ev_gen);
        if (activate) {
            activate->AddRef();
            hw_activate_.reset(activate);
        }
        out_info_ = info;
        in_stream_id_ = in_id;
        out_stream_id_ = out_id;
        is_hw_ = hw;
        is_async_ = async_mode;
        hw_error_ = false;
        pending_need_input_ = initial_need_input;
        encoder_name_ = name;
        return true;
    }

    static bool poll_event(IMFMediaEventGenerator *gen, ComPtr<IMFMediaEvent> &ev, int timeout_ms) {
        auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(std::max(1, timeout_ms));
        while (true) {
            HRESULT hr = gen->GetEvent(kMF_EVENT_FLAG_NO_WAIT, ev.put());
            if (SUCCEEDED(hr) && ev) return true;
            if (hr != kMF_E_NO_EVENTS_AVAILABLE) return false;
            if (std::chrono::steady_clock::now() >= deadline) return false;
            Sleep(1);
        }
    }

    bool pull_one_output(std::vector<uint8_t> &out) {
        MFT_OUTPUT_DATA_BUFFER odb{};
        odb.dwStreamID = out_stream_id_;
        ComPtr<IMFSample> out_sample;
        const bool provides_samples = (out_info_.dwFlags & (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES |
                                                            MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES)) != 0;
        if (!provides_samples) {
            if (FAILED(g_mf.MFCreateSample(out_sample.put()))) return false;
            ComPtr<IMFMediaBuffer> ob;
            DWORD cb = std::max<DWORD>(out_info_.cbSize, static_cast<DWORD>(w_ * h_));
            if (FAILED(g_mf.MFCreateMemoryBuffer(cb, ob.put()))) return false;
            out_sample->AddBuffer(ob.get());
            odb.pSample = out_sample.get();
        }
        DWORD status = 0;
        HRESULT hr_out = mft_->ProcessOutput(0, 1, &odb, &status);
        if (odb.pEvents) {
            odb.pEvents->Release();
            odb.pEvents = nullptr;
        }
        if (hr_out == MF_E_TRANSFORM_STREAM_CHANGE) {
            mft_->GetOutputStreamInfo(out_stream_id_, &out_info_);
            return false;
        }
        if (SUCCEEDED(hr_out) && odb.pSample) {
            ComPtr<IMFMediaBuffer> flat;
            if (SUCCEEDED(odb.pSample->ConvertToContiguousBuffer(flat.put()))) {
                BYTE *p = nullptr;
                DWORD cur_len = 0;
                if (SUCCEEDED(flat->Lock(&p, nullptr, &cur_len)) && cur_len > 0) {
                    out.insert(out.end(), p, p + cur_len);
                    flat->Unlock();
                }
            }
            if (provides_samples) {
                odb.pSample->Release();
            }
            return true;
        }
        if (provides_samples && odb.pSample) odb.pSample->Release();
        if (FAILED(hr_out) && hr_out != MF_E_TRANSFORM_NEED_MORE_INPUT) {
            hw_error_ = true;
        }
        return false;
    }

    bool encode_bgra_impl(const uint8_t *bgra, bool force_keyframe, std::vector<uint8_t> &out, bool &is_keyframe) {
        out.clear();
        is_keyframe = false;
        hw_error_ = false;

        if ((force_keyframe || frame_idx_ == 0) && codec_api_) {
            VARIANT v;
            VariantInit(&v);
            v.vt = VT_UI4;
            v.ulVal = 1;
            codec_api_->SetValue(&kCODECAPI_AVEncVideoForceKeyFrame, &v);
        }

        bgra_to_nv12(bgra, w_, h_, nv12_buf_.data());

        ComPtr<IMFMediaBuffer> in_buf;
        if (FAILED(g_mf.MFCreateMemoryBuffer(static_cast<DWORD>(nv12_buf_.size()), in_buf.put()))) {
            return false;
        }
        BYTE *dst = nullptr;
        if (FAILED(in_buf->Lock(&dst, nullptr, nullptr))) return false;
        std::memcpy(dst, nv12_buf_.data(), nv12_buf_.size());
        in_buf->Unlock();
        in_buf->SetCurrentLength(static_cast<DWORD>(nv12_buf_.size()));

        ComPtr<IMFSample> sample;
        if (FAILED(g_mf.MFCreateSample(sample.put()))) return false;
        sample->AddBuffer(in_buf.get());
        sample->SetSampleTime(frame_idx_ * frame_dur_);
        sample->SetSampleDuration(frame_dur_);
        ++frame_idx_;

        if (is_async_ && ev_gen_) {
            // Wait for METransformNeedInput with bounded timeout (never blocks forever!)
            for (int tries = 0; tries < 16 && pending_need_input_ == 0; ++tries) {
                ComPtr<IMFMediaEvent> ev;
                if (!poll_event(ev_gen_.get(), ev, 150)) {
                    hw_error_ = true;
                    return false;
                }
                MediaEventType et = 0;
                ev->GetType(&et);
                if (et == kMETransformNeedInput) {
                    ++pending_need_input_;
                } else if (et == kMETransformHaveOutput) {
                    pull_one_output(out);
                }
            }
            if (pending_need_input_ <= 0) {
                hw_error_ = true;
                return false;
            }
            --pending_need_input_;
            HRESULT hr = mft_->ProcessInput(in_stream_id_, sample.get(), 0);
            if (FAILED(hr)) {
                hw_error_ = true;
                return false;
            }
            // Collect output event for this frame (bounded timeout -> auto-fallback to CPU if stalled)
            for (int tries = 0; tries < 16; ++tries) {
                ComPtr<IMFMediaEvent> ev;
                if (!poll_event(ev_gen_.get(), ev, 150)) {
                    hw_error_ = true;
                    return false;
                }
                MediaEventType et = 0;
                ev->GetType(&et);
                if (et == kMETransformHaveOutput) {
                    pull_one_output(out);
                    if (!out.empty()) break;
                } else if (et == kMETransformNeedInput) {
                    ++pending_need_input_;
                    // Warmup frame: encoder asks for next input before emitting output
                    break;
                }
            }
            if (!out.empty()) {
                is_keyframe = h264_has_idr(out.data(), out.size());
                return true;
            }
            return false;
        }

        // Synchronous MFT path (CPU H.264 MFT)
        HRESULT hr = mft_->ProcessInput(in_stream_id_, sample.get(), 0);
        if (FAILED(hr) && hr != MF_E_NOTACCEPTING) {
            return false;
        }

        for (int tries = 0; tries < 8; ++tries) {
            size_t before = out.size();
            if (!pull_one_output(out)) {
                if (out.size() == before) break;
            }
        }
        if (!out.empty()) {
            is_keyframe = h264_has_idr(out.data(), out.size());
            return true;
        }
        return false;
    }

    ComPtr<IMFTransform> mft_;
    ComPtr<ICodecAPI> codec_api_;
    ComPtr<IMFMediaEventGenerator> ev_gen_;
    ComPtr<IMFActivate> hw_activate_;
    MFT_OUTPUT_STREAM_INFO out_info_{};
    DWORD in_stream_id_ = 0;
    DWORD out_stream_id_ = 0;
    std::vector<uint8_t> nv12_buf_;
    int w_ = 0;
    int h_ = 0;
    int fps_ = 30;
    int bitrate_ = 2500000;
    LONGLONG frame_dur_ = 333333;
    LONGLONG frame_idx_ = 0;
    bool ready_ = false;
    bool is_hw_ = false;
    bool is_async_ = false;
    bool hw_error_ = false;
    int pending_need_input_ = 0;
    std::string encoder_name_;
};

class MfH264Decoder {
public:
    bool init() {
        close();
        if (!g_mf.ensure_started()) return false;
        HRESULT hr = CoCreateInstance(
            kCLSID_CMSH264DecoderMFT, nullptr, CLSCTX_INPROC_SERVER,
            kIID_IMFTransform, reinterpret_cast<void **>(mft_.put()));
        if (FAILED(hr) || !mft_) return false;

        // Low-latency via IMFAttributes (required by CMSH264DecoderMFT to output on frame 1!)
        ComPtr<IMFAttributes> attrs;
        if (SUCCEEDED(mft_->GetAttributes(attrs.put())) && attrs) {
            attrs->SetUINT32(kCODECAPI_AVLowLatencyMode, 1);
        }
        ComPtr<ICodecAPI> api;
        if (SUCCEEDED(mft_->QueryInterface(kIID_ICodecAPI, reinterpret_cast<void **>(api.put()))) && api) {
            VARIANT v;
            VariantInit(&v);
            v.vt = VT_BOOL;
            v.boolVal = VARIANT_TRUE;
            api->SetValue(&kCODECAPI_AVLowLatencyMode, &v);
        }

        ComPtr<IMFMediaType> in_type;
        if (FAILED(g_mf.MFCreateMediaType(in_type.put()))) { close(); return false; }
        in_type->SetGUID(kMF_MT_MAJOR_TYPE, kMFMediaType_Video);
        in_type->SetGUID(kMF_MT_SUBTYPE, kMFVideoFormat_H264);
        in_type->SetUINT32(kMF_MT_INTERLACE_MODE, 2);
        if (FAILED(mft_->SetInputType(0, in_type.get(), 0))) {
            close();
            return false;
        }
        select_nv12_output();   // may finalize after first SPS via STREAM_CHANGE
        mft_->ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0);
        mft_->ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0);
        ready_ = true;
        return true;
    }

    bool decode(const uint8_t *h264, size_t len, int &out_w, int &out_h, std::vector<uint8_t> &bgra) {
        if (!ready_ || !h264 || len == 0) return false;
        ComPtr<IMFMediaBuffer> in_buf;
        if (FAILED(g_mf.MFCreateMemoryBuffer(static_cast<DWORD>(len), in_buf.put()))) return false;
        BYTE *dst = nullptr;
        if (FAILED(in_buf->Lock(&dst, nullptr, nullptr))) return false;
        std::memcpy(dst, h264, len);
        in_buf->Unlock();
        in_buf->SetCurrentLength(static_cast<DWORD>(len));

        ComPtr<IMFSample> sample;
        if (FAILED(g_mf.MFCreateSample(sample.put()))) return false;
        sample->AddBuffer(in_buf.get());
        sample->SetSampleTime(frame_idx_ * 333333LL);
        sample->SetSampleDuration(333333LL);
        ++frame_idx_;

        HRESULT hr_in = mft_->ProcessInput(0, sample.get(), 0);
        if (FAILED(hr_in) && hr_in != MF_E_NOTACCEPTING) return false;

        bool got = false;
        for (int tries = 0; tries < 8; ++tries) {
            MFT_OUTPUT_DATA_BUFFER odb{};
            odb.dwStreamID = 0;
            ComPtr<IMFSample> out_sample;
            const bool provides_samples = (out_info_.dwFlags & (MFT_OUTPUT_STREAM_PROVIDES_SAMPLES |
                                                                MFT_OUTPUT_STREAM_CAN_PROVIDE_SAMPLES)) != 0;
            if (!provides_samples) {
                if (FAILED(g_mf.MFCreateSample(out_sample.put()))) break;
                ComPtr<IMFMediaBuffer> ob;
                DWORD cb = std::max<DWORD>(out_info_.cbSize, static_cast<DWORD>(std::max(1, stride_) * std::max(1, h_) * 3 / 2 + 4096));
                if (FAILED(g_mf.MFCreateMemoryBuffer(cb, ob.put()))) break;
                out_sample->AddBuffer(ob.get());
                odb.pSample = out_sample.get();
            }
            DWORD status = 0;
            HRESULT hr_out = mft_->ProcessOutput(0, 1, &odb, &status);
            if (odb.pEvents) {
                odb.pEvents->Release();
                odb.pEvents = nullptr;
            }
            if (hr_out == MF_E_TRANSFORM_STREAM_CHANGE) {
                if (!select_nv12_output()) break;
                continue;
            }
            if (hr_out == MF_E_TRANSFORM_NEED_MORE_INPUT) {
                break;
            }
            if (SUCCEEDED(hr_out) && odb.pSample) {
                ComPtr<IMFMediaBuffer> flat;
                if (SUCCEEDED(odb.pSample->ConvertToContiguousBuffer(flat.put()))) {
                    BYTE *p = nullptr;
                    DWORD cur_len = 0;
                    if (SUCCEEDED(flat->Lock(&p, nullptr, &cur_len)) && disp_w_ > 0 && disp_h_ > 0) {
                        int st = std::max(w_, stride_);
                        size_t need = static_cast<size_t>(st) * h_ * 3 / 2;
                        if (cur_len >= need) {
                            out_w = disp_w_;
                            out_h = disp_h_;
                            bgra.resize(static_cast<size_t>(disp_w_) * disp_h_ * 4);
                            nv12_to_bgra(p, disp_w_, disp_h_, st, h_, bgra.data());
                            got = true;
                        }
                        flat->Unlock();
                    }
                }
                if (provides_samples) odb.pSample->Release();
            } else {
                if (provides_samples && odb.pSample) odb.pSample->Release();
                break;
            }
        }
        return got;
    }

    void close() {
        if (mft_) {
            mft_->ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0);
        }
        mft_.reset();
        ready_ = false;
    }

private:
    bool select_nv12_output() {
        for (DWORD idx = 0; idx < 32; ++idx) {
            ComPtr<IMFMediaType> mt;
            HRESULT hr = mft_->GetOutputAvailableType(0, idx, mt.put());
            if (FAILED(hr)) break;
            GUID sub{};
            if (SUCCEEDED(mt->GetGUID(kMF_MT_SUBTYPE, &sub)) && IsEqualGUID(sub, kMFVideoFormat_NV12)) {
                if (SUCCEEDED(mft_->SetOutputType(0, mt.get(), 0))) {
                    UINT64 sz = 0;
                    if (SUCCEEDED(mt->GetUINT64(kMF_MT_FRAME_SIZE, &sz))) {
                        w_ = static_cast<int>(sz >> 32);
                        h_ = static_cast<int>(sz & 0xFFFFFFFFu);
                    }
                    disp_w_ = w_;
                    disp_h_ = h_;
                    MFVideoArea area{};
                    UINT32 area_sz = 0;
                    if (SUCCEEDED(mt->GetBlob(kMF_MT_MINIMUM_DISPLAY_APERTURE,
                                              reinterpret_cast<UINT8 *>(&area), sizeof(area), &area_sz)) &&
                        area_sz == sizeof(area) && area.Area.cx > 0 && area.Area.cy > 0) {
                        disp_w_ = std::min(w_, static_cast<int>(area.Area.cx));
                        disp_h_ = std::min(h_, static_cast<int>(area.Area.cy));
                    }
                    UINT32 st = 0;
                    if (SUCCEEDED(mt->GetUINT32(kMF_MT_DEFAULT_STRIDE, &st)) && static_cast<int32_t>(st) > 0) {
                        stride_ = static_cast<int>(st);
                    } else {
                        stride_ = w_;
                    }
                    mft_->GetOutputStreamInfo(0, &out_info_);
                    return true;
                }
            }
        }
        return false;
    }

    ComPtr<IMFTransform> mft_;
    MFT_OUTPUT_STREAM_INFO out_info_{};
    int w_ = 0;
    int h_ = 0;
    int disp_w_ = 0;
    int disp_h_ = 0;
    int stride_ = 0;
    LONGLONG frame_idx_ = 0;
    bool ready_ = false;
};

// ---------------------------------------------------------------------------
// GDI Screen Capture (Always available fallback — works in VMbox / RDP)
// ---------------------------------------------------------------------------

class GdiCapture {
public:
    bool init(const MonitorInfoItem &mon) {
        close();
        left_ = mon.left;
        top_ = mon.top;
        w_ = mon.width;
        h_ = mon.height;
        screen_dc_ = GetDC(nullptr);
        if (!screen_dc_) return false;
        mem_dc_ = CreateCompatibleDC(screen_dc_);
        if (!mem_dc_) { close(); return false; }

        BITMAPINFO bmi{};
        bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
        bmi.bmiHeader.biWidth = w_;
        bmi.bmiHeader.biHeight = -h_;  // top-down
        bmi.bmiHeader.biPlanes = 1;
        bmi.bmiHeader.biBitCount = 32;
        bmi.bmiHeader.biCompression = BI_RGB;
        dib_ = CreateDIBSection(mem_dc_, &bmi, DIB_RGB_COLORS, reinterpret_cast<void **>(&bits_), nullptr, 0);
        if (!dib_ || !bits_) { close(); return false; }
        old_bmp_ = SelectObject(mem_dc_, dib_);
        return true;
    }

    bool grab(std::vector<uint8_t> &bgra, int &w, int &h, int &stride) {
        if (!mem_dc_ || !screen_dc_ || !bits_) return false;
        if (!BitBlt(mem_dc_, 0, 0, w_, h_, screen_dc_, left_, top_, SRCCOPY)) {
            return false;
        }
        // Draw mouse cursor onto the captured monitor frame
        CURSORINFO ci{};
        ci.cbSize = sizeof(ci);
        if (GetCursorInfo(&ci) && (ci.flags & CURSOR_SHOWING)) {
            ICONINFO ii{};
            if (GetIconInfo(ci.hCursor, &ii)) {
                int cx = ci.ptScreenPos.x - left_ - static_cast<int>(ii.xHotspot);
                int cy = ci.ptScreenPos.y - top_ - static_cast<int>(ii.yHotspot);
                if (cx > -64 && cx < w_ + 64 && cy > -64 && cy < h_ + 64) {
                    DrawIconEx(mem_dc_, cx, cy, ci.hCursor, 0, 0, 0, nullptr, DI_NORMAL);
                }
                if (ii.hbmColor) DeleteObject(ii.hbmColor);
                if (ii.hbmMask) DeleteObject(ii.hbmMask);
            }
        }
        w = w_;
        h = h_;
        stride = w_ * 4;
        size_t total = static_cast<size_t>(stride) * h_;
        bgra.resize(total);
        std::memcpy(bgra.data(), bits_, total);
        return true;
    }

    void close() {
        if (mem_dc_ && old_bmp_) {
            SelectObject(mem_dc_, old_bmp_);
            old_bmp_ = nullptr;
        }
        if (dib_) { DeleteObject(dib_); dib_ = nullptr; }
        if (mem_dc_) { DeleteDC(mem_dc_); mem_dc_ = nullptr; }
        if (screen_dc_) { ReleaseDC(nullptr, screen_dc_); screen_dc_ = nullptr; }
        bits_ = nullptr;
    }

    ~GdiCapture() { close(); }

private:
    HDC screen_dc_ = nullptr;
    HDC mem_dc_ = nullptr;
    HBITMAP dib_ = nullptr;
    HGDIOBJ old_bmp_ = nullptr;
    uint8_t *bits_ = nullptr;
    int left_ = 0;
    int top_ = 0;
    int w_ = 0;
    int h_ = 0;
};

// ---------------------------------------------------------------------------
// DXGI Desktop Duplication Capture (GPU-accelerated primary)
// ---------------------------------------------------------------------------

class DxgiCapture {
public:
    bool init(const MonitorInfoItem &mon) {
        close();
        mon_ = mon;
        D3D_FEATURE_LEVEL fl{};
        HRESULT hr = D3D11CreateDevice(
            nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, 0,
            nullptr, 0, D3D11_SDK_VERSION,
            device_.put(), &fl, ctx_.put());
        if (FAILED(hr) || !device_ || !ctx_) {
            close();
            return false;
        }
        ComPtr<IDXGIDevice> dxgi_dev;
        if (FAILED(device_->QueryInterface(kIID_IDXGIDevice, reinterpret_cast<void **>(dxgi_dev.put())))) {
            close();
            return false;
        }
        ComPtr<IDXGIAdapter> adapter;
        if (FAILED(dxgi_dev->GetAdapter(adapter.put()))) {
            close();
            return false;
        }
        ComPtr<IDXGIOutput> matched_output;
        for (UINT idx = 0; idx < 16; ++idx) {
            ComPtr<IDXGIOutput> out;
            if (FAILED(adapter->EnumOutputs(idx, out.put()))) break;
            DXGI_OUTPUT_DESC desc{};
            if (SUCCEEDED(out->GetDesc(&desc)) && desc.Monitor == mon.hmon) {
                matched_output = std::move(out);
                break;
            }
        }
        if (!matched_output) {
            close();
            return false;
        }
        ComPtr<IDXGIOutput1> out1;
        if (FAILED(matched_output->QueryInterface(kIID_IDXGIOutput1, reinterpret_cast<void **>(out1.put())))) {
            close();
            return false;
        }
        if (FAILED(out1->DuplicateOutput(device_.get(), dup_.put())) || !dup_) {
            close();
            return false;
        }
        return true;
    }

    // Returns: 1 = new frame, 0 = timeout/unchanged, -1 = lost (needs reinit or GDI fallback)
    int grab(int timeout_ms, std::vector<uint8_t> &bgra, int &w, int &h, int &stride) {
        if (!dup_) return -1;
        DXGI_OUTDUPL_FRAME_INFO info{};
        ComPtr<IDXGIResource> res;
        HRESULT hr = dup_->AcquireNextFrame(static_cast<UINT>(std::max(0, timeout_ms)), &info, res.put());
        if (hr == DXGI_ERROR_WAIT_TIMEOUT) {
            return 0;
        }
        if (hr == DXGI_ERROR_ACCESS_LOST || FAILED(hr) || !res) {
            return -1;
        }

        int rc = -1;
        ComPtr<ID3D11Texture2D> tex;
        if (SUCCEEDED(res->QueryInterface(kIID_ID3D11Texture2D, reinterpret_cast<void **>(tex.put()))) && tex) {
            D3D11_TEXTURE2D_DESC desc{};
            tex->GetDesc(&desc);
            if (desc.Width > 0 && desc.Height > 0 && ensure_staging(desc)) {
                ctx_->CopyResource(staging_.get(), tex.get());
                D3D11_MAPPED_SUBRESOURCE mapped{};
                if (SUCCEEDED(ctx_->Map(staging_.get(), 0, D3D11_MAP_READ, 0, &mapped))) {
                    w = static_cast<int>(desc.Width);
                    h = static_cast<int>(desc.Height);
                    stride = w * 4;
                    bgra.resize(static_cast<size_t>(stride) * h);
                    const uint8_t *src = static_cast<const uint8_t *>(mapped.pData);
                    for (int y = 0; y < h; ++y) {
                        std::memcpy(bgra.data() + static_cast<size_t>(y) * stride,
                                    src + static_cast<size_t>(y) * mapped.RowPitch,
                                    static_cast<size_t>(stride));
                    }
                    ctx_->Unmap(staging_.get(), 0);
                    rc = 1;
                }
            }
        }
        dup_->ReleaseFrame();
        return rc;
    }

    void close() {
        staging_.reset();
        dup_.reset();
        ctx_.reset();
        device_.reset();
        staging_w_ = staging_h_ = 0;
    }

    ~DxgiCapture() { close(); }

private:
    bool ensure_staging(const D3D11_TEXTURE2D_DESC &src) {
        if (staging_ && staging_w_ == src.Width && staging_h_ == src.Height) {
            return true;
        }
        staging_.reset();
        D3D11_TEXTURE2D_DESC d{};
        d.Width = src.Width;
        d.Height = src.Height;
        d.MipLevels = 1;
        d.ArraySize = 1;
        d.Format = src.Format;
        d.SampleDesc.Count = 1;
        d.Usage = D3D11_USAGE_STAGING;
        d.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
        if (FAILED(device_->CreateTexture2D(&d, nullptr, staging_.put()))) {
            return false;
        }
        staging_w_ = src.Width;
        staging_h_ = src.Height;
        return true;
    }

    MonitorInfoItem mon_{};
    ComPtr<ID3D11Device> device_;
    ComPtr<ID3D11DeviceContext> ctx_;
    ComPtr<IDXGIOutputDuplication> dup_;
    ComPtr<ID3D11Texture2D> staging_;
    UINT staging_w_ = 0;
    UINT staging_h_ = 0;
};

// ---------------------------------------------------------------------------
// Unified ScreenCapturer (DXGI -> GDI fallback + H.264 MFT -> WIC JPEG fallback)
// ---------------------------------------------------------------------------

struct ScreenCapturerObj {
    std::mutex mu;
    MonitorInfoItem mon;
    int max_w = 1280;
    int max_h = 720;
    int out_w = 1280;
    int out_h = 720;
    int fps = 30;
    int bitrate_kbps = 2500;
    int codec = CODEC_H264;
    bool use_dxgi = false;
    bool closed = false;
    bool true_color = false;
    float tc_quality = 0.90f;
    int dxgi_failures = 0;
    DxgiCapture dxgi;
    GdiCapture gdi;
    MfH264Encoder h264;
    std::vector<uint8_t> raw_bgra;
    std::vector<uint8_t> scaled_bgra;

    bool init(int monitor_index, int mw, int mh, int target_fps, int br_kbps, const std::string &prefer) {
        ScopedComInit com;
        auto mons = enumerate_monitors();
        if (mons.empty()) return false;
        if (monitor_index < 0 || monitor_index >= static_cast<int>(mons.size())) {
            monitor_index = 0;
        }
        mon = mons[monitor_index];
        max_w = std::max(160, mw);
        max_h = std::max(120, mh);
        fps = std::max(1, std::min(60, target_fps));
        const bool want_jpeg = (prefer == "jpeg" || prefer == "truecolor" || prefer == "jpeg_truecolor");
        const int max_br_kbps = want_jpeg ? 24000 : 12000;
        bitrate_kbps = std::max(300, std::min(max_br_kbps, br_kbps));
        compute_target_size(mon.width, mon.height, max_w, max_h, out_w, out_h);

        if (dxgi.init(mon)) {
            use_dxgi = true;
        } else if (gdi.init(mon)) {
            use_dxgi = false;
        } else {
            return false;
        }

        true_color = want_jpeg && (bitrate_kbps >= 10000 || prefer == "truecolor" || prefer == "jpeg_truecolor");
        tc_quality = 0.92f;

        if (!want_jpeg && h264.init(out_w, out_h, fps, bitrate_kbps)) {
            codec = CODEC_H264;
        } else {
            codec = CODEC_JPEG;
        }
        scaled_bgra.resize(static_cast<size_t>(out_w) * out_h * 4);
        return true;
    }

    // Returns 1 if frame encoded, 0 if no new frame, -1 on error
    int grab_encoded(int timeout_ms, bool force_keyframe, std::vector<uint8_t> &out, int &flags) {
        std::lock_guard<std::mutex> lock(mu);
        if (closed) return -1;
        ScopedComInit com;

        int src_w = 0, src_h = 0, src_stride = 0;
        bool got_raw = false;

        if (use_dxgi) {
            int rc = dxgi.grab(timeout_ms, raw_bgra, src_w, src_h, src_stride);
            if (rc == 1) {
                dxgi_failures = 0;
                got_raw = true;
            } else if (rc == 0) {
                if (!force_keyframe || scaled_bgra.empty()) {
                    return 0;
                }
                // Re-encode last frame if keyframe explicitly requested while screen is static
                src_w = out_w;
                src_h = out_h;
                src_stride = out_w * 4;
                raw_bgra = scaled_bgra;
                got_raw = true;
            } else {
                // DXGI_ERROR_ACCESS_LOST (UAC / resolution change / VM driver): try reinit, else fallback GDI
                dxgi.close();
                ++dxgi_failures;
                if (dxgi_failures <= 3 && dxgi.init(mon)) {
                    return 0;
                }
                use_dxgi = false;
                if (!gdi.init(mon)) return -1;
            }
        }
        if (!use_dxgi) {
            if (!gdi.grab(raw_bgra, src_w, src_h, src_stride)) {
                return -1;
            }
            got_raw = true;
        }
        if (!got_raw || src_w <= 0 || src_h <= 0) return 0;

        int new_w = 0, new_h = 0;
        compute_target_size(src_w, src_h, max_w, max_h, new_w, new_h);
        if (new_w != out_w || new_h != out_h) {
            out_w = new_w;
            out_h = new_h;
            scaled_bgra.resize(static_cast<size_t>(out_w) * out_h * 4);
            if (codec == CODEC_H264) {
                if (!h264.init(out_w, out_h, fps, bitrate_kbps)) {
                    codec = CODEC_JPEG;
                }
            }
        }

        downscale_bgra(raw_bgra.data(), src_w, src_h, src_stride, scaled_bgra.data(), out_w, out_h);

        flags = 0;
        if (codec == CODEC_H264) {
            bool is_kf = false;
            if (h264.encode_bgra(scaled_bgra.data(), force_keyframe, out, is_kf)) {
                if (is_kf) flags |= FLAG_KEYFRAME;
                return 1;
            }
            return 0;
        }
        if (true_color) {
            // Adaptive 4:4:4 full-range JPEG targeting the configured bitrate budget
            const size_t target_bytes = static_cast<size_t>((bitrate_kbps * 1000) / (8 * std::max(1, fps)));
            if (!wic_encode_jpeg(scaled_bgra.data(), out_w, out_h, tc_quality, out, true)) {
                return -1;
            }
            if (out.size() > target_bytes * 2 && tc_quality > 0.76f) {
                tc_quality = std::max(0.74f, tc_quality - 0.08f);
                wic_encode_jpeg(scaled_bgra.data(), out_w, out_h, tc_quality, out, true);
            } else if (out.size() > (target_bytes * 5) / 4) {
                tc_quality = std::max(0.74f, tc_quality - 0.03f);
            } else if (out.size() < (target_bytes * 85) / 100) {
                tc_quality = std::min(0.95f, tc_quality + 0.02f);
            }
            flags = FLAG_KEYFRAME;
            return 1;
        }
        float q = (bitrate_kbps <= 2000) ? 0.60f : (bitrate_kbps >= 8000 ? 0.84f : 0.74f);
        if (wic_encode_jpeg(scaled_bgra.data(), out_w, out_h, q, out, false)) {
            flags = FLAG_KEYFRAME;
            return 1;
        }
        return -1;
    }

    void close() {
        std::lock_guard<std::mutex> lock(mu);
        if (closed) return;
        closed = true;
        ScopedComInit com;
        h264.close();
        dxgi.close();
        gdi.close();
        raw_bgra.clear();
        scaled_bgra.clear();
    }

    ~ScreenCapturerObj() { close(); }
};

struct ScreenDecoderObj {
    std::mutex mu;
    int codec = CODEC_H264;
    bool closed = false;
    MfH264Decoder h264;

    bool init(int codec_id) {
        ScopedComInit com;
        codec = codec_id;
        if (codec == CODEC_H264) {
            return h264.init();
        }
        return codec == CODEC_JPEG;
    }

    bool decode(const uint8_t *data, size_t len, int &w, int &h, std::vector<uint8_t> &bgra) {
        std::lock_guard<std::mutex> lock(mu);
        if (closed) return false;
        ScopedComInit com;
        if (codec == CODEC_H264) {
            return h264.decode(data, len, w, h, bgra);
        }
        if (codec == CODEC_JPEG) {
            return wic_decode_jpeg(data, len, w, h, bgra);
        }
        return false;
    }

    void close() {
        std::lock_guard<std::mutex> lock(mu);
        if (closed) return;
        closed = true;
        ScopedComInit com;
        h264.close();
    }

    ~ScreenDecoderObj() { close(); }
};

// ---------------------------------------------------------------------------
// WASAPI System Audio Loopback (Process-Tree Exclude GinkgoApp -> Device fallback)
// ---------------------------------------------------------------------------

class LoopbackCompletionHandler final : public IActivateAudioInterfaceCompletionHandler {
public:
    LoopbackCompletionHandler() : ref_(1), event_(CreateEventW(nullptr, TRUE, FALSE, nullptr)) {}
    ~LoopbackCompletionHandler() {
        if (event_) CloseHandle(event_);
    }

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void **ppv) override {
        if (!ppv) return E_POINTER;
        static const GUID kIID_IUnknown = {0x00000000, 0x0000, 0x0000, {0xC0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x46}};
        static const GUID kIID_IAgileObject = {0x94EA2B94, 0xE9CC, 0x49E0, {0xC0, 0xFF, 0xEE, 0x64, 0xCA, 0x8F, 0x5B, 0x90}};
        static const GUID kIID_Handler = {0x41D949AB, 0x9862, 0x444A, {0x80, 0xF6, 0xC2, 0x61, 0x33, 0x4D, 0xA5, 0xEB}};
        if (IsEqualGUID(riid, kIID_IUnknown) || IsEqualGUID(riid, kIID_IAgileObject) || IsEqualGUID(riid, kIID_Handler)) {
            *ppv = static_cast<IActivateAudioInterfaceCompletionHandler *>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return static_cast<ULONG>(++ref_); }
    ULONG STDMETHODCALLTYPE Release() override {
        ULONG r = static_cast<ULONG>(--ref_);
        if (r == 0) delete this;
        return r;
    }

    HRESULT STDMETHODCALLTYPE ActivateCompleted(IActivateAudioInterfaceAsyncOperation *op) override {
        HRESULT hr_act = E_FAIL;
        IUnknown *unk = nullptr;
        if (op && SUCCEEDED(op->GetActivateResult(&hr_act, &unk)) && SUCCEEDED(hr_act) && unk) {
            unk->QueryInterface(kIID_IAudioClient, reinterpret_cast<void **>(client_.put()));
            unk->Release();
        }
        hr_ = hr_act;
        if (event_) SetEvent(event_);
        return S_OK;
    }

    bool wait(DWORD ms) const {
        return event_ && WaitForSingleObject(event_, ms) == WAIT_OBJECT_0;
    }
    IAudioClient *detach_client() {
        IAudioClient *c = client_.get();
        if (c) c->AddRef();
        return c;
    }
    HRESULT result() const { return hr_; }

private:
    std::atomic<long> ref_;
    HANDLE event_ = nullptr;
    HRESULT hr_ = E_FAIL;
    ComPtr<IAudioClient> client_;
};

struct SystemAudioCapturerObj {
    std::mutex mu;
    ComPtr<IAudioClient> client;
    ComPtr<IAudioCaptureClient> cap;
    std::string backend;
    int src_rate = 48000;
    int src_ch = 2;
    bool src_float = true;
    int src_bits = 32;
    int out_rate = 48000;
    int out_ch = 2;
    size_t chunk_bytes = 3840;   // 20 ms
    std::vector<uint8_t> accum;
    bool closed = false;

    bool init(int target_rate, int target_ch) {
        ScopedComInit com;
        out_rate = (target_rate == 24000) ? 24000 : 48000;
        out_ch = (target_ch == 1) ? 1 : 2;
        chunk_bytes = static_cast<size_t>(out_rate / 50) * out_ch * 2;  // 20 ms PCM16

        if (init_process_loopback()) {
            backend = "process_loopback";
            return true;
        }
        if (init_device_loopback()) {
            backend = "device_loopback";
            return true;
        }
        return false;
    }

    bool init_process_loopback() {
        HMODULE mmdev = LoadLibraryW(L"mmdevapi.dll");
        if (!mmdev) return false;
        using ActivateFn = HRESULT (WINAPI *)(
            LPCWSTR, REFIID, PROPVARIANT *, IActivateAudioInterfaceCompletionHandler *,
            IActivateAudioInterfaceAsyncOperation **);
        auto fn = reinterpret_cast<ActivateFn>(reinterpret_cast<void *>(GetProcAddress(mmdev, "ActivateAudioInterfaceAsync")));
        if (!fn) return false;

        GinkgoAudioClientActivationParams params{};
        params.activationType = kAUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK;
        params.processLoopbackParams.targetProcessId = GetCurrentProcessId();
        params.processLoopbackParams.processLoopbackMode = kPROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE;

        PROPVARIANT pv{};
        pv.vt = VT_BLOB;
        pv.blob.cbSize = sizeof(params);
        pv.blob.pBlobData = reinterpret_cast<BYTE *>(&params);

        auto *handler = new LoopbackCompletionHandler();
        ComPtr<IActivateAudioInterfaceAsyncOperation> op;
        HRESULT hr = fn(kVIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK, kIID_IAudioClient, &pv, handler, op.put());
        bool ok = false;
        if (SUCCEEDED(hr) && handler->wait(1500) && SUCCEEDED(handler->result())) {
            client.reset(handler->detach_client());
            if (client) {
                WAVEFORMATEX wf{};
                wf.wFormatTag = WAVE_FORMAT_PCM;
                wf.nChannels = static_cast<WORD>(out_ch);
                wf.nSamplesPerSec = static_cast<DWORD>(out_rate);
                wf.wBitsPerSample = 16;
                wf.nBlockAlign = wf.nChannels * 2;
                wf.nAvgBytesPerSec = wf.nSamplesPerSec * wf.nBlockAlign;
                // AUDCLNT_STREAMFLAGS_LOOPBACK (0x00020000) | AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM (0x80000000)
                DWORD flags = 0x00020000u | 0x80000000u | 0x08000000u;
                // Low-latency 30 ms WASAPI buffer (fallback to 200 ms only if driver rejects 30 ms)
                HRESULT hr_init = client->Initialize(AUDCLNT_SHAREMODE_SHARED, flags, 300000, 0, &wf, nullptr);
                if (FAILED(hr_init)) {
                    hr_init = client->Initialize(AUDCLNT_SHAREMODE_SHARED, flags, 2000000, 0, &wf, nullptr);
                }
                if (SUCCEEDED(hr_init) &&
                    SUCCEEDED(client->GetService(kIID_IAudioCaptureClient, reinterpret_cast<void **>(cap.put()))) &&
                    SUCCEEDED(client->Start())) {
                    src_rate = out_rate;
                    src_ch = out_ch;
                    src_float = false;
                    src_bits = 16;
                    ok = true;
                }
            }
        }
        handler->Release();
        if (!ok) {
            cap.reset();
            client.reset();
        }
        return ok;
    }

    bool init_device_loopback() {
        ComPtr<IMMDeviceEnumerator> en;
        if (FAILED(CoCreateInstance(kCLSID_MMDeviceEnumerator, nullptr, CLSCTX_ALL,
                                    kIID_IMMDeviceEnumerator, reinterpret_cast<void **>(en.put())))) {
            return false;
        }
        ComPtr<IMMDevice> dev;
        if (FAILED(en->GetDefaultAudioEndpoint(eRender, eConsole, dev.put()))) {
            return false;
        }
        if (FAILED(dev->Activate(kIID_IAudioClient, CLSCTX_ALL, nullptr, reinterpret_cast<void **>(client.put())))) {
            return false;
        }
        WAVEFORMATEX *mix = nullptr;
        if (FAILED(client->GetMixFormat(&mix)) || !mix) {
            client.reset();
            return false;
        }
        src_rate = static_cast<int>(mix->nSamplesPerSec);
        src_ch = std::max(1, static_cast<int>(mix->nChannels));
        src_bits = static_cast<int>(mix->wBitsPerSample);
        src_float = (mix->wFormatTag == WAVE_FORMAT_IEEE_FLOAT);
        if (mix->wFormatTag == WAVE_FORMAT_EXTENSIBLE && mix->cbSize >= 22) {
            const auto *ext = reinterpret_cast<const WAVEFORMATEXTENSIBLE *>(mix);
            src_float = IsEqualGUID(ext->SubFormat, kKSDATAFORMAT_SUBTYPE_IEEE_FLOAT);
        }
        HRESULT hr = client->Initialize(AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK, 300000, 0, mix, nullptr);
        if (FAILED(hr)) {
            hr = client->Initialize(AUDCLNT_SHAREMODE_SHARED, AUDCLNT_STREAMFLAGS_LOOPBACK, 2000000, 0, mix, nullptr);
        }
        CoTaskMemFree(mix);
        if (FAILED(hr) ||
            FAILED(client->GetService(kIID_IAudioCaptureClient, reinterpret_cast<void **>(cap.put()))) ||
            FAILED(client->Start())) {
            cap.reset();
            client.reset();
            return false;
        }
        return true;
    }

    bool read_chunk(int timeout_ms, std::vector<uint8_t> &out) {
        std::lock_guard<std::mutex> lock(mu);
        if (closed || !cap) return false;
        auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(std::max(1, timeout_ms));

        while (accum.size() < chunk_bytes) {
            UINT32 pkt_frames = 0;
            if (FAILED(cap->GetNextPacketSize(&pkt_frames))) return false;
            if (pkt_frames == 0) {
                if (std::chrono::steady_clock::now() >= deadline) break;
                Sleep(1);
                continue;
            }
            BYTE *data = nullptr;
            UINT32 frames = 0;
            DWORD flags = 0;
            if (FAILED(cap->GetBuffer(&data, &frames, &flags, nullptr, nullptr))) return false;
            append_resampled(data, frames, (flags & AUDCLNT_BUFFERFLAGS_SILENT) != 0);
            cap->ReleaseBuffer(frames);
            // Cap accumulated backlog to ~60 ms (3 chunks) so system audio never drifts behind video
            if (accum.size() > chunk_bytes * 3) {
                size_t drop = accum.size() - chunk_bytes * 2;
                accum.erase(accum.begin(), accum.begin() + static_cast<std::ptrdiff_t>(drop));
            }
        }

        if (accum.size() < chunk_bytes) {
            return false;
        }
        out.assign(accum.begin(), accum.begin() + static_cast<std::ptrdiff_t>(chunk_bytes));
        accum.erase(accum.begin(), accum.begin() + static_cast<std::ptrdiff_t>(chunk_bytes));
        return true;
    }

    void close() {
        std::lock_guard<std::mutex> lock(mu);
        if (closed) return;
        closed = true;
        ScopedComInit com;
        if (client) client->Stop();
        cap.reset();
        client.reset();
        accum.clear();
    }

    ~SystemAudioCapturerObj() { close(); }

private:
    void append_resampled(const BYTE *data, UINT32 frames, bool silent) {
        if (frames == 0) return;
        size_t out_frames = static_cast<size_t>(
            std::max<uint64_t>(1, (static_cast<uint64_t>(frames) * out_rate) / std::max(1, src_rate)));
        size_t start = accum.size();
        accum.resize(start + out_frames * out_ch * 2, 0);
        if (silent || !data) return;

        int16_t *dst = reinterpret_cast<int16_t *>(accum.data() + start);
        if (!src_float && src_bits == 16 && src_rate == out_rate && src_ch == out_ch) {
            std::memcpy(dst, data, out_frames * out_ch * 2);
            return;
        }

        auto read_sample = [&](size_t f, int c) -> float {
            int ch = std::min(c, src_ch - 1);
            size_t idx = f * src_ch + ch;
            if (src_float && src_bits == 32) {
                return reinterpret_cast<const float *>(data)[idx];
            }
            if (!src_float && src_bits == 16) {
                return static_cast<float>(reinterpret_cast<const int16_t *>(data)[idx]) / 32768.0f;
            }
            return 0.0f;
        };

        for (size_t i = 0; i < out_frames; ++i) {
            size_t sf = std::min<size_t>(frames - 1, (i * src_rate) / std::max(1, out_rate));
            if (out_ch == 1) {
                float sum = 0.0f;
                for (int c = 0; c < src_ch; ++c) sum += read_sample(sf, c);
                float v = std::max(-1.0f, std::min(1.0f, sum / src_ch));
                dst[i] = static_cast<int16_t>(std::lround(v * 32767.0f));
            } else {
                float l = std::max(-1.0f, std::min(1.0f, read_sample(sf, 0)));
                float r = std::max(-1.0f, std::min(1.0f, read_sample(sf, src_ch > 1 ? 1 : 0)));
                dst[i * 2 + 0] = static_cast<int16_t>(std::lround(l * 32767.0f));
                dst[i * 2 + 1] = static_cast<int16_t>(std::lround(r * 32767.0f));
            }
        }
    }
};

// ---------------------------------------------------------------------------
// Python C-API bindings
// ---------------------------------------------------------------------------

static void destroy_capturer(PyObject *capsule) {
    auto *obj = static_cast<ScreenCapturerObj *>(PyCapsule_GetPointer(capsule, CAP_CAPSULE));
    if (!obj) { PyErr_Clear(); return; }
    delete obj;
}

static void destroy_decoder(PyObject *capsule) {
    auto *obj = static_cast<ScreenDecoderObj *>(PyCapsule_GetPointer(capsule, DEC_CAPSULE));
    if (!obj) { PyErr_Clear(); return; }
    delete obj;
}

static void destroy_audio(PyObject *capsule) {
    auto *obj = static_cast<SystemAudioCapturerObj *>(PyCapsule_GetPointer(capsule, AUD_CAPSULE));
    if (!obj) { PyErr_Clear(); return; }
    delete obj;
}

static PyObject *py_list_monitors(PyObject *, PyObject *) {
    auto mons = enumerate_monitors();
    PyObject *list = PyList_New(static_cast<Py_ssize_t>(mons.size()));
    if (!list) return nullptr;
    for (size_t i = 0; i < mons.size(); ++i) {
        const auto &m = mons[i];
        PyObject *d = PyDict_New();
        if (!d) { Py_DECREF(list); return nullptr; }
        PyObject *v_idx = PyLong_FromLong(m.index);
        PyObject *v_name = PyUnicode_FromWideChar(m.device_name.c_str(), static_cast<Py_ssize_t>(m.device_name.size()));
        PyObject *v_l = PyLong_FromLong(m.left);
        PyObject *v_t = PyLong_FromLong(m.top);
        PyObject *v_w = PyLong_FromLong(m.width);
        PyObject *v_h = PyLong_FromLong(m.height);
        PyObject *v_p = PyBool_FromLong(m.is_primary ? 1 : 0);
        PyDict_SetItemString(d, "index", v_idx);
        PyDict_SetItemString(d, "name", v_name);
        PyDict_SetItemString(d, "left", v_l);
        PyDict_SetItemString(d, "top", v_t);
        PyDict_SetItemString(d, "width", v_w);
        PyDict_SetItemString(d, "height", v_h);
        PyDict_SetItemString(d, "is_primary", v_p);
        Py_DECREF(v_idx); Py_DECREF(v_name); Py_DECREF(v_l);
        Py_DECREF(v_t); Py_DECREF(v_w); Py_DECREF(v_h); Py_DECREF(v_p);
        PyList_SET_ITEM(list, static_cast<Py_ssize_t>(i), d);
    }
    return list;
}

static PyObject *py_capture_monitor_preview(PyObject *, PyObject *args) {
    int monitor_index = 0;
    int max_width = 260;
    if (!PyArg_ParseTuple(args, "i|i", &monitor_index, &max_width)) return nullptr;

    std::vector<uint8_t> scaled;
    int out_w = 0, out_h = 0;
    bool ok = false;

    Py_BEGIN_ALLOW_THREADS
    auto mons = enumerate_monitors();
    if (monitor_index >= 0 && monitor_index < static_cast<int>(mons.size())) {
        GdiCapture gdi;
        if (gdi.init(mons[monitor_index])) {
            std::vector<uint8_t> raw;
            int w = 0, h = 0, stride = 0;
            if (gdi.grab(raw, w, h, stride)) {
                compute_target_size(w, h, std::max(64, max_width), std::max(64, max_width), out_w, out_h);
                scaled.resize(static_cast<size_t>(out_w) * out_h * 4);
                downscale_bgra(raw.data(), w, h, stride, scaled.data(), out_w, out_h);
                ok = true;
            }
        }
    }
    Py_END_ALLOW_THREADS

    if (!ok) Py_RETURN_NONE;
    return Py_BuildValue("(iiy#)", out_w, out_h,
                         reinterpret_cast<const char *>(scaled.data()),
                         static_cast<Py_ssize_t>(scaled.size()));
}

static PyObject *py_new_capturer(PyObject *, PyObject *args) {
    int monitor_index = 0, max_w = 1280, max_h = 720, fps = 30, bitrate_kbps = 2500;
    const char *prefer = "h264";
    if (!PyArg_ParseTuple(args, "iiiii|s", &monitor_index, &max_w, &max_h, &fps, &bitrate_kbps, &prefer)) {
        return nullptr;
    }
    auto *obj = new (std::nothrow) ScreenCapturerObj();
    if (!obj) return PyErr_NoMemory();
    bool ok = false;
    std::string pref(prefer ? prefer : "h264");
    Py_BEGIN_ALLOW_THREADS
    ok = obj->init(monitor_index, max_w, max_h, fps, bitrate_kbps, pref);
    Py_END_ALLOW_THREADS
    if (!ok) {
        delete obj;
        PyErr_SetString(PyExc_RuntimeError, "Could not initialize Windows screen capturer");
        return nullptr;
    }
    PyObject *cap = PyCapsule_New(obj, CAP_CAPSULE, destroy_capturer);
    if (!cap) {
        delete obj;
        return nullptr;
    }
    return cap;
}

static PyObject *py_capturer_info(PyObject *, PyObject *args) {
    PyObject *cap = nullptr;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto *obj = static_cast<ScreenCapturerObj *>(PyCapsule_GetPointer(cap, CAP_CAPSULE));
    if (!obj) return nullptr;
    std::lock_guard<std::mutex> lock(obj->mu);
    const char *enc_name = (obj->codec == CODEC_H264)
        ? (obj->h264.encoder_name().empty() ? "H.264 MFT" : obj->h264.encoder_name().c_str())
        : (obj->true_color ? "WIC JPEG 4:4:4 (True Color)" : "WIC JPEG");
    return Py_BuildValue("{s:i,s:s,s:s,s:O,s:i,s:i,s:i}",
                         "codec", obj->codec,
                         "capture_backend", obj->use_dxgi ? "dxgi" : "gdi",
                         "encoder", enc_name,
                         "hardware_encoder", (obj->codec == CODEC_H264 && obj->h264.is_hardware()) ? Py_True : Py_False,
                         "width", obj->out_w,
                         "height", obj->out_h,
                         "fps", obj->fps);
}

static PyObject *py_grab_encoded(PyObject *, PyObject *args) {
    PyObject *cap = nullptr;
    int timeout_ms = 50;
    int force_kf = 0;
    if (!PyArg_ParseTuple(args, "O|ip", &cap, &timeout_ms, &force_kf)) return nullptr;
    auto *obj = static_cast<ScreenCapturerObj *>(PyCapsule_GetPointer(cap, CAP_CAPSULE));
    if (!obj) return nullptr;

    std::vector<uint8_t> out;
    int flags = 0;
    int rc = 0;
    int codec = 0, w = 0, h = 0;
    Py_BEGIN_ALLOW_THREADS
    rc = obj->grab_encoded(timeout_ms, force_kf != 0, out, flags);
    if (rc == 1) {
        std::lock_guard<std::mutex> lock(obj->mu);
        codec = obj->codec;
        w = obj->out_w;
        h = obj->out_h;
    }
    Py_END_ALLOW_THREADS

    if (rc != 1) Py_RETURN_NONE;
    return Py_BuildValue("(iiiiy#)", codec, flags, w, h,
                         reinterpret_cast<const char *>(out.data()),
                         static_cast<Py_ssize_t>(out.size()));
}

static PyObject *py_close_capturer(PyObject *, PyObject *args) {
    PyObject *cap = nullptr;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto *obj = static_cast<ScreenCapturerObj *>(PyCapsule_GetPointer(cap, CAP_CAPSULE));
    if (!obj) return nullptr;
    Py_BEGIN_ALLOW_THREADS
    obj->close();
    Py_END_ALLOW_THREADS
    Py_RETURN_NONE;
}

static PyObject *py_new_decoder(PyObject *, PyObject *args) {
    int codec_id = CODEC_H264;
    if (!PyArg_ParseTuple(args, "i", &codec_id)) return nullptr;
    auto *obj = new (std::nothrow) ScreenDecoderObj();
    if (!obj) return PyErr_NoMemory();
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = obj->init(codec_id);
    Py_END_ALLOW_THREADS
    if (!ok) {
        delete obj;
        PyErr_SetString(PyExc_RuntimeError, "Could not initialize Windows video decoder");
        return nullptr;
    }
    PyObject *dec = PyCapsule_New(obj, DEC_CAPSULE, destroy_decoder);
    if (!dec) { delete obj; return nullptr; }
    return dec;
}

static PyObject *py_decode_frame(PyObject *, PyObject *args) {
    PyObject *dec = nullptr;
    Py_buffer view{};
    if (!PyArg_ParseTuple(args, "Oy*", &dec, &view)) return nullptr;
    auto *obj = static_cast<ScreenDecoderObj *>(PyCapsule_GetPointer(dec, DEC_CAPSULE));
    if (!obj) { PyBuffer_Release(&view); return nullptr; }

    std::vector<uint8_t> bgra;
    int w = 0, h = 0;
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = obj->decode(static_cast<const uint8_t *>(view.buf), static_cast<size_t>(view.len), w, h, bgra);
    Py_END_ALLOW_THREADS
    PyBuffer_Release(&view);

    if (!ok) Py_RETURN_NONE;
    return Py_BuildValue("(iiy#)", w, h,
                         reinterpret_cast<const char *>(bgra.data()),
                         static_cast<Py_ssize_t>(bgra.size()));
}

static PyObject *py_close_decoder(PyObject *, PyObject *args) {
    PyObject *dec = nullptr;
    if (!PyArg_ParseTuple(args, "O", &dec)) return nullptr;
    auto *obj = static_cast<ScreenDecoderObj *>(PyCapsule_GetPointer(dec, DEC_CAPSULE));
    if (!obj) return nullptr;
    Py_BEGIN_ALLOW_THREADS
    obj->close();
    Py_END_ALLOW_THREADS
    Py_RETURN_NONE;
}

static PyObject *py_encode_test_frame(PyObject *, PyObject *args) {
    int w = 0, h = 0, codec_id = CODEC_H264, bitrate_kbps = 2000, fps = 30;
    Py_buffer view{};
    if (!PyArg_ParseTuple(args, "iiy*|iii", &w, &h, &view, &codec_id, &bitrate_kbps, &fps)) {
        return nullptr;
    }
    if (w <= 0 || h <= 0 || (w & 1) || (h & 1) || static_cast<size_t>(view.len) < static_cast<size_t>(w) * h * 4) {
        PyBuffer_Release(&view);
        PyErr_SetString(PyExc_ValueError, "Invalid BGRA dimensions or buffer size");
        return nullptr;
    }

    std::vector<uint8_t> out;
    int used_codec = codec_id;
    int flags = 0;
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ScopedComInit com;
    if (codec_id == CODEC_H264) {
        MfH264Encoder enc;
        if (enc.init(w, h, fps, bitrate_kbps)) {
            bool kf = false;
            // Some MFT builds buffer 1 frame before emitting first output; feed up to 3 frames in test helper
            for (int i = 0; i < 3 && !ok; ++i) {
                ok = enc.encode_bgra(static_cast<const uint8_t *>(view.buf), i == 0, out, kf);
            }
            if (ok && kf) flags |= FLAG_KEYFRAME;
        }
    }
    if (!ok) {
        used_codec = CODEC_JPEG;
        bool use_444 = (codec_id == CODEC_JPEG && bitrate_kbps >= 10000);
        ok = wic_encode_jpeg(static_cast<const uint8_t *>(view.buf), w, h, use_444 ? 0.90f : 0.7f, out, use_444);
        if (ok) flags = FLAG_KEYFRAME;
    }
    Py_END_ALLOW_THREADS
    PyBuffer_Release(&view);

    if (!ok) Py_RETURN_NONE;
    return Py_BuildValue("(iiy#)", used_codec, flags,
                         reinterpret_cast<const char *>(out.data()),
                         static_cast<Py_ssize_t>(out.size()));
}

static PyObject *py_new_audio_capturer(PyObject *, PyObject *args) {
    int rate = 48000, ch = 2;
    if (!PyArg_ParseTuple(args, "|ii", &rate, &ch)) return nullptr;
    auto *obj = new (std::nothrow) SystemAudioCapturerObj();
    if (!obj) return PyErr_NoMemory();
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = obj->init(rate, ch);
    Py_END_ALLOW_THREADS
    if (!ok) {
        delete obj;
        PyErr_SetString(PyExc_RuntimeError, "Could not initialize WASAPI loopback audio capturer");
        return nullptr;
    }
    PyObject *cap = PyCapsule_New(obj, AUD_CAPSULE, destroy_audio);
    if (!cap) { delete obj; return nullptr; }
    return cap;
}

static PyObject *py_audio_capturer_info(PyObject *, PyObject *args) {
    PyObject *cap = nullptr;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto *obj = static_cast<SystemAudioCapturerObj *>(PyCapsule_GetPointer(cap, AUD_CAPSULE));
    if (!obj) return nullptr;
    std::lock_guard<std::mutex> lock(obj->mu);
    return Py_BuildValue("{s:s,s:i,s:i}",
                         "backend", obj->backend.c_str(),
                         "sample_rate", obj->out_rate,
                         "channels", obj->out_ch);
}

static PyObject *py_read_audio_chunk(PyObject *, PyObject *args) {
    PyObject *cap = nullptr;
    int timeout_ms = 40;
    if (!PyArg_ParseTuple(args, "O|i", &cap, &timeout_ms)) return nullptr;
    auto *obj = static_cast<SystemAudioCapturerObj *>(PyCapsule_GetPointer(cap, AUD_CAPSULE));
    if (!obj) return nullptr;

    std::vector<uint8_t> chunk;
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = obj->read_chunk(timeout_ms, chunk);
    Py_END_ALLOW_THREADS
    if (!ok) Py_RETURN_NONE;
    return PyBytes_FromStringAndSize(reinterpret_cast<const char *>(chunk.data()),
                                     static_cast<Py_ssize_t>(chunk.size()));
}

static PyObject *py_close_audio_capturer(PyObject *, PyObject *args) {
    PyObject *cap = nullptr;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto *obj = static_cast<SystemAudioCapturerObj *>(PyCapsule_GetPointer(cap, AUD_CAPSULE));
    if (!obj) return nullptr;
    Py_BEGIN_ALLOW_THREADS
    obj->close();
    Py_END_ALLOW_THREADS
    Py_RETURN_NONE;
}

// ---------------------------------------------------------------------------
// Native C++17 Frame-Paced Capture & System Audio Scheduler
// ---------------------------------------------------------------------------

struct CaptureSchedulerObj {
    PyObject *cap_capsule = nullptr;
    ScreenCapturerObj *capturer = nullptr;
    PyObject *aud_capsule = nullptr;
    SystemAudioCapturerObj *audio_cap = nullptr;
    PyObject *push_video_cb = nullptr;
    PyObject *push_audio_cb = nullptr;
    PyObject *consume_kf_cb = nullptr;
    PyObject *is_connected_cb = nullptr;

    int fps = 30;
    bool mono_24k = false;
    std::atomic<bool> stop_flag{false};
    std::atomic<bool> audio_muted{false};
    std::atomic<bool> stopped{false};
    std::thread vid_thread;
    std::thread aud_thread;

    bool check_connected() {
        if (stop_flag.load(std::memory_order_acquire) || !is_connected_cb) return false;
        bool conn = false;
        PyGILState_STATE g = PyGILState_Ensure();
        if (!stop_flag.load(std::memory_order_acquire) && is_connected_cb) {
            PyObject *r = PyObject_CallNoArgs(is_connected_cb);
            if (!r) PyErr_Clear();
            else {
                conn = PyObject_IsTrue(r) == 1;
                Py_DECREF(r);
            }
        }
        PyGILState_Release(g);
        return conn;
    }

    bool consume_kf() {
        if (stop_flag.load(std::memory_order_acquire) || !consume_kf_cb) return false;
        bool kf = false;
        PyGILState_STATE g = PyGILState_Ensure();
        if (!stop_flag.load(std::memory_order_acquire) && consume_kf_cb) {
            PyObject *r = PyObject_CallNoArgs(consume_kf_cb);
            if (!r) PyErr_Clear();
            else {
                kf = PyObject_IsTrue(r) == 1;
                Py_DECREF(r);
            }
        }
        PyGILState_Release(g);
        return kf;
    }

    void video_loop() {
        const auto interval = std::chrono::microseconds(1000000 / std::max(1, fps));
        const int grab_ms = std::max(8, 1000 / std::max(1, fps));
        std::vector<uint8_t> encoded;
        encoded.reserve(65536);

        while (!stop_flag.load(std::memory_order_acquire)) {
            if (!check_connected()) {
                Sleep(20);
                continue;
            }
            auto t0 = std::chrono::steady_clock::now();
            bool force_kf = consume_kf();
            int flags = 0;
            int rc = capturer->grab_encoded(grab_ms, force_kf, encoded, flags);
            if (rc == 1 && !stop_flag.load(std::memory_order_acquire) && push_video_cb) {
                int codec_id = capturer->codec;
                int w = capturer->out_w;
                int h = capturer->out_h;
                PyGILState_STATE g = PyGILState_Ensure();
                if (!stop_flag.load(std::memory_order_acquire) && push_video_cb) {
                    PyObject *r = PyObject_CallFunction(
                        push_video_cb, "iiiiy#",
                        codec_id, flags, w, h,
                        reinterpret_cast<const char *>(encoded.data()),
                        static_cast<Py_ssize_t>(encoded.size()));
                    if (!r) PyErr_Clear();
                    else Py_DECREF(r);
                }
                PyGILState_Release(g);
            } else if (rc < 0) {
                break;
            }
            auto next_tick = t0 + interval;
            while (!stop_flag.load(std::memory_order_acquire)) {
                auto now = std::chrono::steady_clock::now();
                if (now >= next_tick) break;
                auto rem_ms = std::chrono::duration_cast<std::chrono::milliseconds>(next_tick - now).count();
                if (rem_ms <= 1) break;
                Sleep(static_cast<DWORD>(std::min<long long>(rem_ms, 5)));
            }
        }
    }

    void audio_loop() {
        std::vector<uint8_t> chunk;
        while (!stop_flag.load(std::memory_order_acquire)) {
            if (!audio_cap->read_chunk(30, chunk)) continue;
            if (stop_flag.load(std::memory_order_acquire)) break;
            if (audio_muted.load(std::memory_order_acquire)) continue;
            if (!check_connected()) continue;
            if (push_audio_cb && !chunk.empty()) {
                PyGILState_STATE g = PyGILState_Ensure();
                if (!stop_flag.load(std::memory_order_acquire) && push_audio_cb) {
                    PyObject *r = PyObject_CallFunction(
                        push_audio_cb, "y#O",
                        reinterpret_cast<const char *>(chunk.data()),
                        static_cast<Py_ssize_t>(chunk.size()),
                        mono_24k ? Py_True : Py_False);
                    if (!r) PyErr_Clear();
                    else Py_DECREF(r);
                }
                PyGILState_Release(g);
            }
        }
    }

    void stop_and_cleanup() {
        if (stopped.exchange(true, std::memory_order_acq_rel)) return;
        stop_flag.store(true, std::memory_order_release);
        Py_BEGIN_ALLOW_THREADS
        if (vid_thread.joinable()) vid_thread.join();
        if (aud_thread.joinable()) aud_thread.join();
        Py_END_ALLOW_THREADS
        Py_CLEAR(push_video_cb);
        Py_CLEAR(push_audio_cb);
        Py_CLEAR(consume_kf_cb);
        Py_CLEAR(is_connected_cb);
        Py_CLEAR(cap_capsule);
        Py_CLEAR(aud_capsule);
        capturer = nullptr;
        audio_cap = nullptr;
    }
};

static void destroy_scheduler(PyObject *cap) {
    auto *obj = static_cast<CaptureSchedulerObj *>(PyCapsule_GetPointer(cap, SCHED_CAPSULE));
    if (!obj) { PyErr_Clear(); return; }
    obj->stop_and_cleanup();
    delete obj;
}

static PyObject *py_start_scheduler(PyObject *, PyObject *args) {
    PyObject *cap_capsule, *aud_capsule, *push_vid, *push_aud, *consume_kf, *is_conn;
    int fps = 30, mono_24k = 0;
    if (!PyArg_ParseTuple(args, "OOOOOOip",
                          &cap_capsule, &aud_capsule,
                          &push_vid, &push_aud, &consume_kf, &is_conn,
                          &fps, &mono_24k)) {
        return nullptr;
    }
    auto *cap_obj = static_cast<ScreenCapturerObj *>(PyCapsule_GetPointer(cap_capsule, CAP_CAPSULE));
    if (!cap_obj) return nullptr;
    SystemAudioCapturerObj *aud_obj = nullptr;
    if (aud_capsule && aud_capsule != Py_None) {
        aud_obj = static_cast<SystemAudioCapturerObj *>(PyCapsule_GetPointer(aud_capsule, AUD_CAPSULE));
        if (!aud_obj) return nullptr;
    }

    auto st = std::make_unique<CaptureSchedulerObj>();
    st->capturer = cap_obj;
    st->audio_cap = aud_obj;
    st->fps = std::max(1, std::min(60, fps));
    st->mono_24k = (mono_24k != 0);
    Py_INCREF(cap_capsule); st->cap_capsule = cap_capsule;
    if (aud_obj) { Py_INCREF(aud_capsule); st->aud_capsule = aud_capsule; }
    if (push_vid && push_vid != Py_None) { Py_INCREF(push_vid); st->push_video_cb = push_vid; }
    if (push_aud && push_aud != Py_None) { Py_INCREF(push_aud); st->push_audio_cb = push_aud; }
    if (consume_kf && consume_kf != Py_None) { Py_INCREF(consume_kf); st->consume_kf_cb = consume_kf; }
    if (is_conn && is_conn != Py_None) { Py_INCREF(is_conn); st->is_connected_cb = is_conn; }

    st->vid_thread = std::thread(&CaptureSchedulerObj::video_loop, st.get());
    if (aud_obj) {
        st->aud_thread = std::thread(&CaptureSchedulerObj::audio_loop, st.get());
    }
    PyObject *cap = PyCapsule_New(st.get(), SCHED_CAPSULE, destroy_scheduler);
    if (!cap) {
        st->stop_and_cleanup();
        return nullptr;
    }
    st.release();
    return cap;
}

static PyObject *py_set_scheduler_audio_muted(PyObject *, PyObject *args) {
    PyObject *cap;
    int muted = 0;
    if (!PyArg_ParseTuple(args, "Op", &cap, &muted)) return nullptr;
    auto *obj = static_cast<CaptureSchedulerObj *>(PyCapsule_GetPointer(cap, SCHED_CAPSULE));
    if (!obj) return nullptr;
    obj->audio_muted.store(muted != 0, std::memory_order_release);
    Py_RETURN_NONE;
}

static PyObject *py_stop_scheduler(PyObject *, PyObject *args) {
    PyObject *cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto *obj = static_cast<CaptureSchedulerObj *>(PyCapsule_GetPointer(cap, SCHED_CAPSULE));
    if (!obj) return nullptr;
    obj->stop_and_cleanup();
    Py_RETURN_NONE;
}

static PyMethodDef kMethods[] = {
    {"list_monitors", py_list_monitors, METH_NOARGS, "List active Windows monitors."},
    {"capture_monitor_preview", py_capture_monitor_preview, METH_VARARGS, "Capture scaled BGRA thumbnail of a monitor."},
    {"new_capturer", py_new_capturer, METH_VARARGS, "Create native DXGI/GDI + H.264/JPEG screen capturer."},
    {"capturer_info", py_capturer_info, METH_VARARGS, "Inspect active codec and capture backend."},
    {"grab_encoded", py_grab_encoded, METH_VARARGS, "Capture and encode the next monitor frame."},
    {"close_capturer", py_close_capturer, METH_VARARGS, "Close screen capturer resources."},
    {"new_decoder", py_new_decoder, METH_VARARGS, "Create native H.264/JPEG decoder."},
    {"decode_frame", py_decode_frame, METH_VARARGS, "Decode encoded frame into BGRA bytes."},
    {"close_decoder", py_close_decoder, METH_VARARGS, "Close video decoder resources."},
    {"encode_test_frame", py_encode_test_frame, METH_VARARGS, "Encode a synthetic BGRA frame for self-tests."},
    {"new_audio_capturer", py_new_audio_capturer, METH_VARARGS, "Create WASAPI process-exclude loopback capturer."},
    {"audio_capturer_info", py_audio_capturer_info, METH_VARARGS, "Inspect active WASAPI loopback backend."},
    {"read_audio_chunk", py_read_audio_chunk, METH_VARARGS, "Read one 20ms PCM16 system audio chunk."},
    {"close_audio_capturer", py_close_audio_capturer, METH_VARARGS, "Close WASAPI loopback capturer."},
    {"start_scheduler", py_start_scheduler, METH_VARARGS, "Start native C++17 frame-paced video & system audio scheduler."},
    {"set_scheduler_audio_muted", py_set_scheduler_audio_muted, METH_VARARGS, "Atomically mute/unmute scheduler system audio."},
    {"stop_scheduler", py_stop_scheduler, METH_VARARGS, "Stop native capture scheduler cleanly."},
    {nullptr, nullptr, 0, nullptr}
};

static struct PyModuleDef kModule = {
    PyModuleDef_HEAD_INIT,
    "_screen_share_native",
    "Windows native C++17 screen capture (DXGI/GDI), codec (MF H.264/WIC JPEG), and WASAPI loopback.",
    -1,
    kMethods,
    nullptr,
    nullptr,
    nullptr,
    nullptr
};

PyMODINIT_FUNC PyInit__screen_share_native(void) {
    PyObject *mod = PyModule_Create(&kModule);
    if (!mod) return nullptr;
    PyModule_AddIntConstant(mod, "CODEC_H264", CODEC_H264);
    PyModule_AddIntConstant(mod, "CODEC_JPEG", CODEC_JPEG);
    PyModule_AddIntConstant(mod, "FLAG_KEYFRAME", FLAG_KEYFRAME);
    return mod;
}
