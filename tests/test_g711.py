from bridge.g711 import MULAW_SILENCE_BYTE, linear_to_ulaw, tone, ulaw_to_linear, ulaw_to_wav, ulaw_wav_header


def test_silence_encodes_to_0xff():
    assert linear_to_ulaw(0) == MULAW_SILENCE_BYTE
    assert ulaw_to_linear(0xFF) == 0


def test_round_trip_is_close():
    for sample in (-30000, -1000, -50, 0, 50, 1000, 12345, 30000):
        back = ulaw_to_linear(linear_to_ulaw(sample))
        assert abs(back - sample) <= max(16, abs(sample) // 16)


def test_tone_length_and_wav():
    t = tone(440, 100)
    assert len(t) == 800
    wav = ulaw_to_wav(t)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE"
    assert len(wav) == 44 + 1600


def test_ulaw_wav_header_declares_format_7():
    h = ulaw_wav_header()
    assert h[20:22] == b"\x07\x00"
