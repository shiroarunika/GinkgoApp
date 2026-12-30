// Test only. No service registration, machine keys, or production profile access.
#define main vaultServiceEntry
#include "../../src/security/vault_service.cpp"
#undef main
#include <iostream>

static void checkServiceImageAcl() {
    require(allowServiceImageQuery() == ERROR_SUCCESS);
    PACL acl = nullptr;
    PSECURITY_DESCRIPTOR descriptor = nullptr;
    require(GetSecurityInfo(GetCurrentProcess(), SE_KERNEL_OBJECT, DACL_SECURITY_INFORMATION,
                            nullptr, nullptr, &acl, nullptr, &descriptor) == ERROR_SUCCESS);
    DWORD mask = 0;
    for (DWORD i = 0; acl && i < acl->AceCount; ++i) {
        void* raw = nullptr;
        require(GetAce(acl, i, &raw) != FALSE);
        auto* ace = static_cast<ACCESS_ALLOWED_ACE*>(raw);
        if (ace->Header.AceType == ACCESS_ALLOWED_ACE_TYPE &&
            IsWellKnownSid(&ace->SidStart, WinInteractiveSid)) mask |= ace->Mask;
    }
    LocalFree(descriptor);
    require(mask == PROCESS_QUERY_LIMITED_INFORMATION);
    std::cout << "OK: interactive users granted limited image query only\n";
}

int main() {
    try {
        checkServiceImageAcl();
        auto name = std::wstring(LR"(\\.\pipe\Ginkgo.Unit.)") + std::to_wstring(GetCurrentProcessId());
        Handle server(CreateNamedPipeW(name.c_str(), PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE,
            PIPE_TYPE_BYTE | PIPE_REJECT_REMOTE_CLIENTS, 1, 4096, 4096, 1000, nullptr));
        require(server.value != INVALID_HANDLE_VALUE);
        Handle user(CreateFileW(name.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr,
                                OPEN_EXISTING, SECURITY_SQOS_PRESENT | SECURITY_IMPERSONATION, nullptr));
        require(user.value != INVALID_HANDLE_VALUE);
        Handle process(nullptr);
        require(!trustedClient(server.value, process));
        require(sendFrame(user.value, Open, "test", 4));
        std::string request;
        uint32_t operation = 0;
        require(receive(server.value, operation, request) && operation == Open);
        auto noTpm = [] { return false; };
        Key32 created, restored;
        auto blob = unlock(server.value, "", created, noTpm);
        require(blob.compare(0, 5, "GVA1S") == 0);
        require(unlock(server.value, blob, restored, noTpm) == blob);
        require(ct_equal32(created.b.data(), restored.b.data()));
        auto legacy = protect(server.value, true, b64url_encode(created.b.data(), 32));
        Key32 migrated;
        auto converted = unlock(server.value, "DPAPI1:" + legacy, migrated, noTpm);
        require(ct_equal32(created.b.data(), migrated.b.data()) && converted.substr(0,5) == "GVA1S");
        blob[4] = 'T';
        bool rejected = false;
        try { unlock(server.value, blob, restored, noTpm); }
        catch (const std::runtime_error&) { rejected = true; }
        require(rejected);
        std::string batch, response;
        for (int i = 0; i < 128; ++i) {
            std::string token;
            require(fernet_encrypt_evp(created, (const BYTE*)"chat", 4, token));
            vaultipc::append(batch, token.data(), DWORD(token.size()));
        }
        require(countBatch(batch) == 128);
        require(decryptBatch(restored, batch, response) == 128);
        std::string_view frame(response), part;
        for (int i = 0; i < 128; ++i) require(vaultipc::pop(frame, part) && part == "chat");
        require(frame.empty());
        require(isClientDebugged(0));
        require(!isClientDebugged(GetCurrentProcessId()));
        require(!clientHardeningActive(GetCurrentProcessId()));
        using SetPolicyFn = BOOL(WINAPI*)(int, PVOID, SIZE_T);
        HMODULE k32 = GetModuleHandleW(L"kernel32.dll");
        auto setPolicy = k32 ? reinterpret_cast<SetPolicyFn>(GetProcAddress(k32, "SetProcessMitigationPolicy")) : nullptr;
        DWORD extFlags = 1, imgFlags = 0x1 | 0x2 | 0x4;
        if (setPolicy && setPolicy(6, &extFlags, sizeof extFlags) && setPolicy(10, &imgFlags, sizeof imgFlags)) {
            require(clientHardeningActive(GetCurrentProcessId()));
        }
        auto shared1 = limiterForSid("S-1-5-21-test");
        auto shared2 = limiterForSid("S-1-5-21-test");
        require(shared1.get() == shared2.get());
        DecryptLimiter limiter(64.0, 2000.0);
        require(limiter.consume(32.0, nullptr, nullptr));
        require(limiter.consume(32.0, nullptr, nullptr));
        require(limiter.consume(10.0, nullptr, nullptr));
        std::cout << "OK: unsigned process rejected, DPAPI wrap, legacy migration, mode integrity, fail-closed debug, hardening policy, shared limiter\n";
        if (hasTpm2()) {
            PlatformKey ephemeral;
            ephemeral.create(nullptr);
            std::string synthetic(32, 'x');
            auto encrypted = ephemeral.transform(true, synthetic);
            require(ephemeral.transform(false, encrypted) == synthetic);
            std::cout << "OK: ephemeral TPM 2.0 round trip\n";
        }
        return 0;
    } catch (...) {
        std::cerr << "Native vault test failed. Win32 code " << GetLastError() << '\n';
        return 1;
    }
}
