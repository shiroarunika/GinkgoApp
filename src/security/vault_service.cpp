// Installed next to the signed client in a protected Program Files directory.
#define GINKGO_SERVICE
#define NOMINMAX
#define WIN32_LEAN_AND_MEAN
#include "vault_pipe.hpp"
#include <wincrypt.h>
#include <bcrypt.h>
#include <ncrypt.h>
#include <sddl.h>
#include <aclapi.h>
#include "release_verify.hpp"
#include <winsvc.h>
#include <algorithm>
#include <array>
#include <chrono>
#include <cstring>
#include <ctime>
#include <mutex>
#include <vector>
#include <thread>
#include <atomic>
#include <stdexcept>
#include <memory>
#include <cstdio>
#include <unordered_map>
#include <tbs.h>

namespace {
#include "fernet.hpp"
using namespace vaultipc;
#ifndef GINKGO_CLIENT_HASH
#define GINKGO_CLIENT_HASH ""
#endif

void require(bool ok) {
    if (!ok) throw std::runtime_error("Vault operation refused");
}
struct Handle {
    HANDLE value;
    explicit Handle(HANDLE h) : value(h) {}
    Handle(const Handle&) = delete;
    ~Handle() { if (value && value != INVALID_HANDLE_VALUE) CloseHandle(value); }
};
struct Wipe {
    std::string& value;
    ~Wipe() { secure_zero(value.data(), value.size()); }
};

// The pipe client checks the service image before sending the vault envelope.
// Keep the service's existing DACL and grant only limited process queries.
DWORD allowServiceImageQuery() {
    BYTE interactive[SECURITY_MAX_SID_SIZE]{};
    DWORD size = sizeof interactive;
    if (!CreateWellKnownSid(WinInteractiveSid, nullptr, interactive, &size)) return GetLastError();
    PACL original = nullptr, updated = nullptr;
    PSECURITY_DESCRIPTOR security = nullptr;
    HANDLE process = GetCurrentProcess();
    DWORD error = GetSecurityInfo(process, SE_KERNEL_OBJECT, DACL_SECURITY_INFORMATION,
                                  nullptr, nullptr, &original, nullptr, &security);
    if (error != ERROR_SUCCESS) return error;
    EXPLICIT_ACCESSW rule{};
    rule.grfAccessPermissions = PROCESS_QUERY_LIMITED_INFORMATION;
    rule.grfAccessMode = GRANT_ACCESS;
    rule.grfInheritance = NO_INHERITANCE;
    BuildTrusteeWithSidW(&rule.Trustee, interactive);
    error = original ? SetEntriesInAclW(1, &rule, original, &updated) : ERROR_INVALID_ACL;
    if (error == ERROR_SUCCESS) {
        error = SetSecurityInfo(process, SE_KERNEL_OBJECT, DACL_SECURITY_INFORMATION,
                                nullptr, nullptr, updated, nullptr);
    }
    if (updated) LocalFree(updated);
    LocalFree(security);
    return error;
}

bool trustedClient(HANDLE pipe, Handle& client, ULONG* pidOut = nullptr) {
    ULONG pid = 0;
    if (!GetNamedPipeClientProcessId(pipe, &pid)) return false;
    if (pidOut) *pidOut = pid;
    client.value = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, pid);
    if (!client.value) return false;
    wchar_t image[32768], service[32768];
    DWORD count = 32768;
    if (!QueryFullProcessImageNameW(client.value, 0, image, &count) ||
        !GetModuleFileNameW(nullptr, service, 32768)) return false;
    std::wstring path(service);
    path.resize(path.find_last_of(L'\\') + 1);
    path += L"GinkgoApp.exe";
    if (!release_verify::samePath(image, path)) return false;
    const auto digest = release_verify::sha256(release_verify::File(image));
    return digest.size() == 64 && digest == GINKGO_CLIENT_HASH;
}

bool isClientDebugged(ULONG pid) {
    if (!pid) return true;
    Handle proc(OpenProcess(PROCESS_QUERY_INFORMATION, FALSE, pid));
    if (!proc.value) return true;
    BOOL debugged = FALSE;
    if (!CheckRemoteDebuggerPresent(proc.value, &debugged)) return true;
    return debugged == TRUE;
}

bool clientHardeningActive(ULONG pid) {
    if (!pid) return false;
    using GetPolicyFn = BOOL(WINAPI*)(HANDLE, int, PVOID, SIZE_T);
    HMODULE k32 = GetModuleHandleW(L"kernel32.dll");
    auto getPolicy = k32 ? reinterpret_cast<GetPolicyFn>(GetProcAddress(k32, "GetProcessMitigationPolicy")) : nullptr;
    if (!getPolicy) return false;
    Handle proc(OpenProcess(PROCESS_QUERY_INFORMATION, FALSE, pid));
    if (!proc.value) return false;
    DWORD extFlags = 0, imgFlags = 0;
    constexpr int kExtPolicy = 6;   // ProcessExtensionPointDisablePolicy
    constexpr int kImgPolicy = 10;  // ProcessImageLoadPolicy
    if (!getPolicy(proc.value, kExtPolicy, &extFlags, sizeof extFlags)) return false;
    if (!getPolicy(proc.value, kImgPolicy, &imgFlags, sizeof imgFlags)) return false;
    return (extFlags & 0x1u) != 0 && (imgFlags & 0x7u) == 0x7u;
}

std::string currentImpersonatedSid() {
    HANDLE rawToken = nullptr;
    if (!OpenThreadToken(GetCurrentThread(), TOKEN_QUERY, TRUE, &rawToken)) return {};
    Handle token(rawToken);
    DWORD needed = 0;
    GetTokenInformation(token.value, TokenUser, nullptr, 0, &needed);
    if (!needed) return {};
    std::vector<BYTE> buf(needed);
    if (!GetTokenInformation(token.value, TokenUser, buf.data(), needed, &needed)) return {};
    auto* user = reinterpret_cast<TOKEN_USER*>(buf.data());
    LPSTR sidStr = nullptr;
    if (!ConvertSidToStringSidA(user->User.Sid, &sidStr) || !sidStr) return {};
    std::string out(sidStr);
    LocalFree(sidStr);
    return out;
}

// Smooth thread-safe token bucket shared per user SID across all pipe connections.
class DecryptLimiter {
    std::mutex mtx_;
    double tokens_;
    double capacity_;
    double refill_per_ms_;
    ULONGLONG last_ms_;
public:
    explicit DecryptLimiter(double capacity = 2048.0, double per_second = 512.0)
        : tokens_(capacity), capacity_(capacity), refill_per_ms_(per_second / 1000.0), last_ms_(GetTickCount64()) {}

    bool consume(double cost, HANDLE client, HANDLE stop) {
        if (cost <= 0.0) return true;
        if (cost > capacity_) cost = capacity_;
        for (;;) {
            DWORD wait_ms = 0;
            {
                std::lock_guard<std::mutex> lk(mtx_);
                ULONGLONG now = GetTickCount64();
                if (now > last_ms_) {
                    tokens_ = std::min(capacity_, tokens_ + double(now - last_ms_) * refill_per_ms_);
                    last_ms_ = now;
                }
                if (tokens_ >= cost) {
                    tokens_ -= cost;
                    return true;
                }
                double deficit = cost - tokens_;
                wait_ms = static_cast<DWORD>(std::min(250.0, std::max(5.0, deficit / refill_per_ms_)));
            }
            if (client && WaitForSingleObject(client, 0) != WAIT_TIMEOUT) return false;
            if (stop && WaitForSingleObject(stop, wait_ms) != WAIT_TIMEOUT) return false;
            if (!stop) Sleep(wait_ms);
        }
    }
};

std::shared_ptr<DecryptLimiter> limiterForSid(const std::string& sid) {
    static std::mutex mapMtx;
    static std::unordered_map<std::string, std::shared_ptr<DecryptLimiter>> limiters;
    std::lock_guard<std::mutex> lk(mapMtx);
    auto& entry = limiters[sid];
    if (!entry) entry = std::make_shared<DecryptLimiter>();
    return entry;
}

std::string protect(HANDLE pipe, bool wrap, const std::string& value) {
    const char* label = pipe ? "GinkgoApp.vault.v1" : "GinkgoApp.service.v1";
    DATA_BLOB entropy{DWORD(strlen(label)), (BYTE*)label};
    DATA_BLOB input{DWORD(value.size()), (BYTE*)value.data()}, result{};
    if (pipe) require(ImpersonateNamedPipeClient(pipe));
    BOOL ok = wrap ? CryptProtectData(&input, L"GinkgoApp", &entropy, nullptr, nullptr,
                                      CRYPTPROTECT_UI_FORBIDDEN, &result)
                   : CryptUnprotectData(&input, nullptr, &entropy, nullptr, nullptr,
                                        CRYPTPROTECT_UI_FORBIDDEN, &result);
    if (pipe && !RevertToSelf()) std::terminate();
    require(ok);
    std::string bytes((char*)result.pbData, result.cbData);
    secure_zero(result.pbData, result.cbData);
    LocalFree(result.pbData);
    return bytes;
}

struct PlatformKey {
    NCRYPT_PROV_HANDLE provider = 0;
    NCRYPT_KEY_HANDLE key = 0;
    ~PlatformKey() {
        if (key) NCryptFreeObject(key);
        if (provider) NCryptFreeObject(provider);
    }
    PlatformKey() {
        require(!NCryptOpenStorageProvider(&provider, MS_PLATFORM_CRYPTO_PROVIDER, 0));
    }
    void create(const wchar_t* name) {
        require(!NCryptCreatePersistedKey(provider, &key, NCRYPT_RSA_ALGORITHM, name, 0, 0));
        DWORD length = 2048;
        require(!NCryptSetProperty(key, NCRYPT_LENGTH_PROPERTY, (BYTE*)&length, sizeof length, 0));
        require(!NCryptFinalizeKey(key, NCRYPT_SILENT_FLAG));
    }
    std::string transform(bool wrap, const std::string& input) {
        if (!key) {
            static std::mutex provision;
            std::lock_guard<std::mutex> lock(provision);
            const wchar_t* name = L"GinkgoVault.Device.v1";
            auto status = NCryptOpenKey(provider, &key, name, 0, NCRYPT_SILENT_FLAG);
            if (wrap && status == NTE_BAD_KEYSET) create(name);
            else require(!status);
        }
        DWORD policy = 0, returned = 0;
        require(!NCryptGetProperty(key, NCRYPT_EXPORT_POLICY_PROPERTY, (BYTE*)&policy, sizeof policy, &returned, 0));
        require(returned == sizeof policy && policy == 0);
        BCRYPT_OAEP_PADDING_INFO padding{BCRYPT_SHA256_ALGORITHM, nullptr, 0};
        std::string out(256, '\0');
        DWORD size = 0;
        auto operation = wrap ? NCryptEncrypt : NCryptDecrypt;
        require(!operation(key, (BYTE*)input.data(), DWORD(input.size()), &padding,
                           (BYTE*)out.data(), DWORD(out.size()), &size,
                           NCRYPT_PAD_OAEP_FLAG | NCRYPT_SILENT_FLAG));
        out.resize(size);
        return out;
    }
};

bool hasTpm2() {
    using Query = UINT32(WINAPI*)(UINT32, PVOID);
    HMODULE tbs = LoadLibraryExW(L"tbs.dll", nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
    require(tbs != nullptr);
    auto query = reinterpret_cast<Query>(GetProcAddress(tbs, "Tbsi_GetDeviceInfo"));
    UINT32 info[4]{};
    UINT32 status = query ? query(sizeof info, info) : 1;
    FreeLibrary(tbs);
    if (status == UINT32(TBS_E_TPM_NOT_FOUND)) return false;
    require(status == 0);
    return info[1] == 2;
}

bool deepProbeTpm(std::string& detailOut) {
    detailOut.clear();
    try {
        if (!hasTpm2()) {
            detailOut = "NO_TPM2";
            return false;
        }
    } catch (...) {
        detailOut = "TBS_ERROR";
        return false;
    }
    NCRYPT_PROV_HANDLE provider = 0;
    NCRYPT_KEY_HANDLE key = 0;
    bool ok = false;
    do {
        if (NCryptOpenStorageProvider(&provider, MS_PLATFORM_CRYPTO_PROVIDER, 0) != 0) {
            detailOut = "NO_PROVIDER";
            break;
        }
        const wchar_t* name = L"GinkgoVault.Device.v1";
        if (NCryptOpenKey(provider, &key, name, 0, NCRYPT_SILENT_FLAG) != 0) {
            detailOut = "NO_PERSISTED_KEY";
            break;
        }
        DWORD policy = 1, returned = 0;
        if (NCryptGetProperty(key, NCRYPT_EXPORT_POLICY_PROPERTY, (BYTE*)&policy, sizeof policy, &returned, 0) != 0 ||
            returned != sizeof policy || policy != 0) {
            detailOut = "EXPORTABLE_KEY";
            break;
        }
        std::string challenge(32, '\0');
        if (BCryptGenRandom(nullptr, (BYTE*)challenge.data(), 32, BCRYPT_USE_SYSTEM_PREFERRED_RNG) != 0) {
            detailOut = "RNG_FAILED";
            break;
        }
        BCRYPT_OAEP_PADDING_INFO padding{BCRYPT_SHA256_ALGORITHM, nullptr, 0};
        std::string cipher(256, '\0'), plain(256, '\0');
        DWORD csize = 0, psize = 0;
        if (NCryptEncrypt(key, (BYTE*)challenge.data(), 32, &padding,
                          (BYTE*)cipher.data(), DWORD(cipher.size()), &csize,
                          NCRYPT_PAD_OAEP_FLAG | NCRYPT_SILENT_FLAG) != 0 || csize == 0) {
            secure_zero(challenge.data(), challenge.size());
            detailOut = "ENCRYPT_FAILED";
            break;
        }
        cipher.resize(csize);
        if (NCryptDecrypt(key, (BYTE*)cipher.data(), DWORD(cipher.size()), &padding,
                          (BYTE*)plain.data(), DWORD(plain.size()), &psize,
                          NCRYPT_PAD_OAEP_FLAG | NCRYPT_SILENT_FLAG) != 0 || psize != 32) {
            secure_zero(challenge.data(), challenge.size());
            secure_zero(plain.data(), plain.size());
            detailOut = "DECRYPT_FAILED";
            break;
        }
        plain.resize(psize);
        ok = ct_equal32(reinterpret_cast<const uint8_t*>(challenge.data()),
                        reinterpret_cast<const uint8_t*>(plain.data()));
        secure_zero(challenge.data(), challenge.size());
        secure_zero(plain.data(), plain.size());
        detailOut = ok ? "TPM2_OK" : "ROUNDTRIP_MISMATCH";
    } while (false);
    if (key) NCryptFreeObject(key);
    if (provider) NCryptFreeObject(provider);
    return ok;
}

std::string wrapKeyMode(HANDLE pipe, const Key32& key, bool useTpm) {
    std::string raw(reinterpret_cast<const char*>(key.b.data()), 32);
    Wipe guard{raw};
    if (useTpm) require(hasTpm2());
    auto user = useTpm ? protect(pipe, true, PlatformKey().transform(true, raw))
                       : protect(pipe, true, raw);
    char mode = useTpm ? 'T' : 'S';
    std::string env = std::string("GVA1") + mode + protect(nullptr, true, mode + user);
    // Verify round-trip unwrap before returning migrated envelope
    Key32 verifyKey;
    std::string inner = protect(nullptr, false, env.substr(5));
    require(inner.size() > 1 && inner[0] == mode);
    std::string check = protect(pipe, false, inner.substr(1));
    Wipe checkGuard{check};
    if (useTpm) check = PlatformKey().transform(false, check);
    require(check.size() == 32 && ct_equal32(reinterpret_cast<const uint8_t*>(check.data()), key.b.data()));
    return env;
}

std::string unlock(HANDLE pipe, const std::string& blob, Key32& key, bool (*detectTpm)() = hasTpm2) {
    const bool existing = blob.compare(0, 5, "GVA1T") == 0 || blob.compare(0, 5, "GVA1S") == 0;
    bool tpm = existing ? blob[4] == 'T' : detectTpm();
    std::string raw;
    Wipe guard{raw};
    if (existing) {
        std::string inner = protect(nullptr, false, blob.substr(5));
        require(inner.size() > 1 && inner[0] == blob[4]);
        raw = protect(pipe, false, inner.substr(1));
        if (tpm) raw = PlatformKey().transform(false, raw);
    } else if (blob.empty()) {
        raw.resize(32);
        require(!BCryptGenRandom(nullptr, (BYTE*)raw.data(), 32, BCRYPT_USE_SYSTEM_PREFERRED_RNG));
    } else {
        require(blob.compare(0, 7, "DPAPI1:") == 0);
        auto encoded = protect(pipe, false, blob.substr(7));
        Wipe clear{encoded};
        std::vector<uint8_t> bytes;
        require(encoded.size() == 44 && b64url_decode((BYTE*)encoded.data(), encoded.size(), bytes));
        raw.assign((char*)bytes.data(), bytes.size());
        secure_zero(bytes.data(), bytes.size());
    }
    require(raw.size() == 32);
    std::memcpy(key.b.data(), raw.data(), 32);
    if (existing) return blob;
    auto user = tpm ? protect(pipe, true, PlatformKey().transform(true, raw))
                    : protect(pipe, true, raw);
    char mode = tpm ? 'T' : 'S';
    return std::string("GVA1") + mode + protect(nullptr, true, mode + user);
}

unsigned countBatch(std::string_view input) {
    std::string_view token;
    unsigned count = 0;
    while (!input.empty()) {
        require(++count <= 128 && pop(input, token));
    }
    return count;
}

unsigned decryptBatch(const Key32& key, std::string_view input, std::string& out) {
    std::string_view token;
    unsigned count = 0;
    while (!input.empty()) {
        require(++count <= 128 && pop(input, token));
        std::string plain;
        Wipe clear{plain};
        if (!fernet_decrypt_evp(key, (const BYTE*)token.data(), token.size(), plain)) plain.clear();
        append(out, plain.data(), DWORD(plain.size()));
    }
    return count;
}

HANDLE stopEvent = nullptr;

void serve(HANDLE connection) {
    Handle pipe(connection), client(nullptr);
    try {
        // Bound unauthenticated handshake time, even if the sender stalls mid-frame.
        std::array<uint8_t, sizeof(Header)> preview{};
        auto deadline = GetTickCount64() + 5000;
        for (;;) {
            DWORD count = 0, available = 0;
            require(PeekNamedPipe(connection, preview.data(), DWORD(preview.size()), &count, &available, nullptr));
            if (count == sizeof(Header)) {
                Header h{};
                std::memcpy(&h, preview.data(), sizeof h);
                require(h.op == Open && h.size <= 16384);
                if (available >= sizeof h + h.size) break;
            }
            require(GetTickCount64() < deadline);
            Sleep(10);
        }
        uint32_t op;
        std::string blob;
        require(receive(connection, op, blob, 16384) && op == Open);
        // Inspect the process using the caller's access rights, then drop impersonation.
        ULONG clientPid = 0;
        std::string userSid;
        require(ImpersonateNamedPipeClient(connection));
        bool authorized = trustedClient(connection, client, &clientPid);
        if (authorized) userSid = currentImpersonatedSid();
        if (!RevertToSelf()) std::terminate();
        require(authorized && !userSid.empty() && !isClientDebugged(clientPid) && clientHardeningActive(clientPid));
        require(release_verify::installed(L"GinkgoVaultService.exe"));
        Key32 key;
        auto wrapped = unlock(connection, blob, key);
        std::array<Key32, DomainCount> domainKeys{};
        for (uint8_t d = 0; d < DomainCount; ++d) {
            require(derive_domain_subkey(key, d, domainKeys[d]));
        }
        require(sendFrame(connection, Open, wrapped.data(), wrapped.size()));
        auto limiter = limiterForSid(userSid);
        for (;;) {
            std::string data, out;
            Wipe wipeIn{data}, wipeOut{out};
            if (!receive(connection, op, data)) break;
            require(WaitForSingleObject(client.value, 0) == WAIT_TIMEOUT);
            if (op == Batch || op == BatchDom) {
                require(!isClientDebugged(clientPid));
                uint8_t dom = DomainUnified;
                std::string_view batchView(data);
                if (op == BatchDom) {
                    require(!batchView.empty());
                    dom = static_cast<uint8_t>(batchView[0]);
                    require(dom < DomainCount);
                    batchView.remove_prefix(1);
                }
                unsigned count = countBatch(batchView);
                require(limiter->consume(double(count), client.value, stopEvent));
                decryptBatch(domainKeys[dom], batchView, out);
                require(sendFrame(connection, Encrypted, out.data(), out.size()));
                continue;
            }
            if (op == Index || op == IndexDom) {
                require(data.size() <= 4096);
                uint8_t dom = DomainUnified;
                std::string_view view(data);
                if (op == IndexDom) {
                    require(!view.empty());
                    dom = static_cast<uint8_t>(view[0]);
                    require(dom < DomainCount);
                    view.remove_prefix(1);
                }
                auto sep = view.find('\0');
                require(sep != std::string_view::npos);
                std::string_view field(view.data(), sep);
                std::string_view val(view.data() + sep + 1, view.size() - sep - 1);
                bool ok = fernet_index_token(domainKeys[dom], field, val, out);
                require(sendFrame(connection, ok ? Encrypted : Invalid, out.data(), ok ? out.size() : 0));
                continue;
            }
            if (op == ProbeTpm) {
                std::string detail;
                bool ok = deepProbeTpm(detail);
                require(sendFrame(connection, ok ? Encrypted : Invalid, detail.data(), detail.size()));
                continue;
            }
            if (op == MigrateMode) {
                require(!isClientDebugged(clientPid));
                require(data.size() == 1 && (data[0] == 'T' || data[0] == 'S'));
                std::string migrated = wrapKeyMode(connection, key, data[0] == 'T');
                require(sendFrame(connection, Encrypted, migrated.data(), migrated.size()));
                continue;
            }
            if (op == EncryptDom || op == DecryptDom) {
                require(!data.empty());
                uint8_t dom = static_cast<uint8_t>(data[0]);
                require(dom < DomainCount);
                if (op == DecryptDom) {
                    require(!isClientDebugged(clientPid));
                    require(limiter->consume(1.0, client.value, stopEvent));
                }
                bool ok = (op == EncryptDom)
                    ? fernet_encrypt_evp(domainKeys[dom], (BYTE*)data.data() + 1, data.size() - 1, out)
                    : fernet_decrypt_evp(domainKeys[dom], (BYTE*)data.data() + 1, data.size() - 1, out);
                require(sendFrame(connection, ok ? Encrypted : Invalid, out.data(), ok ? out.size() : 0));
                continue;
            }
            require(op == Encrypt || op == Decrypt);
            if (op == Decrypt) {
                require(!isClientDebugged(clientPid));
                require(limiter->consume(1.0, client.value, stopEvent));
            }
            bool ok = op == Encrypt
                ? fernet_encrypt_evp(key, (BYTE*)data.data(), data.size(), out)
                : fernet_decrypt_evp(key, (BYTE*)data.data(), data.size(), out);
            require(sendFrame(connection, ok ? Encrypted : Invalid, out.data(), ok ? out.size() : 0));
        }
    } catch (...) {
        // Deny malformed or unauthorized requests without logging sensitive input.
    }
    DisconnectNamedPipe(connection);
}

SERVICE_STATUS_HANDLE registration;
SERVICE_STATUS status{};
void report(DWORD state, DWORD error = 0) {
    status.dwServiceType = SERVICE_WIN32_OWN_PROCESS;
    status.dwCurrentState = state;
    status.dwControlsAccepted = state == SERVICE_RUNNING ? SERVICE_ACCEPT_STOP : 0;
    status.dwWin32ExitCode = error;
    SetServiceStatus(registration, &status);
}
void WINAPI control(DWORD code) {
    if (code == SERVICE_CONTROL_STOP) SetEvent(stopEvent);
}
void WINAPI run(DWORD, wchar_t**) {
    stopEvent = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    const DWORD eventError = stopEvent ? ERROR_SUCCESS : GetLastError();
    registration = RegisterServiceCtrlHandlerW(serviceName, control);
    if (!registration) return;
    report(SERVICE_START_PENDING);
    PSECURITY_DESCRIPTOR descriptor = nullptr;
    if (!stopEvent) {
        report(SERVICE_STOPPED, eventError);
        return;
    }
    if (strlen(GINKGO_CLIENT_HASH) != 64 ||
        !release_verify::installed(L"GinkgoVaultService.exe")) {
        report(SERVICE_STOPPED, ERROR_INVALID_IMAGE_HASH);
        return;
    }
    if (!g_ssl.ensure_loaded()) {
        report(SERVICE_STOPPED, ERROR_DLL_INIT_FAILED);
        return;
    }
    DWORD error = allowServiceImageQuery();
    if (error != ERROR_SUCCESS) {
        report(SERVICE_STOPPED, error);
        return;
    }
    if (!ConvertStringSecurityDescriptorToSecurityDescriptorW(
            L"D:P(A;;GA;;;SY)(A;;GA;;;LS)(A;;0x12008b;;;IU)", SDDL_REVISION_1, &descriptor, nullptr)) {
        report(SERVICE_STOPPED, GetLastError());
        return;
    }
    SECURITY_ATTRIBUTES attributes{sizeof attributes, descriptor, FALSE};
    bool first = true;
    while (WaitForSingleObject(stopEvent, 0) == WAIT_TIMEOUT) {
        HANDLE pipe = CreateNamedPipeW(pipeName, PIPE_ACCESS_DUPLEX | (first ? FILE_FLAG_FIRST_PIPE_INSTANCE : 0),
            PIPE_TYPE_BYTE | PIPE_NOWAIT | PIPE_REJECT_REMOTE_CLIENTS, 16, 65536, 65536, 1000, &attributes);
        if (pipe == INVALID_HANDLE_VALUE) {
            if (!first && GetLastError() == ERROR_PIPE_BUSY) { Sleep(100); continue; }
            error = GetLastError();
            break;
        }
        if (first) { report(SERVICE_RUNNING); first = false; }
        bool connected = false;
        while (!(connected = (ConnectNamedPipe(pipe, nullptr) || GetLastError() == ERROR_PIPE_CONNECTED))) {
            if (GetLastError() != ERROR_PIPE_LISTENING) break;
            if (WaitForSingleObject(stopEvent, 50) != WAIT_TIMEOUT) break;
        }
        DWORD mode = PIPE_WAIT;
        if (!connected || !SetNamedPipeHandleState(pipe, &mode, nullptr, nullptr) ||
            WaitForSingleObject(stopEvent, 0) != WAIT_TIMEOUT) CloseHandle(pipe);
        else std::thread(serve, pipe).detach();
    }
    LocalFree(descriptor);
    report(SERVICE_STOPPED, error);
}
}

int main() {
    SetDefaultDllDirectories(LOAD_LIBRARY_SEARCH_APPLICATION_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32);
    SERVICE_TABLE_ENTRYW table[] = {{const_cast<wchar_t*>(vaultipc::serviceName), run}, {nullptr, nullptr}};
    return StartServiceCtrlDispatcherW(table) ? 0 : 1;
}
