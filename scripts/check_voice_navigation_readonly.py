"""Check local DCM navigation on existing data without sending mutation requests."""
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", headless=True)
        page = browser.new_page()
        def restrict(route):
            request = route.request
            url = urlsplit(request.url)
            allowed = {"/", "/api/v1/config/domains", "/api/v1/search"}
            if request.method == "GET" and url.scheme == "http" and url.netloc == "127.0.0.1:8070" and url.path in allowed:
                route.continue_()
            else:
                route.abort()
        page.route("**/*", restrict)
        page.goto("http://127.0.0.1:8070/", wait_until="domcontentloaded")
        page.wait_for_function("typeof handleExactVoiceNavigation === 'function' && currentRecords.length > 0", timeout=15000)
        result = page.evaluate("""async () => {
          const index = currentRecords.findIndex(r => mediaPartsOf(r.id).length > 1);
          if (index < 0) return {status:'no_item_with_multiple_files', records:currentRecords.length};
          voiceRecordIndex = index;
          const parts = mediaPartsOf(currentRecords[index].id);
          await handleMediaVoice('פתח את הפריט');
          if (!mediaStageOpen || mediaStageIndex !== parts[0].index) throw Error('open failed');
          await handleMediaVoice('הצג את הבא');
          if (voiceRecordIndex !== index || mediaStageIndex !== parts[1].index) throw Error('file next failed');
          await handleMediaVoice('הצג את הקודם');
          if (voiceRecordIndex !== index || mediaStageIndex !== parts[0].index) throw Error('file previous failed');
          await handleMediaVoice('אל תציג את הבא');
          if (voiceRecordIndex !== index || mediaStageIndex !== parts[0].index) throw Error('negation moved');
          return {status:'passed', records:currentRecords.length};
        }""")
        print(result)
        browser.close()


if __name__ == "__main__":
    main()
