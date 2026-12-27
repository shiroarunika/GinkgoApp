/*
 * _net_native.cpp — C++17 native networking hot-path extension for GinkgoApp.
 *
 * Provides GIL-released, RAII memory-safe implementations of:
 *   1. RFC 8439 ChaCha20-Poly1305 AEAD (constant-time tag verify, SecureZeroMemory key scrub)
 *   2. Voice Call UDP cipher + 128-bit ReplayWindow (CallCipher)
 *   3. Screen Share TCP frame cipher (ScreenCipher)
 *   4. Thread-safe voice JitterBuffer (JitterBuffer)
 *   5. High-throughput TCP + disk + AEAD file streaming (stream_send_file, stream_recv_file)
 *
 * 100% wire-compatible with GinkgoApp's Python implementation (call_media.py / cipher.py).
 */
#define PY_SSIZE_T_CLEAN
#include <Python.h>

#ifdef _WIN32
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#endif

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdint>
#include <cstring>
#include <deque>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace {

// =========================================================================
// Memory hygiene & RAII helpers
// =========================================================================

inline void secure_zero(void* ptr, size_t len) noexcept {
    if (!ptr || len == 0) return;
#ifdef _WIN32
    SecureZeroMemory(ptr, len);
#else
    volatile uint8_t* p = static_cast<volatile uint8_t*>(ptr);
    while (len--) *p++ = 0;
#endif
}

struct Key32 {
    std::array<uint8_t, 32> b{};
    Key32() = default;
    explicit Key32(const uint8_t* src) { std::memcpy(b.data(), src, 32); }
    Key32(const Key32&) = delete;
    Key32& operator=(const Key32&) = delete;
    ~Key32() { secure_zero(b.data(), b.size()); }
};

struct PyBufferGuard {
    Py_buffer view{};
    bool active = false;
    bool acquire(PyObject* obj) {
        if (PyObject_GetBuffer(obj, &view, PyBUF_SIMPLE) != 0) return false;
        active = true;
        return true;
    }
    ~PyBufferGuard() {
        if (active) PyBuffer_Release(&view);
    }
};

#ifdef _WIN32
struct WinFileGuard {
    HANDLE h = INVALID_HANDLE_VALUE;
    WinFileGuard() = default;
    explicit WinFileGuard(HANDLE handle) : h(handle) {}
    WinFileGuard(const WinFileGuard&) = delete;
    WinFileGuard& operator=(const WinFileGuard&) = delete;
    ~WinFileGuard() {
        if (h != INVALID_HANDLE_VALUE) {
            CloseHandle(h);
            h = INVALID_HANDLE_VALUE;
        }
    }
    bool valid() const noexcept { return h != INVALID_HANDLE_VALUE; }
};

struct PyWideStrGuard {
    wchar_t* ptr = nullptr;
    explicit PyWideStrGuard(PyObject* unicode_obj) {
        ptr = PyUnicode_AsWideCharString(unicode_obj, nullptr);
    }
    PyWideStrGuard(const PyWideStrGuard&) = delete;
    PyWideStrGuard& operator=(const PyWideStrGuard&) = delete;
    ~PyWideStrGuard() {
        if (ptr) PyMem_Free(ptr);
    }
};
#endif

// =========================================================================
// Byte packing helpers
// =========================================================================

inline uint32_t load32_le(const uint8_t* p) noexcept {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
inline void store32_le(uint8_t* p, uint32_t v) noexcept {
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
    p[2] = (uint8_t)((v >> 16) & 0xFFu);
    p[3] = (uint8_t)((v >> 24) & 0xFFu);
}
inline void store64_le(uint8_t* p, uint64_t v) noexcept {
    store32_le(p, (uint32_t)(v & 0xFFFFFFFFull));
    store32_le(p + 4, (uint32_t)(v >> 32));
}
inline uint16_t load16_be(const uint8_t* p) noexcept {
    return (uint16_t)(((uint16_t)p[0] << 8) | (uint16_t)p[1]);
}
inline void store16_be(uint8_t* p, uint16_t v) noexcept {
    p[0] = (uint8_t)((v >> 8) & 0xFFu);
    p[1] = (uint8_t)(v & 0xFFu);
}
inline uint32_t load32_be(const uint8_t* p) noexcept {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}
inline void store32_be(uint8_t* p, uint32_t v) noexcept {
    p[0] = (uint8_t)((v >> 24) & 0xFFu);
    p[1] = (uint8_t)((v >> 16) & 0xFFu);
    p[2] = (uint8_t)((v >> 8) & 0xFFu);
    p[3] = (uint8_t)(v & 0xFFu);
}
inline uint64_t load64_be(const uint8_t* p) noexcept {
    return ((uint64_t)load32_be(p) << 32) | (uint64_t)load32_be(p + 4);
}
inline void store64_be(uint8_t* p, uint64_t v) noexcept {
    store32_be(p, (uint32_t)(v >> 32));
    store32_be(p + 4, (uint32_t)(v & 0xFFFFFFFFull));
}

inline uint32_t rotl32(uint32_t v, int c) noexcept {
    return (v << c) | (v >> (32 - c));
}

inline bool ct_equal16(const uint8_t a[16], const uint8_t b[16]) noexcept {
    uint8_t diff = 0;
    for (int i = 0; i < 16; ++i) diff |= (uint8_t)(a[i] ^ b[i]);
    return diff == 0;
}

// =========================================================================
// RFC 8439 ChaCha20 + Poly1305 AEAD (zero dependencies, constant-time)
// =========================================================================

inline void chacha20_qr(uint32_t& a, uint32_t& b, uint32_t& c, uint32_t& d) noexcept {
    a += b; d ^= a; d = rotl32(d, 16);
    c += d; b ^= c; b = rotl32(b, 12);
    a += b; d ^= a; d = rotl32(d, 8);
    c += d; b ^= c; b = rotl32(b, 7);
}

static void chacha20_block(const uint8_t key[32], uint32_t counter, const uint8_t nonce[12], uint8_t out[64]) noexcept {
    uint32_t st[16];
    st[0]  = 0x61707865u;
    st[1]  = 0x3320646eu;
    st[2]  = 0x79622d32u;
    st[3]  = 0x6b206574u;
    for (int i = 0; i < 8; ++i) st[4 + i] = load32_le(key + i * 4);
    st[12] = counter;
    st[13] = load32_le(nonce);
    st[14] = load32_le(nonce + 4);
    st[15] = load32_le(nonce + 8);

    uint32_t x[16];
    std::memcpy(x, st, sizeof(st));
    for (int i = 0; i < 10; ++i) {
        chacha20_qr(x[0], x[4], x[8],  x[12]);
        chacha20_qr(x[1], x[5], x[9],  x[13]);
        chacha20_qr(x[2], x[6], x[10], x[14]);
        chacha20_qr(x[3], x[7], x[11], x[15]);
        chacha20_qr(x[0], x[5], x[10], x[15]);
        chacha20_qr(x[1], x[6], x[11], x[12]);
        chacha20_qr(x[2], x[7], x[8],  x[13]);
        chacha20_qr(x[3], x[4], x[9],  x[14]);
    }
    for (int i = 0; i < 16; ++i) store32_le(out + i * 4, x[i] + st[i]);
    secure_zero(x, sizeof(x));
    secure_zero(st, sizeof(st));
}

static void chacha20_xor(const uint8_t key[32], uint32_t counter, const uint8_t nonce[12],
                         const uint8_t* in, uint8_t* out, size_t len) noexcept {
    uint8_t block[64];
    size_t off = 0;
    while (off < len) {
        chacha20_block(key, counter++, nonce, block);
        size_t take = std::min<size_t>(64, len - off);
        for (size_t i = 0; i < take; ++i) out[off + i] = (uint8_t)(in[off + i] ^ block[i]);
        off += take;
    }
    secure_zero(block, sizeof(block));
}

// Poly1305 (Donna 26-bit limb arithmetic — portable & constant-time)
struct Poly1305 {
    uint32_t r[5]{};
    uint32_t h[5]{};
    uint32_t pad[4]{};
    uint8_t buf[16]{};
    size_t leftover = 0;

    explicit Poly1305(const uint8_t key[32]) noexcept {
        // Clamp r per RFC 8439 §2.5
        r[0] = (load32_le(key + 0)) & 0x3ffffffu;
        r[1] = (load32_le(key + 3) >> 2) & 0x3ffff03u;
        r[2] = (load32_le(key + 6) >> 4) & 0x3ffc0ffu;
        r[3] = (load32_le(key + 9) >> 6) & 0x3f03fffu;
        r[4] = (load32_le(key + 12) >> 8) & 0x00fffffu;
        pad[0] = load32_le(key + 16);
        pad[1] = load32_le(key + 20);
        pad[2] = load32_le(key + 24);
        pad[3] = load32_le(key + 28);
    }

    ~Poly1305() {
        secure_zero(r, sizeof(r));
        secure_zero(h, sizeof(h));
        secure_zero(pad, sizeof(pad));
        secure_zero(buf, sizeof(buf));
    }

    void blocks(const uint8_t* m, size_t bytes, bool is_final) noexcept {
        const uint32_t hibit = is_final ? 0u : (1u << 24);
        uint32_t r0 = r[0], r1 = r[1], r2 = r[2], r3 = r[3], r4 = r[4];
        uint32_t s1 = r1 * 5u, s2 = r2 * 5u, s3 = r3 * 5u, s4 = r4 * 5u;
        uint32_t h0 = h[0], h1 = h[1], h2 = h[2], h3 = h[3], h4 = h[4];

        while (bytes >= 16) {
            h0 += (load32_le(m + 0)) & 0x3ffffffu;
            h1 += (load32_le(m + 3) >> 2) & 0x3ffffffu;
            h2 += (load32_le(m + 6) >> 4) & 0x3ffffffu;
            h3 += (load32_le(m + 9) >> 6) & 0x3ffffffu;
            h4 += (load32_le(m + 12) >> 8) | hibit;

            uint64_t d0 = (uint64_t)h0 * r0 + (uint64_t)h1 * s4 + (uint64_t)h2 * s3 + (uint64_t)h3 * s2 + (uint64_t)h4 * s1;
            uint64_t d1 = (uint64_t)h0 * r1 + (uint64_t)h1 * r0 + (uint64_t)h2 * s4 + (uint64_t)h3 * s3 + (uint64_t)h4 * s2;
            uint64_t d2 = (uint64_t)h0 * r2 + (uint64_t)h1 * r1 + (uint64_t)h2 * r0 + (uint64_t)h3 * s4 + (uint64_t)h4 * s3;
            uint64_t d3 = (uint64_t)h0 * r3 + (uint64_t)h1 * r2 + (uint64_t)h2 * r1 + (uint64_t)h3 * r0 + (uint64_t)h4 * s4;
            uint64_t d4 = (uint64_t)h0 * r4 + (uint64_t)h1 * r3 + (uint64_t)h2 * r2 + (uint64_t)h3 * r1 + (uint64_t)h4 * r0;

            uint32_t c;
            c = (uint32_t)(d0 >> 26); h0 = (uint32_t)d0 & 0x3ffffffu;
            d1 += c; c = (uint32_t)(d1 >> 26); h1 = (uint32_t)d1 & 0x3ffffffu;
            d2 += c; c = (uint32_t)(d2 >> 26); h2 = (uint32_t)d2 & 0x3ffffffu;
            d3 += c; c = (uint32_t)(d3 >> 26); h3 = (uint32_t)d3 & 0x3ffffffu;
            d4 += c; c = (uint32_t)(d4 >> 26); h4 = (uint32_t)d4 & 0x3ffffffu;
            h0 += c * 5u; c = h0 >> 26; h0 &= 0x3ffffffu;
            h1 += c;

            m += 16;
            bytes -= 16;
        }
        h[0] = h0; h[1] = h1; h[2] = h2; h[3] = h3; h[4] = h4;
    }

    void update(const uint8_t* m, size_t bytes) noexcept {
        if (leftover) {
            size_t want = std::min<size_t>(16 - leftover, bytes);
            std::memcpy(buf + leftover, m, want);
            bytes -= want;
            m += want;
            leftover += want;
            if (leftover < 16) return;
            blocks(buf, 16, false);
            leftover = 0;
        }
        if (bytes >= 16) {
            size_t want = bytes & ~(size_t)15;
            blocks(m, want, false);
            m += want;
            bytes -= want;
        }
        if (bytes) {
            std::memcpy(buf, m, bytes);
            leftover = bytes;
        }
    }

    void update_pad16(size_t n) noexcept {
        static const uint8_t zeros[16] = {};
        size_t rem = n & 15u;
        if (rem) update(zeros, 16u - rem);
    }

    void finish(uint8_t mac[16]) noexcept {
        if (leftover) {
            buf[leftover] = 1;
            for (size_t i = leftover + 1; i < 16; ++i) buf[i] = 0;
            blocks(buf, 16, true);
            leftover = 0;
        }

        uint32_t h0 = h[0], h1 = h[1], h2 = h[2], h3 = h[3], h4 = h[4];
        uint32_t c;
        c = h1 >> 26; h1 &= 0x3ffffffu;
        h2 += c; c = h2 >> 26; h2 &= 0x3ffffffu;
        h3 += c; c = h3 >> 26; h3 &= 0x3ffffffu;
        h4 += c; c = h4 >> 26; h4 &= 0x3ffffffu;
        h0 += c * 5u; c = h0 >> 26; h0 &= 0x3ffffffu;
        h1 += c;

        // Compute h - p = h + 5 - 2^130
        uint32_t g0 = h0 + 5u; c = g0 >> 26; g0 &= 0x3ffffffu;
        uint32_t g1 = h1 + c;  c = g1 >> 26; g1 &= 0x3ffffffu;
        uint32_t g2 = h2 + c;  c = g2 >> 26; g2 &= 0x3ffffffu;
        uint32_t g3 = h3 + c;  c = g3 >> 26; g3 &= 0x3ffffffu;
        uint32_t g4 = h4 + c - (1u << 26);

        // Select h if h < p, or g if h >= p (constant-time)
        uint32_t mask = (g4 >> 31) - 1u;
        g0 &= mask; g1 &= mask; g2 &= mask; g3 &= mask; g4 &= mask;
        mask = ~mask;
        h0 = (h0 & mask) | g0;
        h1 = (h1 & mask) | g1;
        h2 = (h2 & mask) | g2;
        h3 = (h3 & mask) | g3;
        h4 = (h4 & mask) | g4;

        // h = h % 2^128
        h0 = ((h0)      | (h1 << 26)) & 0xffffffffu;
        h1 = ((h1 >> 6) | (h2 << 20)) & 0xffffffffu;
        h2 = ((h2 >> 12)| (h3 << 14)) & 0xffffffffu;
        h3 = ((h3 >> 18)| (h4 << 8))  & 0xffffffffu;

        // mac = (h + pad) mod 2^128
        uint64_t f;
        f = (uint64_t)h0 + pad[0];                h0 = (uint32_t)f;
        f = (uint64_t)h1 + pad[1] + (f >> 32);    h1 = (uint32_t)f;
        f = (uint64_t)h2 + pad[2] + (f >> 32);    h2 = (uint32_t)f;
        f = (uint64_t)h3 + pad[3] + (f >> 32);    h3 = (uint32_t)f;

        store32_le(mac + 0, h0);
        store32_le(mac + 4, h1);
        store32_le(mac + 8, h2);
        store32_le(mac + 12, h3);
    }
};

static void aead_compute_tag(const uint8_t key[32], const uint8_t nonce[12],
                             const uint8_t* aad, size_t aad_len,
                             const uint8_t* ct, size_t ct_len,
                             uint8_t tag[16]) noexcept {
    uint8_t otk_block[64];
    chacha20_block(key, 0u, nonce, otk_block);
    Poly1305 poly(otk_block);
    secure_zero(otk_block, sizeof(otk_block));

    if (aad_len) {
        poly.update(aad, aad_len);
        poly.update_pad16(aad_len);
    }
    if (ct_len) {
        poly.update(ct, ct_len);
        poly.update_pad16(ct_len);
    }
    uint8_t lens[16];
    store64_le(lens, (uint64_t)aad_len);
    store64_le(lens + 8, (uint64_t)ct_len);
    poly.update(lens, 16);
    poly.finish(tag);
}

static void aead_encrypt(const uint8_t key[32], const uint8_t nonce[12],
                         const uint8_t* aad, size_t aad_len,
                         const uint8_t* pt, size_t pt_len,
                         uint8_t* ct_and_tag) noexcept {
    if (pt_len) chacha20_xor(key, 1u, nonce, pt, ct_and_tag, pt_len);
    aead_compute_tag(key, nonce, aad, aad_len, ct_and_tag, pt_len, ct_and_tag + pt_len);
}

static bool aead_decrypt(const uint8_t key[32], const uint8_t nonce[12],
                         const uint8_t* aad, size_t aad_len,
                         const uint8_t* ct_and_tag, size_t ct_and_tag_len,
                         uint8_t* pt_out) noexcept {
    if (ct_and_tag_len < 16) return false;
    size_t ct_len = ct_and_tag_len - 16;
    uint8_t expected_tag[16];
    aead_compute_tag(key, nonce, aad, aad_len, ct_and_tag, ct_len, expected_tag);
    bool ok = ct_equal16(expected_tag, ct_and_tag + ct_len);
    secure_zero(expected_tag, sizeof(expected_tag));
    if (!ok) return false;
    if (ct_len) chacha20_xor(key, 1u, nonce, ct_and_tag, pt_out, ct_len);
    return true;
}

// =========================================================================
// Constants matching call_media.py
// =========================================================================

constexpr size_t CALL_HEADER_LEN = 13;
constexpr size_t CALL_TAG_LEN = 4;
constexpr size_t AEAD_TAG_LEN = 16;
constexpr size_t CALL_MAX_PAYLOAD = 1200;
constexpr uint8_t CALL_KIND_PROBE = 1;
constexpr uint8_t CALL_KIND_AUDIO = 2;

constexpr size_t SCREEN_HEADER_LEN = 18;
constexpr size_t SCREEN_MAX_FRAME = 2 * 1024 * 1024;
constexpr uint8_t SCREEN_KIND_H264 = 1;
constexpr uint8_t SCREEN_KIND_JPEG = 2;
constexpr uint8_t SCREEN_KIND_AUDIO = 3;

constexpr int STATUS_OK = 0;
constexpr int STATUS_MALFORMED = 1;
constexpr int STATUS_FOREIGN = 2;
constexpr int STATUS_AUTH_FAILED = 3;
constexpr int STATUS_REPLAYED = 4;

// =========================================================================
// 1. CallCipher + 128-bit ReplayWindow
// =========================================================================

struct ReplayWindow128 {
    bool has_highest = false;
    uint64_t highest = 0;
    uint64_t lo = 0;   // bits 0..63  (offset 0..63)
    uint64_t hi = 0;   // bits 64..127 (offset 64..127)

    bool accept(uint64_t seq) noexcept {
        if (!has_highest) {
            has_highest = true;
            highest = seq;
            lo = 1ull;
            hi = 0ull;
            return true;
        }
        if (seq > highest) {
            uint64_t shift = seq - highest;
            if (shift >= 128ull) {
                lo = 1ull;
                hi = 0ull;
            } else if (shift >= 64ull) {
                hi = lo << (shift - 64ull);
                lo = 1ull;
            } else {
                hi = (hi << shift) | (lo >> (64ull - shift));
                lo = (lo << shift) | 1ull;
            }
            highest = seq;
            return true;
        }
        uint64_t offset = highest - seq;
        if (offset >= 128ull) return false;
        if (offset < 64ull) {
            uint64_t bit = 1ull << offset;
            if (lo & bit) return false;
            lo |= bit;
            return true;
        }
        uint64_t bit = 1ull << (offset - 64ull);
        if (hi & bit) return false;
        hi |= bit;
        return true;
    }
};

struct CallCipherState {
    Key32 send_key;
    Key32 recv_key;
    uint8_t send_dir = 0;
    uint8_t recv_dir = 1;
    uint8_t call_tag[CALL_TAG_LEN]{};
    uint64_t seq = 0;
    std::mutex seq_mtx;
    ReplayWindow128 replay;
    std::mutex replay_mtx;

    CallCipherState(const uint8_t* sk, const uint8_t* rk, uint8_t sdir, uint8_t rdir, const uint8_t* tag)
        : send_key(sk), recv_key(rk), send_dir(sdir), recv_dir(rdir) {
        std::memcpy(call_tag, tag, CALL_TAG_LEN);
    }
};

constexpr const char* CAP_CALL_CIPHER = "ginkgo.net.CallCipher";

static void call_cipher_dtor(PyObject* cap) {
    auto* st = static_cast<CallCipherState*>(PyCapsule_GetPointer(cap, CAP_CALL_CIPHER));
    delete st;
}

static PyObject* py_call_cipher_new(PyObject*, PyObject* args) {
    PyObject *sk_obj, *rk_obj, *tag_obj;
    int sdir, rdir;
    if (!PyArg_ParseTuple(args, "OOiiO", &sk_obj, &rk_obj, &sdir, &rdir, &tag_obj)) return nullptr;
    PyBufferGuard sk, rk, tag;
    if (!sk.acquire(sk_obj) || !rk.acquire(rk_obj) || !tag.acquire(tag_obj)) return nullptr;
    if (sk.view.len != 32 || rk.view.len != 32 || tag.view.len != (Py_ssize_t)CALL_TAG_LEN) {
        PyErr_SetString(PyExc_ValueError, "invalid key or call_tag length");
        return nullptr;
    }
    auto st = std::make_unique<CallCipherState>(
        static_cast<const uint8_t*>(sk.view.buf),
        static_cast<const uint8_t*>(rk.view.buf),
        (uint8_t)(sdir & 0xFF),
        (uint8_t)(rdir & 0xFF),
        static_cast<const uint8_t*>(tag.view.buf));
    PyObject* cap = PyCapsule_New(st.get(), CAP_CALL_CIPHER, call_cipher_dtor);
    if (!cap) return nullptr;
    st.release();
    return cap;
}

static PyObject* py_call_cipher_seal(PyObject*, PyObject* args) {
    PyObject *cap, *payload_obj;
    int kind;
    if (!PyArg_ParseTuple(args, "OiO", &cap, &kind, &payload_obj)) return nullptr;
    auto* st = static_cast<CallCipherState*>(PyCapsule_GetPointer(cap, CAP_CALL_CIPHER));
    if (!st) return nullptr;
    PyBufferGuard payload;
    if (!payload.acquire(payload_obj)) return nullptr;
    if ((size_t)payload.view.len > CALL_MAX_PAYLOAD) {
        PyErr_SetString(PyExc_ValueError, "payload is too large");
        return nullptr;
    }

    size_t plen = (size_t)payload.view.len;
    size_t total_len = CALL_HEADER_LEN + plen + AEAD_TAG_LEN;
    PyObject* out = PyBytes_FromStringAndSize(nullptr, (Py_ssize_t)total_len);
    if (!out) return nullptr;
    uint8_t* dst = reinterpret_cast<uint8_t*>(PyBytes_AS_STRING(out));
    const uint8_t* src = static_cast<const uint8_t*>(payload.view.buf);

    Py_BEGIN_ALLOW_THREADS
    uint64_t seq;
    {
        std::lock_guard<std::mutex> lk(st->seq_mtx);
        seq = st->seq++;
    }
    dst[0] = (uint8_t)(kind & 0xFF);
    std::memcpy(dst + 1, st->call_tag, CALL_TAG_LEN);
    store64_be(dst + 5, seq);

    uint8_t nonce[12] = {0, 0, 0, st->send_dir};
    store64_be(nonce + 4, seq);
    aead_encrypt(st->send_key.b.data(), nonce, dst, CALL_HEADER_LEN, src, plen, dst + CALL_HEADER_LEN);
    Py_END_ALLOW_THREADS

    return out;
}

static PyObject* py_call_cipher_open(PyObject*, PyObject* args) {
    PyObject *cap, *dg_obj;
    if (!PyArg_ParseTuple(args, "OO", &cap, &dg_obj)) return nullptr;
    auto* st = static_cast<CallCipherState*>(PyCapsule_GetPointer(cap, CAP_CALL_CIPHER));
    if (!st) return nullptr;
    PyBufferGuard dg;
    if (!dg.acquire(dg_obj)) return nullptr;
    if ((size_t)dg.view.len < CALL_HEADER_LEN + AEAD_TAG_LEN) {
        return Py_BuildValue("(iBKO)", STATUS_MALFORMED, (unsigned char)0, (unsigned long long)0, Py_None);
    }

    const uint8_t* src = static_cast<const uint8_t*>(dg.view.buf);
    size_t dlen = (size_t)dg.view.len;
    uint8_t kind = src[0];
    if (std::memcmp(src + 1, st->call_tag, CALL_TAG_LEN) != 0) {
        return Py_BuildValue("(iBKO)", STATUS_FOREIGN, (unsigned char)0, (unsigned long long)0, Py_None);
    }
    if (kind != CALL_KIND_PROBE && kind != CALL_KIND_AUDIO) {
        return Py_BuildValue("(iBKO)", STATUS_MALFORMED, (unsigned char)0, (unsigned long long)0, Py_None);
    }
    uint64_t seq = load64_be(src + 5);
    size_t plen = dlen - CALL_HEADER_LEN - AEAD_TAG_LEN;

    PyObject* out = PyBytes_FromStringAndSize(nullptr, (Py_ssize_t)plen);
    if (!out) return nullptr;
    uint8_t* dst = reinterpret_cast<uint8_t*>(PyBytes_AS_STRING(out));

    int status = STATUS_OK;
    Py_BEGIN_ALLOW_THREADS
    uint8_t nonce[12] = {0, 0, 0, st->recv_dir};
    store64_be(nonce + 4, seq);
    if (!aead_decrypt(st->recv_key.b.data(), nonce, src, CALL_HEADER_LEN,
                      src + CALL_HEADER_LEN, dlen - CALL_HEADER_LEN, dst)) {
        status = STATUS_AUTH_FAILED;
    } else {
        std::lock_guard<std::mutex> lk(st->replay_mtx);
        if (!st->replay.accept(seq)) {
            status = STATUS_REPLAYED;
        }
    }
    Py_END_ALLOW_THREADS

    if (status != STATUS_OK) {
        Py_DECREF(out);
        return Py_BuildValue("(iBKO)", status, (unsigned char)0, (unsigned long long)0, Py_None);
    }
    PyObject* res = Py_BuildValue("(iBKO)", STATUS_OK, (unsigned char)kind, (unsigned long long)seq, out);
    Py_DECREF(out);
    return res;
}

// =========================================================================
// 2. ScreenCipher
// =========================================================================

struct ScreenCipherState {
    Key32 key;
    uint8_t dir = 2;
    uint8_t call_tag[CALL_TAG_LEN]{};
    uint64_t send_seq = 0;
    uint64_t recv_seq = 0;
    std::mutex mtx;

    ScreenCipherState(const uint8_t* k, uint8_t d, const uint8_t* tag) : key(k), dir(d) {
        std::memcpy(call_tag, tag, CALL_TAG_LEN);
    }
};

constexpr const char* CAP_SCREEN_CIPHER = "ginkgo.net.ScreenCipher";

static void screen_cipher_dtor(PyObject* cap) {
    auto* st = static_cast<ScreenCipherState*>(PyCapsule_GetPointer(cap, CAP_SCREEN_CIPHER));
    delete st;
}

static PyObject* py_screen_cipher_new(PyObject*, PyObject* args) {
    PyObject *k_obj, *tag_obj;
    int direction;
    if (!PyArg_ParseTuple(args, "OiO", &k_obj, &direction, &tag_obj)) return nullptr;
    PyBufferGuard k, tag;
    if (!k.acquire(k_obj) || !tag.acquire(tag_obj)) return nullptr;
    if (k.view.len != 32 || tag.view.len != (Py_ssize_t)CALL_TAG_LEN) {
        PyErr_SetString(PyExc_ValueError, "invalid screen key or call_tag length");
        return nullptr;
    }
    auto st = std::make_unique<ScreenCipherState>(
        static_cast<const uint8_t*>(k.view.buf),
        (uint8_t)(direction & 0xFF),
        static_cast<const uint8_t*>(tag.view.buf));
    PyObject* cap = PyCapsule_New(st.get(), CAP_SCREEN_CIPHER, screen_cipher_dtor);
    if (!cap) return nullptr;
    st.release();
    return cap;
}

static PyObject* py_screen_cipher_seal_frame(PyObject*, PyObject* args) {
    PyObject *cap, *payload_obj;
    int kind, flags, width, height;
    if (!PyArg_ParseTuple(args, "OiiiiO", &cap, &kind, &flags, &width, &height, &payload_obj)) return nullptr;
    auto* st = static_cast<ScreenCipherState*>(PyCapsule_GetPointer(cap, CAP_SCREEN_CIPHER));
    if (!st) return nullptr;
    if (kind != SCREEN_KIND_H264 && kind != SCREEN_KIND_JPEG && kind != SCREEN_KIND_AUDIO) {
        PyErr_SetString(PyExc_ValueError, "unknown screen frame kind");
        return nullptr;
    }
    PyBufferGuard payload;
    if (!payload.acquire(payload_obj)) return nullptr;
    if ((size_t)payload.view.len > SCREEN_MAX_FRAME) {
        PyErr_SetString(PyExc_ValueError, "screen frame is too large");
        return nullptr;
    }

    size_t plen = (size_t)payload.view.len;
    size_t body_len = SCREEN_HEADER_LEN + plen + AEAD_TAG_LEN;
    PyObject* out = PyBytes_FromStringAndSize(nullptr, (Py_ssize_t)(4 + body_len));
    if (!out) return nullptr;
    uint8_t* dst = reinterpret_cast<uint8_t*>(PyBytes_AS_STRING(out));
    const uint8_t* src = static_cast<const uint8_t*>(payload.view.buf);
    uint16_t cw = (uint16_t)std::max(0, std::min(65535, width));
    uint16_t ch = (uint16_t)std::max(0, std::min(65535, height));

    Py_BEGIN_ALLOW_THREADS
    uint64_t seq;
    {
        std::lock_guard<std::mutex> lk(st->mtx);
        seq = st->send_seq++;
    }
    store32_be(dst, (uint32_t)body_len);
    uint8_t* hdr = dst + 4;
    hdr[0] = (uint8_t)(kind & 0xFF);
    hdr[1] = (uint8_t)(flags & 0xFF);
    store16_be(hdr + 2, cw);
    store16_be(hdr + 4, ch);
    std::memcpy(hdr + 6, st->call_tag, CALL_TAG_LEN);
    store64_be(hdr + 10, seq);

    uint8_t nonce[12] = {0, 0, 0, st->dir};
    store64_be(nonce + 4, seq);
    aead_encrypt(st->key.b.data(), nonce, hdr, SCREEN_HEADER_LEN, src, plen, hdr + SCREEN_HEADER_LEN);
    Py_END_ALLOW_THREADS

    return out;
}

static PyObject* py_screen_cipher_open_frame(PyObject*, PyObject* args) {
    PyObject *cap, *body_obj;
    if (!PyArg_ParseTuple(args, "OO", &cap, &body_obj)) return nullptr;
    auto* st = static_cast<ScreenCipherState*>(PyCapsule_GetPointer(cap, CAP_SCREEN_CIPHER));
    if (!st) return nullptr;
    PyBufferGuard body;
    if (!body.acquire(body_obj)) return nullptr;
    if ((size_t)body.view.len < SCREEN_HEADER_LEN + AEAD_TAG_LEN) {
        return Py_BuildValue("(iBBHHKO)", STATUS_MALFORMED, 0, 0, 0, 0, (unsigned long long)0, Py_None);
    }

    const uint8_t* src = static_cast<const uint8_t*>(body.view.buf);
    size_t blen = (size_t)body.view.len;
    uint8_t kind = src[0];
    uint8_t flags = src[1];
    uint16_t width = load16_be(src + 2);
    uint16_t height = load16_be(src + 4);
    if (std::memcmp(src + 6, st->call_tag, CALL_TAG_LEN) != 0) {
        return Py_BuildValue("(iBBHHKO)", STATUS_FOREIGN, 0, 0, 0, 0, (unsigned long long)0, Py_None);
    }
    if (kind != SCREEN_KIND_H264 && kind != SCREEN_KIND_JPEG && kind != SCREEN_KIND_AUDIO) {
        return Py_BuildValue("(iBBHHKO)", STATUS_MALFORMED, 0, 0, 0, 0, (unsigned long long)0, Py_None);
    }
    uint64_t seq = load64_be(src + 10);
    size_t plen = blen - SCREEN_HEADER_LEN - AEAD_TAG_LEN;

    PyObject* out = PyBytes_FromStringAndSize(nullptr, (Py_ssize_t)plen);
    if (!out) return nullptr;
    uint8_t* dst = reinterpret_cast<uint8_t*>(PyBytes_AS_STRING(out));

    int status = STATUS_OK;
    Py_BEGIN_ALLOW_THREADS
    std::lock_guard<std::mutex> lk(st->mtx);
    if (seq != st->recv_seq) {
        status = STATUS_REPLAYED;
    } else {
        uint8_t nonce[12] = {0, 0, 0, st->dir};
        store64_be(nonce + 4, seq);
        if (!aead_decrypt(st->key.b.data(), nonce, src, SCREEN_HEADER_LEN,
                          src + SCREEN_HEADER_LEN, blen - SCREEN_HEADER_LEN, dst)) {
            status = STATUS_AUTH_FAILED;
        } else {
            st->recv_seq++;
        }
    }
    Py_END_ALLOW_THREADS

    if (status != STATUS_OK) {
        Py_DECREF(out);
        return Py_BuildValue("(iBBHHKO)", status, 0, 0, 0, 0, (unsigned long long)0, Py_None);
    }
    PyObject* res = Py_BuildValue("(iBBHHKO)", STATUS_OK,
                                  (unsigned char)kind, (unsigned char)flags,
                                  (unsigned short)width, (unsigned short)height,
                                  (unsigned long long)seq, out);
    Py_DECREF(out);
    return res;
}

// =========================================================================
// 3. Thread-safe JitterBuffer
// =========================================================================

struct JitterState {
    size_t target = 3;
    size_t max_frames = 12;
    size_t frame_bytes = 640;
    std::map<int64_t, std::vector<uint8_t>> frames;
    int64_t next = 0;
    int64_t floor = 0;
    bool primed = false;
    uint64_t lost = 0;
    uint64_t late = 0;
    uint64_t underruns = 0;
    std::mutex mtx;
};

constexpr const char* CAP_JITTER = "ginkgo.net.JitterBuffer";

static void jitter_dtor(PyObject* cap) {
    auto* st = static_cast<JitterState*>(PyCapsule_GetPointer(cap, CAP_JITTER));
    delete st;
}

static PyObject* py_jitter_new(PyObject*, PyObject* args) {
    int target = 3, max_frames = 12, frame_bytes = 640;
    if (!PyArg_ParseTuple(args, "|iii", &target, &max_frames, &frame_bytes)) return nullptr;
    auto st = std::make_unique<JitterState>();
    st->target = (size_t)std::max(1, target);
    st->max_frames = (size_t)std::max(1, max_frames);
    st->frame_bytes = (size_t)std::max(1, frame_bytes);
    PyObject* cap = PyCapsule_New(st.get(), CAP_JITTER, jitter_dtor);
    if (!cap) return nullptr;
    st.release();
    return cap;
}

static PyObject* py_jitter_push(PyObject*, PyObject* args) {
    PyObject *cap, *pcm_obj;
    long long seq;
    if (!PyArg_ParseTuple(args, "OLO", &cap, &seq, &pcm_obj)) return nullptr;
    auto* st = static_cast<JitterState*>(PyCapsule_GetPointer(cap, CAP_JITTER));
    if (!st) return nullptr;
    PyBufferGuard pcm;
    if (!pcm.acquire(pcm_obj)) return nullptr;

    const uint8_t* ptr = static_cast<const uint8_t*>(pcm.view.buf);
    size_t len = (size_t)pcm.view.len;
    Py_BEGIN_ALLOW_THREADS
    std::lock_guard<std::mutex> lk(st->mtx);
    if ((int64_t)seq < st->floor) {
        st->late++;
    } else {
        st->frames[(int64_t)seq] = std::vector<uint8_t>(ptr, ptr + len);
        while (st->frames.size() > st->max_frames) {
            st->frames.erase(st->frames.begin());
            if (st->primed && !st->frames.empty()) {
                st->next = st->floor = st->frames.begin()->first;
            }
        }
        if (!st->primed && st->frames.size() >= st->target) {
            st->primed = true;
            st->next = st->floor = st->frames.begin()->first;
        }
    }
    Py_END_ALLOW_THREADS
    Py_RETURN_NONE;
}

static PyObject* py_jitter_pop(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = static_cast<JitterState*>(PyCapsule_GetPointer(cap, CAP_JITTER));
    if (!st) return nullptr;

    std::vector<uint8_t> frame;
    bool is_silence = false;
    size_t silence_len = 0;

    Py_BEGIN_ALLOW_THREADS
    std::lock_guard<std::mutex> lk(st->mtx);
    silence_len = st->frame_bytes;
    if (!st->primed) {
        is_silence = true;
    } else if (st->frames.empty()) {
        st->underruns++;
        st->primed = false;
        is_silence = true;
    } else {
        auto it = st->frames.find(st->next);
        if (it != st->frames.end()) {
            frame = std::move(it->second);
            st->frames.erase(it);
        } else {
            st->lost++;
            is_silence = true;
        }
        st->next++;
        st->floor = st->next;
    }
    Py_END_ALLOW_THREADS

    if (is_silence) {
        PyObject* out = PyBytes_FromStringAndSize(nullptr, (Py_ssize_t)silence_len);
        if (!out) return nullptr;
        std::memset(PyBytes_AS_STRING(out), 0, silence_len);
        return out;
    }
    return PyBytes_FromStringAndSize(reinterpret_cast<const char*>(frame.data()), (Py_ssize_t)frame.size());
}

static PyObject* py_jitter_clear(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = static_cast<JitterState*>(PyCapsule_GetPointer(cap, CAP_JITTER));
    if (!st) return nullptr;
    Py_BEGIN_ALLOW_THREADS
    std::lock_guard<std::mutex> lk(st->mtx);
    st->frames.clear();
    st->next = 0;
    st->floor = 0;
    st->primed = false;
    Py_END_ALLOW_THREADS
    Py_RETURN_NONE;
}

static PyObject* py_jitter_len(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = static_cast<JitterState*>(PyCapsule_GetPointer(cap, CAP_JITTER));
    if (!st) return nullptr;
    size_t n;
    {
        std::lock_guard<std::mutex> lk(st->mtx);
        n = st->frames.size();
    }
    return PyLong_FromSize_t(n);
}

static PyObject* py_jitter_stats(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = static_cast<JitterState*>(PyCapsule_GetPointer(cap, CAP_JITTER));
    if (!st) return nullptr;
    uint64_t lost, late, underruns;
    {
        std::lock_guard<std::mutex> lk(st->mtx);
        lost = st->lost;
        late = st->late;
        underruns = st->underruns;
    }
    return Py_BuildValue("(KKK)", (unsigned long long)lost, (unsigned long long)late, (unsigned long long)underruns);
}

// =========================================================================
// 4. High-Throughput File Streaming (Windows Winsock + CreateFileW + AEAD)
// =========================================================================

#ifdef _WIN32

// Wait for a non-blocking (or blocking) Windows socket to become ready for I/O.
// Returns 1 if ready, 0 on timeout, -1 on socket error.
static int wait_socket(SOCKET s, bool for_write, int timeout_ms) noexcept {
    int rem_ms = std::max(100, timeout_ms);
    auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(rem_ms);
    while (true) {
        fd_set fds, efds;
        FD_ZERO(&fds);
        FD_ZERO(&efds);
        FD_SET(s, &fds);
        FD_SET(s, &efds);

        auto now = std::chrono::steady_clock::now();
        if (now >= deadline) return 0;
        auto left_ms = std::chrono::duration_cast<std::chrono::milliseconds>(deadline - now).count();
        if (left_ms <= 0) left_ms = 1;
        timeval tv;
        tv.tv_sec = (long)(left_ms / 1000);
        tv.tv_usec = (long)((left_ms % 1000) * 1000);

        int rc = for_write ? ::select(0, nullptr, &fds, &efds, &tv)
                           : ::select(0, &fds, nullptr, &efds, &tv);
        if (rc > 0) {
            if (FD_ISSET(s, &efds)) return -1;
            if (FD_ISSET(s, &fds)) return 1;
            return -1;
        }
        if (rc == 0) return 0;
        int err = WSAGetLastError();
        if (err == WSAEINTR) continue;
        return -1;
    }
}

static bool sock_send_all(SOCKET s, const uint8_t* data, size_t len, int timeout_ms) noexcept {
    size_t sent = 0;
    while (sent < len) {
        int chunk = (int)std::min<size_t>(len - sent, 1u << 20);
        int n = ::send(s, reinterpret_cast<const char*>(data + sent), chunk, 0);
        if (n > 0) {
            sent += (size_t)n;
            continue;
        }
        if (n == 0) return false;
        int err = WSAGetLastError();
        if (err == WSAEINTR) continue;
        if (err == WSAEWOULDBLOCK) {
            if (wait_socket(s, true, timeout_ms) == 1) continue;
        }
        return false;
    }
    return true;
}

static int sock_recv_exact(SOCKET s, uint8_t* dst, size_t len, int timeout_ms) noexcept {
    // Returns: 1 = OK, 0 = EOF/closed, -1 = socket error / timeout
    size_t got = 0;
    while (got < len) {
        int chunk = (int)std::min<size_t>(len - got, 1u << 20);
        int n = ::recv(s, reinterpret_cast<char*>(dst + got), chunk, 0);
        if (n > 0) {
            got += (size_t)n;
            continue;
        }
        if (n == 0) return 0;
        int err = WSAGetLastError();
        if (err == WSAEINTR) continue;
        if (err == WSAEWOULDBLOCK) {
            int w = wait_socket(s, false, timeout_ms);
            if (w == 1) continue;
        }
        return -1;
    }
    return 1;
}

constexpr int STREAM_OK = 0;
constexpr int STREAM_IO_ERROR = 1;
constexpr int STREAM_AUTH_ERROR = 2;
constexpr int STREAM_SIZE_ERROR = 3;
constexpr int STREAM_FRAME_ERROR = 4;
constexpr int STREAM_CALLBACK_ERROR = 5;

static PyObject* py_stream_send_file(PyObject*, PyObject* args) {
    unsigned long long sock_fd;
    PyObject *path_obj, *key_obj, *aad_prefix_obj, *progress_cb = Py_None;
    unsigned long long start_seq, filesize;
    unsigned long chunk_size;
    int timeout_ms = 60000;
    unsigned long long offset = 0;
    if (!PyArg_ParseTuple(args, "KOOOKKk|OiK",
                          &sock_fd, &path_obj, &key_obj, &aad_prefix_obj,
                          &start_seq, &filesize, &chunk_size, &progress_cb, &timeout_ms, &offset)) {
        return nullptr;
    }
    if (!PyUnicode_Check(path_obj)) {
        PyErr_SetString(PyExc_TypeError, "filepath must be str");
        return nullptr;
    }
    if (offset > filesize) {
        PyErr_SetString(PyExc_ValueError, "offset exceeds filesize");
        return nullptr;
    }
    PyBufferGuard key_buf, aad_buf;
    if (!key_buf.acquire(key_obj) || !aad_buf.acquire(aad_prefix_obj)) return nullptr;
    if (key_buf.view.len != 32) {
        PyErr_SetString(PyExc_ValueError, "key must be 32 bytes");
        return nullptr;
    }
    if (chunk_size == 0 || chunk_size > (4u * 1024u * 1024u)) {
        PyErr_SetString(PyExc_ValueError, "invalid chunk_size");
        return nullptr;
    }

    PyWideStrGuard wpath(path_obj);
    if (!wpath.ptr) return nullptr;

    Key32 key(static_cast<const uint8_t*>(key_buf.view.buf));
    std::vector<uint8_t> aad(static_cast<const uint8_t*>(aad_buf.view.buf),
                             static_cast<const uint8_t*>(aad_buf.view.buf) + aad_buf.view.len);
    const size_t aad_prefix_len = aad.size();
    aad.resize(aad_prefix_len + 8);

    const bool has_cb = (progress_cb != nullptr && progress_cb != Py_None);
    SOCKET sock = (SOCKET)sock_fd;

    int status = STREAM_OK;
    std::string err_msg;
    uint64_t seq = (uint64_t)start_seq;
    uint64_t sent_total = (uint64_t)offset;

    // Pre-allocate reusable RAII buffers (zero per-chunk allocation)
    std::vector<uint8_t> plain_buf(chunk_size);
    std::vector<uint8_t> wire_buf(4 + chunk_size + AEAD_TAG_LEN);

    Py_BEGIN_ALLOW_THREADS
    WinFileGuard file(CreateFileW(
        wpath.ptr, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL | FILE_FLAG_SEQUENTIAL_SCAN, nullptr));
    if (!file.valid()) {
        status = STREAM_IO_ERROR;
        err_msg = "could not open file for reading";
    } else {
        if (offset > 0) {
            LARGE_INTEGER li{};
            li.QuadPart = (LONGLONG)offset;
            if (!SetFilePointerEx(file.h, li, nullptr, FILE_BEGIN)) {
                status = STREAM_IO_ERROR;
                err_msg = "could not seek to resume offset";
            }
        }
        auto last_cb = std::chrono::steady_clock::now();
        uint64_t remaining = (status == STREAM_OK) ? ((uint64_t)filesize - (uint64_t)offset) : 0;
        while (remaining > 0) {
            DWORD want = (DWORD)std::min<uint64_t>(chunk_size, remaining);
            DWORD got = 0;
            if (!ReadFile(file.h, plain_buf.data(), want, &got, nullptr) || got == 0) {
                status = STREAM_IO_ERROR;
                err_msg = "file shrank or read failed while sending";
                break;
            }
            uint8_t nonce[12] = {};
            store64_be(nonce + 4, seq);
            store64_be(aad.data() + aad_prefix_len, seq);

            uint32_t ct_len = (uint32_t)(got + AEAD_TAG_LEN);
            store32_be(wire_buf.data(), ct_len);
            aead_encrypt(key.b.data(), nonce, aad.data(), aad.size(),
                         plain_buf.data(), (size_t)got, wire_buf.data() + 4);

            if (!sock_send_all(sock, wire_buf.data(), 4u + (size_t)ct_len, timeout_ms)) {
                status = STREAM_IO_ERROR;
                err_msg = "socket send failed";
                break;
            }
            seq++;
            remaining -= got;
            sent_total += got;

            if (has_cb) {
                auto now = std::chrono::steady_clock::now();
                if (remaining == 0 ||
                    std::chrono::duration_cast<std::chrono::milliseconds>(now - last_cb).count() >= 80) {
                    last_cb = now;
                    Py_BLOCK_THREADS
                    PyObject* r = PyObject_CallFunction(progress_cb, "K", (unsigned long long)sent_total);
                    if (!r) {
                        status = STREAM_CALLBACK_ERROR;
                    } else {
                        Py_DECREF(r);
                    }
                    Py_UNBLOCK_THREADS
                    if (status != STREAM_OK) break;
                }
            }
        }
    }
    Py_END_ALLOW_THREADS

    secure_zero(plain_buf.data(), plain_buf.size());
    if (status == STREAM_CALLBACK_ERROR) return nullptr;
    return Py_BuildValue("(iKKs)", status, (unsigned long long)sent_total,
                         (unsigned long long)seq, err_msg.c_str());
}

static PyObject* py_stream_recv_file(PyObject*, PyObject* args) {
    unsigned long long sock_fd;
    PyObject *path_obj, *key_obj, *aad_prefix_obj, *progress_cb = Py_None;
    unsigned long long start_seq, expected_size;
    unsigned long max_frame;
    int timeout_ms = 60000;
    unsigned long long offset = 0;
    if (!PyArg_ParseTuple(args, "KOOOKKk|OiK",
                          &sock_fd, &path_obj, &key_obj, &aad_prefix_obj,
                          &start_seq, &expected_size, &max_frame, &progress_cb, &timeout_ms, &offset)) {
        return nullptr;
    }
    if (!PyUnicode_Check(path_obj)) {
        PyErr_SetString(PyExc_TypeError, "filepath must be str");
        return nullptr;
    }
    if (offset > expected_size) {
        PyErr_SetString(PyExc_ValueError, "offset exceeds expected_size");
        return nullptr;
    }
    PyBufferGuard key_buf, aad_buf;
    if (!key_buf.acquire(key_obj) || !aad_buf.acquire(aad_prefix_obj)) return nullptr;
    if (key_buf.view.len != 32) {
        PyErr_SetString(PyExc_ValueError, "key must be 32 bytes");
        return nullptr;
    }
    if (max_frame < AEAD_TAG_LEN || max_frame > (8u * 1024u * 1024u)) {
        PyErr_SetString(PyExc_ValueError, "invalid max_frame");
        return nullptr;
    }

    PyWideStrGuard wpath(path_obj);
    if (!wpath.ptr) return nullptr;

    Key32 key(static_cast<const uint8_t*>(key_buf.view.buf));
    std::vector<uint8_t> aad(static_cast<const uint8_t*>(aad_buf.view.buf),
                             static_cast<const uint8_t*>(aad_buf.view.buf) + aad_buf.view.len);
    const size_t aad_prefix_len = aad.size();
    aad.resize(aad_prefix_len + 8);

    const bool has_cb = (progress_cb != nullptr && progress_cb != Py_None);
    SOCKET sock = (SOCKET)sock_fd;

    int status = STREAM_OK;
    std::string err_msg;
    uint64_t seq = (uint64_t)start_seq;
    uint64_t received_total = (uint64_t)offset;

    std::vector<uint8_t> ct_buf;
    std::vector<uint8_t> plain_buf;

    Py_BEGIN_ALLOW_THREADS
    DWORD disposition = (offset > 0) ? OPEN_ALWAYS : CREATE_ALWAYS;
    WinFileGuard file(CreateFileW(
        wpath.ptr, GENERIC_WRITE, 0, nullptr, disposition,
        FILE_ATTRIBUTE_NORMAL | FILE_FLAG_SEQUENTIAL_SCAN, nullptr));
    if (!file.valid()) {
        status = STREAM_IO_ERROR;
        err_msg = "could not open output file for writing";
    } else {
        if (offset > 0) {
            LARGE_INTEGER li{};
            li.QuadPart = (LONGLONG)offset;
            if (!SetFilePointerEx(file.h, li, nullptr, FILE_BEGIN) || !SetEndOfFile(file.h)) {
                status = STREAM_IO_ERROR;
                err_msg = "could not seek/truncate output file to resume offset";
            }
        }
        auto last_cb = std::chrono::steady_clock::now();
        while (status == STREAM_OK && received_total < (uint64_t)expected_size) {
            uint8_t len_hdr[4];
            int rc = sock_recv_exact(sock, len_hdr, 4, timeout_ms);
            if (rc <= 0) {
                status = STREAM_IO_ERROR;
                err_msg = (rc == 0) ? "connection closed before frame header" : "socket recv error";
                break;
            }
            uint32_t flen = load32_be(len_hdr);
            if (flen < AEAD_TAG_LEN || flen > max_frame) {
                status = STREAM_FRAME_ERROR;
                err_msg = "frame size out of bounds";
                break;
            }
            if (ct_buf.size() < flen) ct_buf.resize(flen);
            rc = sock_recv_exact(sock, ct_buf.data(), flen, timeout_ms);
            if (rc <= 0) {
                status = STREAM_IO_ERROR;
                err_msg = (rc == 0) ? "connection closed mid-frame" : "socket recv error";
                break;
            }

            size_t plen = (size_t)flen - AEAD_TAG_LEN;
            if (plain_buf.size() < plen) plain_buf.resize(plen);

            uint8_t nonce[12] = {};
            store64_be(nonce + 4, seq);
            store64_be(aad.data() + aad_prefix_len, seq);
            if (!aead_decrypt(key.b.data(), nonce, aad.data(), aad.size(),
                              ct_buf.data(), flen, plain_buf.data())) {
                status = STREAM_AUTH_ERROR;
                err_msg = "file frame failed authentication (wrong key, altered data, or wrong order)";
                break;
            }
            if (received_total + plen > (uint64_t)expected_size) {
                status = STREAM_SIZE_ERROR;
                err_msg = "data exceeds the size promised in the header";
                break;
            }
            if (plen > 0) {
                DWORD written = 0;
                if (!WriteFile(file.h, plain_buf.data(), (DWORD)plen, &written, nullptr) || written != (DWORD)plen) {
                    status = STREAM_IO_ERROR;
                    err_msg = "disk write failed";
                    break;
                }
            }
            seq++;
            received_total += plen;

            if (has_cb) {
                auto now = std::chrono::steady_clock::now();
                if (received_total >= (uint64_t)expected_size ||
                    std::chrono::duration_cast<std::chrono::milliseconds>(now - last_cb).count() >= 100) {
                    last_cb = now;
                    Py_BLOCK_THREADS
                    PyObject* r = PyObject_CallFunction(progress_cb, "K", (unsigned long long)received_total);
                    if (!r) {
                        status = STREAM_CALLBACK_ERROR;
                    } else {
                        Py_DECREF(r);
                    }
                    Py_UNBLOCK_THREADS
                    if (status != STREAM_OK) break;
                }
            }
        }
    }
    Py_END_ALLOW_THREADS

    secure_zero(plain_buf.data(), plain_buf.size());
    if (status == STREAM_CALLBACK_ERROR) return nullptr;
    return Py_BuildValue("(iKKs)", status, (unsigned long long)received_total,
                         (unsigned long long)seq, err_msg.c_str());
}

#endif // _WIN32

// Direct AEAD selftest helper (for smoke-testing bit-exact RFC 8439 compatibility)
static PyObject* py_aead_encrypt(PyObject*, PyObject* args) {
    PyObject *k_obj, *n_obj, *pt_obj, *aad_obj;
    if (!PyArg_ParseTuple(args, "OOOO", &k_obj, &n_obj, &pt_obj, &aad_obj)) return nullptr;
    PyBufferGuard k, n, pt, aad;
    if (!k.acquire(k_obj) || !n.acquire(n_obj) || !pt.acquire(pt_obj) || !aad.acquire(aad_obj)) return nullptr;
    if (k.view.len != 32 || n.view.len != 12) {
        PyErr_SetString(PyExc_ValueError, "key must be 32B and nonce 12B");
        return nullptr;
    }
    PyObject* out = PyBytes_FromStringAndSize(nullptr, pt.view.len + (Py_ssize_t)AEAD_TAG_LEN);
    if (!out) return nullptr;
    uint8_t* dst = reinterpret_cast<uint8_t*>(PyBytes_AS_STRING(out));
    Py_BEGIN_ALLOW_THREADS
    aead_encrypt(static_cast<const uint8_t*>(k.view.buf),
                 static_cast<const uint8_t*>(n.view.buf),
                 static_cast<const uint8_t*>(aad.view.buf), (size_t)aad.view.len,
                 static_cast<const uint8_t*>(pt.view.buf), (size_t)pt.view.len, dst);
    Py_END_ALLOW_THREADS
    return out;
}

static PyObject* py_aead_decrypt(PyObject*, PyObject* args) {
    PyObject *k_obj, *n_obj, *ct_obj, *aad_obj;
    if (!PyArg_ParseTuple(args, "OOOO", &k_obj, &n_obj, &ct_obj, &aad_obj)) return nullptr;
    PyBufferGuard k, n, ct, aad;
    if (!k.acquire(k_obj) || !n.acquire(n_obj) || !ct.acquire(ct_obj) || !aad.acquire(aad_obj)) return nullptr;
    if (k.view.len != 32 || n.view.len != 12) {
        PyErr_SetString(PyExc_ValueError, "key must be 32B and nonce 12B");
        return nullptr;
    }
    if (ct.view.len < (Py_ssize_t)AEAD_TAG_LEN) {
        Py_RETURN_NONE;
    }
    size_t plen = (size_t)ct.view.len - AEAD_TAG_LEN;
    PyObject* out = PyBytes_FromStringAndSize(nullptr, (Py_ssize_t)plen);
    if (!out) return nullptr;
    uint8_t* dst = reinterpret_cast<uint8_t*>(PyBytes_AS_STRING(out));
    bool ok = false;
    Py_BEGIN_ALLOW_THREADS
    ok = aead_decrypt(static_cast<const uint8_t*>(k.view.buf),
                      static_cast<const uint8_t*>(n.view.buf),
                      static_cast<const uint8_t*>(aad.view.buf), (size_t)aad.view.len,
                      static_cast<const uint8_t*>(ct.view.buf), (size_t)ct.view.len, dst);
    Py_END_ALLOW_THREADS
    if (!ok) {
        Py_DECREF(out);
        Py_RETURN_NONE;
    }
    return out;
}

#ifdef _WIN32

// =========================================================================
// 5. Native C++17 Screen Share TCP Transport (ScreenOutNative / ScreenInNative)
//    & Voice UDP Media Loop (VoiceUdpNative)
// =========================================================================

static void ensure_wsa_started() {
    static std::once_flag once;
    std::call_once(once, []() {
        WSADATA wsa{};
        WSAStartup(MAKEWORD(2, 2), &wsa);
    });
}

static void close_socket_safe(SOCKET& s) noexcept {
    if (s != INVALID_SOCKET) {
        ::shutdown(s, SD_BOTH);
        ::closesocket(s);
        s = INVALID_SOCKET;
    }
}

static int sock_recv_exact_stop(SOCKET s, uint8_t* dst, size_t len,
                                const std::atomic<bool>& stop_flag) noexcept {
    // Returns: 1 = OK, 0 = EOF/stopped, -1 = error
    size_t got = 0;
    while (got < len) {
        if (stop_flag.load(std::memory_order_acquire)) return 0;
        int chunk = (int)std::min<size_t>(len - got, 1u << 20);
        int n = ::recv(s, reinterpret_cast<char*>(dst + got), chunk, 0);
        if (n > 0) {
            got += (size_t)n;
            continue;
        }
        if (n == 0) return 0;
        int err = WSAGetLastError();
        if (err == WSAEINTR) continue;
        if (err == WSAEWOULDBLOCK) {
            int w = wait_socket(s, false, 100);
            if (w >= 0) continue; // ready or 100 ms tick -> re-check stop_flag
        }
        return -1;
    }
    return 1;
}

static bool sock_send_all_stop(SOCKET s, const uint8_t* data, size_t len,
                               const std::atomic<bool>& stop_flag, int timeout_ms) noexcept {
    size_t sent = 0;
    while (sent < len) {
        if (stop_flag.load(std::memory_order_acquire)) return false;
        int chunk = (int)std::min<size_t>(len - sent, 1u << 20);
        int n = ::send(s, reinterpret_cast<const char*>(data + sent), chunk, 0);
        if (n > 0) {
            sent += (size_t)n;
            continue;
        }
        if (n == 0) return false;
        int err = WSAGetLastError();
        if (err == WSAEINTR) continue;
        if (err == WSAEWOULDBLOCK) {
            int waited = 0;
            bool ready = false;
            while (waited < timeout_ms && !stop_flag.load(std::memory_order_acquire)) {
                int w = wait_socket(s, true, 100);
                if (w == 1) { ready = true; break; }
                if (w < 0) return false;
                waited += 100;
            }
            if (ready) continue;
        }
        return false;
    }
    return true;
}

// Direct C++ helpers on ScreenCipherState / CallCipherState / JitterState
static void screen_seal_into(ScreenCipherState* st, uint8_t kind, uint8_t flags,
                             uint16_t width, uint16_t height,
                             const uint8_t* payload, size_t plen,
                             std::vector<uint8_t>& wire_out) {
    size_t body_len = SCREEN_HEADER_LEN + plen + AEAD_TAG_LEN;
    wire_out.resize(4 + body_len);
    uint8_t* dst = wire_out.data();
    uint64_t seq;
    {
        std::lock_guard<std::mutex> lk(st->mtx);
        seq = st->send_seq++;
    }
    store32_be(dst, (uint32_t)body_len);
    uint8_t* hdr = dst + 4;
    hdr[0] = kind;
    hdr[1] = flags;
    store16_be(hdr + 2, width);
    store16_be(hdr + 4, height);
    std::memcpy(hdr + 6, st->call_tag, CALL_TAG_LEN);
    store64_be(hdr + 10, seq);
    uint8_t nonce[12] = {0, 0, 0, st->dir};
    store64_be(nonce + 4, seq);
    aead_encrypt(st->key.b.data(), nonce, hdr, SCREEN_HEADER_LEN, payload, plen, hdr + SCREEN_HEADER_LEN);
}

static int screen_open_into(ScreenCipherState* st, const uint8_t* src, size_t blen,
                            uint8_t& kind, uint8_t& flags, uint16_t& width, uint16_t& height,
                            std::vector<uint8_t>& plain_out) {
    if (blen < SCREEN_HEADER_LEN + AEAD_TAG_LEN) return STATUS_MALFORMED;
    kind = src[0];
    flags = src[1];
    width = load16_be(src + 2);
    height = load16_be(src + 4);
    if (std::memcmp(src + 6, st->call_tag, CALL_TAG_LEN) != 0) return STATUS_FOREIGN;
    if (kind != SCREEN_KIND_H264 && kind != SCREEN_KIND_JPEG && kind != SCREEN_KIND_AUDIO) return STATUS_MALFORMED;
    uint64_t seq = load64_be(src + 10);
    size_t plen = blen - SCREEN_HEADER_LEN - AEAD_TAG_LEN;
    plain_out.resize(plen);
    std::lock_guard<std::mutex> lk(st->mtx);
    if (seq != st->recv_seq) return STATUS_REPLAYED;
    uint8_t nonce[12] = {0, 0, 0, st->dir};
    store64_be(nonce + 4, seq);
    if (!aead_decrypt(st->key.b.data(), nonce, src, SCREEN_HEADER_LEN,
                      src + SCREEN_HEADER_LEN, blen - SCREEN_HEADER_LEN, plain_out.data())) {
        return STATUS_AUTH_FAILED;
    }
    st->recv_seq++;
    return STATUS_OK;
}

// --- ScreenOutNative ---
struct ScreenFrameItem {
    uint8_t kind = 0;
    uint8_t flags = 0;
    uint16_t width = 0;
    uint16_t height = 0;
    std::vector<uint8_t> payload;
};

struct ScreenOutNative {
    static constexpr size_t MAX_AUDIO_Q = 10;
    std::string peer_ip;
    uint32_t peer_addr_be = 0;
    std::string stream_id;
    PyObject* cipher_cap = nullptr;
    ScreenCipherState* cipher = nullptr;
    PyObject* on_closed_cb = nullptr;

    SOCKET srv_sock = INVALID_SOCKET;
    SOCKET conn_sock = INVALID_SOCKET;
    std::mutex sock_mtx;
    int bound_port = 0;

    std::atomic<bool> stop_flag{false};
    std::atomic<bool> connected{false};
    std::atomic<bool> need_keyframe{true};
    std::atomic<bool> stopped{false};

    std::mutex q_mtx;
    std::condition_variable q_cv;
    bool has_video = false;
    ScreenFrameItem pending_video;
    std::deque<ScreenFrameItem> pending_audio;

    std::thread worker;

    bool init_listener() {
        ensure_wsa_started();
        in_addr addr{};
        if (::inet_pton(AF_INET, peer_ip.c_str(), &addr) != 1) return false;
        peer_addr_be = addr.s_addr;

        SOCKET s = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (s == INVALID_SOCKET) return false;
        int reuse = 1;
        ::setsockopt(s, SOL_SOCKET, SO_REUSEADDR, reinterpret_cast<const char*>(&reuse), sizeof(reuse));
        sockaddr_in sa{};
        sa.sin_family = AF_INET;
        sa.sin_addr.s_addr = INADDR_ANY;
        sa.sin_port = 0;
        if (::bind(s, reinterpret_cast<sockaddr*>(&sa), sizeof(sa)) != 0 || ::listen(s, 2) != 0) {
            ::closesocket(s);
            return false;
        }
        int salen = sizeof(sa);
        if (::getsockname(s, reinterpret_cast<sockaddr*>(&sa), &salen) != 0) {
            ::closesocket(s);
            return false;
        }
        u_long nb = 1;
        ::ioctlsocket(s, FIONBIO, &nb);
        srv_sock = s;
        bound_port = (int)ntohs(sa.sin_port);
        return true;
    }

    SOCKET accept_peer() {
        auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(8);
        while (!stop_flag.load(std::memory_order_acquire) && std::chrono::steady_clock::now() < deadline) {
            SOCKET srv;
            {
                std::lock_guard<std::mutex> lk(sock_mtx);
                srv = srv_sock;
            }
            if (srv == INVALID_SOCKET) return INVALID_SOCKET;
            int w = wait_socket(srv, false, 100);
            if (w <= 0) continue;
            sockaddr_in cli{};
            int clilen = sizeof(cli);
            SOCKET c = ::accept(srv, reinterpret_cast<sockaddr*>(&cli), &clilen);
            if (c == INVALID_SOCKET) continue;
            if (cli.sin_addr.s_addr != peer_addr_be) {
                ::closesocket(c);
                continue;
            }
            int nodelay = 1;
            int sndbuf = 256 * 1024;
            ::setsockopt(c, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&nodelay), sizeof(nodelay));
            ::setsockopt(c, SOL_SOCKET, SO_SNDBUF, reinterpret_cast<const char*>(&sndbuf), sizeof(sndbuf));
            u_long nb = 1;
            ::ioctlsocket(c, FIONBIO, &nb);
            return c;
        }
        return INVALID_SOCKET;
    }

    void run_loop() {
        std::string reason = "stopped";
        SOCKET c = accept_peer();
        {
            std::lock_guard<std::mutex> lk(sock_mtx);
            close_socket_safe(srv_sock);
            conn_sock = c;
        }
        if (c == INVALID_SOCKET) {
            reason = "timeout";
        } else {
            connected.store(true, std::memory_order_release);
            need_keyframe.store(true, std::memory_order_release);
            std::vector<uint8_t> wire_buf;
            wire_buf.reserve(65536);

            while (!stop_flag.load(std::memory_order_acquire)) {
                ScreenFrameItem item;
                bool got = false;
                {
                    std::unique_lock<std::mutex> lk(q_mtx);
                    q_cv.wait_for(lk, std::chrono::milliseconds(100), [&]() {
                        return stop_flag.load(std::memory_order_acquire) || !pending_audio.empty() || has_video;
                    });
                    if (stop_flag.load(std::memory_order_acquire)) break;
                    if (!pending_audio.empty()) {
                        item = std::move(pending_audio.front());
                        pending_audio.pop_front();
                        got = true;
                    } else if (has_video) {
                        item = std::move(pending_video);
                        has_video = false;
                        got = true;
                    }
                }
                if (!got) continue;
                screen_seal_into(cipher, item.kind, item.flags, item.width, item.height,
                                 item.payload.data(), item.payload.size(), wire_buf);
                if (!sock_send_all_stop(c, wire_buf.data(), wire_buf.size(), stop_flag, 5000)) {
                    reason = "disconnected";
                    break;
                }
            }
        }

        connected.store(false, std::memory_order_release);
        {
            std::lock_guard<std::mutex> lk(sock_mtx);
            close_socket_safe(srv_sock);
            close_socket_safe(conn_sock);
        }
        if (!stop_flag.load(std::memory_order_acquire)) {
            PyGILState_STATE g = PyGILState_Ensure();
            PyObject* cb = on_closed_cb;
            if (!stop_flag.load(std::memory_order_acquire) && cb) {
                Py_INCREF(cb);
                PyObject* r = PyObject_CallFunction(cb, "ss", stream_id.c_str(), reason.c_str());
                if (!r) PyErr_Clear();
                else Py_DECREF(r);
                Py_DECREF(cb);
            }
            PyGILState_Release(g);
        }
    }

    void stop_and_cleanup() {
        if (stopped.exchange(true, std::memory_order_acq_rel)) return;
        stop_flag.store(true, std::memory_order_release);
        connected.store(false, std::memory_order_release);
        {
            std::lock_guard<std::mutex> lk(q_mtx);
            has_video = false;
            pending_audio.clear();
        }
        q_cv.notify_all();
        {
            std::lock_guard<std::mutex> lk(sock_mtx);
            close_socket_safe(srv_sock);
            close_socket_safe(conn_sock);
        }
        if (worker.joinable()) {
            if (worker.get_id() == std::this_thread::get_id()) {
                worker.detach();
            } else {
                Py_BEGIN_ALLOW_THREADS
                worker.join();
                Py_END_ALLOW_THREADS
            }
        }
        Py_CLEAR(on_closed_cb);
        Py_CLEAR(cipher_cap);
        cipher = nullptr;
    }
};

constexpr const char* CAP_SCREEN_OUT = "ginkgo.net.ScreenOut";

static ScreenOutNative* get_screen_out(PyObject* cap) {
    auto* sp = static_cast<std::shared_ptr<ScreenOutNative>*>(PyCapsule_GetPointer(cap, CAP_SCREEN_OUT));
    return (sp && *sp) ? sp->get() : nullptr;
}

static void screen_out_dtor(PyObject* cap) {
    auto* sp = static_cast<std::shared_ptr<ScreenOutNative>*>(PyCapsule_GetPointer(cap, CAP_SCREEN_OUT));
    if (!sp) { PyErr_Clear(); return; }
    if (*sp) (*sp)->stop_and_cleanup();
    delete sp;
}

static PyObject* py_screen_out_new(PyObject*, PyObject* args) {
    const char *peer_ip, *stream_id;
    PyObject *cipher_cap, *on_closed = Py_None;
    if (!PyArg_ParseTuple(args, "sOs|O", &peer_ip, &cipher_cap, &stream_id, &on_closed)) return nullptr;
    auto* c_st = static_cast<ScreenCipherState*>(PyCapsule_GetPointer(cipher_cap, CAP_SCREEN_CIPHER));
    if (!c_st) return nullptr;

    auto st = std::make_shared<ScreenOutNative>();
    st->peer_ip = peer_ip;
    st->stream_id = stream_id;
    st->cipher = c_st;
    if (!st->init_listener()) {
        PyErr_SetString(PyExc_OSError, "Could not bind native TCP screen-share listener");
        return nullptr;
    }
    Py_INCREF(cipher_cap);
    st->cipher_cap = cipher_cap;
    if (on_closed && on_closed != Py_None) {
        Py_INCREF(on_closed);
        st->on_closed_cb = on_closed;
    }
    auto* holder = new std::shared_ptr<ScreenOutNative>(st);
    PyObject* cap = PyCapsule_New(holder, CAP_SCREEN_OUT, screen_out_dtor);
    if (!cap) {
        st->stop_and_cleanup();
        delete holder;
        return nullptr;
    }
    st->worker = std::thread([self = st]() { self->run_loop(); });
    return cap;
}

static PyObject* py_screen_out_port(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = get_screen_out(cap);
    if (!st) return nullptr;
    return PyLong_FromLong(st->bound_port);
}

static PyObject* py_screen_out_is_connected(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = get_screen_out(cap);
    if (!st) return nullptr;
    bool ok = st->connected.load(std::memory_order_acquire) && !st->stop_flag.load(std::memory_order_acquire);
    return PyBool_FromLong(ok ? 1 : 0);
}

static PyObject* py_screen_out_request_keyframe(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = get_screen_out(cap);
    if (!st) return nullptr;
    st->need_keyframe.store(true, std::memory_order_release);
    Py_RETURN_NONE;
}

static PyObject* py_screen_out_consume_keyframe(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = get_screen_out(cap);
    if (!st) return nullptr;
    bool prev = st->need_keyframe.exchange(false, std::memory_order_acq_rel);
    return PyBool_FromLong(prev ? 1 : 0);
}

static PyObject* py_screen_out_push_video(PyObject*, PyObject* args) {
    PyObject *cap, *payload_obj;
    int kind, flags, width, height;
    if (!PyArg_ParseTuple(args, "OiiiiO", &cap, &kind, &flags, &width, &height, &payload_obj)) return nullptr;
    auto* st = get_screen_out(cap);
    if (!st) return nullptr;
    if (st->stop_flag.load(std::memory_order_acquire) || !st->connected.load(std::memory_order_acquire)) {
        Py_RETURN_NONE;
    }
    PyBufferGuard buf;
    if (!buf.acquire(payload_obj)) return nullptr;
    if ((size_t)buf.view.len > SCREEN_MAX_FRAME) {
        PyErr_SetString(PyExc_ValueError, "screen frame is too large");
        return nullptr;
    }
    const auto* ptr = static_cast<const uint8_t*>(buf.view.buf);
    size_t len = (size_t)buf.view.len;
    Py_BEGIN_ALLOW_THREADS
    {
        std::lock_guard<std::mutex> lk(st->q_mtx);
        if (st->has_video && !(flags & 1)) {
            st->need_keyframe.store(true, std::memory_order_release);
        }
        st->pending_video.kind = (uint8_t)(kind & 0xFF);
        st->pending_video.flags = (uint8_t)(flags & 0xFF);
        st->pending_video.width = (uint16_t)std::max(0, std::min(65535, width));
        st->pending_video.height = (uint16_t)std::max(0, std::min(65535, height));
        st->pending_video.payload.assign(ptr, ptr + len);
        st->has_video = true;
    }
    st->q_cv.notify_one();
    Py_END_ALLOW_THREADS
    Py_RETURN_NONE;
}

static PyObject* py_screen_out_push_audio(PyObject*, PyObject* args) {
    PyObject *cap, *pcm_obj;
    int mono_24k = 0;
    if (!PyArg_ParseTuple(args, "OO|p", &cap, &pcm_obj, &mono_24k)) return nullptr;
    auto* st = get_screen_out(cap);
    if (!st) return nullptr;
    if (st->stop_flag.load(std::memory_order_acquire) || !st->connected.load(std::memory_order_acquire)) {
        Py_RETURN_NONE;
    }
    PyBufferGuard buf;
    if (!buf.acquire(pcm_obj)) return nullptr;
    if (buf.view.len <= 0) Py_RETURN_NONE;
    const auto* ptr = static_cast<const uint8_t*>(buf.view.buf);
    size_t len = (size_t)buf.view.len;
    Py_BEGIN_ALLOW_THREADS
    {
        std::lock_guard<std::mutex> lk(st->q_mtx);
        while (st->pending_audio.size() >= ScreenOutNative::MAX_AUDIO_Q) {
            st->pending_audio.pop_front();
        }
        ScreenFrameItem it;
        it.kind = SCREEN_KIND_AUDIO;
        it.flags = mono_24k ? 2 : 0;
        it.payload.assign(ptr, ptr + len);
        st->pending_audio.push_back(std::move(it));
    }
    st->q_cv.notify_one();
    Py_END_ALLOW_THREADS
    Py_RETURN_NONE;
}

static PyObject* py_screen_out_stop(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = get_screen_out(cap);
    if (!st) return nullptr;
    st->stop_and_cleanup();
    Py_RETURN_NONE;
}

// --- ScreenInNative ---
struct ScreenInNative {
    std::string peer_ip;
    int port = 0;
    std::string stream_id;
    PyObject* cipher_cap = nullptr;
    ScreenCipherState* cipher = nullptr;
    PyObject* on_video_cb = nullptr;
    PyObject* on_audio_cb = nullptr;
    PyObject* on_closed_cb = nullptr;

    SOCKET conn_sock = INVALID_SOCKET;
    std::mutex sock_mtx;
    std::atomic<bool> stop_flag{false};
    std::atomic<bool> stopped{false};
    std::thread worker;

    SOCKET connect_peer() {
        ensure_wsa_started();
        in_addr addr{};
        if (::inet_pton(AF_INET, peer_ip.c_str(), &addr) != 1) return INVALID_SOCKET;
        SOCKET s = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        if (s == INVALID_SOCKET) return INVALID_SOCKET;
        u_long nb = 1;
        ::ioctlsocket(s, FIONBIO, &nb);
        sockaddr_in sa{};
        sa.sin_family = AF_INET;
        sa.sin_addr = addr;
        sa.sin_port = htons((u_short)port);
        int rc = ::connect(s, reinterpret_cast<sockaddr*>(&sa), sizeof(sa));
        if (rc != 0) {
            int err = WSAGetLastError();
            if (err != WSAEWOULDBLOCK && err != WSAEINPROGRESS) {
                ::closesocket(s);
                return INVALID_SOCKET;
            }
            int waited = 0;
            bool ok = false;
            while (waited < 5000 && !stop_flag.load(std::memory_order_acquire)) {
                int w = wait_socket(s, true, 100);
                if (w == 1) {
                    int so_err = 0;
                    int len = sizeof(so_err);
                    if (::getsockopt(s, SOL_SOCKET, SO_ERROR, reinterpret_cast<char*>(&so_err), &len) == 0 && so_err == 0) {
                        ok = true;
                    }
                    break;
                }
                if (w < 0) break;
                waited += 100;
            }
            if (!ok) {
                ::closesocket(s);
                return INVALID_SOCKET;
            }
        }
        int nodelay = 1;
        int rcvbuf = 512 * 1024;
        ::setsockopt(s, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&nodelay), sizeof(nodelay));
        ::setsockopt(s, SOL_SOCKET, SO_RCVBUF, reinterpret_cast<const char*>(&rcvbuf), sizeof(rcvbuf));
        return s;
    }

    void run_loop() {
        std::string reason = "stopped";
        SOCKET c = connect_peer();
        {
            std::lock_guard<std::mutex> lk(sock_mtx);
            conn_sock = c;
        }
        if (c == INVALID_SOCKET) {
            reason = "disconnected";
        } else {
            const size_t max_body = SCREEN_HEADER_LEN + SCREEN_MAX_FRAME + AEAD_TAG_LEN;
            std::vector<uint8_t> body_buf;
            std::vector<uint8_t> plain_buf;
            while (!stop_flag.load(std::memory_order_acquire)) {
                uint8_t len_hdr[4];
                int rc = sock_recv_exact_stop(c, len_hdr, 4, stop_flag);
                if (rc <= 0) {
                    reason = "disconnected";
                    break;
                }
                uint32_t body_len = load32_be(len_hdr);
                if (body_len < SCREEN_HEADER_LEN + AEAD_TAG_LEN || body_len > max_body) {
                    reason = "malformed";
                    break;
                }
                body_buf.resize(body_len);
                rc = sock_recv_exact_stop(c, body_buf.data(), body_len, stop_flag);
                if (rc <= 0) {
                    reason = "disconnected";
                    break;
                }
                uint8_t kind = 0, flags = 0;
                uint16_t width = 0, height = 0;
                int st = screen_open_into(cipher, body_buf.data(), body_len, kind, flags, width, height, plain_buf);
                if (st != STATUS_OK) {
                    reason = "security";
                    break;
                }
                if (stop_flag.load(std::memory_order_acquire)) break;
                if ((kind == SCREEN_KIND_H264 || kind == SCREEN_KIND_JPEG) && on_video_cb) {
                    PyGILState_STATE g = PyGILState_Ensure();
                    PyObject* cb = on_video_cb;
                    if (!stop_flag.load(std::memory_order_acquire) && cb) {
                        Py_INCREF(cb);
                        PyObject* r = PyObject_CallFunction(
                            cb, "iiiiy#",
                            (int)kind, (int)flags, (int)width, (int)height,
                            reinterpret_cast<const char*>(plain_buf.data()),
                            (Py_ssize_t)plain_buf.size());
                        if (!r) PyErr_Clear();
                        else Py_DECREF(r);
                        Py_DECREF(cb);
                    }
                    PyGILState_Release(g);
                } else if (kind == SCREEN_KIND_AUDIO && on_audio_cb) {
                    int rate = (flags & 2) ? 24000 : 48000;
                    int ch = (flags & 2) ? 1 : 2;
                    PyGILState_STATE g = PyGILState_Ensure();
                    PyObject* cb = on_audio_cb;
                    if (!stop_flag.load(std::memory_order_acquire) && cb) {
                        Py_INCREF(cb);
                        PyObject* r = PyObject_CallFunction(
                            cb, "y#ii",
                            reinterpret_cast<const char*>(plain_buf.data()),
                            (Py_ssize_t)plain_buf.size(), rate, ch);
                        if (!r) PyErr_Clear();
                        else Py_DECREF(r);
                        Py_DECREF(cb);
                    }
                    PyGILState_Release(g);
                }
            }
        }
        {
            std::lock_guard<std::mutex> lk(sock_mtx);
            close_socket_safe(conn_sock);
        }
        if (!stop_flag.load(std::memory_order_acquire)) {
            PyGILState_STATE g = PyGILState_Ensure();
            PyObject* cb = on_closed_cb;
            if (!stop_flag.load(std::memory_order_acquire) && cb) {
                Py_INCREF(cb);
                PyObject* r = PyObject_CallFunction(cb, "ss", stream_id.c_str(), reason.c_str());
                if (!r) PyErr_Clear();
                else Py_DECREF(r);
                Py_DECREF(cb);
            }
            PyGILState_Release(g);
        }
    }

    void stop_and_cleanup() {
        if (stopped.exchange(true, std::memory_order_acq_rel)) return;
        stop_flag.store(true, std::memory_order_release);
        {
            std::lock_guard<std::mutex> lk(sock_mtx);
            close_socket_safe(conn_sock);
        }
        if (worker.joinable()) {
            if (worker.get_id() == std::this_thread::get_id()) {
                worker.detach();
            } else {
                Py_BEGIN_ALLOW_THREADS
                worker.join();
                Py_END_ALLOW_THREADS
            }
        }
        Py_CLEAR(on_video_cb);
        Py_CLEAR(on_audio_cb);
        Py_CLEAR(on_closed_cb);
        Py_CLEAR(cipher_cap);
        cipher = nullptr;
    }
};

constexpr const char* CAP_SCREEN_IN = "ginkgo.net.ScreenIn";

static ScreenInNative* get_screen_in(PyObject* cap) {
    auto* sp = static_cast<std::shared_ptr<ScreenInNative>*>(PyCapsule_GetPointer(cap, CAP_SCREEN_IN));
    return (sp && *sp) ? sp->get() : nullptr;
}

static void screen_in_dtor(PyObject* cap) {
    auto* sp = static_cast<std::shared_ptr<ScreenInNative>*>(PyCapsule_GetPointer(cap, CAP_SCREEN_IN));
    if (!sp) { PyErr_Clear(); return; }
    if (*sp) (*sp)->stop_and_cleanup();
    delete sp;
}

static PyObject* py_screen_in_new(PyObject*, PyObject* args) {
    const char *peer_ip, *stream_id;
    int port;
    PyObject *cipher_cap, *on_video = Py_None, *on_audio = Py_None, *on_closed = Py_None;
    if (!PyArg_ParseTuple(args, "siOs|OOO",
                          &peer_ip, &port, &cipher_cap, &stream_id,
                          &on_video, &on_audio, &on_closed)) {
        return nullptr;
    }
    auto* c_st = static_cast<ScreenCipherState*>(PyCapsule_GetPointer(cipher_cap, CAP_SCREEN_CIPHER));
    if (!c_st) return nullptr;

    auto st = std::make_shared<ScreenInNative>();
    st->peer_ip = peer_ip;
    st->port = port;
    st->stream_id = stream_id;
    st->cipher = c_st;
    Py_INCREF(cipher_cap);
    st->cipher_cap = cipher_cap;
    if (on_video && on_video != Py_None) { Py_INCREF(on_video); st->on_video_cb = on_video; }
    if (on_audio && on_audio != Py_None) { Py_INCREF(on_audio); st->on_audio_cb = on_audio; }
    if (on_closed && on_closed != Py_None) { Py_INCREF(on_closed); st->on_closed_cb = on_closed; }

    auto* holder = new std::shared_ptr<ScreenInNative>(st);
    PyObject* cap = PyCapsule_New(holder, CAP_SCREEN_IN, screen_in_dtor);
    if (!cap) {
        st->stop_and_cleanup();
        delete holder;
        return nullptr;
    }
    st->worker = std::thread([self = st]() { self->run_loop(); });
    return cap;
}

static PyObject* py_screen_in_stop(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = get_screen_in(cap);
    if (!st) return nullptr;
    st->stop_and_cleanup();
    Py_RETURN_NONE;
}

// --- VoiceUdpNative (Zero-GIL UDP recv -> CallCipher -> JitterBuffer + direct send) ---
static inline int64_t steady_now_ms() noexcept {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}

static inline double perf_now_sec() noexcept {
    LARGE_INTEGER freq{}, ctr{};
    QueryPerformanceFrequency(&freq);
    QueryPerformanceCounter(&ctr);
    return (freq.QuadPart > 0) ? ((double)ctr.QuadPart / (double)freq.QuadPart) : 0.0;
}

struct VoiceUdpNative {
    SOCKET sock = INVALID_SOCKET;   // borrowed from Python socket (owned & closed by CallService)
    sockaddr_in peer_addr{};
    bool has_peer_addr = false;

    PyObject* cipher_cap = nullptr;
    CallCipherState* cipher = nullptr;
    PyObject* jitter_cap = nullptr;
    JitterState* jitter = nullptr;
    PyObject* on_probe_cb = nullptr;
    PyObject* on_tampered_cb = nullptr;
    PyObject* on_activity_cb = nullptr;

    std::atomic<bool> stop_flag{false};
    std::atomic<bool> stopped{false};
    std::atomic<int64_t> last_rx_ms{0};
    std::thread rx_thread;

    void rx_loop() {
        uint8_t dg[2048];
        uint8_t plain[2048];
        int64_t last_activity_ms = 0;

        while (!stop_flag.load(std::memory_order_acquire)) {
            int w = wait_socket(sock, false, 100);
            if (w == 0) continue;
            if (w < 0) {
                if (stop_flag.load(std::memory_order_acquire)) break;
                Sleep(5);
                continue;
            }
            sockaddr_in from{};
            int fromlen = sizeof(from);
            int n = ::recvfrom(sock, reinterpret_cast<char*>(dg), (int)sizeof(dg), 0,
                               reinterpret_cast<sockaddr*>(&from), &fromlen);
            if (n <= 0) {
                int err = WSAGetLastError();
                if (err == WSAEWOULDBLOCK || err == WSAEINTR || err == WSAECONNRESET) continue;
                break;
            }
            double arrival = perf_now_sec();
            size_t dlen = (size_t)n;
            if (dlen < CALL_HEADER_LEN + AEAD_TAG_LEN) continue;
            uint8_t kind = dg[0];
            if (std::memcmp(dg + 1, cipher->call_tag, CALL_TAG_LEN) != 0) continue;
            if (kind != CALL_KIND_PROBE && kind != CALL_KIND_AUDIO) continue;
            uint64_t seq = load64_be(dg + 5);
            size_t plen = dlen - CALL_HEADER_LEN - AEAD_TAG_LEN;

            uint8_t nonce[12] = {0, 0, 0, cipher->recv_dir};
            store64_be(nonce + 4, seq);
            if (!aead_decrypt(cipher->recv_key.b.data(), nonce, dg, CALL_HEADER_LEN,
                              dg + CALL_HEADER_LEN, dlen - CALL_HEADER_LEN, plain)) {
                if (!stop_flag.load(std::memory_order_acquire) && on_tampered_cb) {
                    PyGILState_STATE g = PyGILState_Ensure();
                    PyObject* cb = on_tampered_cb;
                    if (!stop_flag.load(std::memory_order_acquire) && cb) {
                        Py_INCREF(cb);
                        PyObject* r = PyObject_CallNoArgs(cb);
                        if (!r) PyErr_Clear();
                        else Py_DECREF(r);
                        Py_DECREF(cb);
                    }
                    PyGILState_Release(g);
                }
                continue;
            }
            {
                std::lock_guard<std::mutex> lk(cipher->replay_mtx);
                if (!cipher->replay.accept(seq)) continue;
            }

            int64_t now = steady_now_ms();
            last_rx_ms.store(now, std::memory_order_release);

            if (kind == CALL_KIND_AUDIO) {
                // Direct C++ push into JitterState — ZERO GIL, ZERO Python calls!
                if (plen == jitter->frame_bytes) {
                    std::lock_guard<std::mutex> lk(jitter->mtx);
                    int64_t iseq = (int64_t)seq;
                    if (iseq < jitter->floor) {
                        jitter->late++;
                    } else {
                        jitter->frames[iseq].assign(plain, plain + plen);
                        while (jitter->frames.size() > jitter->max_frames) {
                            jitter->frames.erase(jitter->frames.begin());
                            if (jitter->primed && !jitter->frames.empty()) {
                                jitter->next = jitter->floor = jitter->frames.begin()->first;
                            }
                        }
                        if (!jitter->primed && jitter->frames.size() >= jitter->target) {
                            jitter->primed = true;
                            jitter->next = jitter->floor = jitter->frames.begin()->first;
                        }
                    }
                }
            } else if (kind == CALL_KIND_PROBE && plen >= 8 && on_probe_cb) {
                uint64_t send_us = load64_be(plain);
                PyGILState_STATE g = PyGILState_Ensure();
                PyObject* cb = on_probe_cb;
                if (!stop_flag.load(std::memory_order_acquire) && cb) {
                    Py_INCREF(cb);
                    PyObject* r = PyObject_CallFunction(
                        cb, "KKd",
                        (unsigned long long)seq, (unsigned long long)send_us, arrival);
                    if (!r) PyErr_Clear();
                    else Py_DECREF(r);
                    Py_DECREF(cb);
                }
                PyGILState_Release(g);
                if (stop_flag.load(std::memory_order_acquire)) break;
            }

            // Throttle peer-activity notification to once every 2 seconds
            if (on_activity_cb && (now - last_activity_ms >= 2000)) {
                last_activity_ms = now;
                PyGILState_STATE g = PyGILState_Ensure();
                PyObject* cb = on_activity_cb;
                if (!stop_flag.load(std::memory_order_acquire) && cb) {
                    Py_INCREF(cb);
                    PyObject* r = PyObject_CallNoArgs(cb);
                    if (!r) PyErr_Clear();
                    else Py_DECREF(r);
                    Py_DECREF(cb);
                }
                PyGILState_Release(g);
            }
        }
    }

    void stop_and_cleanup() {
        if (stopped.exchange(true, std::memory_order_acq_rel)) return;
        stop_flag.store(true, std::memory_order_release);
        if (rx_thread.joinable()) {
            if (rx_thread.get_id() == std::this_thread::get_id()) {
                rx_thread.detach();
            } else {
                Py_BEGIN_ALLOW_THREADS
                rx_thread.join();
                Py_END_ALLOW_THREADS
            }
        }
        Py_CLEAR(on_probe_cb);
        Py_CLEAR(on_tampered_cb);
        Py_CLEAR(on_activity_cb);
        Py_CLEAR(cipher_cap);
        Py_CLEAR(jitter_cap);
        cipher = nullptr;
        jitter = nullptr;
    }
};

constexpr const char* CAP_VOICE_UDP = "ginkgo.net.VoiceUdp";

static VoiceUdpNative* get_voice_udp(PyObject* cap) {
    auto* sp = static_cast<std::shared_ptr<VoiceUdpNative>*>(PyCapsule_GetPointer(cap, CAP_VOICE_UDP));
    return (sp && *sp) ? sp->get() : nullptr;
}

static void voice_udp_dtor(PyObject* cap) {
    auto* sp = static_cast<std::shared_ptr<VoiceUdpNative>*>(PyCapsule_GetPointer(cap, CAP_VOICE_UDP));
    if (!sp) { PyErr_Clear(); return; }
    if (*sp) (*sp)->stop_and_cleanup();
    delete sp;
}

static PyObject* py_voice_udp_start(PyObject*, PyObject* args) {
    unsigned long long sock_fd;
    const char* peer_ip;
    int peer_port;
    PyObject *cipher_cap, *jitter_cap;
    PyObject *on_probe = Py_None, *on_tampered = Py_None, *on_activity = Py_None;
    if (!PyArg_ParseTuple(args, "KsiOO|OOO",
                          &sock_fd, &peer_ip, &peer_port, &cipher_cap, &jitter_cap,
                          &on_probe, &on_tampered, &on_activity)) {
        return nullptr;
    }
    auto* c_st = static_cast<CallCipherState*>(PyCapsule_GetPointer(cipher_cap, CAP_CALL_CIPHER));
    auto* j_st = static_cast<JitterState*>(PyCapsule_GetPointer(jitter_cap, CAP_JITTER));
    if (!c_st || !j_st) return nullptr;

    ensure_wsa_started();
    auto st = std::make_shared<VoiceUdpNative>();
    st->sock = (SOCKET)sock_fd;
    st->cipher = c_st;
    st->jitter = j_st;
    st->last_rx_ms.store(steady_now_ms(), std::memory_order_release);
    in_addr addr{};
    if (peer_ip && *peer_ip && peer_port > 0 && ::inet_pton(AF_INET, peer_ip, &addr) == 1) {
        st->peer_addr.sin_family = AF_INET;
        st->peer_addr.sin_addr = addr;
        st->peer_addr.sin_port = htons((u_short)peer_port);
        st->has_peer_addr = true;
    }

    Py_INCREF(cipher_cap); st->cipher_cap = cipher_cap;
    Py_INCREF(jitter_cap); st->jitter_cap = jitter_cap;
    if (on_probe && on_probe != Py_None) { Py_INCREF(on_probe); st->on_probe_cb = on_probe; }
    if (on_tampered && on_tampered != Py_None) { Py_INCREF(on_tampered); st->on_tampered_cb = on_tampered; }
    if (on_activity && on_activity != Py_None) { Py_INCREF(on_activity); st->on_activity_cb = on_activity; }

    auto* holder = new std::shared_ptr<VoiceUdpNative>(st);
    PyObject* cap = PyCapsule_New(holder, CAP_VOICE_UDP, voice_udp_dtor);
    if (!cap) {
        st->stop_and_cleanup();
        delete holder;
        return nullptr;
    }
    st->rx_thread = std::thread([self = st]() { self->rx_loop(); });
    return cap;
}

static PyObject* py_voice_udp_send_audio(PyObject*, PyObject* args) {
    PyObject *cap, *pcm_obj;
    int muted = 0;
    if (!PyArg_ParseTuple(args, "OO|p", &cap, &pcm_obj, &muted)) return nullptr;
    auto* st = get_voice_udp(cap);
    if (!st) return nullptr;
    if (st->stop_flag.load(std::memory_order_acquire) || !st->has_peer_addr || !st->cipher) {
        Py_RETURN_NONE;
    }
    PyBufferGuard pcm;
    if (!pcm.acquire(pcm_obj)) return nullptr;
    if ((size_t)pcm.view.len != 640u) {
        Py_RETURN_NONE;
    }

    const uint8_t* src = static_cast<const uint8_t*>(pcm.view.buf);
    Py_BEGIN_ALLOW_THREADS
    static const uint8_t kSilence[640] = {};
    const uint8_t* payload = muted ? kSilence : src;
    uint8_t dg[CALL_HEADER_LEN + 640 + AEAD_TAG_LEN];
    uint64_t seq;
    {
        std::lock_guard<std::mutex> lk(st->cipher->seq_mtx);
        seq = st->cipher->seq++;
    }
    dg[0] = CALL_KIND_AUDIO;
    std::memcpy(dg + 1, st->cipher->call_tag, CALL_TAG_LEN);
    store64_be(dg + 5, seq);
    uint8_t nonce[12] = {0, 0, 0, st->cipher->send_dir};
    store64_be(nonce + 4, seq);
    aead_encrypt(st->cipher->send_key.b.data(), nonce, dg, CALL_HEADER_LEN, payload, 640u, dg + CALL_HEADER_LEN);
    ::sendto(st->sock, reinterpret_cast<const char*>(dg), (int)sizeof(dg), 0,
             reinterpret_cast<const sockaddr*>(&st->peer_addr), sizeof(st->peer_addr));
    Py_END_ALLOW_THREADS
    Py_RETURN_NONE;
}

static PyObject* py_voice_udp_last_rx_age(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = get_voice_udp(cap);
    if (!st) return nullptr;
    int64_t age_ms = std::max<int64_t>(0, steady_now_ms() - st->last_rx_ms.load(std::memory_order_acquire));
    return PyFloat_FromDouble((double)age_ms / 1000.0);
}

static PyObject* py_voice_udp_reset_rx_timer(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = get_voice_udp(cap);
    if (!st) return nullptr;
    st->last_rx_ms.store(steady_now_ms(), std::memory_order_release);
    Py_RETURN_NONE;
}

static PyObject* py_voice_udp_stop(PyObject*, PyObject* args) {
    PyObject* cap;
    if (!PyArg_ParseTuple(args, "O", &cap)) return nullptr;
    auto* st = get_voice_udp(cap);
    if (!st) return nullptr;
    st->stop_and_cleanup();
    Py_RETURN_NONE;
}

#endif // _WIN32

static PyMethodDef kMethods[] = {
    {"aead_encrypt", py_aead_encrypt, METH_VARARGS, "RFC 8439 ChaCha20-Poly1305 encrypt."},
    {"aead_decrypt", py_aead_decrypt, METH_VARARGS, "RFC 8439 ChaCha20-Poly1305 decrypt (None on bad tag)."},
    {"call_cipher_new", py_call_cipher_new, METH_VARARGS, "Create CallCipher capsule."},
    {"call_cipher_seal", py_call_cipher_seal, METH_VARARGS, "Seal a UDP voice/probe datagram."},
    {"call_cipher_open", py_call_cipher_open, METH_VARARGS, "Open & verify a UDP voice/probe datagram."},
    {"screen_cipher_new", py_screen_cipher_new, METH_VARARGS, "Create ScreenCipher capsule."},
    {"screen_cipher_seal_frame", py_screen_cipher_seal_frame, METH_VARARGS, "Seal a TCP screen-share frame."},
    {"screen_cipher_open_frame", py_screen_cipher_open_frame, METH_VARARGS, "Open & verify a TCP screen-share frame."},
    {"jitter_new", py_jitter_new, METH_VARARGS, "Create thread-safe JitterBuffer capsule."},
    {"jitter_push", py_jitter_push, METH_VARARGS, "Push a sequenced PCM frame into JitterBuffer."},
    {"jitter_pop", py_jitter_pop, METH_VARARGS, "Pop the next PCM frame (or silence) from JitterBuffer."},
    {"jitter_clear", py_jitter_clear, METH_VARARGS, "Clear JitterBuffer state."},
    {"jitter_len", py_jitter_len, METH_VARARGS, "Return number of buffered frames in JitterBuffer."},
    {"jitter_stats", py_jitter_stats, METH_VARARGS, "Return (lost, late, underruns) tuple."},
#ifdef _WIN32
    {"stream_send_file", py_stream_send_file, METH_VARARGS, "Stream-encrypt and send a file over TCP without holding GIL."},
    {"stream_recv_file", py_stream_recv_file, METH_VARARGS, "Stream-receive, authenticate, decrypt, and write a file without holding GIL."},
    {"screen_out_new", py_screen_out_new, METH_VARARGS, "Start native C++17 encrypted TCP screen-share sender."},
    {"screen_out_port", py_screen_out_port, METH_VARARGS, "Return bound TCP port of ScreenOut."},
    {"screen_out_is_connected", py_screen_out_is_connected, METH_VARARGS, "Return whether peer is connected to ScreenOut."},
    {"screen_out_request_keyframe", py_screen_out_request_keyframe, METH_VARARGS, "Request an IDR keyframe on next video frame."},
    {"screen_out_consume_keyframe", py_screen_out_consume_keyframe, METH_VARARGS, "Atomically consume pending keyframe request."},
    {"screen_out_push_video", py_screen_out_push_video, METH_VARARGS, "Enqueue latest video frame for encrypted TCP send."},
    {"screen_out_push_audio", py_screen_out_push_audio, METH_VARARGS, "Enqueue 20ms system audio PCM chunk for encrypted TCP send."},
    {"screen_out_stop", py_screen_out_stop, METH_VARARGS, "Stop native TCP screen-share sender."},
    {"screen_in_new", py_screen_in_new, METH_VARARGS, "Start native C++17 encrypted TCP screen-share receiver."},
    {"screen_in_stop", py_screen_in_stop, METH_VARARGS, "Stop native TCP screen-share receiver."},
    {"voice_udp_start", py_voice_udp_start, METH_VARARGS, "Start zero-GIL C++17 UDP voice transport loop."},
    {"voice_udp_send_audio", py_voice_udp_send_audio, METH_VARARGS, "Encrypt and send a 20ms PCM audio frame over UDP."},
    {"voice_udp_last_rx_age", py_voice_udp_last_rx_age, METH_VARARGS, "Seconds elapsed since last authenticated UDP voice packet."},
    {"voice_udp_reset_rx_timer", py_voice_udp_reset_rx_timer, METH_VARARGS, "Reset watchdog RX timestamp."},
    {"voice_udp_stop", py_voice_udp_stop, METH_VARARGS, "Stop native UDP voice transport loop."},
#endif
    {nullptr, nullptr, 0, nullptr},
};

static struct PyModuleDef kModule = {
    PyModuleDef_HEAD_INIT,
    "_net_native",
    "C++17 native ChaCha20-Poly1305 media transport & TCP file streaming for GinkgoApp.",
    -1,
    kMethods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

} // namespace

PyMODINIT_FUNC PyInit__net_native(void) {
    PyObject* m = PyModule_Create(&kModule);
    if (!m) return nullptr;
    PyModule_AddIntConstant(m, "STATUS_OK", STATUS_OK);
    PyModule_AddIntConstant(m, "STATUS_MALFORMED", STATUS_MALFORMED);
    PyModule_AddIntConstant(m, "STATUS_FOREIGN", STATUS_FOREIGN);
    PyModule_AddIntConstant(m, "STATUS_AUTH_FAILED", STATUS_AUTH_FAILED);
    PyModule_AddIntConstant(m, "STATUS_REPLAYED", STATUS_REPLAYED);
#ifdef _WIN32
    PyModule_AddIntConstant(m, "STREAM_OK", STREAM_OK);
    PyModule_AddIntConstant(m, "STREAM_IO_ERROR", STREAM_IO_ERROR);
    PyModule_AddIntConstant(m, "STREAM_AUTH_ERROR", STREAM_AUTH_ERROR);
    PyModule_AddIntConstant(m, "STREAM_SIZE_ERROR", STREAM_SIZE_ERROR);
    PyModule_AddIntConstant(m, "STREAM_FRAME_ERROR", STREAM_FRAME_ERROR);
    PyModule_AddIntConstant(m, "STREAM_SUPPORTS_OFFSET", 1);
#endif
    return m;
}
