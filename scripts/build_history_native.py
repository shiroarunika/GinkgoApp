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
    "    eng = h.engine_open(os.path.join(td, 'history.db'), raw32, 15, 1200, 200*1024*1024)\n"
    "    h.engine_apply_ops(eng, 'P1', 'p1', [(h.OP_APPEND, i, f'm{i}', 1000.0+i, 'text', f'{{\"msg_id\":\"m{i}\",\"type\":\"text\",\"content\":\"pesan ke {i}\"}}'.encode()) for i in range(25)])\n"
    "    tot, rec = h.engine_get_recent(eng, 'P1', 15)\n"
    "    assert tot == 25 and len(rec) == 15 and rec[0][0] == 10 and rec[-1][0] == 24\n"
    "    tot2, older = h.engine_load_older(eng, 'P1', 10)\n"
    "    assert len(older) == 10 and older[0][0] == 0\n"
    "    hits = h.engine_search_disk(eng, 'P1', 'pesan ke 3', False)\n"
    "    assert len(hits) == 1 and hits[0][0] == 3\n"
    "    h.engine_close(eng)\n"
    "print('Smoke OK: _history_native OpenSSL EVP AES + SQLite + lazy cache + disk search verified')\n"
)


def main():
    build_cpp_extension("src/data/_history_native.cpp", smoke_code=SMOKE)


if __name__ == "__main__":
    main()
