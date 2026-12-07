"""Offline text-to-speech chimes using Piper (preferred) or eSpeak NG.

Text is passed on stdin, never as a command-line argument.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .audio import AudioError, AudioOptions, Converted, convert_file

MAX_TEXT = 300


@dataclass
class TTSSettings:
    engine: str = "auto"  # auto | piper | espeak
    piper_bin: str | None = None
    piper_model: str | None = None  # path to a .onnx voice
    espeak_bin: str | None = None
    espeak_voice: str = "en-us"
    espeak_speed: int = 150


def available(settings: TTSSettings) -> list[str]:
    engines = []
    if (settings.piper_bin or shutil.which("piper")) and settings.piper_model:
        engines.append("piper")
    if settings.espeak_bin or shutil.which("espeak-ng") or shutil.which("espeak"):
        engines.append("espeak")
    return engines


def synthesize_wav(text: str, settings: TTSSettings, out: Path, voice: str | None = None) -> str:
    text = " ".join(text.split())
    if not 1 <= len(text) <= MAX_TEXT:
        raise AudioError(f"Text must be 1–{MAX_TEXT} characters")
    engines = available(settings)
    engine = settings.engine
    if engine == "auto":
        if not engines:
            raise AudioError("No TTS engine found. Install espeak-ng, or piper plus a voice model.")
        engine = engines[0]
    elif engine not in engines:
        raise AudioError(f"TTS engine '{engine}' is not installed or not configured")

    if engine == "piper":
        model = voice if voice and voice.endswith(".onnx") else settings.piper_model
        cmd = [settings.piper_bin or shutil.which("piper"), "--model", str(model), "--output_file", str(out)]
    else:
        binary = settings.espeak_bin or shutil.which("espeak-ng") or shutil.which("espeak")
        cmd = [binary, "-v", voice or settings.espeak_voice, "-s", str(settings.espeak_speed), "-w", str(out), "--stdin"]
    result = subprocess.run(cmd, input=text.encode(), capture_output=True, timeout=120, check=False)
    if result.returncode or not out.exists() or out.stat().st_size < 64:
        raise AudioError(f"TTS failed: {result.stderr.decode(errors='replace').strip()[:200]}")
    return engine


def synthesize(text: str, settings: TTSSettings, opts: AudioOptions | None = None,
               ffmpeg: str | None = None, voice: str | None = None) -> tuple[Converted, str]:
    opts = opts or AudioOptions(normalize="peak", eq="voice", trim_silence=True, fade_out=0.1)
    with tempfile.TemporaryDirectory(prefix="dbs-tts-") as tmp:
        wav = Path(tmp) / "speech.wav"
        engine = synthesize_wav(text, settings, wav, voice)
        return convert_file(wav, opts, ffmpeg), engine
