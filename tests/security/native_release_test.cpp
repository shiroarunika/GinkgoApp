// Only synthetic payloads. No service registration or access to user profiles.
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include "../../src/security/release_verify.hpp"

int main() {
    wchar_t dir[32768]{};
    DWORD n = GetCurrentDirectoryW(32768, dir);
    if (!n || n >= 32768) return 2;
    wchar_t alias[32768]{};
    DWORD length = GetShortPathNameW(dir, alias, 32768);
    if (!length || length >= 32768 || !release_verify::samePath(alias, dir)) return 3;
    if (release_verify::samePath(alias, std::wstring(dir) + L"\\data")) return 4;
    return release_verify::verifyAt(std::wstring(dir) + L"\\") ? 0 : 1;
}
