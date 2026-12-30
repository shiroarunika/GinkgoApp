import sys
from _native_build import build_cpp_extension

SMOKE = (
    "import base64, os, tempfile\n"
    "from cryptography.fernet import Fernet\n"
    "import _history_native as h\n"
    "fk = Fernet.generate_key()\n"
    "raw32 = base64.urlsafe_b64decode(fk)\n"
    "f = Fernet(fk)\n"
    "tok_cpp = h.fernet_encrypt(raw32, b'hello openssl evp aes!')\n"
    "assert f.decrypt(tok_cpp) == b'hello openssl evp aes!', 'C++->Py Fernet mismatch'\n"
    "tok_py = f.encrypt(b'from python fernet')\n"
    "assert h.fernet_decrypt(raw32, tok_py) == b'from python fernet', 'Py->C++ Fernet mismatch'\n"
    "with tempfile.TemporaryDirectory() as td:\n"
    "    eng = h.engine_open(os.path.join(td, 'history.db'), raw32, 15, 300, 32*1024*1024)\n"
    "    h.engine_apply_ops(eng, 'P1', 'p1', [(h.OP_APPEND, i, f'm{i}', 1000.0+i, 'text', f'{{\"msg_id\":\"m{i}\",\"type\":\"text\",\"content\":\"pesan ke {i}\"}}'.encode()) for i in range(25)])\n"
    "    tot, rec = h.engine_get_recent(eng, 'P1', 15)\n"
    "    assert tot == 25 and len(rec) == 15 and rec[0][0] == 10 and rec[-1][0] == 24\n"
    "    st = h.engine_stats(eng)\n"
    "    assert st['ram_protected'] is True, f'Expected RAM protection active: {st}'\n"
    "    tot2, older = h.engine_load_older(eng, 'P1', 10)\n"
    "    assert len(older) == 10 and older[0][0] == 0\n"
    "    hits = h.engine_search_disk(eng, 'P1', 'pesan ke 3', False)\n"
    "    assert len(hits) == 1 and hits[0][0] == 3\n"
    "    wiped, rem = h.engine_wipe_cache(eng, True)\n"
    "    assert wiped == 1 and rem == 0 and h.engine_stats(eng)['peers'] == 0\n"
    "    tot3, rec3 = h.engine_get_recent(eng, 'P1', 15)\n"
    "    assert tot3 == 25 and len(rec3) == 15\n"
    "    h.engine_close(eng)\n"
    "print('Smoke OK: _history_native OpenSSL EVP AES + SQLite + encrypted RAM cache + disk search verified')\n"
)


def main():
    defines = ()
    if "--release" in sys.argv:
        from _release_build import release_defines
        defines = ("GINKGO_BOUND_BUILD", *release_defines())
    build_cpp_extension("src/data/_history_native.cpp", defines=defines, win_libs=("advapi32", "crypt32", "bcrypt", "shell32"), smoke_code=SMOKE)


if __name__ == "__main__":
    main()
