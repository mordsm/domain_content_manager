"""Check that a secondary transcription cannot override the primary result."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_primary_transcript_is_used_even_when_alternative_is_a_command():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    page = (Path(__file__).parents[1] / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    start = page.index("                recognition.onresult =")
    callback = page[start:page.index("                recognition.onerror =", start)]
    program = """
let recognition={}, voicePausedForSpeech=false, siteVoiceAudio=null, selected=null;
function scheduleVoiceForget() {} function handleMediaVoice(text) { selected=text; }
""" + callback + """
recognition.onresult({results:[[{transcript:'אל תעבור לשלב הבא'}, {transcript:'השלב הבא'}]]});
if (selected !== 'אל תעבור לשלב הבא') throw Error('secondary transcript selected');
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
