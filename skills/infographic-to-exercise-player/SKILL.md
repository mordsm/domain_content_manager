---
name: infographic-to-exercise-player
description: Convert exercise infographics into a reusable timed HTML exercise player with Hebrew instructions and visual assets.
---
# Workflow
1. Inspect the uploaded image visually. Identify each numbered exercise, reading order, labels, repetitions and transitions. Record missing or ambiguous cells. Never claim reconstructed content was visible. Ask for the complete source when exact recovery is essential; otherwise label proposed additions.
2. Produce routine.json as an array of objects: id (unique integer), title (Hebrew), english (source label), instructions (setup, movement, breathing, common mistakes and safe modification), seconds (default 30), source (visible or proposed), images (array of relative paths or data URLs). Preserve original numbering and repetitions; explicitly resolve any conflict between repetitions and duration.
3. If image generation is available, generate realistic consistent instructor illustrations for each distinct pose, using at least two ordered frames for dynamic exercises. Inspect anatomy and compare with source; regenerate incorrect poses. Never invent image paths. If unavailable, crop original cells and clearly label fallback; do not call these realistic. For unknown poses without verified assets use text only. Avoid unsafe exercise claims.
4. Reuse exercise-player.js unchanged unless a feature requires modification. Generate standalone HTML by embedding JS and JSON, plus separate reusable component and data files. For external assets bundle all files and use relative URLs. No network dependency for basic playback.
5. Validate unique IDs, ordering, all asset paths, source flags, mobile layout, start/pause/resume, next/previous, last-step completion, timer and optional Hebrew speech. Report tests actually run and limitations. Provide a ZIP and standalone HTML. Do not claim installation into any host unless verified.
# Integration
Use `<script src="exercise-player.js"></script><exercise-player src="routine.json"></exercise-player>` on an HTTP server, or assign the array to `element.exercises` directly. Local file fetch may be blocked; use the standalone demo instead.
# Acceptance
Every visible exercise represented, missing items explicitly marked, current pose large, remaining sequence scrollable, default 30 seconds, manual controls, Hebrew instructions, no auto-start. Generated images are checked for pose fidelity. If timing is not suitable for a difficult pose, allow skipping or resting.
