"""Exercise local voice UI decisions without a microphone or live records."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_voice_pilot_confirms_and_cancels_if_screen_changes():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    page = (Path(__file__).parents[1] / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    start = page.index("        let localVoiceToken =")
    ui = page[start:page.index("        function handleExactVoiceNavigation(", start)]
    script = """
let currentRecords=[{id:'a'}], voiceRecordIndex=0, mediaStageOpen=false, mediaStageIndex=0;
let currentDomain='all', currentSubTopic='all', executed=0, allow=true, mutate=false, stopped=0, legacy=false, retries=0;
const domainConfig={}, DOMAIN_SPOKEN={}; function normalizeVoice(text) { return String(text || '').trim().toLowerCase(); }
const location={origin:'http://127.0.0.1:8070'}, document={hasFocus:()=>true};
function mediaPartsOf() { return [{index:0,url:'one'}]; }
function setMediaVoiceStatus() {} function prompt() { return 'x'.repeat(32); }
function confirm() { return allow; } function handleExactVoiceNavigation() { executed++; }
const navigator={mediaDevices:{getUserMedia:async()=>({getTracks:()=>[{stop:()=>stopped++}]})}};
class MediaRecorder { constructor() { this.mimeType='audio/webm'; }
 start() { this.ondataavailable({data:new Blob(['audio'])}); }
 stop() { this.onstop(); } }
function setTimeout(fn) { fn(); }
async function fetch(url, options) {
 if (url.endsWith('/proposal')) {
   const body=JSON.parse(options.body);
   if (legacy && 'vocabulary' in body) { retries++; return {ok:false,status:400}; }
   return {ok:true,json:async()=>({transcript:'פתח את הפריט',response:{status:'action',request_id:'r',action:{id:'item.open'}}})};
 }
 if (mutate) currentRecords.push({id:'b'});
 return {ok:true,json:async()=>({action:{id:'item.open'}})};
}
""" + ui + """
(async()=>{
 await runLocalVoicePilot(); if (executed!==1 || stopped!==1) throw Error('approved action failed');
 allow=false; await runLocalVoicePilot(); if (executed!==1 || stopped!==2) throw Error('cancel failed');
 allow=true; mutate=true; await runLocalVoicePilot(); if (executed!==1 || stopped!==3) throw Error('stale screen acted');
 mutate=false; legacy=true; await runLocalVoicePilot(); if (executed!==2 || retries!==1 || stopped!==4) throw Error('legacy fallback failed');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr


def test_fullscreen_actions_follow_the_current_view():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    page = (Path(__file__).parents[1] / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    start = page.index("        let localVoiceToken =")
    ui = page[start:page.index("        async function runLocalVoicePilot()", start)]
    script = """
let currentRecords=[{id:'a'}], voiceRecordIndex=0, mediaStageOpen=true, mediaStageIndex=0;
let currentDomain='all', currentSubTopic='all';
const domainConfig={}, DOMAIN_SPOKEN={}; function normalizeVoice(text) { return String(text || '').trim().toLowerCase(); }
const stage={}, document={fullscreenElement:null,getElementById:()=>stage};
function mediaPartsOf() { return [{index:0,url:'one'}]; }
""" + ui + """
if (!localVoiceContext().actions.includes('view.fullscreen')) throw Error('open unavailable');
document.fullscreenElement=stage;
if (!localVoiceContext().actions.includes('view.exit_fullscreen') || localVoiceContext().actions.includes('view.fullscreen')) throw Error('exit unavailable');
document.fullscreenElement={};
if (localVoiceContext().actions.includes('view.exit_fullscreen')) throw Error('unrelated fullscreen accepted');
"""
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr


def test_topic_matching_rejects_ambiguous_and_unknown_names():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    page = (Path(__file__).parents[1] / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    start = page.index("        function resolveLocalTopic(")
    function = page[start:page.index("        function localVoiceContext(", start)]
    script = """
let currentDomain='health';
const domainConfig={health:{label_he:'בריאות',sub_topics:{one:{label_he:'תוספים',keywords:['ויטמינים']},two:{label_he:'מזון',keywords:['ויטמינים']}}},diet:{label_he:'תזונה'}};
const DOMAIN_SPOKEN={diet:['אוכל']};
function normalizeVoice(text) { return String(text || '').trim().toLowerCase(); }
""" + function + """
if (resolveLocalTopic('topic.open','תזונה').key !== 'diet') throw Error('domain not found');
if (resolveLocalTopic('topic.open','אוכל').key !== 'diet') throw Error('alias not found');
if (resolveLocalTopic('subtopic.open','ויטמינים') !== null) throw Error('ambiguous match accepted');
if (resolveLocalTopic('topic.open','unknown') !== null) throw Error('unknown match accepted');
"""
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr


def test_topic_retry_cannot_change_action_kind():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    page = (Path(__file__).parents[1] / "app" / "templates" / "index.html").read_text(encoding="utf-8")
    start = page.index("        let localVoiceToken =")
    ui = page[start:page.index("        function handleExactVoiceNavigation(", start)]
    script = """
let currentRecords=[], voiceRecordIndex=0, mediaStageOpen=false, mediaStageIndex=0;
let currentDomain='health', currentSubTopic='all', calls=0, confirms=0, executed=0;
const domainConfig={health:{label_he:'Health',sub_topics:{food:{label_he:'Food'}}}, diet:{label_he:'Diet'}};
const DOMAIN_SPOKEN={};
function normalizeVoice(s) { return String(s || '').trim().toLowerCase(); }
function editDistance() { return 1; }
const location={origin:'http://127.0.0.1:8070'}, document={hasFocus:()=>true};
function mediaPartsOf() { return []; } function setMediaVoiceStatus() {}
function prompt() { return 'x'.repeat(32); } function confirm() { confirms++; return true; }
async function chooseMediaSubTopic() { executed++; }
const navigator={mediaDevices:{getUserMedia:async()=>({getTracks:()=>[{stop(){}}]})}};
class MediaRecorder { constructor(){this.mimeType='audio/webm';} start(){this.ondataavailable({data:new Blob(['audio'])});} stop(){this.onstop();} }
function setTimeout(fn) { fn(); }
async function fetch(url) {
 if (!url.endsWith('/proposal')) throw Error('unexpected confirmation');
 calls++;
 return {ok:true,json:async()=>({transcript:'test',response:{status:'action',request_id:'r',action:calls===1?
  {id:'topic.open',parameters:{query:'dite'}}:{id:'subtopic.open',parameters:{query:'Food'}}}})};
}
""" + ui + """
(async()=>{ await runLocalVoicePilot(); if(calls!==2 || confirms || executed) throw Error('retry changed action kind'); })()
.catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr


def test_unrecognized_topic_requires_choice_and_confirmation():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js is required')
    page = (Path(__file__).parents[1] / 'app' / 'templates' / 'index.html').read_text(encoding='utf-8')
    start = page.index('        let localVoiceToken =')
    ui = page[start:page.index('        function handleExactVoiceNavigation(', start)]
    script = """
let currentRecords=[], voiceRecordIndex=0, mediaStageOpen=false, mediaStageIndex=0;
let currentDomain='all', currentSubTopic='all', choice='2', accept=true, stale=false, selected=[], confirms=0;
const domainConfig={health:{label_he:'Health'},diet:{label_he:'Diet'}}, DOMAIN_SPOKEN={};
function normalizeVoice(s){return String(s || '').trim().toLowerCase();}
function editDistance(){return 99;}
const location={origin:'http://127.0.0.1:8070'}, document={hasFocus:()=>true};
function mediaPartsOf(){return [];} function setMediaVoiceStatus(){}
let prompted=0; function prompt(){return prompted++===0?'x'.repeat(32):choice;}
function confirm(text){confirms++; if (!text.includes('Diet')) throw Error('choice missing from confirmation'); if(stale) currentSubTopic='changed'; return accept;}
async function chooseMediaDomain(key){selected.push(key);}
const navigator={mediaDevices:{getUserMedia:async()=>({getTracks:()=>[{stop(){}}]})}};
class MediaRecorder {constructor(){this.mimeType='audio/webm';} start(){this.ondataavailable({data:new Blob(['audio'])});} stop(){this.onstop();}}
function setTimeout(fn){fn();}
async function fetch(url){
 if(url.endsWith('/proposal')) return {ok:true,json:async()=>({transcript:'unknown',response:{status:'action',request_id:'r',action:{id:'topic.open',parameters:{query:'unknown'}}}})};
 return {ok:true,json:async()=>({action:{id:'topic.open',parameters:{query:'unknown'}}})};
}
""" + ui + """
(async()=>{
 await runLocalVoicePilot(); if(selected.join()!=='diet' || confirms!==1) throw Error('choice failed');
 choice=null; await runLocalVoicePilot(); if(selected.length!==1 || confirms!==1) throw Error('cancel failed');
 choice='3'; await runLocalVoicePilot(); if(selected.length!==1 || confirms!==1) throw Error('invalid choice accepted');
 choice='2'; accept=false; await runLocalVoicePilot(); if(selected.length!==1) throw Error('confirmation ignored');
 accept=true; stale=true; await runLocalVoicePilot(); if(selected.length!==1) throw Error('stale choice applied');
})().catch(e=>{console.error(e);process.exit(1)});
"""
    result = subprocess.run([node, '-e', script], capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0, result.stderr
