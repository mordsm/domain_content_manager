"""Image intake action: infographic-to-exercise-player for Domain Content Manager.

Handles visual infographic intake into a validated local exercise routine draft:
- Discovers installed skills under `skills/<name>/SKILL.md`
- Checks configured vision and image-generation providers without faking availability
- Stores source and generated/fallback assets locally under `data/exercise_drafts/<draft_id>/`
- Validates generated image files (headers, non-empty, anatomy check results)
- Marks missing/ambiguous source poses explicitly as `source: "proposed"` and logs `source_gaps`
- Enforces human review gate before publication
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.config import settings

SAFE_DATA_IMAGE_RE = re.compile(
    r"^data:image/(png|jpeg|jpg|webp|gif);base64,([A-Za-z0-9+/=\s]+)$",
    re.IGNORECASE,
)
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

IMAGE_MAGIC_EXT: Tuple[Tuple[bytes, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"RIFF", ".webp"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _detect_image_ext(raw: bytes) -> Optional[str]:
    if not raw or len(raw) < 12:
        return None
    for magic, ext in IMAGE_MAGIC_EXT:
        if raw.startswith(magic):
            if ext == ".webp" and raw[8:12] != b"WEBP":
                continue
            return ext
    return None


def _safe_slug(value: Optional[str], default: str = "routine") -> str:
    raw = (value or "").strip().lower()
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-_")
    if cleaned and SLUG_RE.match(cleaned):
        return cleaned
    return f"{default}-{uuid.uuid4().hex[:8]}"


def _is_safe_local_or_data_image(url: str) -> bool:
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not u:
        return False
    low = u.lower()
    if low.startswith(("javascript:", "vbscript:", "data:text/", "data:image/svg", "file:")):
        return False
    if SAFE_DATA_IMAGE_RE.match(u):
        return True
    if ".." in u or "\\" in u:
        return False
    if u.startswith(("/", "./", "assets/", "media/")):
        return True
    if low.startswith(("http://127.0.0.1", "http://localhost", "https://")):
        return True
    return False


def discover_registered_skills(base_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    root = (base_dir or settings.BASE_DIR) / "skills"
    if not root.exists():
        return []
    skills: List[Dict[str, Any]] = []
    for skill_file in sorted(root.glob("*/SKILL.md")):
        text = skill_file.read_text(encoding="utf-8", errors="replace")
        name = skill_file.parent.name
        description = ""
        m_name = re.search(r"^name:\s*(.+)$", text, re.MULTILINE)
        m_desc = re.search(r"^description:\s*(.+)$", text, re.MULTILINE)
        if m_name:
            name = m_name.group(1).strip()
        if m_desc:
            description = m_desc.group(1).strip()
        skills.append(
            {
                "name": name,
                "description": description,
                "path": str(skill_file),
                "action": name,
            }
        )
    return skills


def detect_provider_capabilities() -> Dict[str, Any]:
    """Report which vision and image-generation providers are explicitly configured.

    Having a generic API key alone does not imply an active generation call unless a
    provider is configured via DCM_VISION_PROVIDER / DCM_IMAGE_GEN_PROVIDER.
    """
    openai_key = bool(os.getenv("OPENAI_API_KEY", "").strip())
    gemini_key = bool(os.getenv("GEMINI_API_KEY", "").strip())
    vision_provider = os.getenv("DCM_VISION_PROVIDER", "").strip().lower()
    image_gen_provider = os.getenv("DCM_IMAGE_GEN_PROVIDER", "").strip().lower()

    vision_ready = bool(
        (vision_provider == "openai" and openai_key)
        or (vision_provider == "gemini" and gemini_key)
        or vision_provider == "local"
    )
    image_gen_ready = bool(
        (image_gen_provider == "openai" and openai_key)
        or (image_gen_provider == "gemini" and gemini_key)
        or image_gen_provider == "local"
    )

    missing: List[str] = []
    if not vision_ready:
        missing.append("vision_extraction")
    if not image_gen_ready:
        missing.append("image_generation")

    return {
        "vision_provider": vision_provider or None,
        "vision_configured": vision_ready,
        "image_gen_provider": image_gen_provider or None,
        "image_gen_configured": image_gen_ready,
        "missing_capabilities": missing,
    }


def validate_anatomy_asset(
    exercise: Dict[str, Any],
    asset_file: Path,
    anatomy_validator: Optional[Callable[[Dict[str, Any], Path], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Verify an image asset exists on disk, is a valid raster image, and run anatomy check."""
    if not asset_file.exists() or not asset_file.is_file():
        return {
            "asset": str(asset_file),
            "exists": False,
            "anatomy_checked": False,
            "anatomy_passed": False,
            "issues": ["missing_asset_file"],
        }
    raw = asset_file.read_bytes()
    ext = _detect_image_ext(raw)
    if ext is None:
        return {
            "asset": str(asset_file),
            "exists": True,
            "anatomy_checked": False,
            "anatomy_passed": False,
            "issues": ["invalid_image_binary"],
        }
    if anatomy_validator is not None:
        result = anatomy_validator(exercise, asset_file) or {}
        passed = bool(result.get("passed", False))
        issues = list(result.get("issues") or [])
        if not passed and not issues:
            issues.append("anatomy_validation_failed")
        return {
            "asset": str(asset_file),
            "exists": True,
            "anatomy_checked": True,
            "anatomy_passed": passed,
            "issues": issues,
        }
    # Without a vision anatomy validator, mark unchecked so review gate requires inspection.
    return {
        "asset": str(asset_file),
        "exists": True,
        "anatomy_checked": False,
        "anatomy_passed": False,
        "issues": ["manual_anatomy_review_required"],
    }


def _openai_post_json(path: str, payload: Dict[str, Any], timeout: float = 45.0) -> Dict[str, Any]:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY_not_configured")
    req = urllib.request.Request(
        f"https://api.openai.com/v1/{path.lstrip('/')}",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _build_default_vision_extractor() -> Optional[Callable[[bytes, str], List[Dict[str, Any]]]]:
    caps = detect_provider_capabilities()
    if not caps["vision_configured"] or caps["vision_provider"] != "openai":
        return None

    model = os.getenv("DCM_VISION_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"

    def _extract(source_bytes: bytes, source_filename: str) -> List[Dict[str, Any]]:
        ext = (_detect_image_ext(source_bytes) or ".png").lstrip(".")
        mime = "jpeg" if ext == "jpg" else ext
        data_url = f"data:image/{mime};base64," + base64.b64encode(source_bytes).decode("ascii")
        prompt = (
            "Inspect this exercise infographic image carefully. Return ONLY a JSON object "
            '{"exercises": [{"id": int, "title": "Hebrew title", "english": "English pose label", '
            '"instructions": "Hebrew setup, movement, breathing, common mistakes, safe modification", '
            '"seconds": 30, "source": "visible" or "proposed"}]}. '
            "Mark any cropped/missing/ambiguous cells explicitly as source='proposed'. Never invent visible content."
        )
        res = _openai_post_json(
            "chat/completions",
            {
                "model": model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
                "max_tokens": 4000,
            },
        )
        content = res["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        items = parsed.get("exercises") if isinstance(parsed, dict) else parsed
        return items if isinstance(items, list) else []

    return _extract


def _build_default_image_generator() -> Optional[Callable[[Dict[str, Any], Path], List[Path]]]:
    caps = detect_provider_capabilities()
    if not caps["image_gen_configured"] or caps["image_gen_provider"] != "openai":
        return None

    model = os.getenv("DCM_IMAGE_GEN_MODEL", "gpt-image-1").strip() or "gpt-image-1"

    def _generate(exercise: Dict[str, Any], assets_dir: Path) -> List[Path]:
        pose_en = str(exercise.get("english") or exercise.get("title") or "yoga pose").strip()
        ex_id = exercise.get("id", "pose")
        prompt = (
            f"Clean realistic studio illustration of one athletic yoga instructor in sage-green top and charcoal leggings "
            f"performing '{pose_en}' on a teal yoga mat, bright neutral off-white background, full body visible with margin, "
            f"exact human anatomy, no text, no arrows, no watermarks."
        )
        res = _openai_post_json(
            "images/generations",
            {"model": model, "prompt": prompt, "size": "1024x1024", "n": 1},
            timeout=90.0,
        )
        entry = (res.get("data") or [{}])[0]
        b64 = entry.get("b64_json")
        if not b64:
            return []
        raw = base64.b64decode(b64)
        ext = _detect_image_ext(raw) or ".png"
        out = assets_dir / f"gen_{ex_id}{ext}"
        out.write_bytes(raw)
        return [out]

    return _generate


def _build_default_anatomy_validator() -> Optional[Callable[[Dict[str, Any], Path], Dict[str, Any]]]:
    caps = detect_provider_capabilities()
    if not caps["vision_configured"] or caps["vision_provider"] != "openai":
        return None

    model = os.getenv("DCM_VISION_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"

    def _validate(exercise: Dict[str, Any], asset_file: Path) -> Dict[str, Any]:
        raw = asset_file.read_bytes()
        ext = (_detect_image_ext(raw) or ".png").lstrip(".")
        mime = "jpeg" if ext == "jpg" else ext
        data_url = f"data:image/{mime};base64," + base64.b64encode(raw).decode("ascii")
        pose_en = str(exercise.get("english") or exercise.get("title") or "").strip()
        res = _openai_post_json(
            "chat/completions",
            {
                "model": model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    f"Inspect this exercise illustration for '{pose_en}'. Check anatomy (exact 2 arms, "
                                    f"2 legs, natural joints, single person, no cropped head/limbs) and pose fidelity. "
                                    f'Return JSON: {{"passed": true|false, "issues": [string]}}.'
                                ),
                            },
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
                "max_tokens": 300,
            },
        )
        parsed = json.loads(res["choices"][0]["message"]["content"])
        return {
            "passed": bool(parsed.get("passed", False)),
            "issues": list(parsed.get("issues") or []),
        }

    return _validate


class ExerciseIntakeService:
    def __init__(self, drafts_dir: Optional[Path] = None, base_dir: Optional[Path] = None):
        self.base_dir = base_dir or settings.BASE_DIR
        self.drafts_dir = drafts_dir or (settings.DATA_DIR / "exercise_drafts")
        self.drafts_dir.mkdir(parents=True, exist_ok=True)

    def _draft_dir(self, draft_id: str) -> Path:
        if not SLUG_RE.match(draft_id):
            raise ValueError("invalid_draft_id")
        return self.drafts_dir / draft_id

    def _save_data_image(self, data_url: str, assets_dir: Path) -> Optional[str]:
        m = SAFE_DATA_IMAGE_RE.match(data_url.strip())
        if not m:
            return None
        try:
            raw = base64.b64decode(m.group(2), validate=True)
        except Exception:
            return None
        ext = _detect_image_ext(raw)
        if not ext:
            return None
        digest = hashlib.sha256(raw).hexdigest()[:16]
        filename = f"crop_{digest}{ext}"
        target = assets_dir / filename
        if not target.exists():
            target.write_bytes(raw)
        return f"assets/{filename}"

    def run_infographic_intake(
        self,
        *,
        source_bytes: Optional[bytes] = None,
        source_filename: Optional[str] = None,
        routine_id: Optional[str] = None,
        title: Optional[str] = None,
        workspace_id: str = "default_ws",
        owner_id: str = "default_owner",
        supplied_exercises: Optional[List[Dict[str, Any]]] = None,
        vision_extractor: Optional[Callable[[bytes, str], List[Dict[str, Any]]]] = None,
        image_generator: Optional[Callable[[Dict[str, Any], Path], List[Path]]] = None,
        anatomy_validator: Optional[Callable[[Dict[str, Any], Path], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Run `infographic-to-exercise-player` intake and persist a validated draft locally."""
        capabilities = detect_provider_capabilities()
        missing_caps: List[str] = []

        slug = _safe_slug(routine_id or title or "exercise-routine", default="routine")
        draft_id = _safe_slug(f"{slug}-{uuid.uuid4().hex[:6]}", default="draft")
        draft_dir = self._draft_dir(draft_id)
        assets_dir = draft_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)

        source_rel_path: Optional[str] = None
        source_sha256: Optional[str] = None
        if source_bytes:
            ext = _detect_image_ext(source_bytes)
            if not ext:
                raise ValueError("source_file_is_not_a_supported_image")
            source_sha256 = hashlib.sha256(source_bytes).hexdigest()
            safe_source_name = f"source{ext}"
            (draft_dir / safe_source_name).write_bytes(source_bytes)
            source_rel_path = safe_source_name

        # Resolve configured real providers if callers did not inject custom callables
        if vision_extractor is None and supplied_exercises is None:
            vision_extractor = _build_default_vision_extractor()
        if image_generator is None:
            image_generator = _build_default_image_generator()
        if anatomy_validator is None and image_generator is not None:
            anatomy_validator = _build_default_anatomy_validator()

        # Step 1: Obtain raw exercise items (supplied prototype or vision provider)
        raw_items: List[Dict[str, Any]] = []
        extraction_mode = "none"
        if supplied_exercises is not None:
            raw_items = list(supplied_exercises)
            extraction_mode = "supplied_prototype"
        elif vision_extractor is not None and source_bytes:
            raw_items = list(vision_extractor(source_bytes, source_filename or "source") or [])
            extraction_mode = "vision_provider"
        else:
            missing_caps.append("vision_extraction")
            extraction_mode = "unavailable_provider"

        # Step 2: Normalize exercises, materialize local assets, check image generation & anatomy
        normalized_exercises: List[Dict[str, Any]] = []
        source_gaps: List[Dict[str, Any]] = []
        anatomy_reports: List[Dict[str, Any]] = []
        generated_asset_files: List[str] = []
        fallback_asset_files: List[str] = []

        image_gen_attempted = image_generator is not None
        if not image_gen_attempted:
            missing_caps.append("image_generation")

        seen_ids: set[int] = set()
        for idx, raw in enumerate(raw_items, start=1):
            ex_num = raw.get("id")
            if not isinstance(ex_num, int) or ex_num in seen_ids:
                ex_num = idx
            seen_ids.add(ex_num)

            source_flag = "proposed" if str(raw.get("source", "")).strip().lower() == "proposed" else "visible"
            seconds_raw = raw.get("seconds", 30)
            try:
                seconds = max(5, min(600, int(seconds_raw)))
            except (TypeError, ValueError):
                seconds = 30

            ex_title = str(raw.get("title") or f"תרגיל {ex_num}").strip()
            ex_english = str(raw.get("english") or "").strip()
            ex_instructions = str(raw.get("instructions") or "").strip()

            local_images: List[str] = []
            asset_kind = "none"
            anatomy_status = "not_applicable"

            # Attempt image generation only when a real generator is supplied
            if image_generator is not None:
                try:
                    gen_paths = [Path(p) for p in (image_generator(raw, assets_dir) or [])]
                except Exception:
                    gen_paths = []
                verified_gen: List[str] = []
                ex_passed_all = bool(gen_paths)
                for p in gen_paths:
                    report = validate_anatomy_asset(raw, p, anatomy_validator=anatomy_validator)
                    anatomy_reports.append({"exercise_id": ex_num, **report})
                    if report["exists"] and "invalid_image_binary" not in report["issues"]:
                        rel = f"assets/{p.name}"
                        verified_gen.append(rel)
                        generated_asset_files.append(rel)
                    if not report["anatomy_passed"]:
                        ex_passed_all = False
                if verified_gen:
                    local_images = verified_gen
                    asset_kind = "realistic_generated"
                    anatomy_status = "passed" if ex_passed_all else "needs_review"

            # Fallback to localizing supplied source crops (never claim realistic!)
            if not local_images:
                for img in raw.get("images") or []:
                    if not _is_safe_local_or_data_image(img):
                        continue
                    if img.strip().lower().startswith("data:image/"):
                        saved_rel = self._save_data_image(img, assets_dir)
                        if saved_rel:
                            local_images.append(saved_rel)
                            fallback_asset_files.append(saved_rel)
                    else:
                        local_images.append(img.strip())
                if local_images:
                    asset_kind = "source_crop_fallback"
                    anatomy_status = "unverified_fallback"

            if source_flag == "proposed" or not local_images:
                source_gaps.append(
                    {
                        "id": ex_num,
                        "title": ex_title,
                        "english": ex_english,
                        "source": source_flag,
                        "missing_image": len(local_images) == 0,
                        "reason": (
                            "missing_source_pose_and_image"
                            if source_flag == "proposed" and not local_images
                            else "proposed_missing_source_pose"
                            if source_flag == "proposed"
                            else "missing_verified_asset"
                        ),
                    }
                )

            normalized_exercises.append(
                {
                    "id": ex_num,
                    "title": ex_title,
                    "english": ex_english,
                    "instructions": ex_instructions,
                    "seconds": seconds,
                    "source": source_flag,
                    "images": local_images,
                    "asset_kind": asset_kind,
                    "anatomy_status": anatomy_status,
                }
            )

        # Deduplicate missing capability labels while preserving order
        missing_unique = list(dict.fromkeys(missing_caps))
        image_generation_succeeded = bool(image_gen_attempted and len(generated_asset_files) > 0)
        if image_gen_attempted and not generated_asset_files:
            if "image_generation_no_assets_produced" not in missing_unique:
                missing_unique.append("image_generation_no_assets_produced")

        routine_file = draft_dir / "routine.json"
        routine_file.write_text(
            json.dumps(normalized_exercises, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        manifest: Dict[str, Any] = {
            "draft_id": draft_id,
            "action": "infographic-to-exercise-player",
            "routine_id": slug,
            "title": title or slug,
            "workspace_id": workspace_id,
            "owner_id": owner_id,
            "status": "draft",
            "review_status": "pending_review",
            "published": False,
            "created_at": _utc_now(),
            "updated_at": _utc_now(),
            "source_file": source_rel_path,
            "source_sha256": source_sha256,
            "extraction_mode": extraction_mode,
            "provider_capabilities": capabilities,
            "missing_capabilities": missing_unique,
            "image_generation_succeeded": image_generation_succeeded,
            "generated_assets_count": len(set(generated_asset_files)),
            "fallback_crop_assets_count": len(set(fallback_asset_files)),
            "exercise_count": len(normalized_exercises),
            "proposed_count": sum(1 for e in normalized_exercises if e["source"] == "proposed"),
            "source_gaps": source_gaps,
            "anatomy_reports": anatomy_reports,
            "review": None,
            "draft_dir": str(draft_dir),
            "routine_path": str(routine_file),
        }
        (draft_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return manifest

    def get_draft(self, draft_id: str) -> Optional[Dict[str, Any]]:
        draft_dir = self._draft_dir(draft_id)
        manifest_file = draft_dir / "manifest.json"
        if not manifest_file.exists():
            return None
        return json.loads(manifest_file.read_text(encoding="utf-8"))

    def review_draft(
        self,
        draft_id: str,
        *,
        reviewer: str,
        approved: bool,
        approved_proposed_ids: Optional[List[int]] = None,
        anatomy_approved: bool = False,
        notes: str = "",
    ) -> Dict[str, Any]:
        manifest = self.get_draft(draft_id)
        if not manifest:
            raise KeyError("draft_not_found")
        draft_dir = self._draft_dir(draft_id)
        manifest["review_status"] = "approved" if approved else "rejected"
        manifest["review"] = {
            "reviewer": reviewer,
            "approved": bool(approved),
            "approved_proposed_ids": list(approved_proposed_ids or []),
            "anatomy_approved": bool(anatomy_approved),
            "notes": notes,
            "reviewed_at": _utc_now(),
        }
        manifest["updated_at"] = _utc_now()
        (draft_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return manifest

    def publish_draft(self, draft_id: str, *, sync_to_wiki: bool = False, llm_wiki_root: Optional[Path] = None) -> Dict[str, Any]:
        manifest = self.get_draft(draft_id)
        if not manifest:
            raise KeyError("draft_not_found")
        if manifest.get("review_status") != "approved" or not (manifest.get("review") or {}).get("approved"):
            raise PermissionError("review_required_before_publish")

        draft_dir = self._draft_dir(draft_id)
        routine_items = json.loads((draft_dir / "routine.json").read_text(encoding="utf-8"))
        if not routine_items:
            raise ValueError("cannot_publish_empty_draft")

        proposed_ids = {int(e["id"]) for e in routine_items if e.get("source") == "proposed"}
        approved_proposed = set(int(i) for i in (manifest["review"].get("approved_proposed_ids") or []))
        unreviewed_proposed = sorted(proposed_ids - approved_proposed)
        if unreviewed_proposed:
            raise PermissionError(f"unreviewed_proposed_poses:{unreviewed_proposed}")

        # Verify realistic generated assets passed anatomy check or explicit anatomy approval
        if manifest.get("image_generation_succeeded"):
            failed_anatomy = [
                r for r in (manifest.get("anatomy_reports") or []) if not r.get("anatomy_passed")
            ]
            if failed_anatomy and not manifest["review"].get("anatomy_approved"):
                raise PermissionError("anatomy_review_required_before_publish")

        manifest["status"] = "published"
        manifest["published"] = True
        manifest["published_at"] = _utc_now()
        manifest["updated_at"] = _utc_now()

        if sync_to_wiki:
            manifest["wiki_sync"] = self._export_draft_to_llm_wiki(
                draft_dir, manifest, llm_wiki_root=llm_wiki_root
            )

        (draft_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return manifest

    def _export_draft_to_llm_wiki(
        self,
        draft_dir: Path,
        manifest: Dict[str, Any],
        *,
        llm_wiki_root: Optional[Path] = None,
    ) -> Dict[str, Any]:
        wiki_root = (
            llm_wiki_root
            or (Path(os.getenv("LLM_WIKI_ROOT", "").strip()) if os.getenv("LLM_WIKI_ROOT", "").strip() else None)
            or (self.base_dir.parent / "llm_wiki")
        )
        if not wiki_root.exists():
            return {"synced": False, "error": "llm_wiki_root_not_found"}

        # Materialize local asset files into data URLs inside a temporary export JSON so LLM-Wiki
        # can store deduplicated binary media files without duplicating knowledge across DBs.
        routine_items = json.loads((draft_dir / "routine.json").read_text(encoding="utf-8"))
        export_items = []
        for item in routine_items:
            copied = dict(item)
            encoded_imgs = []
            for img in item.get("images") or []:
                if isinstance(img, str) and img.startswith("assets/"):
                    asset_path = (draft_dir / img).resolve()
                    if asset_path.exists() and str(asset_path).startswith(str(draft_dir.resolve())):
                        raw = asset_path.read_bytes()
                        ext = (_detect_image_ext(raw) or ".png").lstrip(".")
                        mime = "jpeg" if ext == "jpg" else ext
                        encoded_imgs.append(
                            f"data:image/{mime};base64," + base64.b64encode(raw).decode("ascii")
                        )
                elif isinstance(img, str) and img.startswith("data:image/"):
                    encoded_imgs.append(img)
            copied["images"] = encoded_imgs
            export_items.append(copied)

        export_json = draft_dir / "wiki_export.json"
        export_json.write_text(json.dumps(export_items, ensure_ascii=False, indent=2), encoding="utf-8")
        src_media = draft_dir / manifest["source_file"] if manifest.get("source_file") else None

        import importlib.util

        mod_path = wiki_root / "app" / "services" / "exercise_routines.py"
        if not mod_path.exists():
            return {"synced": False, "error": "exercise_routines_module_not_found"}
        spec = importlib.util.spec_from_file_location("llm_wiki_exercise_routines", str(mod_path))
        if spec is None or spec.loader is None:
            return {"synced": False, "error": "module_load_failed"}
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        store = mod.ExerciseRoutineStore(wiki_root)

        asset_origin = (
            "realistic_generated"
            if manifest.get("image_generation_succeeded")
            else "source_crop_fallback"
        )
        doc = store.import_routine_draft(
            routine_id=manifest["routine_id"],
            raw_routine_path=export_json,
            source_media_path=src_media if (src_media and src_media.exists()) else None,
            title=manifest.get("title") or manifest["routine_id"],
            version="1.0.0",
            asset_origin=asset_origin,
            imported_from=f"dcm:{manifest['draft_id']}",
        )
        review = manifest.get("review") or {}
        store.review_routine(
            manifest["routine_id"],
            reviewer=review.get("reviewer") or "dcm_reviewer",
            approved=True,
            approved_proposed_ids=review.get("approved_proposed_ids") or [],
            notes=review.get("notes") or "Approved via DCM intake pipeline",
        )
        published_doc = store.publish_routine(manifest["routine_id"])
        return {
            "synced": True,
            "routine_id": published_doc["routine_id"],
            "published": bool(published_doc.get("published")),
            "total_steps": published_doc.get("total_steps"),
        }


exercise_intake_service = ExerciseIntakeService()
