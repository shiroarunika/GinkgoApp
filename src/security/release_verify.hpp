#pragma once
#include <windows.h>
#include <bcrypt.h>
#include <shlobj.h>
#include <string>
#include <string_view>

namespace release_verify {
// Expand 8.3 aliases without following a junction to a different installation.
inline std::wstring longPath(const wchar_t* path) {
    DWORD size = GetLongPathNameW(path, nullptr, 0);
    if (!size || size > 32768) return {};
    std::wstring expanded(size, L'\0');
    DWORD length = GetLongPathNameW(path, expanded.data(), size);
    if (!length || length >= size) return {};
    expanded.resize(length);
    return expanded;
}

inline bool samePath(const wchar_t* actual, const std::wstring& expected) {
    if (!actual || !*actual || expected.empty()) return false;
    // Expanding an alias may require listing parents even when the file is readable.
    if (!_wcsicmp(actual, expected.c_str())) return true;
    const auto a = longPath(actual);
    const auto b = longPath(expected.c_str());
    return !a.empty() && !b.empty() && !_wcsicmp(a.c_str(), b.c_str());
}

struct File {
    HANDLE handle;
    explicit File(const std::wstring& path)
        : handle(CreateFileW(path.c_str(), GENERIC_READ, FILE_SHARE_READ, nullptr, OPEN_EXISTING,
                             FILE_FLAG_SEQUENTIAL_SCAN | FILE_FLAG_OPEN_REPARSE_POINT, nullptr)) {}
    File(const File&) = delete;
    ~File() { if (handle != INVALID_HANDLE_VALUE) CloseHandle(handle); }
    bool regular() const {
        BY_HANDLE_FILE_INFORMATION info{};
        return handle != INVALID_HANDLE_VALUE && GetFileInformationByHandle(handle, &info) &&
               !(info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT));
    }
};

inline std::string sha256(const File& file) {
    if (!file.regular()) return {};
    BCRYPT_ALG_HANDLE alg = nullptr;
    BCRYPT_HASH_HANDLE hash = nullptr;
    if (BCryptOpenAlgorithmProvider(&alg, BCRYPT_SHA256_ALGORITHM, nullptr, 0)) return {};
    bool ok = BCryptCreateHash(alg, &hash, nullptr, 0, nullptr, 0, 0) == 0;
    BYTE buffer[65536], digest[32]{};
    while (ok) {
        DWORD n = 0;
        ok = ReadFile(file.handle, buffer, sizeof buffer, &n, nullptr) != FALSE;
        if (!ok || !n) break;
        ok = BCryptHashData(hash, buffer, n, 0) == 0;
    }
    ok = ok && BCryptFinishHash(hash, digest, sizeof digest, 0) == 0;
    if (hash) BCryptDestroyHash(hash);
    BCryptCloseAlgorithmProvider(alg, 0);
    if (!ok) return {};
    constexpr char digits[] = "0123456789abcdef";
    std::string hex;
    for (auto b : digest) { hex += digits[b >> 4]; hex += digits[b & 15]; }
    return hex;
}

#ifdef GINKGO_ROOT_HEX
inline std::string unhex(std::string_view hex) {
    constexpr std::string_view digits = "0123456789abcdef";
    std::string bytes;
    if (hex.size() % 2) return {};
    for (size_t i = 0; i < hex.size(); i += 2) {
        auto hi = digits.find(hex[i]), lo = digits.find(hex[i + 1]);
        if (hi > 15 || lo > 15) return {};
        bytes += static_cast<char>(hi * 16 + lo);
    }
    return bytes;
}

inline std::string readExact(const std::wstring& path, DWORD length) {
    File file(path);
    std::string bytes(length + 1, '\0');
    DWORD n = 0;
    if (!file.regular() || !ReadFile(file.handle, bytes.data(), length + 1, &n, nullptr) ||
        n != length) return {};
    bytes.resize(n);
    return bytes;
}

inline void* symbol(HMODULE dll, const char* name) {
    return reinterpret_cast<void*>(GetProcAddress(dll, name));
}

// One-shot Ed25519 via the hash-pinned OpenSSL DLL shipped with Python.
inline bool signature(HMODULE dll, std::string_view key, std::string_view data, std::string_view sig) {
    if (key.size() != 32 || sig.size() != 64) return false;
    auto nid = reinterpret_cast<int (*)(const char*)>(symbol(dll, "OBJ_txt2nid"));
    auto makeKey = reinterpret_cast<void* (*)(int, void*, const void*, size_t)>(
        symbol(dll, "EVP_PKEY_new_raw_public_key"));
    auto freeKey = reinterpret_cast<void (*)(void*)>(symbol(dll, "EVP_PKEY_free"));
    auto makeCtx = reinterpret_cast<void* (*)()>(symbol(dll, "EVP_MD_CTX_new"));
    auto freeCtx = reinterpret_cast<void (*)(void*)>(symbol(dll, "EVP_MD_CTX_free"));
    auto init = reinterpret_cast<int (*)(void*, void*, void*, void*, void*)>(
        symbol(dll, "EVP_DigestVerifyInit"));
    auto verify = reinterpret_cast<int (*)(void*, const void*, size_t, const void*, size_t)>(
        symbol(dll, "EVP_DigestVerify"));
    if (!nid || !makeKey || !freeKey || !makeCtx || !freeCtx || !init || !verify) return false;
    void* pub = makeKey(nid("ED25519"), nullptr, key.data(), key.size());
    if (!pub) return false;
    void* ctx = makeCtx();
    bool ok = ctx && init(ctx, nullptr, nullptr, nullptr, pub) == 1 &&
              verify(ctx, sig.data(), sig.size(), data.data(), data.size()) == 1;
    if (ctx) freeCtx(ctx);
    freeKey(pub);
    return ok;
}

inline std::wstring fullPath(const std::wstring& dir, std::string_view name) {
    std::wstring path = dir;
    for (auto c : name) path += c == '/' ? L'\\' : wchar_t(c);
    return path;
}

inline HMODULE loadCrypto(const std::wstring& dir) {
    if (dir.empty()) return nullptr;
    const auto path = fullPath(dir, GINKGO_CRYPTO_DLL);
    File provider(path);
    const auto hash = sha256(provider);
    if (hash.empty() || hash != GINKGO_CRYPTO_HASH) return nullptr;
    HMODULE dll = LoadLibraryExW(path.c_str(), nullptr,
                                 LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32);
    if (!dll) return nullptr;
    wchar_t actual[32768]{};
    DWORD len = GetModuleFileNameW(dll, actual, 32768);
    if (len && len < 32768 && samePath(actual, path)) return dll;
    FreeLibrary(dll);
    return nullptr;
}

inline bool verifyAt(const std::wstring& dir) {
    const auto root = unhex(GINKGO_ROOT_HEX), auth = unhex(GINKGO_AUTH_HEX);
    if (root.size() != 32 || auth.size() != 100 || auth.substr(0, 4) == std::string(4, '\0')) return false;
    const auto release = auth.substr(4, 32);
    if (root == release || root == std::string(32, '\0') || release == std::string(32, '\0')) return false;

    std::string data = "GinkgoApp release v1\n" GINKGO_RELEASE_VERSION "\n";
    for (const char* name : {"GinkgoApp.exe", "GinkgoVaultService.exe", "data/_history_native.pyd",
                             "data/_search_native.pyd", "networking/_net_native.pyd",
                             "ui/chat/_call_audio_native.pyd", "ui/chat/_screen_share_native.pyd",
                             "sqlite3.dll"}) {
        const auto path = fullPath(dir, name);
        for (size_t i = dir.size(); i < path.size(); ++i) {
            if (path[i] == L'\\' && (GetFileAttributesW(path.substr(0, i).c_str()) &
                                     FILE_ATTRIBUTE_REPARSE_POINT)) return false;
        }
        auto hash = sha256(File(path));
        if (hash.empty()) return false;
        data += hash + "  " + name + "\n";
    }
    data += GINKGO_CRYPTO_HASH "  " GINKGO_CRYPTO_DLL "\n";
    if (readExact(dir + L"release.manifest", DWORD(data.size())) != data) return false;
    auto sig = readExact(dir + L"release.sig", 64);
    if (sig.empty()) return false;
    HMODULE dll = loadCrypto(dir);
    if (!dll) return false;
    bool ok = signature(dll, root, "GinkgoApp release key v1\n" + auth.substr(0, 36), auth.substr(36)) &&
              signature(dll, release, data, sig);
    FreeLibrary(dll);
    return ok;
}

inline std::wstring installDir() {
    wchar_t pf[MAX_PATH]{};
    if (FAILED(SHGetFolderPathW(nullptr, CSIDL_PROGRAM_FILES, nullptr, SHGFP_TYPE_CURRENT, pf))) return {};
    auto dir = std::wstring(pf) + L"\\Ginkgo App";
    if (GetFileAttributesW(dir.c_str()) & FILE_ATTRIBUTE_REPARSE_POINT) return {};
    return dir + L"\\";
}

inline bool installed(const wchar_t* expected, HANDLE process = GetCurrentProcess()) {
    auto dir = installDir();
    wchar_t image[32768]{};
    DWORD length = 32768;
    return !dir.empty() && QueryFullProcessImageNameW(process, 0, image, &length) &&
           samePath(image, dir + expected) && verifyAt(dir);
}
#else
inline bool installed(const wchar_t*, HANDLE = GetCurrentProcess()) { return false; }
#endif
} // namespace release_verify
