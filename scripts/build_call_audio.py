"""Build Ginkgo's Windows C++17 voice call audio & WASAPI extension (_call_audio_native)."""
from _native_build import build_cpp_extension

SMOKE = (
    "import _call_audio_native as pcm; "
    "assert pcm.scale_pcm(b'\\x02\\x00', 50) == b'\\x01\\x00'; "
    "assert hasattr(pcm, 'start_voice_stream') and hasattr(pcm, 'stop_voice_stream'); "
    "print('Smoke OK: _call_audio_native PCM + WASAPI exports verified')"
)


def main():
    build_cpp_extension("src/ui/chat/_call_audio_native.cpp", win_libs=("ole32", "uuid"), smoke_code=SMOKE)


if __name__ == "__main__":
    main()
