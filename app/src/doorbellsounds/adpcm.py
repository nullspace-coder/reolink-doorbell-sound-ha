"""Raw IMA ADPCM codec used by the D340W button-sound slot.

Format (matches the verified-audio firmware's declared V2 format):
16 kHz, mono, 4 bits per sample, no header, high nibble first,
initial predictor 0 and initial step index 0. 80,000 bytes = 10 seconds.

The encoder is a line-for-line port of the original app's encoder so that the
same PCM input produces byte-identical output (and therefore the same SHA-256).
"""

from __future__ import annotations

import struct
from array import array

SAMPLE_RATE = 16_000
BYTES_PER_SECOND = SAMPLE_RATE // 2  # 4-bit samples
MAX_BYTES = 80_000
MAX_SECONDS = 10

STEPS = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
    11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
    32767,
)
CHANGES = (-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8)


def encode(pcm: bytes) -> bytes:
    """Encode little-endian signed 16-bit mono PCM to high-nibble-first IMA ADPCM."""
    if len(pcm) % 4:
        raise ValueError("PCM sample count must be even")
    predictor = 0
    index = 0
    nibbles = bytearray()
    for (sample,) in struct.iter_unpack("<h", pcm):
        step = STEPS[index]
        diff = sample - predictor
        nibble = 8 if diff < 0 else 0
        diff = abs(diff)
        delta = step >> 3
        for bit, value in ((4, step), (2, step >> 1), (1, step >> 2)):
            if diff >= value:
                nibble |= bit
                diff -= value
                delta += value
        predictor = max(-32768, min(32767, predictor + (-delta if nibble & 8 else delta)))
        index = max(0, min(88, index + CHANGES[nibble]))
        nibbles.append(nibble)
    return bytes((hi << 4) | lo for hi, lo in zip(nibbles[0::2], nibbles[1::2]))


def decode(adpcm: bytes) -> bytes:
    """Decode the doorbell's ADPCM back to 16-bit PCM — exactly what the speaker plays."""
    predictor = 0
    index = 0
    out = array("h")
    for byte in adpcm:
        for nibble in (byte >> 4, byte & 0x0F):
            step = STEPS[index]
            delta = step >> 3
            if nibble & 4:
                delta += step
            if nibble & 2:
                delta += step >> 1
            if nibble & 1:
                delta += step >> 2
            predictor = max(-32768, min(32767, predictor + (-delta if nibble & 8 else delta)))
            index = max(0, min(88, index + CHANGES[nibble]))
            out.append(predictor)
    if out.itemsize != 2:  # pragma: no cover
        raise RuntimeError("unexpected array item size")
    data = out.tobytes()
    if struct.pack("=h", 1) != struct.pack("<h", 1):  # pragma: no cover - big-endian host
        swapped = array("h", data)
        swapped.byteswap()
        data = swapped.tobytes()
    return data


def duration(adpcm_len: int) -> float:
    return adpcm_len / BYTES_PER_SECOND


def peaks(pcm: bytes, buckets: int = 200) -> list[float]:
    """Normalised absolute peak per bucket, for waveform drawings (0.0–1.0)."""
    samples = array("h", pcm[: len(pcm) - len(pcm) % 2])
    if not samples:
        return []
    size = max(1, len(samples) // buckets)
    result = []
    for start in range(0, len(samples), size):
        chunk = samples[start : start + size]
        result.append(round(max(abs(min(chunk)), abs(max(chunk))) / 32768, 4))
    return result[:buckets]
