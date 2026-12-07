// Ginkgo App - entri menu klik kanan Windows 11 (menu utama) lewat IExplorerCommand.
//
// DLL ini sengaja kecil: tidak membentuk link sendiri. Invoke() hanya menjalankan perintah yang sama dengan
// entri menu klasik:   <Command dari registry> --copy-explorer-link "<path>"
// sehingga seluruh logika (UNC, backtick, clipboard) tetap satu tempat: src/core/explorer_menu.py.
//
// Registry (HKCU\Software\GinkgoApp\ExplorerMenu), ditulis oleh core/explorer_menu_win11.py:
//   Command  (REG_SZ)  awalan perintah, mis. "C:\...\GinkgoApp.exe"
//   Icon     (REG_SZ)  opsional, mis. C:\...\GinkgoApp.exe,0
//
// Dijalankan di dllhost.exe (SurrogateServer), bukan di dalam explorer.exe. Tanpa CRT C++/STL/exception.
// Build: lihat build.bat (ekspor lewat GinkgoExplorerCmd.def). Hanya x64.

#define WIN32_LEAN_AND_MEAN
#define UNICODE
#define _UNICODE
#include <windows.h>
#include <shlobj.h>
#include <shobjidl.h>
#include <shlwapi.h>

// {B5C4F3A2-8D1E-4F6A-9C27-3E5A7D9B1F40}  -- harus sama dengan VERB_CLSID di core/explorer_menu_win11.py
static const CLSID CLSID_GinkgoCopyLink =
    {0xB5C4F3A2, 0x8D1E, 0x4F6A, {0x9C, 0x27, 0x3E, 0x5A, 0x7D, 0x9B, 0x1F, 0x40}};

static const wchar_t kRegKey[] = L"Software\\GinkgoApp\\ExplorerMenu";
static const wchar_t kFlag[]   = L" --copy-explorer-link \"";

static LONG g_objects = 0;

void* operator new(size_t n) { return HeapAlloc(GetProcessHeap(), 0, n); }
void operator delete(void* p) noexcept { if (p) HeapFree(GetProcessHeap(), 0, p); }
void operator delete(void* p, size_t) noexcept { if (p) HeapFree(GetProcessHeap(), 0, p); }

// ---------------------------------------------------------------- helper
static wchar_t* ReadRegString(const wchar_t* name)
{
    DWORD bytes = 0;
    if (RegGetValueW(HKEY_CURRENT_USER, kRegKey, name, RRF_RT_REG_SZ, nullptr, nullptr, &bytes) != ERROR_SUCCESS || bytes < 4)
        return nullptr;
    wchar_t* buf = (wchar_t*)HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, bytes + sizeof(wchar_t));
    if (!buf) return nullptr;
    if (RegGetValueW(HKEY_CURRENT_USER, kRegKey, name, RRF_RT_REG_SZ, nullptr, buf, &bytes) != ERROR_SUCCESS) {
        HeapFree(GetProcessHeap(), 0, buf);
        return nullptr;
    }
    return buf;
}

// Item pertama dari seleksi (nullptr kalau seleksi kosong = klik kanan di latar folder).
static IShellItem* FirstItem(IShellItemArray* arr, DWORD* count)
{
    *count = 0;
    if (!arr || FAILED(arr->GetCount(count)) || *count == 0) return nullptr;
    IShellItem* item = nullptr;
    if (FAILED(arr->GetItemAt(0, &item))) return nullptr;
    return item;
}

static bool IsFolderItem(IShellItem* item)
{
    SFGAOF attrs = 0;
    if (FAILED(item->GetAttributes(SFGAO_FOLDER | SFGAO_STREAM, &attrs))) return false;
    return (attrs & SFGAO_FOLDER) && !(attrs & SFGAO_STREAM);        // .zip: folder sekaligus stream -> dianggap file
}

// ---------------------------------------------------------------- command
class CopyLinkCommand : public IExplorerCommand, public IObjectWithSite
{
    LONG m_ref;
    IUnknown* m_site;

    // Folder yang sedang dibuka (untuk klik kanan di latar folder, saat seleksi kosong).
    PWSTR CurrentFolderPath()
    {
        if (!m_site) return nullptr;
        IServiceProvider* sp = nullptr;
        if (FAILED(m_site->QueryInterface(IID_IServiceProvider, (void**)&sp)) || !sp) return nullptr;

        IFolderView* view = nullptr;
        IShellBrowser* browser = nullptr;
        if (SUCCEEDED(sp->QueryService(SID_STopLevelBrowser, IID_IShellBrowser, (void**)&browser)) && browser) {
            IShellView* sv = nullptr;
            if (SUCCEEDED(browser->QueryActiveShellView(&sv)) && sv) {
                sv->QueryInterface(IID_IFolderView, (void**)&view);
                sv->Release();
            }
            browser->Release();
        }
        if (!view) sp->QueryService(SID_SFolderView, IID_IFolderView, (void**)&view);
        sp->Release();
        if (!view) return nullptr;

        PWSTR result = nullptr;
        IPersistFolder2* folder = nullptr;
        if (SUCCEEDED(view->GetFolder(IID_IPersistFolder2, (void**)&folder)) && folder) {
            PIDLIST_ABSOLUTE pidl = nullptr;
            if (SUCCEEDED(folder->GetCurFolder(&pidl)) && pidl) {
                SHGetNameFromIDList(pidl, SIGDN_FILESYSPATH, &result);
                CoTaskMemFree(pidl);
            }
            folder->Release();
        }
        view->Release();
        return result;
    }

public:
    CopyLinkCommand() : m_ref(1), m_site(nullptr) { InterlockedIncrement(&g_objects); }
    virtual ~CopyLinkCommand() { if (m_site) m_site->Release(); InterlockedDecrement(&g_objects); }

    // IUnknown
    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppv) override
    {
        if (!ppv) return E_POINTER;
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IExplorerCommand))
            *ppv = static_cast<IExplorerCommand*>(this);
        else if (IsEqualIID(riid, IID_IObjectWithSite))
            *ppv = static_cast<IObjectWithSite*>(this);
        else { *ppv = nullptr; return E_NOINTERFACE; }
        AddRef();
        return S_OK;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return InterlockedIncrement(&m_ref); }
    ULONG STDMETHODCALLTYPE Release() override
    {
        LONG r = InterlockedDecrement(&m_ref);
        if (r == 0) delete this;
        return r;
    }

    // IObjectWithSite
    HRESULT STDMETHODCALLTYPE SetSite(IUnknown* site) override
    {
        if (m_site) m_site->Release();
        m_site = site;
        if (m_site) m_site->AddRef();
        return S_OK;
    }
    HRESULT STDMETHODCALLTYPE GetSite(REFIID riid, void** ppv) override
    {
        if (!m_site) { if (ppv) *ppv = nullptr; return E_FAIL; }
        return m_site->QueryInterface(riid, ppv);
    }

    // IExplorerCommand
    HRESULT STDMETHODCALLTYPE GetTitle(IShellItemArray* arr, PWSTR* name) override
    {
        DWORD count = 0;
        IShellItem* item = FirstItem(arr, &count);
        bool folder = !item || IsFolderItem(item);                    // tanpa seleksi = latar folder
        if (item) item->Release();
        return SHStrDupW(folder ? L"Copy folder link" : L"Copy file link", name);
    }

    HRESULT STDMETHODCALLTYPE GetIcon(IShellItemArray*, PWSTR* icon) override
    {
        wchar_t* value = ReadRegString(L"Icon");
        if (!value) { *icon = nullptr; return E_NOTIMPL; }
        HRESULT hr = SHStrDupW(value, icon);
        HeapFree(GetProcessHeap(), 0, value);
        return hr;
    }

    HRESULT STDMETHODCALLTYPE GetToolTip(IShellItemArray*, PWSTR* tip) override { *tip = nullptr; return E_NOTIMPL; }

    HRESULT STDMETHODCALLTYPE GetCanonicalName(GUID* name) override { *name = CLSID_GinkgoCopyLink; return S_OK; }

    HRESULT STDMETHODCALLTYPE GetState(IShellItemArray* arr, BOOL, EXPCMDSTATE* state) override
    {
        *state = ECS_ENABLED;
        DWORD count = 0;
        IShellItem* item = FirstItem(arr, &count);
        if (count > 1) *state = ECS_HIDDEN;                           // satu klik = satu link
        else if (item) {
            PWSTR path = nullptr;                                     // item virtual (Recycle Bin, dll.) tak punya path
            if (FAILED(item->GetDisplayName(SIGDN_FILESYSPATH, &path)) || !path) *state = ECS_HIDDEN;
            if (path) CoTaskMemFree(path);
        }
        if (item) item->Release();
        return S_OK;
    }

    HRESULT STDMETHODCALLTYPE GetFlags(EXPCMDFLAGS* flags) override { *flags = ECF_DEFAULT; return S_OK; }

    HRESULT STDMETHODCALLTYPE EnumSubCommands(IEnumExplorerCommand** e) override { *e = nullptr; return E_NOTIMPL; }

    HRESULT STDMETHODCALLTYPE Invoke(IShellItemArray* arr, IBindCtx*) override
    {
        PWSTR target = nullptr;
        DWORD count = 0;
        IShellItem* item = FirstItem(arr, &count);
        if (item) {
            item->GetDisplayName(SIGDN_FILESYSPATH, &target);
            item->Release();
        } else {
            target = CurrentFolderPath();
        }
        if (!target) return S_OK;

        HRESULT hr = S_OK;
        wchar_t* prefix = ReadRegString(L"Command");
        if (prefix) {
            // Backslash di akhir path ("E:\") harus digandakan agar kutip penutup tidak ikut "lolos" (aturan argv Windows).
            size_t tlen = lstrlenW(target), plen = lstrlenW(prefix), flen = lstrlenW(kFlag);
            size_t cap = plen + flen + tlen * 2 + 4;
            wchar_t* cmd = (wchar_t*)HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, cap * sizeof(wchar_t));
            if (cmd) {
                wchar_t* w = cmd;
                for (const wchar_t* s = prefix; *s; ) *w++ = *s++;
                for (const wchar_t* s = kFlag; *s; ) *w++ = *s++;
                for (const wchar_t* s = target; *s; ) *w++ = *s++;
                size_t trailing = 0;
                for (const wchar_t* s = w; s > cmd && *(s - 1) == L'\\'; --s) ++trailing;
                for (size_t i = 0; i < trailing; ++i) *w++ = L'\\';
                *w++ = L'"';
                *w = 0;

                STARTUPINFOW si = {};
                si.cb = sizeof(si);
                PROCESS_INFORMATION pi = {};
                if (CreateProcessW(nullptr, cmd, nullptr, nullptr, FALSE, CREATE_NO_WINDOW, nullptr, nullptr, &si, &pi)) {
                    CloseHandle(pi.hThread);
                    CloseHandle(pi.hProcess);
                } else {
                    hr = HRESULT_FROM_WIN32(GetLastError());
                }
                HeapFree(GetProcessHeap(), 0, cmd);
            }
            HeapFree(GetProcessHeap(), 0, prefix);
        }
        CoTaskMemFree(target);
        return hr;
    }
};

class Factory : public IClassFactory
{
    LONG m_ref;
public:
    Factory() : m_ref(1) { InterlockedIncrement(&g_objects); }
    virtual ~Factory() { InterlockedDecrement(&g_objects); }

    HRESULT STDMETHODCALLTYPE QueryInterface(REFIID riid, void** ppv) override
    {
        if (!ppv) return E_POINTER;
        if (IsEqualIID(riid, IID_IUnknown) || IsEqualIID(riid, IID_IClassFactory)) {
            *ppv = static_cast<IClassFactory*>(this);
            AddRef();
            return S_OK;
        }
        *ppv = nullptr;
        return E_NOINTERFACE;
    }
    ULONG STDMETHODCALLTYPE AddRef() override { return InterlockedIncrement(&m_ref); }
    ULONG STDMETHODCALLTYPE Release() override
    {
        LONG r = InterlockedDecrement(&m_ref);
        if (r == 0) delete this;
        return r;
    }
    HRESULT STDMETHODCALLTYPE CreateInstance(IUnknown* outer, REFIID riid, void** ppv) override
    {
        if (!ppv) return E_POINTER;
        *ppv = nullptr;
        if (outer) return CLASS_E_NOAGGREGATION;
        CopyLinkCommand* cmd = new CopyLinkCommand();
        if (!cmd) return E_OUTOFMEMORY;
        HRESULT hr = cmd->QueryInterface(riid, ppv);
        cmd->Release();
        return hr;
    }
    HRESULT STDMETHODCALLTYPE LockServer(BOOL lock) override
    {
        if (lock) InterlockedIncrement(&g_objects); else InterlockedDecrement(&g_objects);
        return S_OK;
    }
};

STDAPI DllGetClassObject(REFCLSID clsid, REFIID riid, void** ppv)
{
    if (!ppv) return E_POINTER;
    *ppv = nullptr;
    if (!IsEqualCLSID(clsid, CLSID_GinkgoCopyLink)) return CLASS_E_CLASSNOTAVAILABLE;
    Factory* f = new Factory();
    if (!f) return E_OUTOFMEMORY;
    HRESULT hr = f->QueryInterface(riid, ppv);
    f->Release();
    return hr;
}

STDAPI DllCanUnloadNow()
{
    return g_objects == 0 ? S_OK : S_FALSE;
}

extern "C" BOOL WINAPI DllMain(HINSTANCE module, DWORD reason, LPVOID)
{
    if (reason == DLL_PROCESS_ATTACH) DisableThreadLibraryCalls(module);
    return TRUE;
}
