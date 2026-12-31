#pragma once
#include "vault_pipe.hpp"
#include "release_verify.hpp"
#include <winsvc.h>
#include <atomic>
#include <mutex>

namespace vaultipc {
// Check the actual pipe server against the service control manager before sending any data.
inline bool registeredServer(HANDLE pipe) {
    ULONG pid = 0;
    if (!GetNamedPipeServerProcessId(pipe, &pid) || !pid) return false;
    auto scm = OpenSCManagerW(nullptr, nullptr, SC_MANAGER_CONNECT);
    if (!scm) return false;
    auto svc = OpenServiceW(scm, serviceName, SERVICE_QUERY_STATUS);
    CloseServiceHandle(scm);
    if (!svc) return false;
    SERVICE_STATUS_PROCESS info{};
    DWORD bytes = 0;
    bool ok = QueryServiceStatusEx(svc, SC_STATUS_PROCESS_INFO, (BYTE*)&info, sizeof info, &bytes)
              && info.dwCurrentState == SERVICE_RUNNING && info.dwProcessId == pid;
    CloseServiceHandle(svc);
    if (!ok) return false;
#ifdef GINKGO_BOUND_BUILD
    HANDLE server = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!server) return false;
    ok = release_verify::installed(L"GinkgoVaultService.exe", server);
    CloseHandle(server);
    ULONG current = 0;
    return ok && GetNamedPipeServerProcessId(pipe, &current) && current == pid;
#else
    return false;
#endif
}

thread_local bool failed = false;

class Session {
    HANDLE pipe = INVALID_HANDLE_VALUE;
    std::mutex mutex;
    std::string envelope;
    std::atomic<int> state{0}; // 0=idle, 1=connected, 2=disconnected

    void reset() {
        if (pipe != INVALID_HANDLE_VALUE) CloseHandle(pipe);
        pipe = INVALID_HANDLE_VALUE;
    }
    bool connect(const std::string& blob, std::string& result) {
        reset();
        WaitNamedPipeW(pipeName, 3000);
        pipe = CreateFileW(pipeName, GENERIC_READ | FILE_WRITE_DATA, 0, nullptr, OPEN_EXISTING,
                           SECURITY_SQOS_PRESENT | SECURITY_IMPERSONATION, nullptr);
        uint32_t op;
        if (pipe == INVALID_HANDLE_VALUE || !registeredServer(pipe) ||
            !sendFrame(pipe, Open, blob.data(), blob.size()) ||
            !receive(pipe, op, result, 16384) || op != Open ||
            (result.compare(0, 5, "GVA1T") && result.compare(0, 5, "GVA1S"))) {
            reset();
            return false;
        }
        return true;
    }
public:
    ~Session() { reset(); }
    const char* status_name() const noexcept {
        int s = state.load(std::memory_order_relaxed);
        if (s == 1) return "connected";
        if (s == 2) return "disconnected";
        return "idle";
    }
    bool open(const std::string& blob, std::string& result) {
        std::lock_guard<std::mutex> guard(mutex);
        failed = false;
        if (!connect(blob, result)) {
            state.store(2, std::memory_order_relaxed);
            return false;
        }
        envelope = result;
        state.store(1, std::memory_order_relaxed);
        return true;
    }
    bool request(uint32_t op, const void* data, size_t size, std::string& result) {
        std::lock_guard<std::mutex> guard(mutex);
        if (failed) return false;
        uint32_t response = 0;
        std::string reopened;
        // A restarted service can reopen the same envelope. Never regenerate a key.
        for (int attempt = 0; attempt < 2; ++attempt) {
            if (pipe == INVALID_HANDLE_VALUE &&
                (envelope.empty() || !connect(envelope, reopened) || reopened != envelope)) {
                reset();
                break;
            }
            if (sendFrame(pipe, op, data, size) && receive(pipe, response, result)) {
                state.store(1, std::memory_order_relaxed);
                if (response == Invalid && (op == Decrypt || op == DecryptDom || op == ProbeTpm || op == MigrateMode)) return false;
                if (response == Encrypted) return true;
            }
            reset();
        }
        state.store(2, std::memory_order_relaxed);
        failed = true;
        return false;
    }
};
static Session session;
}
