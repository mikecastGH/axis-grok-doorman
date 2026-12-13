"""Tiny pure-Python G.711 mu-law helpers (no audioop; it was removed in Python 3.13).

The bridge never transcodes live audio: AXIS intercoms speak G.711 mu-law at 8 kHz and so does the
Grok Voice API (audio/pcmu). These helpers exist for tests, the offline simulator and for writing
human-listenable WAV files of what Grok said.
"""

from __future__ import annotations

import math
import struct

MULAW_SILENCE_BYTE = 0xFF
SAMPLE_RATE = 8000
_BIAS = 0x84
_CLIP = 32635


def linear_to_ulaw(sample: int) -> int:
    sign = 0x80 if sample < 0 else 0
    if sample < 0:
        sample = -sample
    if sample > _CLIP:
        sample = _CLIP
    sample += _BIAS
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not (sample & mask):
        exponent -= 1
        mask >>= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF


def ulaw_to_linear(byte: int) -> int:
    byte = ~byte & 0xFF
    sign = byte & 0x80
    exponent = (byte >> 4) & 0x07
    mantissa = byte & 0x0F
    sample = (((mantissa << 3) + _BIAS) << exponent) - _BIAS
    return -sample if sign else sample


def silence(milliseconds: int) -> bytes:
    return bytes([MULAW_SILENCE_BYTE]) * (SAMPLE_RATE * milliseconds // 1000)


def tone(frequency_hz: float = 440.0, milliseconds: int = 200, amplitude: float = 0.3) -> bytes:
    n = SAMPLE_RATE * milliseconds // 1000
    peak = int(32767 * amplitude)
    return bytes(
        linear_to_ulaw(int(peak * math.sin(2 * math.pi * frequency_hz * i / SAMPLE_RATE)))
        for i in range(n)
    )


def ulaw_to_pcm16(data: bytes) -> bytes:
    return b"".join(struct.pack("<h", ulaw_to_linear(b)) for b in data)


def ulaw_to_wav(data: bytes) -> bytes:
    """Wrap raw mu-law in a normal 16-bit PCM WAV (so any player can open it)."""
    pcm = ulaw_to_pcm16(data)
    header = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16)
    header += b"data" + struct.pack("<I", len(pcm))
    return header + pcm


def ulaw_wav_header(data_len: int = 0xFFFFFFFF) -> bytes:
    """A WAV header that declares mu-law (format tag 7), as some devices prepend to streams."""
    header = b"RIFF" + struct.pack("<I", 0xFFFFFFFF if data_len == 0xFFFFFFFF else 36 + data_len) + b"WAVE"
    header += b"fmt " + struct.pack("<IHHIIHH", 16, 7, 1, SAMPLE_RATE, SAMPLE_RATE, 1, 8)
    header += b"data" + struct.pack("<I", data_len)
    return header
