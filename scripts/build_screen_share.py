"""Build Ginkgo's Windows C++17 screen-sharing native extension (_screen_share_native)."""
from _native_build import build_cpp_extension

WIN_LIBS = ("d3d11", "dxgi", "gdi32", "user32", "ole32", "oleaut32", "windowscodecs", "uuid")

SMOKE = (
    "import _screen_share_native as m; "
    "mons = m.list_monitors(); "
    "assert isinstance(mons, list), f'bad mons: {mons}'; "
    "w, h = 128, 128; "
    "bgra = bytes([60, 120, 200, 255]) * (w * h); "
    "enc = m.encode_test_frame(w, h, bgra, m.CODEC_H264, 1500, 30); "
    "assert enc is not None and len(enc[2]) > 0, f'encode failed: {enc}'; "
    "dec = m.new_decoder(enc[0]); "
    "out = None\n"
    "for _ in range(3):\n"
    "    out = m.decode_frame(dec, enc[2])\n"
    "    if out is not None:\n"
    "        break\n"
    "m.close_decoder(dec); "
    "assert out is not None and out[0] == w and out[1] == h and len(out[2]) == w * h * 4, "
    "f'decode failed: codec={enc[0]} len={len(enc[2])}'; "
    "print(f'Smoke OK: monitors={len(mons)}, codec={enc[0]}, encoded={len(enc[2])}B')"
)


def main():
    build_cpp_extension("src/ui/chat/_screen_share_native.cpp", win_libs=WIN_LIBS, smoke_code=SMOKE)


if __name__ == "__main__":
    main()
