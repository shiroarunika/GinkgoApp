"""Build Ginkgo's Windows C++17 networking native extension (_net_native)."""
from _native_build import build_cpp_extension

SMOKE = (
    "import _net_native as m\n"
    "key = bytes.fromhex('808182838485868788898a8b8c8d8e8f909192939495969798999a9b9c9d9e9f')\n"
    "nonce = bytes.fromhex('070000004041424344454647')\n"
    "aad = bytes.fromhex('50515253c0c1c2c3c4c5c6c7')\n"
    "pt = b\"Ladies and Gentlemen of the class of '99: If I could offer you only one tip for the future, sunscreen would be it.\"\n"
    "exp_ct = bytes.fromhex("
    "'d31a8d34648e60db7b86afbc53ef7ec2a4aded51296e08fea9e2b5a736ee62d6'"
    "'3dbea45e8ca9671282fafb69da92728b1a71de0a9e060b2905d6a5b67ecd3b36'"
    "'92ddbd7f2d778b8c9803aee328091b58fab324e4fad675945585808b4831d7bc'"
    "'3ff4def08e4b7a9de576d26586cec64b6116')\n"
    "exp_tag = bytes.fromhex('1ae10b594f09e26a7e902ecbd0600691')\n"
    "ct_tag = m.aead_encrypt(key, nonce, pt, aad)\n"
    "assert ct_tag == exp_ct + exp_tag, 'RFC 8439 vector encrypt mismatch'\n"
    "assert m.aead_decrypt(key, nonce, ct_tag, aad) == pt, 'RFC 8439 vector decrypt mismatch'\n"
    "bad = bytearray(ct_tag); bad[-1] ^= 1\n"
    "assert m.aead_decrypt(key, nonce, bytes(bad), aad) is None, 'tampered tag accepted!'\n"
    "c_a = m.call_cipher_new(key, key[::-1], 0, 1, b'ABCD')\n"
    "c_b = m.call_cipher_new(key[::-1], key, 1, 0, b'ABCD')\n"
    "dg = m.call_cipher_seal(c_a, 2, b'hello voice')\n"
    "assert m.call_cipher_open(c_b, dg) == (m.STATUS_OK, 2, 0, b'hello voice')\n"
    "assert m.call_cipher_open(c_b, dg)[0] == m.STATUS_REPLAYED\n"
    "s_a = m.screen_cipher_new(key, 2, b'ABCD')\n"
    "s_b = m.screen_cipher_new(key, 2, b'ABCD')\n"
    "wire = m.screen_cipher_seal_frame(s_a, 1, 1, 1920, 1080, b'frame0')\n"
    "assert m.screen_cipher_open_frame(s_b, wire[4:]) == (m.STATUS_OK, 1, 1, 1920, 1080, 0, b'frame0')\n"
    "jb = m.jitter_new(2, 6, 4)\n"
    "m.jitter_push(jb, 1, b'bbbb'); m.jitter_push(jb, 0, b'aaaa')\n"
    "assert m.jitter_pop(jb) == b'aaaa' and m.jitter_pop(jb) == b'bbbb'\n"
    "print('Smoke OK: RFC 8439 + CallCipher + ScreenCipher + JitterBuffer verified')\n"
)


def main():
    build_cpp_extension("src/networking/_net_native.cpp", win_libs=("ws2_32",), smoke_code=SMOKE)


if __name__ == "__main__":
    main()
