"""Windows user-bound data protection without profile initialization."""
_ENTROPY = b"GinkgoApp.vault.v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


def dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    def blob_of(raw: bytes):
        buf = ctypes.create_string_buffer(raw, len(raw))
        return DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    blob_in, _keep_in = blob_of(data)
    blob_ent, _keep_ent = blob_of(_ENTROPY)
    blob_out = DATA_BLOB()
    try:
        if protect:
            ok = crypt32.CryptProtectData(ctypes.byref(blob_in), "GinkgoApp", ctypes.byref(blob_ent),
                                          None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
        else:
            ok = crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, ctypes.byref(blob_ent),
                                            None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    finally:
        if len(_keep_in):
            ctypes.memset(_keep_in, 0, len(_keep_in))
    if not ok:
        raise OSError(f"Windows DPAPI failed (error {ctypes.get_last_error()}).")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        if blob_out.pbData and blob_out.cbData:
            ctypes.memset(blob_out.pbData, 0, blob_out.cbData)
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))
