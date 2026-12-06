# SESSION HANDOFF — Domain Content Manager & LLM Wiki (Visual Books v1.0)

## Current State — 2026-12-01

- 2026-12-02: Local voice UI can propose domain/subtopic selection through router snapshot 1.2 with exact, unique matching against config labels, aliases and current subtopic keywords; unknown/ambiguous names are rejected and confirmation binds the exact parameters. Local prompt includes bounded topic vocabulary. Browser check on existing “עבור לנושא תזונה” audio failed safely: transcript was “עבור לנושא את זונה”; no topic was changed. Older running voice service is not restarted; UI falls back to its old item/file contract, and topic use requires restarting it. Focused tests: 7 passed. No general suite or live-data mutation. See router handoff.

- 2026-12-02 continuation: User reported the local microphone pilot worked; details not independently observed. The local voice button now offers fullscreen and exit only when the media stage supports them, includes fullscreen in its state snapshot, and reports browser denial of fullscreen. Four focused UI/router tests passed; real browser fullscreen with a voice turn is unverified and can be denied due to user-activation rules. No broad suite run; still not production-ready.

- 2026-12-02: Added optional `פקודה מקומית (ניסוי)` UI button for the router's separate loopback transcription service. It records only after a click and microphone permission, shows transcript/action for confirmation, and checks visible state and tab focus before restricted item/file navigation. `scripts/check_local_voice_readonly.py` passed against real local DCM records using an existing consented clip, real local Whisper/transport and a mocked microphone; non-allowlisted requests were blocked and no data writes occurred. UI, transport and local router focused tests passed (4). Physical microphone remains untested. The service key is generated per session by `intelligent_router/start_dcm_voice.ps1`; do not store keys. Existing DCM endpoints lack an established authentication boundary; not production-ready. UI template is served from disk and can change on refresh; no restart performed. See router handoff for limitations.

- Changed the browser speech callback to use the primary recognition transcript instead of searching alternatives for a command-shaped phrase. This prevents a secondary alternative from overriding a negation in the primary transcript; it does not establish transcription accuracy or prevent errors in the primary transcript. `tests/test_voice_recognition_selection.py` passed with Node, `--noconftest` and the Chef virtualenv. No broad suite run per user request; no microphone or browser speech provider tested.
- Pilot remains incomplete: local Whisper and Intelligent Router are not connected to the live DCM UI, the existing browser speech provider and privacy are unverified, and DCM endpoints have no established authentication boundary. Existing local server reads the UI template from disk, so edits may affect served pages on reload; no server restart performed.
- Existing DCM test conftest creates/drops tables using the configured engine; do not run it against live data. Pre-existing uncommitted changes and the historical handoff below are preserved. Next: implement a protected local transcription/router boundary and test it on isolated fixtures before using real data.

**Updated:** 2026-11-30  
**Repositories:**
- `c:\workspace\domain_content_manager` (`http://127.0.0.1:8070`)
- `c:\workspace\llm_wiki`

## Completed in This Session
1. **Visual Books & Normalized Infographics (Phases 1–6):**
   - Added non-destructive normalized entities in `app/db/models.py`: `Infographic`, `ItemInfographic`, `InfographicAnalysis`, `Book`, `Chapter`, `BookEntry`, `KnowledgeGap`, `ChangeSet`, `BookRevisionHistory`, `UserReadingState`.
   - Automatically normalized all 129 existing infographics from `ContentRecord` into `Infographic` and `ItemInfographic`.
   - Implemented `app/domain/visual_books.py` and all Section 9 endpoints in `app/api/routes.py`.
2. **UI & Voice Enhancements in `app/templates/index.html`:**
   - Added primary view switcher (`🖼️ תצוגת גלריה`, `📖 תצוגת ספר ויזואלי`, `✅ מרכז הצעות ואישורים`) and standalone/embedded toggle (`🖥️ מצב ספר פנוי`).
   - Added `#createBookModal` and `#assignInfographicModal` for creating/auto-building books and assigning infographics.
   - Voice assistant recognizes **"מסך מלא"** / **"סגור מסך מלא"** to display the active infographic at maximum screen size.
   - Book pages render at full US Letter size (`min-width: 816px; min-height: 1056px`), and the left column for Knowledge Gaps & Wiki Context opens on demand as a Popup (`#bookGapsPopupModal`).
   - Added support for attaching text files (`.txt`, `.md`, `.csv`, `.json`, `.rtf`, `.log`) to infographic items (in Capture, Edit Modal, and Detail Modal) and displaying them in a maximal Left-Side Text Popup (`#textFileLeftPopup`).
3. **LLM Wiki Live Integration:**
   - Added `c:\workspace\llm_wiki\app\services\visual_books_bridge.py`, endpoints in `app/api/routes.py`, and the `📘 ספרים ויזואליים (Visual Books)` tab in `app/api/templates/index.html`.
4. **Tests:**
   - All 59 tests (`tests/test_visual_books.py` + full test suite) pass.
