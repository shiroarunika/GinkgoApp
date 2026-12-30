#pragma once
// Memory Hygiene & Time Helpers
// =========================================================================

inline void secure_zero(void* ptr, size_t len) noexcept {
    if (ptr && len) SecureZeroMemory(ptr, len);
}

struct Key32 {
    bool remote = false;
    std::array<uint8_t, 32> b{};
    Key32() = default;
    explicit Key32(const uint8_t* src) { std::memcpy(b.data(), src, 32); }
    Key32(const Key32&) = delete;
    Key32& operator=(const Key32&) = delete;
    ~Key32() { secure_zero(b.data(), b.size()); }
    const uint8_t* sign_key() const noexcept { return b.data(); }       // 16B HMAC-SHA256 key
    const uint8_t* enc_key() const noexcept { return b.data() + 16; }   // 16B AES-128-CBC key
};

inline bool ct_equal32(const uint8_t a[32], const uint8_t b[32]) noexcept {
    uint8_t diff = 0;
    for (int i = 0; i < 32; ++i) diff |= (uint8_t)(a[i] ^ b[i]);
    return diff == 0;
}

inline int64_t steady_now_ms() noexcept {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}

static std::wstring get_python_dlls_dir() {
    wchar_t buf[MAX_PATH * 2]{};
    DWORD n = GetModuleFileNameW(nullptr, buf, (DWORD)(sizeof(buf) / sizeof(buf[0]) - 1));
    if (n == 0) return {};
    std::wstring exe(buf, n);
    size_t pos = exe.find_last_of(L"\\/");
    if (pos == std::wstring::npos) return {};
    return exe.substr(0, pos) + L"\\DLLs\\";
}

static HMODULE load_python_or_system_dll(const wchar_t* const* names, size_t count) {
    // 1. Already loaded in process?
    for (size_t i = 0; i < count; ++i) {
        if (HMODULE h = GetModuleHandleW(names[i])) return h;
    }
    // 2. Python DLLs directory next to python.exe / Nuitka exe directory
    std::wstring dlls = get_python_dlls_dir();
    wchar_t exe_dir_buf[MAX_PATH * 2]{};
    DWORD n = GetModuleFileNameW(nullptr, exe_dir_buf, (DWORD)(sizeof(exe_dir_buf) / sizeof(exe_dir_buf[0]) - 1));
    std::wstring exe_dir;
    if (n > 0) {
        std::wstring tmp(exe_dir_buf, n);
        size_t pos = tmp.find_last_of(L"\\/");
        if (pos != std::wstring::npos) exe_dir = tmp.substr(0, pos + 1);
    }
    for (size_t i = 0; i < count; ++i) {
        if (!exe_dir.empty()) {
            if (HMODULE h = LoadLibraryW((exe_dir + names[i]).c_str())) return h;
        }
        if (!dlls.empty()) {
            if (HMODULE h = LoadLibraryW((dlls + names[i]).c_str())) return h;
        }
        if (HMODULE h = LoadLibraryW(names[i])) return h;
    }
    return nullptr;
}

// =========================================================================
// 1. Dynamic OpenSSL EVP Loader (Fernet AES-128-CBC + HMAC-SHA256)
// =========================================================================

struct EVP_CIPHER;
struct EVP_CIPHER_CTX;
struct EVP_MD;

struct OpenSslApi {
    HMODULE dll = nullptr;
    const EVP_CIPHER* (*EVP_aes_128_cbc)() = nullptr;
    const EVP_MD* (*EVP_sha256)() = nullptr;
    EVP_CIPHER_CTX* (*EVP_CIPHER_CTX_new)() = nullptr;
    void (*EVP_CIPHER_CTX_free)(EVP_CIPHER_CTX*) = nullptr;
    int (*EVP_EncryptInit_ex)(EVP_CIPHER_CTX*, const EVP_CIPHER*, void*, const uint8_t*, const uint8_t*) = nullptr;
    int (*EVP_EncryptUpdate)(EVP_CIPHER_CTX*, uint8_t*, int*, const uint8_t*, int) = nullptr;
    int (*EVP_EncryptFinal_ex)(EVP_CIPHER_CTX*, uint8_t*, int*) = nullptr;
    int (*EVP_DecryptInit_ex)(EVP_CIPHER_CTX*, const EVP_CIPHER*, void*, const uint8_t*, const uint8_t*) = nullptr;
    int (*EVP_DecryptUpdate)(EVP_CIPHER_CTX*, uint8_t*, int*, const uint8_t*, int) = nullptr;
    int (*EVP_DecryptFinal_ex)(EVP_CIPHER_CTX*, uint8_t*, int*) = nullptr;
    uint8_t* (*HMAC)(const EVP_MD*, const void*, int, const uint8_t*, size_t, uint8_t*, unsigned int*) = nullptr;
    int (*RAND_bytes)(uint8_t*, int) = nullptr;

    std::once_flag once;
    bool ok = false;

    bool ensure_loaded() {
        std::call_once(once, [this]() {
#ifdef GINKGO_ROOT_HEX
            wchar_t exe[32768]{};
            DWORD n = GetModuleFileNameW(nullptr, exe, 32768);
            if (!n || n >= 32768) return;
            std::wstring dir(exe, n);
            auto base = dir.find_last_of(L'\\') + 1;
            bool smoke = !_wcsicmp(dir.c_str() + base, L"python.exe");
            dir.resize(base);
            dll = release_verify::loadCrypto(smoke ? dir + L"DLLs\\" : dir);
#else
            static const wchar_t* kNames[] = {
                L"libcrypto-3-x64.dll", L"libcrypto-3.dll",
                L"libcrypto-1_1-x64.dll", L"libcrypto-1_1.dll",
            };
            dll = load_python_or_system_dll(kNames, sizeof(kNames) / sizeof(kNames[0]));
#endif
            if (!dll) return;
            auto sym = [this](const char* name) -> void* {
                return reinterpret_cast<void*>(GetProcAddress(dll, name));
            };
            EVP_aes_128_cbc = reinterpret_cast<decltype(EVP_aes_128_cbc)>(sym("EVP_aes_128_cbc"));
            EVP_sha256 = reinterpret_cast<decltype(EVP_sha256)>(sym("EVP_sha256"));
            EVP_CIPHER_CTX_new = reinterpret_cast<decltype(EVP_CIPHER_CTX_new)>(sym("EVP_CIPHER_CTX_new"));
            EVP_CIPHER_CTX_free = reinterpret_cast<decltype(EVP_CIPHER_CTX_free)>(sym("EVP_CIPHER_CTX_free"));
            EVP_EncryptInit_ex = reinterpret_cast<decltype(EVP_EncryptInit_ex)>(sym("EVP_EncryptInit_ex"));
            EVP_EncryptUpdate = reinterpret_cast<decltype(EVP_EncryptUpdate)>(sym("EVP_EncryptUpdate"));
            EVP_EncryptFinal_ex = reinterpret_cast<decltype(EVP_EncryptFinal_ex)>(sym("EVP_EncryptFinal_ex"));
            EVP_DecryptInit_ex = reinterpret_cast<decltype(EVP_DecryptInit_ex)>(sym("EVP_DecryptInit_ex"));
            EVP_DecryptUpdate = reinterpret_cast<decltype(EVP_DecryptUpdate)>(sym("EVP_DecryptUpdate"));
            EVP_DecryptFinal_ex = reinterpret_cast<decltype(EVP_DecryptFinal_ex)>(sym("EVP_DecryptFinal_ex"));
            HMAC = reinterpret_cast<decltype(HMAC)>(sym("HMAC"));
            RAND_bytes = reinterpret_cast<decltype(RAND_bytes)>(sym("RAND_bytes"));
            ok = EVP_aes_128_cbc && EVP_sha256 && EVP_CIPHER_CTX_new && EVP_CIPHER_CTX_free &&
                 EVP_EncryptInit_ex && EVP_EncryptUpdate && EVP_EncryptFinal_ex &&
                 EVP_DecryptInit_ex && EVP_DecryptUpdate && EVP_DecryptFinal_ex &&
                 HMAC && RAND_bytes;
        });
        return ok;
    }
};

static OpenSslApi g_ssl;

struct EvpCtxGuard {
    EVP_CIPHER_CTX* ctx = nullptr;
    EvpCtxGuard() : ctx(g_ssl.EVP_CIPHER_CTX_new ? g_ssl.EVP_CIPHER_CTX_new() : nullptr) {}
    EvpCtxGuard(const EvpCtxGuard&) = delete;
    EvpCtxGuard& operator=(const EvpCtxGuard&) = delete;
    ~EvpCtxGuard() { if (ctx && g_ssl.EVP_CIPHER_CTX_free) g_ssl.EVP_CIPHER_CTX_free(ctx); }
};

// URL-safe Base64 (RFC 4648 §5, with '=' padding — exact Fernet format)
static std::string b64url_encode(const uint8_t* data, size_t len) {
    static constexpr char kTab[65] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
    std::string out;
    out.resize(((len + 2) / 3) * 4);
    size_t i = 0, o = 0;
    while (i + 3 <= len) {
        uint32_t v = ((uint32_t)data[i] << 16) | ((uint32_t)data[i + 1] << 8) | data[i + 2];
        out[o++] = kTab[(v >> 18) & 63];
        out[o++] = kTab[(v >> 12) & 63];
        out[o++] = kTab[(v >> 6) & 63];
        out[o++] = kTab[v & 63];
        i += 3;
    }
    if (i < len) {
        uint32_t v = (uint32_t)data[i] << 16;
        if (i + 1 < len) v |= (uint32_t)data[i + 1] << 8;
        out[o++] = kTab[(v >> 18) & 63];
        out[o++] = kTab[(v >> 12) & 63];
        out[o++] = (i + 1 < len) ? kTab[(v >> 6) & 63] : '=';
        out[o++] = '=';
    }
    return out;
}

static bool b64url_decode(const uint8_t* data, size_t len, std::vector<uint8_t>& out) {
    // Trim leading/trailing whitespace
    while (len > 0 && (data[0] == ' ' || data[0] == '\n' || data[0] == '\r' || data[0] == '\t')) { data++; len--; }
    while (len > 0 && (data[len - 1] == ' ' || data[len - 1] == '\n' || data[len - 1] == '\r' || data[len - 1] == '\t')) { len--; }
    if (len == 0 || (len % 4) != 0) return false;
    static const auto dec_val = [](uint8_t c) noexcept -> int {
        if (c >= 'A' && c <= 'Z') return c - 'A';
        if (c >= 'a' && c <= 'z') return c - 'a' + 26;
        if (c >= '0' && c <= '9') return c - '0' + 52;
        if (c == '-' || c == '+') return 62;
        if (c == '_' || c == '/') return 63;
        return -1;
    };
    size_t pad = 0;
    if (data[len - 1] == '=') pad++;
    if (data[len - 2] == '=') pad++;
    out.resize((len / 4) * 3 - pad);
    size_t o = 0;
    for (size_t i = 0; i < len; i += 4) {
        int a = dec_val(data[i]);
        int b = dec_val(data[i + 1]);
        if (a < 0 || b < 0) return false;
        bool p2 = (data[i + 2] == '=');
        bool p3 = (data[i + 3] == '=');
        int c = p2 ? 0 : dec_val(data[i + 2]);
        int d = p3 ? 0 : dec_val(data[i + 3]);
        if (c < 0 || d < 0) return false;
        uint32_t v = ((uint32_t)a << 18) | ((uint32_t)b << 12) | ((uint32_t)c << 6) | (uint32_t)d;
        out[o++] = (uint8_t)((v >> 16) & 0xFF);
        if (!p2 && o < out.size()) out[o++] = (uint8_t)((v >> 8) & 0xFF);
        if (!p3 && o < out.size()) out[o++] = (uint8_t)(v & 0xFF);
    }
    return true;
}

static bool fernet_encrypt_evp(const Key32& key, const uint8_t* pt, size_t pt_len, std::string& token_out) {
#ifndef GINKGO_SERVICE
    if (key.remote) return vaultipc::session.request(vaultipc::Encrypt, pt, pt_len, token_out);
#endif
    if (!g_ssl.ensure_loaded()) return false;
    uint8_t iv[16];
    if (g_ssl.RAND_bytes(iv, 16) != 1) return false;

    uint64_t ts = static_cast<uint64_t>(std::time(nullptr));
    // Raw binary token: 1B version(0x80) + 8B ts + 16B iv + ct (aligned to 16B, +1..16) + 32B HMAC
    std::vector<uint8_t> raw;
    raw.resize(1 + 8 + 16 + pt_len + 16 + 32);
    raw[0] = 0x80u;
    for (int i = 0; i < 8; ++i) raw[1 + i] = (uint8_t)((ts >> ((7 - i) * 8)) & 0xFFu);
    std::memcpy(raw.data() + 9, iv, 16);

    EvpCtxGuard guard;
    if (!guard.ctx) return false;
    if (g_ssl.EVP_EncryptInit_ex(guard.ctx, g_ssl.EVP_aes_128_cbc(), nullptr, key.enc_key(), iv) != 1) return false;
    int len1 = 0, len2 = 0;
    if (pt_len > 0) {
        if (g_ssl.EVP_EncryptUpdate(guard.ctx, raw.data() + 25, &len1, pt, (int)pt_len) != 1) return false;
    }
    if (g_ssl.EVP_EncryptFinal_ex(guard.ctx, raw.data() + 25 + len1, &len2) != 1) return false;
    size_t ct_len = (size_t)(len1 + len2);
    size_t body_len = 25 + ct_len;

    unsigned int mac_len = 0;
    if (!g_ssl.HMAC(g_ssl.EVP_sha256(), key.sign_key(), 16, raw.data(), body_len, raw.data() + body_len, &mac_len) || mac_len != 32) {
        return false;
    }
    token_out = b64url_encode(raw.data(), body_len + 32);
    return true;
}

static bool fernet_decrypt_evp(const Key32& key, const uint8_t* token, size_t token_len, std::string& pt_out) {
#ifndef GINKGO_SERVICE
    if (key.remote) return vaultipc::session.request(vaultipc::Decrypt, token, token_len, pt_out);
#endif
    if (!g_ssl.ensure_loaded()) return false;
    std::vector<uint8_t> raw;
    if (!b64url_decode(token, token_len, raw)) return false;
    // Minimum Fernet binary size: 1B ver + 8B ts + 16B iv + 16B min ct + 32B hmac = 73 bytes
    if (raw.size() < 73 || raw[0] != 0x80u) return false;
    size_t body_len = raw.size() - 32;
    size_t ct_len = body_len - 25;
    if (ct_len == 0 || (ct_len % 16) != 0) return false;

    uint8_t expected_mac[32];
    unsigned int mac_len = 0;
    if (!g_ssl.HMAC(g_ssl.EVP_sha256(), key.sign_key(), 16, raw.data(), body_len, expected_mac, &mac_len) || mac_len != 32) {
        return false;
    }
    bool mac_ok = ct_equal32(expected_mac, raw.data() + body_len);
    secure_zero(expected_mac, sizeof(expected_mac));
    if (!mac_ok) return false;

    EvpCtxGuard guard;
    if (!guard.ctx) return false;
    if (g_ssl.EVP_DecryptInit_ex(guard.ctx, g_ssl.EVP_aes_128_cbc(), nullptr, key.enc_key(), raw.data() + 9) != 1) {
        return false;
    }
    pt_out.resize(ct_len + 16);
    int len1 = 0, len2 = 0;
    if (g_ssl.EVP_DecryptUpdate(guard.ctx, reinterpret_cast<uint8_t*>(pt_out.data()), &len1, raw.data() + 25, (int)ct_len) != 1) {
        pt_out.clear();
        return false;
    }
    if (g_ssl.EVP_DecryptFinal_ex(guard.ctx, reinterpret_cast<uint8_t*>(pt_out.data()) + len1, &len2) != 1) {
        pt_out.clear();
        return false;
    }
    pt_out.resize((size_t)(len1 + len2));
    return true;
}

// =========================================================================
