"""Exercise the actual browser voice handler without opening the live app."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_negated_speech_does_not_navigate():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the browser-handler test")
    page = (Path(__file__).parents[1] / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    normalize = page[page.index("        function normalizeVoice("):page.index("        function isImageUrl(")]
    matcher = page[page.index("        const VOICE_COMMANDS ="):page.index("        let voiceOptionsOnly =")]
    handler = page[page.index("        async function handleMediaVoice("):page.index("        document.addEventListener('keydown'", page.index("        async function handleMediaVoice("))]
    program = """
let voicePausedForSpeech=false, siteVoiceAudio=null, voicePendingChoice=null, voiceBrowsingItems=true;
let moved=0, status='', exact=0;
function stopSpokenAudio() {} function setMediaVoiceStatus(s) { status=s; }
function scheduleVoiceForget() {} function choicesAreOpen() { return false; }
function advanceVoice(delta) { moved += delta; }
function handleExactVoiceNavigation(s) { if (s === 'הצג את הבא') { exact++; return true; } return false; }
""" + normalize + matcher + handler + """
(async () => {
  for (const phrase of ['אל תעבור לפריט הבא', 'לא הבא', 'בלי הבא', "don't go next"]) {
    await handleMediaVoice(phrase);
    if (moved !== 0 || !status.includes('לא בוצעה פעולה')) throw new Error('negation moved');
  }
  await handleMediaVoice('הבא');
  if (moved !== 1) throw new Error('normal next stopped working');
  voicePendingChoice=[1,2];
  await handleMediaVoice('הצג את הבא');
  if (moved !== 1 || exact !== 1 || voicePendingChoice !== null) throw new Error('exact command not isolated');
})().catch(error => { console.error(error); process.exit(1); });
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
