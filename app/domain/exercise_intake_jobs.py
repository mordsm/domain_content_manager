"""Autonomous background infographic-to-exercise-player jobs for Domain Content Manager.

Lets DCM users upload any exercise infographic image and autonomously:
1. Extract Hebrew exercises + canonical dedup keys via OpenAI Vision (`gpt-4o`)
2. Generate realistic looping animated GIFs via `gpt-image-2` (with automatic
   left/right vs top/bottom diptych split detection)
3. Save a validated local DCM draft (`data/exercise_drafts/<draft_id>/`) AND
   sync the draft into LLM-Wiki SSOT (`status: draft`, requiring explicit review)
4. Track live progress via thread-safe job polling (`/api/v1/intake/infographic-to-exercise-player/jobs/{job_id}`)
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, Thread
from typing import Any, Callable, Dict, List, Optional
from urllib.request import Request, urlopen

from app.config import settings
from app.domain.exercise_intake import (
    ExerciseIntakeService,
    _detect_image_ext,
    _safe_slug,
    exercise_intake_service,
)

VISION_MODEL_DEFAULT = "gpt-4o"
IMAGE_MODEL_DEFAULT = "gpt-image-2"

_GIF_SUBPROCESS_HELPER = r"""
import io, json, sys
from pathlib import Path
from PIL import Image, ImageChops, ImageStat

src_path = Path(sys.argv[1])
dst_path = Path(sys.argv[2])
frame_ms = int(sys.argv[3]) if len(sys.argv) > 3 else 780

img = Image.open(src_path).convert("RGB")
w, h = img.size

def seam_score(im, orientation):
    g = im.convert("L")
    iw, ih = g.size
    if orientation == "vertical":
        band = g.crop((max(0, iw // 2 - max(4, iw // 40)), 0, min(iw, iw // 2 + max(4, iw // 40)), ih))
    else:
        band = g.crop((0, max(0, ih // 2 - max(4, ih // 40)), iw, min(ih, ih // 2 + max(4, ih // 40))))
    stat = ImageStat.Stat(band)
    return float(stat.mean[0]) - float(stat.stddev[0]) * 1.4

def trim_frame(frame):
    bg = Image.new("RGB", frame.size, (248, 248, 248))
    diff = ImageChops.difference(frame, bg).convert("L")
    bbox = diff.point(lambda p: 255 if p > 18 else 0).getbbox()
    if not bbox:
        return frame
    x0, y0, x1, y1 = bbox
    pad_x = max(12, int((x1 - x0) * 0.08))
    pad_y = max(12, int((y1 - y0) * 0.08))
    return frame.crop((max(0, x0 - pad_x), max(0, y0 - pad_y), min(frame.width, x1 + pad_x), min(frame.height, y1 + pad_y)))

v_score = seam_score(img, "vertical")
h_score = seam_score(img, "horizontal")
if h_score > v_score + 6.0:
    split_mode = "top_bottom"
    margin = max(6, int(h * 0.015))
    f1 = trim_frame(img.crop((0, 0, w, max(1, h // 2 - margin))))
    f2 = trim_frame(img.crop((0, min(h - 1, h // 2 + margin), w, h)))
else:
    split_mode = "left_right"
    margin = max(6, int(w * 0.015))
    f1 = trim_frame(img.crop((0, 0, max(1, w // 2 - margin), h)))
    f2 = trim_frame(img.crop((min(w - 1, w // 2 + margin), 0, w, h)))

target_w = 480
target_h = max(320, min(480, int(max(f1.height / max(1, f1.width), f2.height / max(1, f2.width)) * target_w)))
out_frames = []
for f in (f1, f2):
    scale = min((target_w - 24) / max(1, f.width), (target_h - 24) / max(1, f.height))
    nw, nh = max(1, int(f.width * scale)), max(1, int(f.height * scale))
    resized = f.resize((nw, nh), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_w, target_h), (248, 248, 248))
    canvas.paste(resized, ((target_w - nw) // 2, (target_h - nh) // 2))
    out_frames.append(canvas.convert("P", palette=Image.Palette.ADAPTIVE, colors=128))

dst_path.parent.mkdir(parents=True, exist_ok=True)
out_frames[0].save(dst_path, format="GIF", save_all=True, append_images=out_frames[1:], duration=frame_ms, loop=0, optimize=True)
print(json.dumps({"split_mode": split_mode, "width": target_w, "height": target_h}))
"""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_dcm_openai_api_key() -> str:
    env_key = os.getenv("OPENAI_API_KEY", "").strip()
    if env_key:
        return env_key
    workspace_root = settings.BASE_DIR.parent
    for candidate in (
        settings.BASE_DIR / ".env",
        workspace_root / "self_manage" / ".env",
    ):
        if not candidate.is_file():
            continue
        for line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s.startswith("OPENAI_API_KEY="):
                val = s.split("=", 1)[1].strip().strip('"').strip("'")
                if val:
                    return val
    return ""


def _openai_post_json(path: str, payload: Dict[str, Any], *, api_key: str, timeout: float = 90.0) -> Dict[str, Any]:
    req = Request(
        f"https://api.openai.com/v1/{path.lstrip('/')}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_exercises_vision(
    source_bytes: bytes,
    *,
    api_key: str,
    preferred_title: Optional[str] = None,
    model: Optional[str] = None,
) -> Dict[str, Any]:
    ext = (_detect_image_ext(source_bytes) or ".jpg").lstrip(".")
    mime = "jpeg" if ext == "jpg" else ext
    data_url = f"data:image/{mime};base64," + base64.b64encode(source_bytes).decode("ascii")
    prompt = (
        "Inspect this exercise/workout/yoga infographic carefully and extract EVERY exercise step in order. "
        "Return ONLY valid JSON with this exact schema:\n"
        "{\n"
        '  "routine_slug": "short-ascii-slug",\n'
        '  "title_he": "כותרת ברורה בעברית לשגרה",\n'
        '  "exercises": [\n'
        "    {\n"
        '      "id": 1,\n'
        '      "title": "כותרת קצרה בעברית",\n'
        '      "english": "English exercise name",\n'
        '      "canonical_key": "short-ascii-pose-key",\n'
        '      "instructions": "הנחיה ברורה בעברית: עמדת מוצא, תנועה, נשימה, טעויות נפוצות והתאמה בטוחה.",\n'
        '      "seconds": 30,\n'
        '      "source": "visible",\n'
        '      "strenuous": false,\n'
        '      "frame1_en": "Detailed English visual description of the START position",\n'
        '      "frame2_en": "Detailed English visual description of the PEAK/END position"\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "Rules: mark cropped/missing/ambiguous cells as source='proposed'; reuse canonical_key for identical poses; "
        "keep instructions concise and natural in Hebrew."
    )
    if preferred_title:
        prompt += f"\nPreferred Hebrew title: {preferred_title}"
    res = _openai_post_json(
        "chat/completions",
        {
            "model": model or os.getenv("DCM_VISION_MODEL", VISION_MODEL_DEFAULT),
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url, "detail": "high"}},
                    ],
                }
            ],
            "max_tokens": 8000,
        },
        api_key=api_key,
        timeout=120.0,
    )
    return json.loads(res["choices"][0]["message"]["content"])


def _compile_diptych_to_gif(diptych_bytes: bytes, dest_gif: Path, *, frame_ms: int = 780) -> Dict[str, Any]:
    # 1. Try local PIL directly if installed
    try:
        from PIL import Image, ImageChops, ImageStat  # type: ignore
        import io as _io

        img = Image.open(_io.BytesIO(diptych_bytes)).convert("RGB")
        w, h = img.size

        def _seam(im, orientation: str) -> float:
            g = im.convert("L")
            iw, ih = g.size
            if orientation == "vertical":
                band = g.crop((max(0, iw // 2 - max(4, iw // 40)), 0, min(iw, iw // 2 + max(4, iw // 40)), ih))
            else:
                band = g.crop((0, max(0, ih // 2 - max(4, ih // 40)), iw, min(ih, ih // 2 + max(4, ih // 40))))
            st = ImageStat.Stat(band)
            return float(st.mean[0]) - float(st.stddev[0]) * 1.4

        def _trim(frame):
            bg = Image.new("RGB", frame.size, (248, 248, 248))
            diff = ImageChops.difference(frame, bg).convert("L")
            bbox = diff.point(lambda p: 255 if p > 18 else 0).getbbox()
            if not bbox:
                return frame
            x0, y0, x1, y1 = bbox
            px, py = max(12, int((x1 - x0) * 0.08)), max(12, int((y1 - y0) * 0.08))
            return frame.crop((max(0, x0 - px), max(0, y0 - py), min(frame.width, x1 + px), min(frame.height, y1 + py)))

        v_score = _seam(img, "vertical")
        h_score = _seam(img, "horizontal")
        if h_score > v_score + 6.0:
            split_mode = "top_bottom"
            m = max(6, int(h * 0.015))
            f1 = _trim(img.crop((0, 0, w, max(1, h // 2 - m))))
            f2 = _trim(img.crop((0, min(h - 1, h // 2 + m), w, h)))
        else:
            split_mode = "left_right"
            m = max(6, int(w * 0.015))
            f1 = _trim(img.crop((0, 0, max(1, w // 2 - m), h)))
            f2 = _trim(img.crop((min(w - 1, w // 2 + m), 0, w, h)))

        tw = 480
        th = max(320, min(480, int(max(f1.height / max(1, f1.width), f2.height / max(1, f2.width)) * tw)))
        frames = []
        for f in (f1, f2):
            sc = min((tw - 24) / max(1, f.width), (th - 24) / max(1, f.height))
            nw, nh = max(1, int(f.width * sc)), max(1, int(f.height * sc))
            rs = f.resize((nw, nh), Image.Resampling.LANCZOS)
            cv = Image.new("RGB", (tw, th), (248, 248, 248))
            cv.paste(rs, ((tw - nw) // 2, (th - nh) // 2))
            frames.append(cv.convert("P", palette=Image.Palette.ADAPTIVE, colors=128))
        dest_gif.parent.mkdir(parents=True, exist_ok=True)
        frames[0].save(dest_gif, format="GIF", save_all=True, append_images=frames[1:], duration=frame_ms, loop=0, optimize=True)
        return {"split_mode": split_mode, "format": "gif"}
    except ImportError:
        pass

    # 2. Delegate GIF compilation to sibling self_manage venv (which has Pillow) if present
    workspace_root = settings.BASE_DIR.parent
    for py_candidate in (
        workspace_root / "self_manage" / ".venv" / "Scripts" / "python.exe",
        workspace_root / "llm_wiki" / ".venv" / "Scripts" / "python.exe",
    ):
        if not py_candidate.is_file():
            continue
        fd, tmp_name = tempfile.mkstemp(prefix="dcm-diptych-", suffix=".png")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.write_bytes(diptych_bytes)
            proc = subprocess.run(
                [str(py_candidate), "-c", _GIF_SUBPROCESS_HELPER, str(tmp_path), str(dest_gif), str(frame_ms)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and dest_gif.is_file() and dest_gif.stat().st_size > 100:
                meta = json.loads(proc.stdout.strip().splitlines()[-1])
                meta["format"] = "gif"
                return meta
        except Exception:
            pass
        finally:
            tmp_path.unlink(missing_ok=True)

    # 3. Clean fallback: save raw PNG directly
    png_dest = dest_gif.with_suffix(".png")
    png_dest.parent.mkdir(parents=True, exist_ok=True)
    png_dest.write_bytes(diptych_bytes)
    return {"split_mode": "raw_png_fallback", "format": "png", "fallback_path": str(png_dest)}


def _generate_pose_gif_openai(exercise: Dict[str, Any], dest_gif: Path, *, api_key: str) -> Dict[str, Any]:
    f1 = exercise.get("frame1_en") or f"Start position of {exercise.get('english') or exercise.get('title')}"
    f2 = exercise.get("frame2_en") or f"Peak active position of {exercise.get('english') or exercise.get('title')}"
    prompt = (
        "Clean studio side-by-side 2-frame fitness instruction diptych on a pure solid #F8F8F8 background, "
        "exact 50% LEFT half and 50% RIGHT half showing the exact same athletic adult in identical olive-green T-shirt "
        "and dark grey shorts, strict realistic human anatomy (two arms, two legs, natural hands), zero text, zero watermarks. "
        f"LEFT HALF (Frame 1): {f1}. "
        f"RIGHT HALF (Frame 2): {f2}."
    )
    res = _openai_post_json(
        "images/generations",
        {
            "model": os.getenv("DCM_IMAGE_GEN_MODEL", IMAGE_MODEL_DEFAULT),
            "prompt": prompt,
            "size": "1536x1024",
            "quality": "medium",
        },
        api_key=api_key,
        timeout=120.0,
    )
    b64 = res["data"][0]["b64_json"]
    return _compile_diptych_to_gif(base64.b64decode(b64), dest_gif)


def _sync_draft_to_llm_wiki(
    *,
    wiki_root: Path,
    routine_id: str,
    title: str,
    source_path: Path,
    exercises_with_data_urls: List[Dict[str, Any]],
    asset_origin: str,
    imported_from: str,
) -> Dict[str, Any]:
    mod_path = wiki_root / "app" / "services" / "exercise_routines.py"
    if not mod_path.is_file():
        return {"synced": False, "error": "llm_wiki_not_found"}
    spec = importlib.util.spec_from_file_location("llm_wiki_exercise_routines_dcm_auto", str(mod_path))
    if spec is None or spec.loader is None:
        return {"synced": False, "error": "llm_wiki_load_failed"}
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    store = mod.ExerciseRoutineStore(wiki_root)

    fd, tmp_json_name = tempfile.mkstemp(prefix="dcm-wiki-routine-", suffix=".json")
    os.close(fd)
    tmp_json = Path(tmp_json_name)
    try:
        tmp_json.write_text(json.dumps(exercises_with_data_urls, ensure_ascii=False, indent=2), encoding="utf-8")
        doc = store.import_routine_draft(
            routine_id=routine_id,
            raw_routine_path=tmp_json,
            source_media_path=source_path if source_path.is_file() else None,
            title=title,
            version="1.0.0",
            asset_origin=asset_origin,
            imported_from=imported_from,
        )
        return {
            "synced": True,
            "routine_id": doc["routine_id"],
            "status": doc.get("status", "draft"),
            "published": bool(doc.get("published", False)),
            "total_steps": doc.get("total_steps", len(exercises_with_data_urls)),
        }
    finally:
        tmp_json.unlink(missing_ok=True)


def run_autonomous_dcm_infographic_intake(
    *,
    source_bytes: bytes,
    source_filename: str = "infographic.jpg",
    preferred_title: Optional[str] = None,
    preferred_slug: Optional[str] = None,
    generate_gifs: bool = True,
    sync_draft_to_wiki: bool = True,
    record_in_dcm_db: bool = False,
    intake_service: Optional[ExerciseIntakeService] = None,
    llm_wiki_root: Optional[Path] = None,
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
    vision_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    gif_fn: Optional[Callable[[Dict[str, Any], Path], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    svc = intake_service or exercise_intake_service
    wiki_root = (
        llm_wiki_root
        or (Path(os.getenv("LLM_WIKI_ROOT", "").strip()) if os.getenv("LLM_WIKI_ROOT", "").strip() else None)
        or (settings.BASE_DIR.parent / "llm_wiki")
    )

    def _emit(stage: str, pct: int, message: str, **extra: Any) -> None:
        if progress_callback:
            progress_callback({"stage": stage, "progress_pct": pct, "message": message, **extra})

    ext = _detect_image_ext(source_bytes)
    if ext is None:
        raise ValueError("unsupported_image_format")

    api_key = ""
    if vision_fn is None or (generate_gifs and gif_fn is None):
        api_key = load_dcm_openai_api_key()
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY_not_configured")

    _emit("extracting_vision", 15, "מנתח את תמונת האינפוגרפיקה ומחלץ תרגילים בעברית...")
    extracted = (
        vision_fn(source_bytes, preferred_title=preferred_title)
        if vision_fn is not None
        else _extract_exercises_vision(source_bytes, api_key=api_key, preferred_title=preferred_title)
    )
    exercises = extracted.get("exercises") or []
    if not isinstance(exercises, list) or not exercises:
        raise RuntimeError("vision_extraction_returned_zero_exercises")

    slug = _safe_slug(preferred_slug or extracted.get("routine_slug") or Path(source_filename).stem, default="routine")
    title_he = (preferred_title or extracted.get("title_he") or slug).strip()

    # Deduplicate canonical keys for GIF generation
    unique_by_key: Dict[str, Dict[str, Any]] = {}
    for idx, ex in enumerate(exercises, start=1):
        ex["id"] = int(ex.get("id") or idx)
        ck = _safe_slug(ex.get("canonical_key") or ex.get("english") or f"pose-{idx}", default=f"pose-{idx}")
        ex["canonical_key"] = ck
        if ck not in unique_by_key:
            unique_by_key[ck] = ex

    generated_assets: Dict[str, Path] = {}
    tmp_gif_dir = Path(tempfile.mkdtemp(prefix=f"dcm-gifs-{slug}-"))
    try:
        if generate_gifs:
            total_unique = len(unique_by_key)
            completed = 0
            _emit("generating_gifs", 30, f"מייצר {total_unique} אנימציות GIF ריאליסטיות במקביל...")

            def _gen_one(ck: str, ex_obj: Dict[str, Any]) -> tuple[str, Path]:
                dest = tmp_gif_dir / f"realistic_{ck}.gif"
                info = gif_fn(ex_obj, dest) if gif_fn is not None else _generate_pose_gif_openai(ex_obj, dest, api_key=api_key)
                if info.get("fallback_path"):
                    return ck, Path(info["fallback_path"])
                return ck, dest

            with ThreadPoolExecutor(max_workers=min(4, max(1, total_unique))) as pool:
                futures = {pool.submit(_gen_one, ck, ex_obj): ck for ck, ex_obj in unique_by_key.items()}
                for fut in as_completed(futures):
                    ck = futures[fut]
                    try:
                        res_ck, res_path = fut.result()
                        if res_path.is_file():
                            generated_assets[res_ck] = res_path
                    except Exception:
                        pass
                    completed += 1
                    pct = 30 + int((completed / max(1, total_unique)) * 50)
                    _emit("generating_gifs", pct, f"נוצרו {completed}/{total_unique} אנימציות תרגילים...")

        _emit("saving_draft", 86, "שומר טיוטה ב-DCM ומסנכרן ל-LLM-Wiki SSOT...")
        supplied_for_dcm: List[Dict[str, Any]] = []
        for ex in exercises:
            ck = ex["canonical_key"]
            img_urls: List[str] = []
            asset_path = generated_assets.get(ck)
            if asset_path and asset_path.is_file():
                raw_asset = asset_path.read_bytes()
                a_ext = (_detect_image_ext(raw_asset) or ".gif").lstrip(".")
                a_mime = "jpeg" if a_ext == "jpg" else a_ext
                img_urls.append(f"data:image/{a_mime};base64," + base64.b64encode(raw_asset).decode("ascii"))
            supplied_for_dcm.append(
                {
                    "id": ex["id"],
                    "title": str(ex.get("title") or f"תרגיל {ex['id']}").strip(),
                    "english": str(ex.get("english") or "").strip(),
                    "instructions": str(ex.get("instructions") or "").strip(),
                    "seconds": max(5, min(600, int(ex.get("seconds") or 30))),
                    "source": "proposed" if str(ex.get("source") or "").lower() == "proposed" else "visible",
                    "strenuous": bool(ex.get("strenuous", False)),
                    "side": str(ex.get("side") or "neutral"),
                    "images": img_urls,
                }
            )

        manifest = svc.run_infographic_intake(
            source_bytes=source_bytes,
            source_filename=source_filename,
            routine_id=slug,
            title=title_he,
            supplied_exercises=supplied_for_dcm,
        )

        wiki_sync: Dict[str, Any] = {"synced": False}
        if sync_draft_to_wiki:
            src_saved = Path(manifest["draft_dir"]) / manifest["source_file"]
            wiki_sync = _sync_draft_to_llm_wiki(
                wiki_root=wiki_root,
                routine_id=slug,
                title=title_he,
                source_path=src_saved,
                exercises_with_data_urls=supplied_for_dcm,
                asset_origin="realistic_generated_gif" if generated_assets else "source_infographic_only",
                imported_from=f"dcm_autonomous:{manifest['draft_id']}",
            )

        dcm_record_id: Optional[str] = None
        if record_in_dcm_db:
            try:
                from app.domain.capture import capture_engine

                uploads_dir = settings.DATA_DIR / "uploads"
                uploads_dir.mkdir(parents=True, exist_ok=True)
                copy_name = f"{uuid.uuid4().hex[:8]}_{slug}{ext}"
                (uploads_dir / copy_name).write_bytes(source_bytes)
                rec = capture_engine.capture_text_or_url(
                    title=title_he,
                    content_text=f"שגרת תרגילים אוטומטית ({len(supplied_for_dcm)} תרגילים) — routine_id: {slug}",
                    source_url=f"/data/uploads/{copy_name}",
                    original_media_url=f"/data/uploads/{copy_name}",
                    source_type="infographic",
                    primary_domain="exercise",
                    domains=["exercise"],
                    custom_tags=["exercise_routine", f"routine:{slug}"],
                )
                dcm_record_id = rec.id
            except Exception:
                pass

        result = {
            "draft_id": manifest["draft_id"],
            "routine_id": slug,
            "title": title_he,
            "status": "draft",
            "published": False,
            "total_steps": len(supplied_for_dcm),
            "proposed_count": manifest.get("proposed_count", 0),
            "generated_gifs": len(generated_assets),
            "wiki_sync": wiki_sync,
            "dcm_record_id": dcm_record_id,
            "player_url": f"http://127.0.0.1:8001/static/routine_player.html?routine_id={slug}&allow_draft=1",
        }
        _emit("done", 100, f"השגרה '{title_he}' מוכנה ({len(supplied_for_dcm)} תרגילים, {len(generated_assets)} אנימציות GIF)!", result=result)
        return result
    finally:
        for f in tmp_gif_dir.glob("*"):
            f.unlink(missing_ok=True)
        try:
            tmp_gif_dir.rmdir()
        except OSError:
            pass


class DCMInfographicJobManager:
    def __init__(self) -> None:
        self._lock = Lock()
        self._jobs: Dict[str, Dict[str, Any]] = {}

    def start_job(
        self,
        *,
        source_bytes: bytes,
        source_filename: str,
        preferred_title: Optional[str] = None,
        preferred_slug: Optional[str] = None,
        generate_gifs: bool = True,
        sync_draft_to_wiki: bool = True,
        record_in_dcm_db: bool = True,
    ) -> Dict[str, Any]:
        job_id = f"dcm_job_{uuid.uuid4().hex[:10]}"
        job: Dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "stage": "queued",
            "progress_pct": 5,
            "message": "המשימה בתור להתחלה...",
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
            "result": None,
            "error": None,
        }
        with self._lock:
            self._jobs[job_id] = job

        def _update(payload: Dict[str, Any]) -> None:
            with self._lock:
                cur = self._jobs.get(job_id)
                if not cur:
                    return
                cur["stage"] = payload.get("stage", cur["stage"])
                cur["progress_pct"] = int(payload.get("progress_pct", cur["progress_pct"]))
                cur["message"] = str(payload.get("message", cur["message"]))
                cur["updated_at"] = _utc_now()
                if "result" in payload:
                    cur["result"] = payload["result"]

        def _worker() -> None:
            with self._lock:
                self._jobs[job_id]["status"] = "running"
            try:
                res = run_autonomous_dcm_infographic_intake(
                    source_bytes=source_bytes,
                    source_filename=source_filename,
                    preferred_title=preferred_title,
                    preferred_slug=preferred_slug,
                    generate_gifs=generate_gifs,
                    sync_draft_to_wiki=sync_draft_to_wiki,
                    record_in_dcm_db=record_in_dcm_db,
                    progress_callback=_update,
                )
                with self._lock:
                    cur = self._jobs[job_id]
                    cur["status"] = "completed"
                    cur["stage"] = "done"
                    cur["progress_pct"] = 100
                    cur["result"] = res
                    cur["updated_at"] = _utc_now()
            except Exception as exc:
                with self._lock:
                    cur = self._jobs[job_id]
                    cur["status"] = "failed"
                    cur["stage"] = "error"
                    cur["error"] = str(exc)
                    cur["message"] = f"שגיאה בקליטת האינפוגרפיקה: {exc}"
                    cur["updated_at"] = _utc_now()

        Thread(target=_worker, name=f"dcm-infographic-{job_id}", daemon=True).start()
        return dict(job)

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            j = self._jobs.get(job_id)
            return dict(j) if j else None

    def list_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(v) for v in list(self._jobs.values())[-20:][::-1]]


dcm_infographic_job_manager = DCMInfographicJobManager()
