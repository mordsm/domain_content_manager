"""Test actual DCM navigation functions in a synthetic browser state."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_item_and_file_navigation_do_not_cross_boundaries():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    page = (Path(__file__).parents[1] / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    start = page.index("        function handleExactVoiceNavigation(")
    function = page[start:page.index("        function syncDomainTabs(", start)]
    program = """
let voiceRecordIndex=0, mediaStageOpen=false, mediaStageIndex=0, voiceBrowsingItems=false, status='';
const currentRecords=[{id:'a',title:'A'}, {id:'b',title:'B'}];
function setMediaVoiceStatus(s) { status=s; }
function highlightVoiceRecord() {}
function mediaPartsOf(id) { return id === 'a' ? [{index:0},{index:1}] : [{index:2}]; }
function openMediaStage(index) { mediaStageOpen=true; mediaStageIndex=index; }
function closeMediaStage() { mediaStageOpen=false; }
function openFocusedRecord() { openMediaStage(mediaPartsOf(currentRecords[voiceRecordIndex].id)[0].index); }
""" + function + """
function check(ok) { if (!ok) throw Error('unexpected navigation'); }
check(handleExactVoiceNavigation('הצג את הבא') && !mediaStageOpen);
check(handleExactVoiceNavigation('פתח את הפריט') && mediaStageIndex===0);
check(handleExactVoiceNavigation('הצג את הבא') && mediaStageIndex===1 && voiceRecordIndex===0);
check(handleExactVoiceNavigation('הצג את הבא') && mediaStageIndex===1 && voiceRecordIndex===0);
check(handleExactVoiceNavigation('הפריט הבא') && voiceRecordIndex===1 && mediaStageIndex===2);
check(handleExactVoiceNavigation('הפריט הבא') && voiceRecordIndex===1);
check(handleExactVoiceNavigation('הפריט הקודם') && voiceRecordIndex===0 && mediaStageIndex===0);
check(!handleExactVoiceNavigation('פקודה אחרת'));
"""
    result = subprocess.run([node, "-e", program], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
