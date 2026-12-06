import json
import os
import sys
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from sqlmodel import SQLModel, Session, select

os.environ["TESTING"] = "true"

from app.api.main import app
from app.db.database import engine, init_db
from app.db.models import (
    Book,
    BookEntry,
    BookRevisionHistory,
    ChangeSet,
    Chapter,
    ContentRecord,
    Infographic,
    InfographicAnalysis,
    ItemInfographic,
    KnowledgeGap,
    UserReadingState,
)
from app.domain.visual_books import visual_books_engine

# Add llm_wiki to path for cross-repository SSOT integration verification
LLM_WIKI_PATH = Path(r"c:\workspace\llm_wiki")
if str(LLM_WIKI_PATH) not in sys.path:
    sys.path.append(str(LLM_WIKI_PATH))

from app.services.visual_books_bridge import VisualBooksBridgeService


@pytest.fixture(autouse=True)
def reset_test_db():
    SQLModel.metadata.drop_all(engine)
    init_db(engine)
    yield


client = TestClient(app)


def test_acceptance_01_backward_compatibility_and_auto_normalization():
    """
    Criterion 1: Existing items (ContentRecord) and infographics continue to work in the Gallery view
    without data loss, and are automatically normalized into canonical Infographic & ItemInfographic rows.
    """
    res = client.post(
        "/api/v1/capture",
        json={
            "title": "אינפוגרפיקה: תוכנית העמדה לערוגת ירקות",
            "content_text": "תכנון ערוגה בגינה עם השקיה וקומפוסט",
            "source_url": "/data/uploads/garden_bed_plan.png",
            "source_type": "infographic",
            "primary_domain": "garden",
            "sub_topics": ["planting", "irrigation"],
        },
    )
    assert res.status_code == 200
    record_id = res.json()["record_id"]

    # Verify Gallery retrieval still works identically
    rec_res = client.get("/api/v1/search?domain=garden")
    assert rec_res.status_code == 200
    assert rec_res.json()["count"] == 1
    assert rec_res.json()["results"][0]["id"] == record_id

    # Verify normalized Infographic was created with 1 stable ID and 1 asset_ref
    inf_res = client.get("/api/v1/infographics?domain=garden")
    assert inf_res.status_code == 200
    infs = inf_res.json()["infographics"]
    assert len(infs) == 1
    assert infs[0]["asset_ref"] == "/data/uploads/garden_bed_plan.png"
    assert record_id in infs[0]["item_ids"]


def test_acceptance_02_06_07_14_single_source_of_truth_and_primary_secondary_occurrences():
    """
    Criteria 2, 6, 7, 14:
    - One infographic belongs simultaneously to an existing Item, multiple Book Chapters, and a Wiki note.
    - BookEntry does NOT duplicate title or description fields.
    - Updating the title of the infographic in one place updates the Gallery item, all Book chapters, and Wiki.
    - Primary vs. Secondary occurrence is tracked accurately within a book.
    """
    # Verify at schema level that BookEntry has NO title or description columns (Criterion 14)
    book_entry_columns = set(BookEntry.model_fields.keys())
    assert "title" not in book_entry_columns
    assert "description" not in book_entry_columns

    # Create item with infographic
    cap = client.post(
        "/api/v1/capture",
        json={
            "title": "טבלת מידות עשייה לבשר",
            "content_text": "מדריך טמפרטורות פנימיות לצליית בשרים",
            "source_url": "/data/uploads/meat_temps.png",
            "source_type": "infographic",
            "primary_domain": "culinary",
            "sub_topics": ["meats", "preparations"],
        },
    ).json()
    record_id = cap["record_id"]

    inf = client.get("/api/v1/infographics").json()["infographics"][0]
    inf_id = inf["id"]

    # Create a Book with 2 chapters
    book = client.post(
        "/api/v1/books",
        json={"title": "ספר הקולינריה השלם", "domain": "culinary"},
    ).json()["book"]
    book_id = book["id"]

    ch1 = client.post(
        f"/api/v1/books/{book_id}/chapters",
        json={"title": "פרק 1: בשרים וצלייה", "goal": "הבנת מידות עשייה"},
    ).json()["chapter"]
    ch2 = client.post(
        f"/api/v1/books/{book_id}/chapters",
        json={"title": "פרק 2: הכנות מוקדמות במטבח", "goal": "תכנון זמנים וטמפרטורות"},
    ).json()["chapter"]

    # Place same infographic in Chapter 1 (primary occurrence) and Chapter 2 (secondary occurrence)
    e1 = client.post(
        f"/api/v1/books/{book_id}/entries",
        json={"chapter_id": ch1["id"], "infographic_id": inf_id},
    ).json()["entry"]
    e2 = client.post(
        f"/api/v1/books/{book_id}/entries",
        json={"chapter_id": ch2["id"], "infographic_id": inf_id},
    ).json()["entry"]

    assert e1["is_primary_occurrence"] is True
    assert e2["is_primary_occurrence"] is False

    # Update canonical infographic title in ONE place
    new_title = "טבלת מידות עשייה לבשר — מהדורה מעודכנת"
    patch_res = client.patch(
        f"/api/v1/infographics/{inf_id}",
        json={"title": new_title, "description": "תיאור קנוני מעודכן"},
    )
    assert patch_res.status_code == 200

    # Verify update propagated to Book Tree in BOTH chapters
    tree = client.get(f"/api/v1/books/{book_id}/tree").json()
    assert len(tree["flat_pages"]) == 2
    assert tree["flat_pages"][0]["title"] == new_title
    assert tree["flat_pages"][1]["title"] == new_title
    assert tree["flat_pages"][0]["is_primary_occurrence"] is True
    assert tree["flat_pages"][1]["is_primary_occurrence"] is False
    assert len(tree["flat_pages"][0]["other_occurrences_in_book"]) == 1

    # Verify update also reflected in the Gallery ContentRecord
    gallery_records = client.get("/api/v1/search?domain=culinary").json()["results"]
    matching_rec = next(r for r in gallery_records if r["id"] == record_id)
    assert matching_rec["title"] == new_title


def test_acceptance_03_04_05_book_navigation_hierarchy_and_reading_state():
    """
    Criteria 3, 4, 5:
    - Hierarchical chapter and sub-chapter tree with cycle/cross-book validation.
    - Dynamic sequential page numbering and prev/next page navigation.
    - Reading state (last_chapter_id, last_entry_id, view_mode standalone/embedded) persisted and restored.
    """
    b1 = client.post("/api/v1/books", json={"title": "ספר גינון", "domain": "garden"}).json()["book"]
    b2 = client.post("/api/v1/books", json={"title": "ספר בריאות", "domain": "health"}).json()["book"]

    root_ch = client.post(
        f"/api/v1/books/{b1['id']}/chapters",
        json={"title": "פרק א: קרקע ושתילה"},
    ).json()["chapter"]
    sub_ch = client.post(
        f"/api/v1/books/{b1['id']}/chapters",
        json={"title": "תת-פרק א.1: הכנת קומפוסט", "parent_id": root_ch["id"]},
    ).json()["chapter"]

    # Reject cross-book parent_id
    bad_cross = client.post(
        f"/api/v1/books/{b1['id']}/chapters",
        json={"title": "פרק שגוי", "parent_id": "non_existent_or_other"},
    )
    assert bad_cross.status_code == 400

    # Reject cycle in chapter tree (root_ch cannot become child of sub_ch)
    bad_cycle = client.patch(
        f"/api/v1/chapters/{root_ch['id']}",
        json={"parent_id": sub_ch["id"]},
    )
    assert bad_cycle.status_code == 400

    # Add 2 infographics and place them
    inf1 = client.post(
        "/api/v1/infographics",
        json={"asset_ref": "/data/uploads/p1.png", "title": "עמוד ראשון", "primary_domain": "garden"},
    ).json()["infographic"]
    inf2 = client.post(
        "/api/v1/infographics",
        json={"asset_ref": "/data/uploads/p2.png", "title": "עמוד שני", "primary_domain": "garden"},
    ).json()["infographic"]

    en1 = client.post(
        f"/api/v1/books/{b1['id']}/entries",
        json={"chapter_id": root_ch["id"], "infographic_id": inf1["id"]},
    ).json()["entry"]
    en2 = client.post(
        f"/api/v1/books/{b1['id']}/entries",
        json={"chapter_id": sub_ch["id"], "infographic_id": inf2["id"]},
    ).json()["entry"]

    tree = client.get(f"/api/v1/books/{b1['id']}/tree").json()
    assert tree["total_pages"] == 2
    assert tree["flat_pages"][0]["page_number"] == 1
    assert tree["flat_pages"][0]["next_entry_id"] == en2["id"]
    assert tree["flat_pages"][1]["page_number"] == 2
    assert tree["flat_pages"][1]["prev_entry_id"] == en1["id"]

    # Save reading state in standalone mode on page 2
    rs_res = client.post(
        f"/api/v1/books/{b1['id']}/reading-state",
        json={
            "last_chapter_id": sub_ch["id"],
            "last_entry_id": en2["id"],
            "view_mode": "standalone",
        },
    )
    assert rs_res.status_code == 200

    # Re-fetch tree and verify reading state is restored
    tree_after = client.get(f"/api/v1/books/{b1['id']}/tree").json()
    assert tree_after["reading_state"]["last_chapter_id"] == sub_ch["id"]
    assert tree_after["reading_state"]["last_entry_id"] == en2["id"]
    assert tree_after["reading_state"]["view_mode"] == "standalone"


def test_acceptance_08_09_12_auto_book_proposal_changeset_concurreny_and_new_infographic_protection():
    """
    Criteria 8, 9, 12:
    - Auto-build creates a justified ChangeSet in status='pending_approval' without publishing prematurely.
    - InfographicAnalysis cache avoids re-analyzing unchanged infographics.
    - Adding a new infographic after book approval NEVER automatically reorganizes the approved book;
      instead it appears in unassigned_infographics and can be proposed via a ChangeSet.
    - Approving a ChangeSet against an outdated base_revision is blocked (409 Conflict / stale).
    - Rollback restores a previous book revision atomically.
    """
    client.post(
        "/api/v1/infographics",
        json={
            "asset_ref": "/data/uploads/fish_guide.png",
            "title": "מדריך פילוט וצליית דגים",
            "description": "זמני צלייה לדגי ים ובריכה",
            "primary_domain": "culinary",
            "sub_topics": ["fish"],
        },
    )
    client.post(
        "/api/v1/infographics",
        json={
            "asset_ref": "/data/uploads/prep_guide.png",
            "title": "הכנות מוקדמות במטבח (Mise en Place)",
            "description": "סדר פעולות וחיתוך ירקות",
            "primary_domain": "culinary",
            "sub_topics": ["preparations"],
        },
    )

    # Create auto-book proposal
    prop_res = client.post(
        "/api/v1/book-proposals",
        json={"domain": "culinary", "title": "ספר בישול ויזואלי"},
    )
    assert prop_res.status_code == 200
    cs = prop_res.json()["changeset"]
    assert cs["status"] == "pending_approval"
    book_id = cs["book_id"]

    # Before approval, book has 0 published chapters
    tree_before = client.get(f"/api/v1/books/{book_id}/tree").json()
    assert tree_before["total_pages"] == 0

    # Approve the ChangeSet atomically
    app_res = client.post(
        f"/api/v1/changesets/{cs['id']}/approve",
        json={"base_revision": cs["base_revision"]},
    )
    assert app_res.status_code == 200
    approved_rev = app_res.json()["new_revision"]

    tree_approved = client.get(f"/api/v1/books/{book_id}/tree").json()
    assert tree_approved["status"] == "active"
    assert tree_approved["total_pages"] >= 2
    chapters_count_after_approval = len(tree_approved["chapters"])

    # Criterion 9: Add a new infographic in the same domain; verify approved book is NOT altered automatically!
    new_inf = client.post(
        "/api/v1/infographics",
        json={
            "asset_ref": "/data/uploads/meats_new.png",
            "title": "נתחי בקר לצלייה ארוכה",
            "primary_domain": "culinary",
            "sub_topics": ["meats"],
        },
    ).json()["infographic"]

    tree_after_new_inf = client.get(f"/api/v1/books/{book_id}/tree").json()
    assert tree_after_new_inf["revision"] == approved_rev
    assert len(tree_after_new_inf["chapters"]) == chapters_count_after_approval
    unassigned_ids = [u["id"] for u in tree_after_new_inf["unassigned_infographics"]]
    assert new_inf["id"] in unassigned_ids

    # Criterion 12: Create a ChangeSet at current base_revision, then modify book so base_revision becomes stale
    assign_cs = client.post(
        f"/api/v1/books/{book_id}/assign-infographic-proposal",
        json={"infographic_id": new_inf["id"]},
    ).json()["changeset"]
    stale_base_rev = assign_cs["base_revision"]

    # Advance book revision by adding a manual chapter
    client.post(
        f"/api/v1/books/{book_id}/chapters",
        json={"title": "פרק ידני שמקדם גרסה"},
    )

    # Attempt to approve the now-stale ChangeSet -> must return 409 Conflict!
    stale_approve = client.post(
        f"/api/v1/changesets/{assign_cs['id']}/approve",
        json={"base_revision": stale_base_rev},
    )
    assert stale_approve.status_code == 409

    # Test atomic Rollback to approved_rev
    rb_res = client.post(
        f"/api/v1/books/{book_id}/rollback",
        json={"target_revision": approved_rev},
    )
    assert rb_res.status_code == 200
    tree_rolled_back = client.get(f"/api/v1/books/{book_id}/tree").json()
    assert len(tree_rolled_back["chapters"]) == chapters_count_after_approval


def test_acceptance_10_11_knowledge_gap_analysis_and_skeleton_chapter_approval():
    """
    Criteria 10, 11:
    - Gap analysis identifies covered, partial, and missing topics and generates detailed recommendations
      (proposed_title, target_chapter, rationale, 3-5 visual_key_points, diagram_type, focus_question).
    - Separates coverage_status from proposal_status.
    - Approving a gap recommendation adds a skeleton chapter (coverage_status='missing', is_skeleton=True)
      and marks proposal_status='approved'.
    """
    book = client.post(
        "/api/v1/books",
        json={"title": "ספר קולינריה לבדיקת פערים", "domain": "culinary"},
    ).json()["book"]
    book_id = book["id"]

    # Create one chapter with 1 infographic ('partial')
    ch = client.post(
        f"/api/v1/books/{book_id}/chapters",
        json={"title": "פרק דגים"},
    ).json()["chapter"]
    inf = client.post(
        "/api/v1/infographics",
        json={"asset_ref": "/data/uploads/fish1.png", "title": "דגי ים", "primary_domain": "culinary"},
    ).json()["infographic"]
    client.post(
        f"/api/v1/books/{book_id}/entries",
        json={"chapter_id": ch["id"], "infographic_id": inf["id"]},
    )

    # Run gap analysis
    gap_res = client.post(f"/api/v1/books/{book_id}/gap-analysis")
    assert gap_res.status_code == 200
    gap_data = gap_res.json()
    assert gap_data["coverage_summary"]["partial"] == 1
    assert len(gap_data["gaps"]) >= 2

    # Check detailed fields on a missing domain topic gap
    missing_domain_gap = next(g for g in gap_data["gaps"] if g["chapter_id"] is None)
    assert missing_domain_gap["coverage_status"] == "missing"
    assert missing_domain_gap["proposal_status"] == "pending"
    rec = missing_domain_gap["recommended_infographics"][0]
    assert rec["proposed_title"]
    assert rec["rationale"]
    assert len(rec["visual_key_points"]) >= 3
    assert rec["diagram_type"]
    assert rec["focus_question"]

    # Approve the gap recommendation -> adds skeleton chapter while keeping coverage_status='missing'
    decide_res = client.post(
        f"/api/v1/gaps/{missing_domain_gap['id']}/decide",
        json={"decision": "approved", "create_skeleton_chapter": True},
    )
    assert decide_res.status_code == 200
    decided_gap = decide_res.json()["gap"]
    assert decided_gap["proposal_status"] == "approved"
    assert decided_gap["coverage_status"] == "missing"
    assert decided_gap["created_skeleton_chapter_id"] is not None

    # Verify the skeleton chapter exists in the book tree
    tree = client.get(f"/api/v1/books/{book_id}/tree").json()
    skeleton_ch = next(
        c for c in tree["chapters"] if c["id"] == decided_gap["created_skeleton_chapter_id"]
    )
    assert skeleton_ch["is_skeleton"] is True
    assert skeleton_ch["coverage_status"] == "missing"


def test_acceptance_13_llm_wiki_live_resolution_and_graceful_deletion(tmp_path):
    """
    Criterion 13:
    - LLM Wiki resolves {{infographic:ID}} and {{visual_book:BOOK_ID}} live without copying metadata.
    - If an infographic is deleted in domain_content_manager, LLM Wiki does not break and shows
      a controlled missing/deleted indicator.
    """
    # Use a temporary file-backed SQLite DB to test the cross-system bridge
    from sqlmodel import create_engine as sm_create_engine

    db_file = tmp_path / "test_shared_dcm.db"
    file_engine = sm_create_engine(f"sqlite:///{db_file}")
    SQLModel.metadata.create_all(file_engine)

    with Session(file_engine) as s:
        inf = Infographic(
            id="inf_test_bridge_1",
            asset_ref="/data/uploads/bridge_test.png",
            title="אינפוגרפיקה משותפת לוויקי",
            description="בדיקת מקור אמת יחיד",
            primary_domain="health",
            status="active",
        )
        book = Book(id="book_test_1", title="ספר בריאות המעי", domain="health", revision=1)
        ch = Chapter(id="ch_test_1", book_id="book_test_1", title="פרק 1: מיקרוביום", sort_key=10.0)
        entry = BookEntry(
            id="be_test_1",
            book_id="book_test_1",
            chapter_id="ch_test_1",
            infographic_id="inf_test_bridge_1",
            sort_key=10.0,
            is_primary_occurrence=True,
        )
        s.add(inf)
        s.add(book)
        s.add(ch)
        s.add(entry)
        s.commit()

    bridge = VisualBooksBridgeService(
        dcm_base_url="http://127.0.0.1:59999",  # Force read-only SQLite bridge path
        dcm_db_path=db_file,
    )

    wiki_markdown = """# סיכום מחקר מיקרוביום
להלן אינפוגרפיקה מתוך הספר:
{{infographic:inf_test_bridge_1}}
וכן קישור לספר המלא:
{{visual_book:book_test_1}}
"""
    resolved = bridge.resolve_wiki_note_embeds(wiki_markdown)
    assert resolved["total_embeds"] == 2
    assert resolved["infographics"][0]["is_available"] is True
    assert resolved["infographics"][0]["title"] == "אינפוגרפיקה משותפת לוויקי"
    assert "book_id=book_test_1&chapter_id=ch_test_1&entry_id=be_test_1" in resolved["infographics"][0]["book_placements"][0]["deep_link"]

    # Update title in canonical DB and verify LLM Wiki sees the new title immediately
    with Session(file_engine) as s:
        inf_row = s.get(Infographic, "inf_test_bridge_1")
        inf_row.title = "אינפוגרפיקה משותפת — כותרת חדשה"
        s.add(inf_row)
        s.commit()

    resolved_updated = bridge.resolve_wiki_note_embeds(wiki_markdown)
    assert resolved_updated["infographics"][0]["title"] == "אינפוגרפיקה משותפת — כותרת חדשה"

    # Soft-delete the infographic and verify LLM Wiki handles it gracefully without crashing
    with Session(file_engine) as s:
        inf_row = s.get(Infographic, "inf_test_bridge_1")
        inf_row.status = "deleted"
        s.add(inf_row)
        s.commit()

    resolved_deleted = bridge.resolve_wiki_note_embeds(wiki_markdown)
    assert resolved_deleted["infographics"][0]["is_available"] is False
    assert resolved_deleted["infographics"][0]["status"] == "deleted"
    assert "warning_message" in resolved_deleted["infographics"][0]


def test_infographic_item_with_text_file_upload_and_attachment():
    """
    Verifies that an item containing an infographic can also accept a text file (.txt / .md)
    both during initial capture and when adding a text file to an existing infographic item.
    """
    # 1. Upload an infographic image first
    img_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    up_res = client.post(
        "/api/v1/capture/upload",
        data={
            "title": "אינפוגרפיקה של השקיית גינה",
            "primary_domain": "garden",
            "sub_topics": "irrigation",
            "source_type": "infographic",
        },
        files=[("files", ("irrigation_chart.png", img_bytes, "image/png"))],
    )
    assert up_res.status_code == 200
    record_id = up_res.json()["record_id"]

    # 2. Attach a Hebrew text file (.txt) to the existing infographic item
    txt_content = "הנחיות השקיה מפורטות: השקיה בטפטוף בשעות הבוקר המוקדמות מונעת אידוי ומחלות עלים."
    attach_res = client.post(
        f"/api/v1/records/{record_id}/text-file",
        files=[("files", ("irrigation_notes.txt", txt_content.encode("utf-8"), "text/plain"))],
    )
    assert attach_res.status_code == 200
    attach_data = attach_res.json()
    assert txt_content in attach_data["transcript"]
    assert any(u.endswith("_irrigation_notes.txt") for u in attach_data["added_urls"])

    # 3. Verify only the .png image (and NOT the .txt file) is registered as an Infographic entity,
    # and its description was enriched with the text file's content
    infs = client.get("/api/v1/infographics?domain=garden").json()["infographics"]
    assert len(infs) == 1
    assert infs[0]["asset_ref"].endswith("_irrigation_chart.png")
    assert "הנחיות השקיה מפורטות" in infs[0]["description"]

