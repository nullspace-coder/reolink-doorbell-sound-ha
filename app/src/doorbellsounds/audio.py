"""Turn any audio file into doorbell-ready ADPCM, with optional clean-up for a small speaker.

Pipeline: FFmpeg decode (+ optional filters) -> 16 kHz mono s16le -> Python gain stages and fades
-> IMA ADPCM. With every option at its default, this matches the original app: start 0 s,
10 s maximum, 0.2 s linear fade-out, no other processing.
"""

from __future__ import annotations

import math
import os
import shutil
import struct
import subprocess
from array import array
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import adpcm

# Forcing the demuxer by extension (as the original does) avoids FFmpeg format sniffing surprises.
DEMUXERS = {
    ".mp3": "mp3",
    ".wav": "wav",
    ".flac": "flac",
    ".ogg": "ogg",
    ".oga": "ogg",
    ".opus": "ogg",
    ".m4a": "mov",
    ".mp4": "mov",
    ".aac": "aac",
    ".aif": "aiff",
    ".aiff": "aiff",
    ".webm": "matroska",
    ".mka": "matroska",
    ".wma": "asf",
    ".amr": "amr",
}
MAX_INPUT_BYTES = 50 * 1024 * 1024

EQ_PRESETS = {
    "off": [],
    # Small doorbell speakers can't reproduce lows; cutting them frees headroom and reduces rattle.
    "doorbell": ["highpass=f=280:p=2", "lowpass=f=7200", "equalizer=f=2500:t=q:w=1.2:g=3"],
    "voice": ["highpass=f=150:p=2", "lowpass=f=7000", "equalizer=f=3000:t=q:w=1:g=4"],
    "bright": ["highpass=f=350:p=2", "equalizer=f=4000:t=q:w=1.5:g=4"],
}


class AudioError(ValueError):
    """The input could not be converted into a doorbell sound."""


@dataclass
class AudioOptions:
    start: float = 0.0
    duration: float = adpcm.MAX_SECONDS
    fade_in: float = 0.0
    fade_out: float = 0.2
    gain_db: float = 0.0
    normalize: str = "off"  # off | peak | loudness
    target_peak_db: float = -1.0
    target_lufs: float = -14.0
    eq: str = "off"  # see EQ_PRESETS
    highpass_hz: float | None = None
    lowpass_hz: float | None = None
    compress: bool = False
    trim_silence: bool = False
    extra_filters: list[str] = field(default_factory=list)

    def validate(self) -> None:
        checks = [
            (math.isfinite(self.start) and 0 <= self.start <= 86_400, "start must be 0–86400 s"),
            (math.isfinite(self.duration) and 0.1 <= self.duration <= adpcm.MAX_SECONDS, "duration must be 0.1–10 s"),
            (math.isfinite(self.fade_in) and 0 <= self.fade_in <= 5, "fade_in must be 0–5 s"),
            (math.isfinite(self.fade_out) and 0 <= self.fade_out <= 5, "fade_out must be 0–5 s"),
            (math.isfinite(self.gain_db) and -40 <= self.gain_db <= 24, "gain_db must be -40–24 dB"),
            (self.normalize in ("off", "peak", "loudness"), "normalize must be off, peak or loudness"),
            (-20 <= self.target_peak_db <= 0, "target_peak_db must be -20–0 dBFS"),
            (-40 <= self.target_lufs <= -5, "target_lufs must be -40 to -5 LUFS"),
            (self.eq in EQ_PRESETS, f"eq must be one of {', '.join(EQ_PRESETS)}"),
            (self.highpass_hz is None or 20 <= self.highpass_hz <= 4000, "highpass_hz must be 20–4000"),
            (self.lowpass_hz is None or 500 <= self.lowpass_hz <= 8000, "lowpass_hz must be 500–8000"),
        ]
        for ok, message in checks:
            if not ok:
                raise AudioError(message)
        for f in self.extra_filters:
            # Block filters that can read files or reach the network.
            if any(bad in f.lower() for bad in ("movie", "amovie", "sendcmd", "file=", "url", "http", "/")):
                raise AudioError(f"Filter not allowed: {f}")

    @classmethod
    def from_dict(cls, data: dict | None) -> "AudioOptions":
        data = dict(data or {})
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__ and v is not None and v != ""}
        for key in ("start", "duration", "fade_in", "fade_out", "gain_db", "target_peak_db", "target_lufs"):
            if key in known:
                known[key] = float(known[key])
        for key in ("highpass_hz", "lowpass_hz"):
            if key in known:
                known[key] = float(known[key])
        for key in ("compress", "trim_silence"):
            if key in known and isinstance(known[key], str):
                known[key] = known[key].lower() in ("1", "true", "yes", "on")
        opts = cls(**known)
        opts.validate()
        return opts

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Converted:
    adpcm: bytes
    pcm: bytes  # the processed PCM that was encoded
    options: AudioOptions

    @property
    def seconds(self) -> float:
        return adpcm.duration(len(self.adpcm))


def ffmpeg_exe(configured: str | None = None) -> str:
    """Locate FFmpeg: explicit setting, $DOORBELL_SOUNDS_FFMPEG, bundled imageio-ffmpeg, then PATH."""
    for candidate in (configured, os.environ.get("DOORBELL_SOUNDS_FFMPEG")):
        if candidate:
            return candidate
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        pass
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise AudioError("FFmpeg not found. Install imageio-ffmpeg or ffmpeg, or set ffmpeg in the config.")


def filter_chain(opts: AudioOptions) -> list[str]:
    chain: list[str] = []
    if opts.trim_silence:
        chain.append("silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.05")
    chain += EQ_PRESETS[opts.eq]
    if opts.highpass_hz:
        chain.append(f"highpass=f={opts.highpass_hz:g}:p=2")
    if opts.lowpass_hz:
        chain.append(f"lowpass=f={opts.lowpass_hz:g}")
    if opts.compress:
        chain.append("acompressor=threshold=-20dB:ratio=4:attack=5:release=80:makeup=2")
    if opts.normalize == "loudness":
        chain.append(f"loudnorm=I={opts.target_lufs:g}:TP={opts.target_peak_db:g}:LRA=7")
    chain += opts.extra_filters
    return chain


def decode_to_pcm(source: Path, opts: AudioOptions, ffmpeg: str | None = None, allow_any_format: bool = False) -> bytes:
    """Decode with a forced demuxer: playlist/concat formats could otherwise make FFmpeg read other files."""
    source = Path(source)
    if not source.is_file():
        raise AudioError(f"File not found: {source}")
    if source.stat().st_size > MAX_INPUT_BYTES:
        raise AudioError("Input file is larger than 50 MiB")
    demuxer = DEMUXERS.get(source.suffix.lower())
    if demuxer is None and not allow_any_format:
        raise AudioError("Unsupported file type; use MP3, WAV, FLAC, OGG, OPUS, M4A, MP4, AAC, AIFF, WEBM, WMA or AMR")
    cmd = [ffmpeg_exe(ffmpeg), "-nostdin", "-hide_banner", "-v", "error", "-threads", "1",
           "-protocol_whitelist", "file,pipe"]
    if demuxer:
        cmd += ["-f", demuxer]
    cmd += ["-ss", f"{opts.start:g}", "-i", str(source), "-map", "0:a:0", "-vn"]
    chain = filter_chain(opts)
    if chain:
        cmd += ["-af", ",".join(chain)]
    cmd += ["-t", f"{opts.duration:g}", "-ac", "1", "-ar", str(adpcm.SAMPLE_RATE),
            "-f", "s16le", "-c:a", "pcm_s16le", "-"]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
    except subprocess.TimeoutExpired as exc:
        raise AudioError("FFmpeg timed out") from exc
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip().splitlines()[-1:] or [""]
        raise AudioError(f"Audio decoding failed: {detail[0]}")
    return result.stdout


def _db(value: float) -> float:
    return 10 ** (value / 20)


def process_pcm(pcm: bytes, opts: AudioOptions) -> bytes:
    """Trim to the slot size, apply gain/normalisation/fades, keep an even sample count."""
    limit = int(opts.duration * adpcm.SAMPLE_RATE) * 2
    pcm = pcm[: min(limit, adpcm.MAX_BYTES * 4)]
    pcm = pcm[: len(pcm) // 4 * 4]
    if len(pcm) < 4:
        raise AudioError("No audio remains at the selected starting position.")
    samples = array("h")
    samples.frombytes(pcm)
    if struct.pack("=h", 1) != struct.pack("<h", 1):  # pragma: no cover
        samples.byteswap()

    count = len(samples)
    needs_float = opts.gain_db or opts.normalize == "peak" or opts.fade_in
    if needs_float:
        values = [float(s) for s in samples]
        if opts.gain_db:
            factor = _db(opts.gain_db)
            values = [v * factor for v in values]
        if opts.normalize == "peak":
            peak = max((abs(v) for v in values), default=0.0)
            if peak > 0:
                factor = 32767 * _db(opts.target_peak_db) / peak
                values = [v * factor for v in values]
        if opts.fade_in:
            n = min(int(opts.fade_in * adpcm.SAMPLE_RATE), count)
            for i in range(n):
                values[i] *= i / max(n - 1, 1)
        samples = array("h", (max(-32768, min(32767, round(v))) for v in values))

    # Fade-out: identical arithmetic to the original app.
    n = min(int(opts.fade_out * adpcm.SAMPLE_RATE), count)
    for i in range(n):
        pos = count - n + i
        samples[pos] = round(samples[pos] * (n - 1 - i) / max(n - 1, 1))

    if struct.pack("=h", 1) != struct.pack("<h", 1):  # pragma: no cover
        samples.byteswap()
    return samples.tobytes()


def convert_file(source: Path, opts: AudioOptions | None = None, ffmpeg: str | None = None) -> Converted:
    opts = opts or AudioOptions()
    opts.validate()
    pcm = process_pcm(decode_to_pcm(source, opts, ffmpeg), opts)
    encoded = adpcm.encode(pcm)
    if not 1 <= len(encoded) <= adpcm.MAX_BYTES:
        raise AudioError("Converted sound does not fit the 80,000-byte slot")
    return Converted(encoded, pcm, opts)


def wav_bytes(pcm: bytes, sample_rate: int = adpcm.SAMPLE_RATE) -> bytes:
    """Wrap 16-bit mono PCM in a WAV header (for previews)."""
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16, b"data", len(pcm),
    )
    return header + pcm


def preview_wav(adpcm_bytes: bytes) -> bytes:
    """What the doorbell will actually play: ADPCM decoded back to PCM."""
    return wav_bytes(adpcm.decode(adpcm_bytes))
