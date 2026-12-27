/*
 * _call_audio_native.cpp — Native C++17 audio engine for GinkgoApp:
 *   1. Fast PCM capture converter/resampler + scaler (used by voice notes, ScreenAudioPlayer, fallback)
 *   2. Dedicated event-driven Windows WASAPI low-latency voice call engine (20 ms buffers,
 *      Pro Audio MMCSS thread priority, completely off the Qt UI thread).
 *
 * Strict RAII memory/COM/handle hygiene, deadlock-free GIL-released thread shutdown.
 */
#define PY_SSIZE_T_CLEAN
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include <Python.h>
#include <windows.h>
#include <objbase.h>
#include <mmdeviceapi.h>
#include <audioclient.h>

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace {

// =========================================================================
// Explicit COM GUIDs (MinGW64 & MSVC portable)
// =========================================================================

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
static const GUID kIID_IAudioRenderClient = {
    0xF294ACFC, 0x3146, 0x4483, {0xA7, 0xBF, 0xAD, 0xDC, 0xA7, 0xC2, 0x60, 0xE2}
};

// AUDCLNT_STREAMFLAGS_AUTOCONVERTPCM | AUDCLNT_STREAMFLAGS_SRC_DEFAULT_QUALITY
static constexpr DWORD kStreamFlagsAutoConvert = 0x80000000u | 0x08000000u;

// =========================================================================
// RAII helpers
// =========================================================================

template <typename T>
class ComPtr {
public:
    ComPtr() = default;
    ~ComPtr() { reset(); }
    ComPtr(const ComPtr &) = delete;
    ComPtr &operator=(const ComPtr &) = delete;
    ComPtr(ComPtr &&o) noexcept : p_(o.p_) { o.p_ = nullptr; }
    ComPtr &operator=(ComPtr &&o) noexcept {
        if (this != &o) { reset(); p_ = o.p_; o.p_ = nullptr; }
        return *this;
    }
    void reset(T *p = nullptr) { if (p_) p_->Release(); p_ = p; }
    T *get() const { return p_; }
    T **put() { reset(); return &p_; }
    T *operator->() const { return p_; }
    explicit operator bool() const { return p_ != nullptr; }
private:
    T *p_ = nullptr;
};

struct WinHandle {
    HANDLE h = nullptr;
    WinHandle() = default;
    explicit WinHandle(HANDLE handle) : h(handle) {}
    WinHandle(const WinHandle &) = delete;
    WinHandle &operator=(const WinHandle &) = delete;
    ~WinHandle() { reset(); }
    void reset(HANDLE nh = nullptr) {
        if (h && h != INVALID_HANDLE_VALUE) CloseHandle(h);
        h = nh;
    }
    explicit operator bool() const { return h != nullptr && h != INVALID_HANDLE_VALUE; }
};

struct ScopedCom {
    bool ok = false;
    ScopedCom() {
        HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
        ok = (hr == S_OK || hr == S_FALSE);
    }
    ~ScopedCom() { if (ok) CoUninitialize(); }
};

// Optional MMCSS "Pro Audio" boost (avrt.dll loaded dynamically, zero extra link lib)
struct ScopedMmcss {
    HANDLE task = nullptr;
    using SetFn = HANDLE (WINAPI *)(LPCWSTR, LPDWORD);
    using RevertFn = BOOL (WINAPI *)(HANDLE);
    RevertFn revert = nullptr;

    ScopedMmcss() {
        HMODULE dll = LoadLibraryW(L"avrt.dll");
        if (!dll) return;
        auto set_fn = reinterpret_cast<SetFn>(reinterpret_cast<void *>(GetProcAddress(dll, "AvSetMmThreadCharacteristicsW")));
        revert = reinterpret_cast<RevertFn>(reinterpret_cast<void *>(GetProcAddress(dll, "AvRevertMmThreadCharacteristics")));
        if (set_fn) {
            DWORD idx = 0;
            task = set_fn(L"Pro Audio", &idx);
        }
    }
    ~ScopedMmcss() {
        if (task && revert) revert(task);
    }
};

static std::wstring utf8_to_wide(const char *s) {
    if (!s || !*s) return {};
    int needed = MultiByteToWideChar(CP_UTF8, 0, s, -1, nullptr, 0);
    if (needed <= 1) return {};
    std::wstring out(static_cast<size_t>(needed - 1), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s, -1, out.data(), needed);
    return out;
}

// =========================================================================
// 1. PCM Capture Resampler & Scaler (preserved API)
// =========================================================================

static constexpr const char *CAPTURE_CAPSULE = "ginkgo.call_audio.capture";

enum SampleFormat {
    PCM_INT16,
    PCM_INT32,
    PCM_UINT8,
    PCM_FLOAT
};

struct Capture {
    int input_rate = 16000;
    int output_rate = 16000;
    int channels = 1;
    SampleFormat format = PCM_INT16;
    size_t sample_bytes = 2;
    size_t input_bytes = 2;
    size_t frame_bytes = 640;
    size_t input_used = 0;
    size_t frame_used = 0;
    std::vector<unsigned char> input;
    std::vector<unsigned char> frame;
    int duration = 0;
    double weighted = 0.0;
};

static void destroy_capture(PyObject *capsule) {
    auto *cap = static_cast<Capture *>(PyCapsule_GetPointer(capsule, CAPTURE_CAPSULE));
    if (!cap) { PyErr_Clear(); return; }
    delete cap;
}

static inline double volume_factor(int volume) noexcept {
    return volume <= 0 ? 0.0 : (volume >= 200 ? 2.0 : volume / 100.0);
}

static inline int16_t clip_sample(double value) noexcept {
    if (value < -32768.0) return -32768;
    if (value > 32767.0) return 32767;
    return static_cast<int16_t>(value);
}

static inline int16_t quantize(double value) noexcept {
    if (value <= -32768.0 || value >= 32767.0) return clip_sample(value);
    int lower = static_cast<int>(std::floor(value));
    double fraction = value - lower;
    return static_cast<int16_t>(lower + (fraction > 0.5 || (fraction == 0.5 && lower % 2 != 0)));
}

static inline double read_sample(const unsigned char *data, SampleFormat format) noexcept {
    switch (format) {
        case PCM_INT16: {
            int16_t v; std::memcpy(&v, data, sizeof(v)); return v;
        }
        case PCM_INT32: {
            int32_t v; std::memcpy(&v, data, sizeof(v)); return v / 65536.0;
        }
        case PCM_UINT8:
            return (static_cast<int>(*data) - 128) * 256.0;
        case PCM_FLOAT: {
            float v; std::memcpy(&v, data, sizeof(v)); return std::isfinite(v) ? v * 32768.0 : 0.0;
        }
    }
    return 0.0;
}

static int append_frame_sample(Capture *capture, PyObject *frames, int16_t sample) {
    std::memcpy(capture->frame.data() + capture->frame_used, &sample, sizeof(sample));
    size_t next_used = capture->frame_used + sizeof(sample);
    if (next_used < capture->frame_bytes) {
        capture->frame_used = next_used;
        return 0;
    }
    PyObject *frame = PyBytes_FromStringAndSize(
        reinterpret_cast<const char *>(capture->frame.data()),
        static_cast<Py_ssize_t>(capture->frame_bytes));
    if (!frame) return -1;
    int status = PyList_Append(frames, frame);
    Py_DECREF(frame);
    if (status == 0) capture->frame_used = 0;
    return status;
}

static int process_input(Capture *capture, const unsigned char *data, double gain, PyObject *frames) {
    double mono = 0.0;
    for (int ch = 0; ch < capture->channels; ++ch) {
        mono += read_sample(data + static_cast<size_t>(ch) * capture->sample_bytes, capture->format);
    }
    mono /= capture->channels;

    if (capture->input_rate == capture->output_rate) {
        return append_frame_sample(capture, frames, clip_sample(quantize(mono) * gain));
    }

    int remaining = capture->output_rate;
    while (remaining > 0) {
        int needed = capture->input_rate - capture->duration;
        int span = std::min(remaining, needed);
        capture->weighted += mono * span;
        capture->duration += span;
        remaining -= span;
        if (capture->duration == capture->input_rate) {
            int16_t sample = quantize(capture->weighted / capture->input_rate);
            capture->duration = 0;
            capture->weighted = 0.0;
            if (append_frame_sample(capture, frames, clip_sample(sample * gain)) < 0) return -1;
        }
    }
    return 0;
}

static PyObject *py_new_capture(PyObject *, PyObject *args) {
    int input_rate, channels, output_rate, frame_bytes;
    const char *format_name;
    if (!PyArg_ParseTuple(args, "iisii", &input_rate, &channels, &format_name, &output_rate, &frame_bytes)) {
        return nullptr;
    }
    SampleFormat format;
    size_t sample_bytes;
    if (std::strcmp(format_name, "Int16") == 0) { format = PCM_INT16; sample_bytes = 2; }
    else if (std::strcmp(format_name, "Int32") == 0) { format = PCM_INT32; sample_bytes = 4; }
    else if (std::strcmp(format_name, "UInt8") == 0) { format = PCM_UINT8; sample_bytes = 1; }
    else if (std::strcmp(format_name, "Float") == 0) { format = PCM_FLOAT; sample_bytes = 4; }
    else {
        PyErr_SetString(PyExc_ValueError, "Unsupported microphone sample format");
        return nullptr;
    }
    if (input_rate <= 0 || input_rate > 384000 || output_rate <= 0 || output_rate > 384000 ||
        channels <= 0 || static_cast<size_t>(channels) > SIZE_MAX / sample_bytes ||
        frame_bytes <= 0 || frame_bytes % 2 != 0) {
        PyErr_SetString(PyExc_ValueError, "Invalid capture format or frame length");
        return nullptr;
    }
    auto cap = std::make_unique<Capture>();
    cap->input_rate = input_rate;
    cap->output_rate = output_rate;
    cap->channels = channels;
    cap->format = format;
    cap->sample_bytes = sample_bytes;
    cap->input_bytes = static_cast<size_t>(channels) * sample_bytes;
    cap->frame_bytes = static_cast<size_t>(frame_bytes);
    cap->input.resize(cap->input_bytes);
    cap->frame.resize(cap->frame_bytes);
    PyObject *capsule = PyCapsule_New(cap.get(), CAPTURE_CAPSULE, destroy_capture);
    if (!capsule) return nullptr;
    cap.release();
    return capsule;
}

static PyObject *py_capture_frames(PyObject *, PyObject *args) {
    PyObject *capsule;
    const char *raw;
    Py_ssize_t length;
    int volume;
    if (!PyArg_ParseTuple(args, "Oy#i", &capsule, &raw, &length, &volume)) return nullptr;
    auto *capture = static_cast<Capture *>(PyCapsule_GetPointer(capsule, CAPTURE_CAPSULE));
    if (!capture) return nullptr;

    PyObject *frames = PyList_New(0);
    if (!frames) return nullptr;

    const auto *data = reinterpret_cast<const unsigned char *>(raw);
    size_t remaining = static_cast<size_t>(length);
    double gain = volume_factor(volume);

    while (remaining > 0) {
        if (capture->input_used == 0 && remaining >= capture->input_bytes) {
            if (process_input(capture, data, gain, frames) < 0) {
                Py_DECREF(frames);
                return nullptr;
            }
            data += capture->input_bytes;
            remaining -= capture->input_bytes;
            continue;
        }
        size_t needed = capture->input_bytes - capture->input_used;
        size_t count = std::min(remaining, needed);
        std::memcpy(capture->input.data() + capture->input_used, data, count);
        capture->input_used += count;
        data += count;
        remaining -= count;
        if (capture->input_used == capture->input_bytes) {
            capture->input_used = 0;
            if (process_input(capture, capture->input.data(), gain, frames) < 0) {
                Py_DECREF(frames);
                return nullptr;
            }
        }
    }
    return frames;
}

static void scale_pcm_inplace(int16_t *samples, size_t count, int volume) noexcept {
    if (volume == 100) return;
    if (volume <= 0) {
        std::memset(samples, 0, count * sizeof(int16_t));
        return;
    }
    double gain = volume_factor(volume);
    for (size_t i = 0; i < count; ++i) {
        samples[i] = clip_sample(samples[i] * gain);
    }
}

static PyObject *py_scale_pcm(PyObject *, PyObject *args) {
    const char *raw;
    Py_ssize_t length;
    int volume;
    if (!PyArg_ParseTuple(args, "y#i", &raw, &length, &volume)) return nullptr;
    length -= length % 2;
    PyObject *result = PyBytes_FromStringAndSize(nullptr, length);
    if (!result) return nullptr;
    char *output = PyBytes_AS_STRING(result);
    double gain = volume_factor(volume);
    for (Py_ssize_t offset = 0; offset < length; offset += 2) {
        int16_t sample;
        std::memcpy(&sample, raw + offset, sizeof(sample));
        sample = clip_sample(sample * gain);
        std::memcpy(output + offset, &sample, sizeof(sample));
    }
    return result;
}

// =========================================================================
// 2. Dedicated Event-Driven Windows WASAPI Voice Call Engine (16 kHz Int16 mono)
// =========================================================================

static constexpr const char *VOICE_CAPSULE = "ginkgo.call_audio.voice_stream";
static constexpr int kVoiceRate = 16000;
static constexpr size_t kFrameSamples = 320;      // 20 ms @ 16 kHz
static constexpr size_t kFrameBytes = 640;        // 320 * 2 bytes

static WAVEFORMATEX make_voice_wfx() noexcept {
    WAVEFORMATEX wf{};
    wf.wFormatTag = WAVE_FORMAT_PCM;
    wf.nChannels = 1;
    wf.nSamplesPerSec = kVoiceRate;
    wf.wBitsPerSample = 16;
    wf.nBlockAlign = 2;
    wf.nAvgBytesPerSec = kVoiceRate * 2;
    return wf;
}

static bool open_endpoint(EDataFlow flow, const std::wstring &device_id, ComPtr<IMMDevice> &out_dev) {
    ComPtr<IMMDeviceEnumerator> en;
    if (FAILED(CoCreateInstance(kCLSID_MMDeviceEnumerator, nullptr, CLSCTX_ALL,
                                kIID_IMMDeviceEnumerator, reinterpret_cast<void **>(en.put()))) || !en) {
        return false;
    }
    if (!device_id.empty()) {
        if (SUCCEEDED(en->GetDevice(device_id.c_str(), out_dev.put())) && out_dev) {
            DWORD state = 0;
            if (SUCCEEDED(out_dev->GetState(&state)) && state == DEVICE_STATE_ACTIVE) {
                return true;
            }
            out_dev.reset();
        }
    }
    // Fallback to default communications / console endpoint
    if (SUCCEEDED(en->GetDefaultAudioEndpoint(flow, eCommunications, out_dev.put())) && out_dev) {
        return true;
    }
    return SUCCEEDED(en->GetDefaultAudioEndpoint(flow, eConsole, out_dev.put())) && out_dev;
}

struct VoiceStream {
    std::atomic<bool> stop_flag{false};
    std::atomic<int> mic_vol{100};
    std::atomic<int> spk_vol{100};
    WinHandle stop_event;

    bool has_mic = false;
    bool has_spk = false;
    std::string mic_error;
    std::string spk_error;

    // Initialized in start(), transferred cleanly to worker threads
    ComPtr<IAudioClient> cap_client;
    ComPtr<IAudioCaptureClient> cap_reader;
    WinHandle cap_event;

    ComPtr<IAudioClient> ren_client;
    ComPtr<IAudioRenderClient> ren_writer;
    WinHandle ren_event;
    UINT32 ren_buf_frames = 0;

    // Owned Python references (released only after threads join!)
    PyObject *send_cb = nullptr;
    PyObject *pull_cb = nullptr;
    PyObject *warn_cb = nullptr;

    std::thread cap_thread;
    std::thread ren_thread;
    std::atomic<bool> stopped{false};

    bool init_capture(const std::wstring &mic_id) {
        ComPtr<IMMDevice> dev;
        if (!open_endpoint(eCapture, mic_id, dev)) {
            mic_error = "No microphone detected — the other person cannot hear you.";
            return false;
        }
        if (FAILED(dev->Activate(kIID_IAudioClient, CLSCTX_ALL, nullptr, reinterpret_cast<void **>(cap_client.put()))) || !cap_client) {
            mic_error = "Microphone could not be opened — the other person cannot hear you.";
            return false;
        }
        WAVEFORMATEX wf = make_voice_wfx();
        DWORD flags = AUDCLNT_STREAMFLAGS_EVENTCALLBACK | kStreamFlagsAutoConvert;
        // Request 20 ms buffer first, fallback 40 ms if driver needs larger
        HRESULT hr = cap_client->Initialize(AUDCLNT_SHAREMODE_SHARED, flags, 200000, 0, &wf, nullptr);
        if (FAILED(hr)) {
            hr = cap_client->Initialize(AUDCLNT_SHAREMODE_SHARED, flags, 400000, 0, &wf, nullptr);
        }
        if (FAILED(hr)) {
            cap_client.reset();
            mic_error = "Microphone format could not be initialized in low-latency mode.";
            return false;
        }
        cap_event.reset(CreateEventW(nullptr, FALSE, FALSE, nullptr));
        if (!cap_event || FAILED(cap_client->SetEventHandle(cap_event.h)) ||
            FAILED(cap_client->GetService(kIID_IAudioCaptureClient, reinterpret_cast<void **>(cap_reader.put()))) ||
            FAILED(cap_client->Start())) {
            cap_reader.reset();
            cap_client.reset();
            cap_event.reset();
            mic_error = "Microphone stream could not be started — the other person cannot hear you.";
            return false;
        }
        has_mic = true;
        return true;
    }

    bool init_render(const std::wstring &spk_id) {
        ComPtr<IMMDevice> dev;
        if (!open_endpoint(eRender, spk_id, dev)) {
            spk_error = "No speaker or headphones detected — you will not hear audio.";
            return false;
        }
        if (FAILED(dev->Activate(kIID_IAudioClient, CLSCTX_ALL, nullptr, reinterpret_cast<void **>(ren_client.put()))) || !ren_client) {
            spk_error = "Speaker could not be opened — you will not hear audio.";
            return false;
        }
        WAVEFORMATEX wf = make_voice_wfx();
        DWORD flags = AUDCLNT_STREAMFLAGS_EVENTCALLBACK | kStreamFlagsAutoConvert;
        // Request 30 ms render buffer (minimum 10 ms device period + 1 frame headroom)
        HRESULT hr = ren_client->Initialize(AUDCLNT_SHAREMODE_SHARED, flags, 300000, 0, &wf, nullptr);
        if (FAILED(hr)) {
            hr = ren_client->Initialize(AUDCLNT_SHAREMODE_SHARED, flags, 500000, 0, &wf, nullptr);
        }
        if (FAILED(hr)) {
            ren_client.reset();
            spk_error = "Speaker format could not be initialized in low-latency mode.";
            return false;
        }
        ren_event.reset(CreateEventW(nullptr, FALSE, FALSE, nullptr));
        if (!ren_event || FAILED(ren_client->SetEventHandle(ren_event.h)) ||
            FAILED(ren_client->GetBufferSize(&ren_buf_frames)) ||
            FAILED(ren_client->GetService(kIID_IAudioRenderClient, reinterpret_cast<void **>(ren_writer.put())))) {
            ren_writer.reset();
            ren_client.reset();
            ren_event.reset();
            spk_error = "Speaker stream could not be started — you will not hear audio.";
            return false;
        }
        // Pre-fill 1 silence packet so WASAPI starts cleanly without glitching
        BYTE *pre = nullptr;
        UINT32 pre_frames = std::min<UINT32>(ren_buf_frames, static_cast<UINT32>(kFrameSamples));
        if (pre_frames > 0 && SUCCEEDED(ren_writer->GetBuffer(pre_frames, &pre)) && pre) {
            std::memset(pre, 0, pre_frames * 2);
            ren_writer->ReleaseBuffer(pre_frames, AUDCLNT_BUFFERFLAGS_SILENT);
        }
        if (FAILED(ren_client->Start())) {
            ren_writer.reset();
            ren_client.reset();
            ren_event.reset();
            spk_error = "Speaker stream could not be started — you will not hear audio.";
            return false;
        }
        has_spk = true;
        return true;
    }

    void emit_warn(const char *kind, const char *msg) {
        if (stop_flag.load(std::memory_order_acquire) || !warn_cb) return;
        PyGILState_STATE g = PyGILState_Ensure();
        if (!stop_flag.load(std::memory_order_acquire) && warn_cb) {
            PyObject *r = PyObject_CallFunction(warn_cb, "ss", kind, msg);
            if (!r) PyErr_Clear();
            else Py_DECREF(r);
        }
        PyGILState_Release(g);
    }

    void capture_loop() {
        ScopedCom com;
        ScopedMmcss mmcss;
        std::vector<int16_t> accum;
        accum.reserve(kFrameSamples * 4);
        HANDLE waits[2] = { stop_event.h, cap_event.h };

        while (!stop_flag.load(std::memory_order_acquire)) {
            DWORD wr = WaitForMultipleObjects(2, waits, FALSE, 50);
            if (wr == WAIT_OBJECT_0 || stop_flag.load(std::memory_order_acquire)) break;

            bool device_lost = false;
            while (!stop_flag.load(std::memory_order_acquire)) {
                UINT32 pkt_frames = 0;
                HRESULT hr = cap_reader->GetNextPacketSize(&pkt_frames);
                if (FAILED(hr)) {
                    device_lost = true;
                    break;
                }
                if (pkt_frames == 0) break;

                BYTE *data = nullptr;
                UINT32 frames = 0;
                DWORD flags = 0;
                hr = cap_reader->GetBuffer(&data, &frames, &flags, nullptr, nullptr);
                if (FAILED(hr)) {
                    device_lost = true;
                    break;
                }
                size_t old_sz = accum.size();
                accum.resize(old_sz + frames);
                if ((flags & AUDCLNT_BUFFERFLAGS_SILENT) || !data) {
                    std::memset(accum.data() + old_sz, 0, frames * sizeof(int16_t));
                } else {
                    std::memcpy(accum.data() + old_sz, data, frames * sizeof(int16_t));
                }
                cap_reader->ReleaseBuffer(frames);

                int vol = mic_vol.load(std::memory_order_relaxed);
                while (accum.size() >= kFrameSamples && !stop_flag.load(std::memory_order_acquire)) {
                    int16_t frame_buf[kFrameSamples];
                    std::memcpy(frame_buf, accum.data(), kFrameBytes);
                    accum.erase(accum.begin(), accum.begin() + static_cast<std::ptrdiff_t>(kFrameSamples));
                    scale_pcm_inplace(frame_buf, kFrameSamples, vol);

                    PyGILState_STATE g = PyGILState_Ensure();
                    if (!stop_flag.load(std::memory_order_acquire) && send_cb) {
                        PyObject *r = PyObject_CallFunction(
                            send_cb, "y#", reinterpret_cast<const char *>(frame_buf),
                            static_cast<Py_ssize_t>(kFrameBytes));
                        if (!r) PyErr_Clear();
                        else Py_DECREF(r);
                    }
                    PyGILState_Release(g);
                }
            }
            if (device_lost) {
                emit_warn("mic", "Microphone disconnected — the other person cannot hear you.");
                break;
            }
        }
        if (cap_client) cap_client->Stop();
    }

    void render_loop() {
        ScopedCom com;
        ScopedMmcss mmcss;
        std::vector<int16_t> pending;
        pending.reserve(kFrameSamples * 4);
        HANDLE waits[2] = { stop_event.h, ren_event.h };

        while (!stop_flag.load(std::memory_order_acquire)) {
            DWORD wr = WaitForMultipleObjects(2, waits, FALSE, 50);
            if (wr == WAIT_OBJECT_0 || stop_flag.load(std::memory_order_acquire)) break;

            UINT32 padding = 0;
            HRESULT hr = ren_client->GetCurrentPadding(&padding);
            if (FAILED(hr)) {
                emit_warn("speaker", "Speaker or headphones disconnected — you will not hear audio.");
                break;
            }
            UINT32 avail = (ren_buf_frames > padding) ? (ren_buf_frames - padding) : 0;
            if (avail == 0) continue;

            while (pending.size() < avail && !stop_flag.load(std::memory_order_acquire)) {
                int16_t pulled[kFrameSamples];
                bool got = false;
                PyGILState_STATE g = PyGILState_Ensure();
                if (!stop_flag.load(std::memory_order_acquire) && pull_cb) {
                    PyObject *r = PyObject_CallNoArgs(pull_cb);
                    if (!r) {
                        PyErr_Clear();
                    } else {
                        if (PyBytes_Check(r) && PyBytes_GET_SIZE(r) >= static_cast<Py_ssize_t>(kFrameBytes)) {
                            std::memcpy(pulled, PyBytes_AS_STRING(r), kFrameBytes);
                            got = true;
                        }
                        Py_DECREF(r);
                    }
                }
                PyGILState_Release(g);
                if (!got) std::memset(pulled, 0, kFrameBytes);
                int vol = spk_vol.load(std::memory_order_relaxed);
                scale_pcm_inplace(pulled, kFrameSamples, vol);
                pending.insert(pending.end(), pulled, pulled + kFrameSamples);
            }

            if (stop_flag.load(std::memory_order_acquire)) break;
            BYTE *dst = nullptr;
            hr = ren_writer->GetBuffer(avail, &dst);
            if (FAILED(hr)) {
                emit_warn("speaker", "Speaker or headphones disconnected — you will not hear audio.");
                break;
            }
            if (dst) {
                std::memcpy(dst, pending.data(), avail * sizeof(int16_t));
            }
            ren_writer->ReleaseBuffer(avail, 0);
            pending.erase(pending.begin(), pending.begin() + static_cast<std::ptrdiff_t>(avail));
        }
        if (ren_client) ren_client->Stop();
    }

    // Must be called WITH GIL held; releases GIL while joining worker threads to prevent deadlock.
    void stop_and_cleanup() {
        if (stopped.exchange(true, std::memory_order_acq_rel)) return;
        stop_flag.store(true, std::memory_order_release);
        if (stop_event) SetEvent(stop_event.h);

        Py_BEGIN_ALLOW_THREADS
        if (cap_thread.joinable()) cap_thread.join();
        if (ren_thread.joinable()) ren_thread.join();
        cap_reader.reset();
        cap_client.reset();
        cap_event.reset();
        ren_writer.reset();
        ren_client.reset();
        ren_event.reset();
        stop_event.reset();
        Py_END_ALLOW_THREADS

        Py_CLEAR(send_cb);
        Py_CLEAR(pull_cb);
        Py_CLEAR(warn_cb);
    }
};

static void destroy_voice_stream(PyObject *capsule) {
    auto *st = static_cast<VoiceStream *>(PyCapsule_GetPointer(capsule, VOICE_CAPSULE));
    if (!st) { PyErr_Clear(); return; }
    st->stop_and_cleanup();
    delete st;
}

static PyObject *py_start_voice_stream(PyObject *, PyObject *args) {
    const char *mic_id_utf8 = "";
    const char *spk_id_utf8 = "";
    PyObject *send_cb = Py_None;
    PyObject *pull_cb = Py_None;
    PyObject *warn_cb = Py_None;
    int mic_vol = 100, spk_vol = 100, want_mic = 1, want_spk = 1;
    if (!PyArg_ParseTuple(args, "ssOOOiiii",
                          &mic_id_utf8, &spk_id_utf8,
                          &send_cb, &pull_cb, &warn_cb,
                          &mic_vol, &spk_vol, &want_mic, &want_spk)) {
        return nullptr;
    }

    auto st = std::make_unique<VoiceStream>();
    st->mic_vol.store(std::max(0, std::min(200, mic_vol)), std::memory_order_relaxed);
    st->spk_vol.store(std::max(0, std::min(200, spk_vol)), std::memory_order_relaxed);
    st->stop_event.reset(CreateEventW(nullptr, TRUE, FALSE, nullptr));
    if (!st->stop_event) {
        PyErr_SetString(PyExc_RuntimeError, "Failed to create WASAPI stop event");
        return nullptr;
    }

    std::wstring w_mic = utf8_to_wide(mic_id_utf8);
    std::wstring w_spk = utf8_to_wide(spk_id_utf8);

    Py_BEGIN_ALLOW_THREADS
    ScopedCom com;
    if (want_mic) st->init_capture(w_mic);
    if (want_spk) st->init_render(w_spk);
    Py_END_ALLOW_THREADS

    if (send_cb != Py_None) { Py_INCREF(send_cb); st->send_cb = send_cb; }
    if (pull_cb != Py_None) { Py_INCREF(pull_cb); st->pull_cb = pull_cb; }
    if (warn_cb != Py_None) { Py_INCREF(warn_cb); st->warn_cb = warn_cb; }

    bool has_mic = st->has_mic;
    bool has_spk = st->has_spk;
    std::string mic_err = st->mic_error;
    std::string spk_err = st->spk_error;

    if (has_mic) st->cap_thread = std::thread(&VoiceStream::capture_loop, st.get());
    if (has_spk) st->ren_thread = std::thread(&VoiceStream::render_loop, st.get());

    PyObject *cap = PyCapsule_New(st.get(), VOICE_CAPSULE, destroy_voice_stream);
    if (!cap) {
        st->stop_and_cleanup();
        return nullptr;
    }
    st.release();

    PyObject *res = Py_BuildValue("(OOOss)", cap,
                                  has_mic ? Py_True : Py_False,
                                  has_spk ? Py_True : Py_False,
                                  mic_err.c_str(), spk_err.c_str());
    Py_DECREF(cap);
    return res;
}

static PyObject *py_set_voice_volumes(PyObject *, PyObject *args) {
    PyObject *cap;
    int mic_vol, spk_vol;
    if (!PyArg_ParseTuple(args, "Oii", &cap, &mic_vol, &spk_vol)) return nullptr;
    auto *st = static_cast<VoiceStream *>(PyCapsule_GetPointer(cap, VOICE_CAPSULE));
    if (!st) return nullptr;
    st->mic_vol.store(std::max(0, std::min(200, mic_vol)), std::memory_order_relaxed);
    st->spk_vol.store(std::max(0, std::min(200, spk_vol)), std::memory_order_relaxed);
    Py_RETURN_NONE;
}

static PyObject *py_stop_voice_stream(PyObject *, PyObject *args) {
    PyObject *cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto *st = static_cast<VoiceStream *>(PyCapsule_GetPointer(cap, VOICE_CAPSULE));
    if (!st) return nullptr;
    st->stop_and_cleanup();
    Py_RETURN_NONE;
}

static PyMethodDef methods[] = {
    {"new_capture", py_new_capture, METH_VARARGS, "Create a native microphone frame processor."},
    {"capture_frames", py_capture_frames, METH_VARARGS, "Convert input into complete call frames."},
    {"scale_pcm", py_scale_pcm, METH_VARARGS, "Scale speaker PCM samples."},
    {"start_voice_stream", py_start_voice_stream, METH_VARARGS, "Start dedicated low-latency WASAPI voice call threads."},
    {"set_voice_volumes", py_set_voice_volumes, METH_VARARGS, "Atomically update mic and speaker volume (0..200)."},
    {"stop_voice_stream", py_stop_voice_stream, METH_VARARGS, "Stop dedicated WASAPI voice call threads cleanly."},
    {nullptr, nullptr, 0, nullptr},
};

static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT,
    "_call_audio_native",
    "Native C++17 PCM processor and dedicated event-driven WASAPI voice engine for GinkgoApp.",
    -1,
    methods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

} // namespace

PyMODINIT_FUNC PyInit__call_audio_native(void) {
    return PyModule_Create(&module);
}
