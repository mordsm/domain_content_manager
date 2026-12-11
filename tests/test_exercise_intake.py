from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from app.domain.exercise_intake import (
    ExerciseIntakeService,
    discover_registered_skills,
    validate_anatomy_asset,
)

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO7+8X8AAAAASUVORK5CYII="
)
TINY_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")


def test_skill_registered_in_dcm():
    skills = discover_registered_skills()
    names = [s["name"] for s in skills]
    assert "infographic-to-exercise-player" in names


def test_intake_without_providers_retains_draft_and_reports_missing_capabilities(tmp_path):
    svc = ExerciseIntakeService(drafts_dir=tmp_path)
    manifest = svc.run_infographic_intake(
        source_bytes=TINY_PNG,
        source_filename="yoga.png",
        routine_id="yoga-34",
        title="Yoga 34",
    )
    assert manifest["status"] == "draft"
    assert manifest["review_status"] == "pending_review"
    assert manifest["published"] is False
    assert manifest["image_generation_succeeded"] is False
    assert "vision_extraction" in manifest["missing_capabilities"]
    assert "image_generation" in manifest["missing_capabilities"]
    assert (Path(manifest["draft_dir"]) / "source.png").exists()


def test_intake_prototype_localizes_crops_tracks_source_gaps_and_enforces_review_gate(tmp_path):
    svc = ExerciseIntakeService(drafts_dir=tmp_path)
    prototype = [
        {
            "id": 1,
            "title": "תנוחת הילד",
            "english": "Child's pose",
            "instructions": "נשום בנחת.",
            "seconds": 30,
            "source": "visible",
            "images": [TINY_PNG_DATA_URL, "javascript:alert(1)"],
        },
        {
            "id": 6,
            "title": "חצי כפיפה",
            "english": "Half lift",
            "instructions": "הארך גב.",
            "seconds": 30,
            "source": "proposed",
            "images": [],
        },
    ]
    manifest = svc.run_infographic_intake(
        source_bytes=TINY_PNG,
        source_filename="source.png",
        routine_id="yoga-34",
        supplied_exercises=prototype,
    )
    # Never claim image generation succeeded when using crop fallback
    assert manifest["image_generation_succeeded"] is False
    assert manifest["fallback_crop_assets_count"] == 1
    assert manifest["proposed_count"] == 1
    assert len(manifest["source_gaps"]) == 1
    assert manifest["source_gaps"][0]["id"] == 6
    assert manifest["source_gaps"][0]["missing_image"] is True

    saved_routine = json.loads(Path(manifest["routine_path"]).read_text(encoding="utf-8"))
    assert len(saved_routine[0]["images"]) == 1
    assert saved_routine[0]["images"][0].startswith("assets/crop_")
    assert saved_routine[0]["asset_kind"] == "source_crop_fallback"
    assert (Path(manifest["draft_dir"]) / saved_routine[0]["images"][0]).exists()

    # Publish blocked before review
    with pytest.raises(PermissionError, match="review_required_before_publish"):
        svc.publish_draft(manifest["draft_id"])

    # Review without approving proposed pose ID 6 still blocks publish
    svc.review_draft(manifest["draft_id"], reviewer="moshe", approved=True, approved_proposed_ids=[])
    with pytest.raises(PermissionError, match="unreviewed_proposed_poses"):
        svc.publish_draft(manifest["draft_id"])

    # Approving proposed pose ID 6 unlocks publish
    svc.review_draft(manifest["draft_id"], reviewer="moshe", approved=True, approved_proposed_ids=[6])
    published = svc.publish_draft(manifest["draft_id"])
    assert published["published"] is True
    assert published["status"] == "published"


def test_intake_with_mocked_image_generator_validates_anatomy(tmp_path):
    svc = ExerciseIntakeService(drafts_dir=tmp_path)

    def fake_gen(ex, assets_dir: Path):
        out = assets_dir / f"gen_{ex['id']}.png"
        out.write_bytes(TINY_PNG)
        return [out]

    def fake_anatomy(ex, asset_file: Path):
        return {"passed": False, "issues": ["extra_limb_detected"]}

    manifest = svc.run_infographic_intake(
        source_bytes=TINY_PNG,
        routine_id="yoga-gen",
        supplied_exercises=[
            {
                "id": 1,
                "title": "פלאנק",
                "english": "Plank",
                "instructions": "גב ישר.",
                "seconds": 30,
                "source": "visible",
                "images": [],
            }
        ],
        image_generator=fake_gen,
        anatomy_validator=fake_anatomy,
    )
    assert manifest["image_generation_succeeded"] is True
    assert manifest["generated_assets_count"] == 1
    assert manifest["anatomy_reports"][0]["anatomy_passed"] is False
    assert "extra_limb_detected" in manifest["anatomy_reports"][0]["issues"]

    svc.review_draft(manifest["draft_id"], reviewer="moshe", approved=True, anatomy_approved=False)
    with pytest.raises(PermissionError, match="anatomy_review_required_before_publish"):
        svc.publish_draft(manifest["draft_id"])

    # Missing file fails anatomy validation
    missing_res = validate_anatomy_asset({}, tmp_path / "does_not_exist.png")
    assert missing_res["exists"] is False
    assert missing_res["anatomy_passed"] is False


def test_publish_draft_syncs_to_isolated_llm_wiki_store(tmp_path):
    svc = ExerciseIntakeService(drafts_dir=tmp_path / "drafts")
    fake_wiki = tmp_path / "fake_llm_wiki"
    (fake_wiki / "app" / "services").mkdir(parents=True)
    real_mod = Path(__file__).resolve().parents[2] / "llm_wiki" / "app" / "services" / "exercise_routines.py"
    (fake_wiki / "app" / "services" / "exercise_routines.py").write_text(
        real_mod.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    manifest = svc.run_infographic_intake(
        source_bytes=TINY_PNG,
        source_filename="source.png",
        routine_id="morning-flow",
        title="זרימת בוקר",
        supplied_exercises=[
            {
                "id": 1,
                "title": "תנוחת הילד",
                "english": "Child's pose",
                "instructions": "נשום עמוק.",
                "seconds": 30,
                "source": "visible",
                "images": [TINY_PNG_DATA_URL],
            },
            {
                "id": 2,
                "title": "חצי כפיפה",
                "english": "Half lift",
                "instructions": "גב ישר.",
                "seconds": 30,
                "source": "proposed",
                "images": [],
            },
        ],
    )
    svc.review_draft(manifest["draft_id"], reviewer="moshe", approved=True, approved_proposed_ids=[2])
    published = svc.publish_draft(manifest["draft_id"], sync_to_wiki=True, llm_wiki_root=fake_wiki)
    assert published["published"] is True
    assert published["wiki_sync"]["synced"] is True
    assert published["wiki_sync"]["routine_id"] == "morning-flow"
    assert published["wiki_sync"]["published"] is True
    assert (fake_wiki / "wiki" / "personal" / "exercises" / "routines" / "morning-flow" / "routine.json").exists()
    assert (fake_wiki / "raw" / "personal" / "exercises" / "morning-flow" / "routine.source.json").exists()
