"""Hebrew speech.

Hila is a neural female Hebrew voice (Microsoft he-IL-HilaNeural). She is the
default because the local Piper Noa voice is less clear. Noa remains the
offline fallback when Hila cannot be reached.
"""

import os
import re
import subprocess
import tempfile
from pathlib import Path

CHEF_PYTHON = Path(r"C:\workspace\chef_mind\.venv\Scripts\python.exe")
NOA_MODEL = Path(r"C:\workspace\chef_mind\.runtime\local-speech\he_IL-noa-medium.onnx")
_CACHE: dict[str, bytes] = {}
_HELPER = r"""
import re
import sys
import wave
from pathlib import Path
from piper import PiperVoice


def spoken_numbers(text):
    try:
        from num2words import num2words
    except ImportError:
        return text
    text = re.sub(
        r"(?<![\d.-])(\d+(?:\.\d+)?)\s*[\u2013-]\s*(\d+(?:\.\d+)?)(?![\d.])",
        r"\1 עד \2",
        text,
    )
    return re.sub(r"-?\d+(?:\.\d+)?", lambda match: num2words(match[0], lang="he"), text)


voice = PiperVoice.load(Path(sys.argv[1]))
text = spoken_numbers(sys.stdin.buffer.read().decode("utf-8").strip())
with wave.open(sys.argv[2], "wb") as wav:
    voice.synthesize_wav(text, wav)
"""


HILA_VOICE = "he-IL-HilaNeural"


def _allow_edge_tts_import() -> None:
    """This Python build aborts inside ssl.create_default_context.

    aiohttp calls that while importing. A context built with load_default_certs
    works, so speech uses that before edge-tts is imported.
    """
    import ssl

    if getattr(ssl, "_dcm_safe_default_context", False):
        return

    def _safe_default_context(*_args, **_kwargs):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_default_certs()
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
        return context

    ssl.create_default_context = _safe_default_context
    ssl._dcm_safe_default_context = True


def synthesize_hila(text: str) -> bytes | None:
    spoken = " ".join((text or "").split())
    if not spoken:
        return None
    cache_key = f"hila:{spoken}"
    if cache_key in _CACHE:
        return _CACHE[cache_key]
    try:
        import asyncio

        _allow_edge_tts_import()
        import edge_tts
    except ImportError:
        return None
    fd, name = tempfile.mkstemp(prefix="hila-", suffix=".mp3")
    os.close(fd)
    path = Path(name)
    try:
        async def _save() -> None:
            await edge_tts.Communicate(spoken, HILA_VOICE).save(str(path))

        asyncio.run(_save())
        data = path.read_bytes() if path.is_file() else b""
    except (OSError, RuntimeError, Exception):
        return None
    finally:
        path.unlink(missing_ok=True)
    if len(data) < 64:
        return None
    _CACHE[cache_key] = data
    while len(_CACHE) > 24:
        _CACHE.pop(next(iter(_CACHE)))
    return data


def synthesize_speech(text: str) -> tuple[bytes | None, str]:
    hila = synthesize_hila(text)
    if hila:
        return hila, "audio/mpeg"
    noa = synthesize_noa(text)
    if noa:
        return noa, "audio/wav"
    return None, "audio/wav"


def synthesize_noa(text: str) -> bytes | None:
    spoken = " ".join((text or "").split())
    if not spoken or not CHEF_PYTHON.exists() or not NOA_MODEL.exists():
        return None
    if spoken in _CACHE:
        return _CACHE[spoken]
    fd, name = tempfile.mkstemp(prefix="noa-", suffix=".wav")
    os.close(fd)
    path = Path(name)
    try:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        completed = subprocess.run(
            [str(CHEF_PYTHON), "-c", _HELPER, str(NOA_MODEL), str(path)],
            input=spoken.encode("utf-8"),
            capture_output=True,
            timeout=90,
            check=False,
            env=env,
        )
        data = path.read_bytes() if path.is_file() else b""
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        path.unlink(missing_ok=True)
    if completed.returncode != 0 or not data.startswith(b"RIFF"):
        return None
    _CACHE[spoken] = data
    while len(_CACHE) > 24:
        _CACHE.pop(next(iter(_CACHE)))
    return data
