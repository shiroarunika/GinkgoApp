#pragma once
#include <windows.h>
#include <cstdint>
#include <string>
#include <cstring>
#include <string_view>

namespace vaultipc {
constexpr wchar_t pipeName[] = LR"(\\.\pipe\GinkgoApp.Vault.v1)";
constexpr wchar_t serviceName[] = L"GinkgoVault";
constexpr uint32_t maxSize = 64u << 20;
enum Operation : uint32_t {
    Open = 1,
    Encrypt = 2,
    Decrypt = 3,
    Encrypted = 4,
    Invalid = 5,
    Batch = 6,
    Index = 7,
    ProbeTpm = 8,
    MigrateMode = 9,
    EncryptDom = 10,
    DecryptDom = 11,
    BatchDom = 12,
    IndexDom = 13,
};
enum VaultDomain : uint8_t {
    DomainUnified = 0,
    DomainIdentity = 1,
    DomainHistory = 2,
    DomainIndex = 3,
    DomainMedia = 4,
    DomainState = 5,
    DomainCount = 6,
};
inline bool pop(std::string_view& frame, std::string_view& item) {
    if (frame.size() < sizeof(uint32_t)) return false;
    uint32_t size = 0;
    std::memcpy(&size, frame.data(), sizeof size);
    frame.remove_prefix(sizeof size);
    if (size > frame.size()) return false;
    item = frame.substr(0, size);
    frame.remove_prefix(size);
    return true;
}
inline void append(std::string& frame, const void* data, uint32_t length) {
    frame.append(reinterpret_cast<const char*>(&length), sizeof length);
    frame.append(static_cast<const char*>(data), length);
}
struct Header { uint32_t op, size; };

inline bool transfer(HANDLE pipe, void* buf, size_t size, bool write) {
    auto p = static_cast<char*>(buf);
    while (size) {
        DWORD n = 0;
        if (!(write ? WriteFile(pipe, p, DWORD(size), &n, nullptr)
                    : ReadFile(pipe, p, DWORD(size), &n, nullptr)) || !n) return false;
        p += n;
        size -= n;
    }
    return true;
}

inline bool sendFrame(HANDLE pipe, uint32_t op, const void* data, size_t size) {
    if (size > maxSize) return false;
    Header h{op, uint32_t(size)};
    return transfer(pipe, &h, sizeof h, true) &&
           transfer(pipe, const_cast<void*>(data), size, true);
}

inline bool receive(HANDLE pipe, uint32_t& op, std::string& data, uint32_t limit = maxSize) {
    Header h{};
    if (!transfer(pipe, &h, sizeof h, false) || h.size > limit) return false;
    op = h.op;
    data.resize(h.size);
    return transfer(pipe, data.data(), data.size(), false);
}
}
