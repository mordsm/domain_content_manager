"""Exercise local voice UI with a consented clip and existing DCM records, read-only."""
import base64
import secrets
import http.client
import argparse
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

from faster_whisper import WhisperModel
from playwright.sync_api import sync_playwright
from intelligent_router.dcm_local import LocalDCMVoice
from intelligent_router.dcm_transport import create_server
from intelligent_router.dcm_voice_sandbox import PHRASES
from intelligent_router.speech import FasterWhisper


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--topic", action="store_true", help="Test navigation to the recorded topic")
    args = parser.parse_args()
    clip = Path.home() / "Downloads" / ("עבור לנושא תזונה.mp4" if args.topic else "פתח את הפריט.mp4")
    model_path = Path.home() / ".cache/huggingface/hub/models--Systran--faster-whisper-base/snapshots/ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66"
    model = WhisperModel(str(model_path), device="cpu", compute_type="int8", local_files_only=True)
    class Transcriber:
        last = None
        nutrition_in_prompt = False
        retry_nutrition = False
        retry_count = 0
        def transcribe_for_actions(self, audio, *, language, actions, vocabulary=(), context_mode="default"):
            prompt = "נושאים: " if context_mode == "topics" else "פקודות ניווט: " + ", ".join(PHRASES[key] for key in sorted(actions))
            if vocabulary:
                prompt = (prompt + ("" if context_mode == "topics" else ". שמות זמינים: ") + ", ".join(vocabulary))[:1000]
            self.nutrition_in_prompt = "תזונה" in prompt
            if context_mode == "topics":
                self.retry_nutrition = "תזונה" in vocabulary
                self.retry_count = len(vocabulary)
            self.last = FasterWhisper(model, initial_prompt=prompt).transcribe(audio, language=language)
            return self.last
    transcriber = Transcriber()
    token = secrets.token_urlsafe(32)
    server = create_server(LocalDCMVoice(transcriber), token, port=0)
    checks = []
    parent = server.RequestHandlerClass
    class InstrumentedHandler(parent):
        def do_OPTIONS(self):
            checks.append((self.valid_origin(), "preflight", self.path))
            super().do_OPTIONS()
        def do_POST(self):
            checks.append((self.valid_origin(), self.headers.get("X-Voice-Token") == token, self.path))
            super().do_POST()
    server.RequestHandlerClass = InstrumentedHandler
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request("OPTIONS", "/proposal", headers={"Origin": "http://127.0.0.1:8070"})
        probe = connection.getresponse()
        if probe.status != 204:
            raise RuntimeError("local voice preflight failed")
        probe.read()
        connection.close()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="msedge", headless=True)
            page = browser.new_page()
            voice_responses = []
            page_errors = []
            console_errors = []
            page.on("console", lambda message: console_errors.append(message.text) if message.type == "error" else None)
            request_failures = []
            voice_requests = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on("requestfailed", lambda request: request_failures.append((urlsplit(request.url).netloc, urlsplit(request.url).path, request.failure))
                    if urlsplit(request.url).netloc == "127.0.0.1:8769" else None)
            page.on("response", lambda response: voice_responses.append((urlsplit(response.url).path, response.status))
                    if urlsplit(response.url).netloc == "127.0.0.1:8769" else None)
            def restrict(route):
                request = route.request
                url = urlsplit(request.url)
                if url.netloc == "127.0.0.1:8769":
                    voice_requests.append((request.method, url.path))
                ui = url.netloc == "127.0.0.1:8070" and request.method == "GET" and url.path in {"/", "/api/v1/config/domains", "/api/v1/search"}
                voice = url.netloc == "127.0.0.1:8769" and request.method in {"POST", "OPTIONS"} and url.path in {"/proposal", "/confirm"}
                if url.scheme == "http" and (ui or voice):
                    if voice:
                        route.continue_(url=request.url.replace("127.0.0.1:8769", f"127.0.0.1:{server.server_port}"))
                    else:
                        route.continue_()
                else:
                    route.abort()
            page.route("**/*", restrict)
            def handle_dialog(dialog):
                if dialog.type == "prompt":
                    lines = dialog.message.splitlines()
                    option = next((line.split(".", 1)[0] for line in lines
                                   if ". " in line and line.split(". ", 1)[1] == "דיאטה"), None)
                    if option is None:
                        dialog.dismiss()
                    else:
                        dialog.accept(option)
                else:
                    dialog.accept()
            page.on("dialog", handle_dialog)
            page.goto("http://127.0.0.1:8070/", wait_until="domcontentloaded")
            page.wait_for_function("currentRecords.length > 0 && typeof runLocalVoicePilot === 'function'", timeout=15000)
            result = page.evaluate("""async ({token, audio, topic}) => {
              const index = currentRecords.findIndex(r => mediaPartsOf(r.id).length > 0);
              if (index < 0) return 'no_record_with_media';
              voiceRecordIndex = index;
              const target = mediaPartsOf(currentRecords[index].id)[0].index;
              localVoiceToken = token;
              const bytes = Uint8Array.from(atob(audio), c => c.charCodeAt(0));
              Object.defineProperty(navigator, 'mediaDevices', {configurable:true, value:{getUserMedia:async()=>({getTracks:()=>[]})}});
              window.MediaRecorder = class {
                constructor() { this.mimeType='audio/mp4'; }
                start() { this.ondataavailable({data:new Blob([bytes], {type:'audio/mp4'})}); }
                stop() { this.onstop(); }
              };
              await runLocalVoicePilot();
              const passed = topic ? currentDomain === 'diet' : mediaStageOpen && mediaStageIndex === target;
              return passed ? 'passed' : 'action_not_applied:' + (document.getElementById('siteVoiceStatus')?.textContent || '');
            }""", {"token": token, "audio": base64.b64encode(clip.read_bytes()).decode(), "topic": args.topic})
            print("local voice UI:", result)
            if result != "passed":
                print("transcript:", transcriber.last)
                if args.topic:
                    print("topic present in prompt:", transcriber.nutrition_in_prompt)
                    print("topic among retry candidates:", transcriber.retry_nutrition, "candidate count:", transcriber.retry_count)
                print("voice response statuses:", voice_responses)
                print("page errors:", page_errors)
                print("pilot error:", page.evaluate("window.__pilotError || null"))
                print("voice request failures:", request_failures)
                print("voice requests:", voice_requests)
                print("console errors:", console_errors)
                print("transport checks:", checks)
            browser.close()
            if result != "passed":
                raise SystemExit(1)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


if __name__ == "__main__":
    main()
