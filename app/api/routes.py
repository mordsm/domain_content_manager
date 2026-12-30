import json
import uuid
from pathlib import Path
from typing import Optional, List
from fastapi import APIRouter, HTTPException, UploadFile, File, Form
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from app.schemas.content import ContentCaptureRequest, ContentEnrichRequest, CookPilotRequest, ContentUpdateRequest
from app.schemas.voice import VoiceCaptureRequest
from app.db.database import engine
from app.db.models import ContentRecord, ContentRelation, Infographic, ItemInfographic
from sqlmodel import Session, select
from app.domain.capture import capture_engine
from app.domain.enrichment import enrichment_engine
from app.domain.retrieval import retrieval_engine
from app.domain.output_builder import output_builder_engine
from app.domain.obsidian_sync import obsidian_sync_engine
from app.domain.cook_pilot import cook_pilot_engine
from app.domain.visual_books import visual_books_engine
from app.config import settings
from app.services.config_service import domain_config_manager
from app.services.video_metadata import fetch_video_metadata
from app.services.noa_speech import synthesize_speech

router = APIRouter(prefix="/api/v1")

TEXT_UPLOAD_EXTENSIONS = (".txt", ".md", ".csv", ".json", ".rtf", ".log", ".yaml", ".yml", ".html", ".htm")


def _is_text_filename(filename: str) -> bool:
    lower = (filename or "").lower().split("?")[0]
    return any(lower.endswith(ext) for ext in TEXT_UPLOAD_EXTENSIONS)


def _decode_text_bytes(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1255", "windows-1255", "latin-1"):
        try:
            return raw_bytes.decode(enc).strip()
        except Exception:
            continue
    return raw_bytes.decode("utf-8", errors="replace").strip()

class SpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=900)


@router.post("/speech")
def speak_text(body: SpeechRequest):
    audio, media_type = synthesize_speech(body.text)
    if not audio:
        raise HTTPException(status_code=503, detail="קול ההקראה אינו זמין כרגע")
    return Response(content=audio, media_type=media_type)


@router.get("/config/domains")
def get_domains_config():
    """Returns the dynamic domains and sub-topics configuration from domains.yaml."""
    return domain_config_manager.get_domains_dict()

@router.get("/utils/video-metadata")
def get_video_metadata(url: str):
    """
    Fetches real video title, thumbnail, and auto-classifies domain and sub-topic.
    """
    if not url or not url.strip():
        raise HTTPException(status_code=400, detail="Missing URL parameter")
    meta = fetch_video_metadata(url.strip())
    return meta

@router.post("/capture")
def capture_content(req: ContentCaptureRequest):
    record = capture_engine.capture_text_or_url(
        title=req.title,
        content_text=req.content_text,
        source_url=req.source_url,
        source_type=req.source_type,
        workspace_id=req.workspace_id,
        owner_id=req.owner_id,
        primary_domain=req.primary_domain,
        domains=req.domains,
        sub_topics=req.sub_topics,
        custom_tags=req.custom_tags
    )
    obsidian_sync_engine.export_record_to_markdown(record)
    visual_books_engine.sync_infographics_from_records()
    return {"status": "CAPTURED", "record_id": record.id, "title": record.title, "domain": record.primary_domain}

@router.post("/capture/upload")
async def upload_file_capture(
    files: List[UploadFile] = File(None),
    file: Optional[UploadFile] = File(None),
    title: Optional[str] = Form(None),
    content_text: Optional[str] = Form(None),
    source_url: Optional[str] = Form(None),
    source_type: str = Form("infographic"),
    primary_domain: str = Form("general"),
    domains: Optional[str] = Form(None),
    sub_topics: Optional[str] = Form(None),
    custom_tags: Optional[str] = Form(None),
    workspace_id: str = Form("default_ws"),
    owner_id: str = Form("default_owner")
):
    uploads_dir = settings.DATA_DIR / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    
    upload_list = [f for f in (files or []) if f.filename]
    if file and file.filename and file not in upload_list:
        upload_list.append(file)

    if not upload_list and not (source_url and source_url.strip()):
        raise HTTPException(status_code=400, detail="לא נשלח קובץ או קישור לקליטה")

    saved_urls = []
    image_saved_urls = []
    extracted_texts = []
    file_names = []

    for item in upload_list:
        unique_filename = f"{uuid.uuid4().hex[:10]}_{item.filename}"
        file_path = uploads_dir / unique_filename
        
        content_bytes = await item.read()
        with open(file_path, "wb") as f:
            f.write(content_bytes)
            
        file_url = f"/data/uploads/{unique_filename}"
        saved_urls.append(file_url)
        file_names.append(item.filename)

        if item.filename.lower().endswith(".pdf"):
            from app.services.pdf_service import extract_pdf_all_page_images, extract_pdf_text

            pdf_txt = extract_pdf_text(file_path)
            if pdf_txt:
                extracted_texts.append(pdf_txt)

            page_paths = extract_pdf_all_page_images(file_path)
            for p in page_paths:
                p_url = f"/data/uploads/{p.name}"
                image_saved_urls.append(p_url)
                if p_url not in saved_urls:
                    saved_urls.append(p_url)
        elif _is_text_filename(item.filename):
            decoded_txt = _decode_text_bytes(content_bytes)
            if decoded_txt:
                extracted_texts.append(decoded_txt)
        else:
            image_saved_urls.append(file_url)

    # Combine video source_url with uploaded files so both coexist in the same cell
    combined_sources = []
    if source_url and source_url.strip():
        combined_sources.append(source_url.strip())
    combined_sources.extend(saved_urls)

    web_url = combined_sources[0] if len(combined_sources) == 1 else json.dumps(combined_sources, ensure_ascii=False)
    
    parsed_domains = [d.strip() for d in domains.split(",")] if domains and domains.strip() else []
    parsed_sub_topics = [st.strip() for st in sub_topics.split(",")] if sub_topics and sub_topics.strip() else []
    parsed_tags = [t.strip() for t in custom_tags.split(",")] if custom_tags and custom_tags.strip() else []
    
    count_str = f" ({len(saved_urls)} קבצים)" if len(saved_urls) > 1 else ""
    record_title = title
    if not record_title:
        if file_names:
            record_title = f"אינפוגרפיקה: {', '.join(file_names[:2])}{count_str}"
        elif source_url:
            record_title = None  # Will auto-fetch from video title
        else:
            record_title = "רשומה חדשה"

    record_text = (content_text or "").strip()
    for ext_txt in extracted_texts:
        if ext_txt not in record_text:
            record_text = f"{record_text}\n\n{ext_txt}".strip() if record_text else ext_txt
    
    effective_source_type = source_type
    if (source_type == "video" or not source_type) and not any(v in (source_url or "") for v in ("youtube.com", "youtu.be", "vimeo.com", ".mp4", ".webm")):
        effective_source_type = "infographic"

    record = capture_engine.capture_text_or_url(
        title=record_title,
        content_text=record_text,
        source_url=web_url,
        original_media_url=image_saved_urls[0] if image_saved_urls else None,
        source_type=effective_source_type,
        workspace_id=workspace_id,
        owner_id=owner_id,
        primary_domain=primary_domain,
        domains=parsed_domains,
        sub_topics=parsed_sub_topics,
        custom_tags=parsed_tags
    )
    obsidian_sync_engine.export_record_to_markdown(record)
    visual_books_engine.sync_infographics_from_records()
    return {
        "status": "UPLOADED_AND_CAPTURED",
        "record_id": record.id,
        "title": record.title,
        "files_count": len(saved_urls),
        "file_urls": saved_urls,
        "source_url": record.source_url,
        "domain": record.primary_domain,
        "sub_topics": parsed_sub_topics
    }

@router.post("/capture/voice")
def capture_voice(req: VoiceCaptureRequest):
    record = capture_engine.capture_voice(
        audio_path=req.audio_path_or_url,
        voice_text=req.voice_note_text,
        workspace_id=req.workspace_id,
        owner_id=req.owner_id
    )
    obsidian_sync_engine.export_record_to_markdown(record)
    return {"status": "CAPTURED_VOICE", "record_id": record.id, "title": record.title, "domain": record.primary_domain}

@router.post("/enrich")
def enrich_content(req: ContentEnrichRequest):
    try:
        record = enrichment_engine.enrich_record(
            record_id=req.record_id,
            primary_domain=req.primary_domain,
            domains=req.domains,
            sub_topics=req.sub_topics,
            custom_tags=req.custom_tags,
            keywords=req.keywords,
            summary=req.summary,
            why_saved=req.why_saved,
            personal_rating=req.personal_rating,
            reliability_layer=req.reliability_layer,
            risk_level=req.risk_level,
            seasonality=req.seasonality,
            domain_specific_data=req.domain_specific_data,
            related_record_ids=req.related_record_ids,
            relation_type=req.relation_type
        )
        obsidian_sync_engine.export_record_to_markdown(record)
        return {"status": "ENRICHED", "record_id": record.id, "status_flag": record.status}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

@router.get("/search")
def search_content(
    query: Optional[str] = None,
    domain: Optional[str] = None,
    sub_topic: Optional[str] = None,
    risk_level: Optional[str] = None,
    seasonality: Optional[str] = None
):
    results = retrieval_engine.search(
        query=query,
        domain=domain,
        sub_topic=sub_topic,
        risk_level=risk_level,
        seasonality=seasonality
    )
    voice_res = retrieval_engine.speak_results_summary(results)
    return {
        "count": len(results),
        "results": [r.dict() for r in results],
        "voice_feedback": voice_res["voice_script"]
    }

@router.post("/obsidian/sync")
def sync_obsidian():
    count = obsidian_sync_engine.sync_all()
    return {"status": "SYNCED", "exported_count": count}

@router.post("/outputs/build")
def build_output(record_ids: List[str], output_type: str = "post", target_title: str = "תוצר חדש"):
    try:
        res = output_builder_engine.assemble_output(
            record_ids=record_ids,
            output_type=output_type,
            target_title=target_title
        )
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

@router.post("/cook-pilot/plan")
def plan_cook(req: CookPilotRequest):
    return cook_pilot_engine.plan_next_cook(
        workspace_id=req.workspace_id,
        owner_id=req.owner_id,
        goal=req.goal,
        available_ingredients=req.available_ingredients,
        avoid_ingredients=req.avoid_ingredients,
        dietary_preferences=req.dietary_preferences,
        equipment=req.equipment,
        servings=req.servings,
        max_minutes=req.max_minutes,
        voice_input=req.voice_input,
        current_step=req.current_step,
        command=req.command,
        include_saved_sources=req.include_saved_sources,
    )

@router.post("/records/{record_id}/cover-image")
@router.post("/records/{record_id}/text-file")
async def add_record_cover_image(
    record_id: str,
    files: List[UploadFile] = File(None),
    file: Optional[UploadFile] = File(None),
):
    uploads_dir = settings.DATA_DIR / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    upload_list = [f for f in (files or []) if f and f.filename]
    if file and file.filename and file not in upload_list:
        upload_list.append(file)
    if not upload_list:
        raise HTTPException(status_code=400, detail="לא נבחר קובץ אינפוגרפיקה או טקסט להעלאה")

    added_urls: list[str] = []
    added_image_urls: list[str] = []
    extracted_texts: list[str] = []

    for item in upload_list:
        unique_filename = f"{uuid.uuid4().hex[:10]}_{item.filename}"
        file_path = uploads_dir / unique_filename
        content_bytes = await item.read()
        with open(file_path, "wb") as f:
            f.write(content_bytes)
        file_url = f"/data/uploads/{unique_filename}"
        added_urls.append(file_url)
        if _is_text_filename(item.filename):
            decoded_txt = _decode_text_bytes(content_bytes)
            if decoded_txt:
                extracted_texts.append(decoded_txt)
        else:
            added_image_urls.append(file_url)

    with Session(engine) as session:
        record = session.get(ContentRecord, record_id)
        if not record:
            raise HTTPException(status_code=404, detail="רשומה לא נמצאה")

        existing_urls: list[str] = []
        if record.source_url:
            try:
                parsed = json.loads(record.source_url)
                if isinstance(parsed, list):
                    existing_urls = [str(u) for u in parsed if u]
                elif isinstance(parsed, str) and parsed.strip():
                    existing_urls = [parsed.strip()]
            except Exception:
                if record.source_url.strip():
                    existing_urls = [record.source_url.strip()]

        combined = existing_urls + added_urls
        record.source_url = combined[0] if len(combined) == 1 else json.dumps(combined, ensure_ascii=False)
        if not record.original_media_url and added_image_urls:
            record.original_media_url = added_image_urls[0]

        if extracted_texts:
            current_transcript = (record.transcript or "").strip()
            if current_transcript.startswith("קבצי אינפוגרפיקה הועלו:"):
                current_transcript = ""
            for ext_txt in extracted_texts:
                if ext_txt not in current_transcript:
                    current_transcript = f"{current_transcript}\n\n{ext_txt}".strip() if current_transcript else ext_txt
            record.transcript = current_transcript

            current_summary = (record.summary or "").strip()
            if (
                not current_summary
                or current_summary == (record.title or "").strip()
                or current_summary.startswith("קבצי אינפוגרפיקה הועלו:")
            ):
                record.summary = current_transcript[:240] + ("..." if len(current_transcript) > 240 else "")

            # Also update canonical Infographic description if linked
            item_links = session.exec(
                select(ItemInfographic).where(ItemInfographic.item_id == record.id)
            ).all()
            for lnk in item_links:
                inf_obj = session.get(Infographic, lnk.infographic_id)
                if inf_obj:
                    inf_obj.description = record.summary or record.transcript
                    inf_obj.revision += 1
                    session.add(inf_obj)

        session.add(record)
        session.commit()
        session.refresh(record)

        obsidian_sync_engine.export_record_to_markdown(record)
        visual_books_engine.sync_infographics_from_records(session)
        return {
            "status": "COVER_IMAGE_ADDED",
            "record_id": record.id,
            "added_count": len(added_urls),
            "added_urls": added_urls,
            "cover_url": added_image_urls[0] if added_image_urls else added_urls[0],
            "source_url": record.source_url,
            "extracted_text": "\n\n".join(extracted_texts),
            "transcript": record.transcript,
            "summary": record.summary,
        }

@router.get("/records/{record_id}/markdown")
def get_record_markdown(record_id: str):
    with Session(engine) as session:
        record = session.get(ContentRecord, record_id)
        if not record:
            raise HTTPException(status_code=404, detail="רשומה לא נמצאה")
        filepath = obsidian_sync_engine.export_record_to_markdown(record)
        if filepath and filepath.exists():
            return FileResponse(filepath, media_type="text/markdown", filename=filepath.name)
        raise HTTPException(status_code=404, detail="קובץ Markdown לא נמצא")

@router.delete("/records/{record_id}")
def delete_record(record_id: str):
    with Session(engine) as session:
        record = session.get(ContentRecord, record_id)
        if not record:
            raise HTTPException(status_code=404, detail="רשומה לא נמצאה")
        
        # Delete related ItemInfographic links and soft-delete orphaned Infographics
        item_links = session.exec(
            select(ItemInfographic).where(ItemInfographic.item_id == record_id)
        ).all()
        affected_inf_ids = [lnk.infographic_id for lnk in item_links]
        for lnk in item_links:
            session.delete(lnk)
        session.flush()
        for inf_id in affected_inf_ids:
            other_links = session.exec(
                select(ItemInfographic).where(ItemInfographic.infographic_id == inf_id)
            ).all()
            if not other_links:
                inf_obj = session.get(Infographic, inf_id)
                if inf_obj:
                    inf_obj.status = "deleted"
                    session.add(inf_obj)

        # Delete related links
        relations = session.exec(
            select(ContentRelation).where(
                (ContentRelation.source_id == record_id) | (ContentRelation.target_id == record_id)
            )
        ).all()
        for rel in relations:
            session.delete(rel)
            
        # Delete Obsidian markdown file
        obsidian_sync_engine.delete_record_markdown(record)
        
        session.delete(record)
        session.commit()
        return {"status": "DELETED", "record_id": record_id}

@router.put("/records/{record_id}")
def update_record(record_id: str, req: ContentUpdateRequest):
    with Session(engine) as session:
        record = session.get(ContentRecord, record_id)
        if not record:
            raise HTTPException(status_code=404, detail="רשומה לא נמצאה")
        
        if req.title is not None:
            record.title = req.title
        if req.summary is not None:
            record.summary = req.summary
        if req.transcript is not None:
            record.transcript = req.transcript
        if req.primary_domain is not None:
            record.primary_domain = req.primary_domain
        if req.domains is not None:
            record.domains_json = json.dumps(req.domains, ensure_ascii=False)
        if req.sub_topics is not None:
            record.sub_topics_json = json.dumps(req.sub_topics, ensure_ascii=False)
        if req.custom_tags is not None:
            record.custom_tags_json = json.dumps(req.custom_tags, ensure_ascii=False)
        if req.source_url is not None:
            record.source_url = req.source_url
        if req.source_type is not None:
            record.source_type = req.source_type

        session.add(record)
        session.commit()
        session.refresh(record)

        # Keep single-image canonical Infographic synchronized when record is edited from Gallery
        visual_books_engine.sync_infographics_from_records(session)
        item_links = session.exec(
            select(ItemInfographic).where(ItemInfographic.item_id == record.id)
        ).all()
        if len(item_links) == 1:
            inf_obj = session.get(Infographic, item_links[0].infographic_id)
            if inf_obj:
                if req.title is not None:
                    inf_obj.title = req.title
                if req.summary is not None:
                    inf_obj.description = req.summary
                if req.primary_domain is not None:
                    inf_obj.primary_domain = req.primary_domain
                if req.sub_topics is not None:
                    inf_obj.sub_topics_json = json.dumps(req.sub_topics, ensure_ascii=False)
                inf_obj.revision += 1
                session.add(inf_obj)
                session.commit()

        obsidian_sync_engine.export_record_to_markdown(record)
        return {"status": "UPDATED", "record_id": record.id, "title": record.title}


# ==============================================================================
# Visual Books & Normalized Infographic Endpoints (Section 9)
# ==============================================================================

class InfographicCreateRequest(BaseModel):
    asset_ref: str
    title: str
    description: Optional[str] = None
    primary_domain: str = "general"
    sub_topics: Optional[List[str]] = None
    tags: Optional[List[str]] = None
    item_id: Optional[str] = None


class InfographicUpdateRequest(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    primary_domain: Optional[str] = None
    sub_topics: Optional[List[str]] = None
    tags: Optional[List[str]] = None
    status: Optional[str] = None


class BookCreateRequest(BaseModel):
    title: str
    domain: str = "general"
    scope: Optional[dict] = None
    status: str = "active"


class ChapterCreateRequest(BaseModel):
    title: str
    parent_id: Optional[str] = None
    goal: Optional[str] = None
    sort_key: Optional[float] = None
    coverage_status: str = "unassessed"
    is_skeleton: bool = False


class ChapterUpdateRequest(BaseModel):
    title: Optional[str] = None
    parent_id: Optional[str] = "__UNSET__"
    goal: Optional[str] = None
    sort_key: Optional[float] = None
    coverage_status: Optional[str] = None


class BookEntryCreateRequest(BaseModel):
    chapter_id: str
    infographic_id: str
    sort_key: Optional[float] = None
    is_primary_occurrence: Optional[bool] = None


class BookEntryUpdateRequest(BaseModel):
    chapter_id: Optional[str] = None
    sort_key: Optional[float] = None
    is_primary_occurrence: Optional[bool] = None


class ReadingStateRequest(BaseModel):
    last_chapter_id: Optional[str] = None
    last_entry_id: Optional[str] = None
    view_mode: str = "embedded"
    user_id: str = "default_owner"


class BookProposalRequest(BaseModel):
    domain: str
    title: Optional[str] = None
    book_id: Optional[str] = None
    infographic_ids: Optional[List[str]] = None


class AssignInfographicProposalRequest(BaseModel):
    infographic_id: str
    target_chapter_id: Optional[str] = None


class ChangeSetApproveRequest(BaseModel):
    base_revision: Optional[int] = None
    modified_operations: Optional[dict] = None


class GapDecisionRequest(BaseModel):
    decision: str  # "approved" | "rejected"
    edited_title: Optional[str] = None
    edited_rationale: Optional[str] = None
    create_skeleton_chapter: bool = True


class RollbackBookRequest(BaseModel):
    target_revision: int


@router.get("/infographics")
def list_infographics(domain: Optional[str] = None, include_deleted: bool = False):
    items = visual_books_engine.list_infographics(domain=domain, include_deleted=include_deleted)
    return {"total": len(items), "infographics": items}


@router.post("/infographics")
def create_infographic(req: InfographicCreateRequest):
    inf = visual_books_engine.create_infographic(
        asset_ref=req.asset_ref,
        title=req.title,
        description=req.description,
        primary_domain=req.primary_domain,
        sub_topics=req.sub_topics,
        tags=req.tags,
        item_id=req.item_id,
    )
    return {"status": "CREATED", "infographic": inf}


@router.get("/infographics/{infographic_id}")
def get_infographic(infographic_id: str):
    inf = visual_books_engine.get_infographic(infographic_id)
    if not inf:
        raise HTTPException(status_code=404, detail="אינפוגרפיקה לא נמצאה")
    return inf


@router.patch("/infographics/{infographic_id}")
def patch_infographic(infographic_id: str, req: InfographicUpdateRequest):
    try:
        inf = visual_books_engine.update_infographic(
            infographic_id=infographic_id,
            title=req.title,
            description=req.description,
            primary_domain=req.primary_domain,
            sub_topics=req.sub_topics,
            tags=req.tags,
            status=req.status,
        )
        return {"status": "UPDATED", "infographic": inf}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.delete("/infographics/{infographic_id}")
def delete_infographic(infographic_id: str):
    try:
        inf = visual_books_engine.update_infographic(
            infographic_id=infographic_id,
            status="deleted",
        )
        return {"status": "DELETED", "infographic": inf}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/books")
def list_books(domain: Optional[str] = None):
    books = visual_books_engine.list_books(domain=domain)
    return {"total": len(books), "books": books}


@router.post("/books")
def create_book(req: BookCreateRequest):
    book = visual_books_engine.create_book(
        title=req.title,
        domain=req.domain,
        scope=req.scope,
        status=req.status,
    )
    return {"status": "CREATED", "book": book}


@router.get("/books/{book_id}/tree")
def get_book_tree(book_id: str, user_id: str = "default_owner"):
    try:
        return visual_books_engine.get_book_tree(book_id=book_id, user_id=user_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/books/{book_id}/chapters")
def create_book_chapter(book_id: str, req: ChapterCreateRequest):
    try:
        ch = visual_books_engine.create_chapter(
            book_id=book_id,
            title=req.title,
            parent_id=req.parent_id,
            goal=req.goal,
            sort_key=req.sort_key,
            coverage_status=req.coverage_status,
            is_skeleton=req.is_skeleton,
        )
        return {"status": "CREATED", "chapter": ch}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.patch("/chapters/{chapter_id}")
def patch_chapter(chapter_id: str, req: ChapterUpdateRequest):
    try:
        ch = visual_books_engine.update_chapter(
            chapter_id=chapter_id,
            title=req.title,
            parent_id=req.parent_id,
            goal=req.goal,
            sort_key=req.sort_key,
            coverage_status=req.coverage_status,
        )
        return {"status": "UPDATED", "chapter": ch}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/books/{book_id}/entries")
def create_book_entry(book_id: str, req: BookEntryCreateRequest):
    try:
        entry = visual_books_engine.add_book_entry(
            book_id=book_id,
            chapter_id=req.chapter_id,
            infographic_id=req.infographic_id,
            sort_key=req.sort_key,
            is_primary_occurrence=req.is_primary_occurrence,
        )
        return {"status": "CREATED", "entry": entry}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.patch("/books/{book_id}/entries/{entry_id}")
def patch_book_entry(book_id: str, entry_id: str, req: BookEntryUpdateRequest):
    try:
        entry = visual_books_engine.update_book_entry(
            book_id=book_id,
            entry_id=entry_id,
            chapter_id=req.chapter_id,
            sort_key=req.sort_key,
            is_primary_occurrence=req.is_primary_occurrence,
        )
        return {"status": "UPDATED", "entry": entry}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/books/{book_id}/entries/{entry_id}")
def remove_book_entry(book_id: str, entry_id: str):
    try:
        return visual_books_engine.delete_book_entry(book_id=book_id, entry_id=entry_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/books/{book_id}/reading-state")
def update_reading_state(book_id: str, req: ReadingStateRequest):
    state = visual_books_engine.save_reading_state(
        book_id=book_id,
        last_chapter_id=req.last_chapter_id,
        last_entry_id=req.last_entry_id,
        view_mode=req.view_mode,
        user_id=req.user_id,
    )
    return {"status": "SAVED", "reading_state": state}


@router.post("/book-proposals")
def create_book_proposal(req: BookProposalRequest):
    try:
        cs = visual_books_engine.create_book_proposal(
            domain=req.domain,
            title=req.title,
            book_id=req.book_id,
            infographic_ids=req.infographic_ids,
        )
        return {"status": "PROPOSAL_CREATED", "changeset": cs}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/books/{book_id}/assign-infographic-proposal")
def create_assign_infographic_proposal(book_id: str, req: AssignInfographicProposalRequest):
    try:
        cs = visual_books_engine.create_new_infographic_assignment_proposal(
            book_id=book_id,
            infographic_id=req.infographic_id,
            target_chapter_id=req.target_chapter_id,
        )
        return {"status": "PROPOSAL_CREATED", "changeset": cs}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/books/{book_id}/gap-analysis")
def run_book_gap_analysis(book_id: str):
    try:
        return visual_books_engine.run_gap_analysis(book_id=book_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/gaps/{gap_id}/decide")
def decide_knowledge_gap(gap_id: str, req: GapDecisionRequest):
    try:
        gap = visual_books_engine.decide_knowledge_gap(
            gap_id=gap_id,
            decision=req.decision,
            edited_title=req.edited_title,
            edited_rationale=req.edited_rationale,
            create_skeleton_chapter=req.create_skeleton_chapter,
        )
        return {"status": "DECIDED", "gap": gap}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/changesets/{changeset_id}")
def get_changeset(changeset_id: str):
    cs = visual_books_engine.get_changeset(changeset_id)
    if not cs:
        raise HTTPException(status_code=404, detail="ChangeSet לא נמצא")
    return cs


@router.post("/changesets/{changeset_id}/approve")
def approve_changeset(changeset_id: str, req: Optional[ChangeSetApproveRequest] = None):
    try:
        res = visual_books_engine.approve_changeset(
            changeset_id=changeset_id,
            expected_base_revision=req.base_revision if req else None,
            modified_operations=req.modified_operations if req else None,
        )
        return res
    except RuntimeError as e:
        if "STALE_REVISION" in str(e):
            raise HTTPException(status_code=409, detail=str(e))
        raise HTTPException(status_code=400, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/changesets/{changeset_id}/reject")
def reject_changeset(changeset_id: str):
    try:
        return visual_books_engine.reject_changeset(changeset_id=changeset_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/books/{book_id}/rollback")
def rollback_book(book_id: str, req: RollbackBookRequest):
    try:
        return visual_books_engine.rollback_book_revision(
            book_id=book_id,
            target_revision=req.target_revision,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class ExerciseDraftReviewRequest(BaseModel):
    reviewer: str
    approved: bool
    approved_proposed_ids: List[int] = Field(default_factory=list)
    anatomy_approved: bool = False
    notes: str = ""


@router.get("/skills")
def list_dcm_skills():
    from app.domain.exercise_intake import discover_registered_skills, detect_provider_capabilities

    return {
        "skills": discover_registered_skills(),
        "providers": detect_provider_capabilities(),
    }


@router.post("/intake/infographic-to-exercise-player")
async def intake_infographic_to_exercise_player(
    file: Optional[UploadFile] = File(None),
    routine_json: Optional[str] = Form(None),
    routine_id: Optional[str] = Form(None),
    title: Optional[str] = Form(None),
    workspace_id: str = Form("default_ws"),
    owner_id: str = Form("default_owner"),
):
    from app.domain.exercise_intake import exercise_intake_service

    source_bytes: Optional[bytes] = None
    source_filename: Optional[str] = None
    if file and file.filename:
        source_bytes = await file.read()
        source_filename = file.filename

    supplied_exercises = None
    if routine_json and routine_json.strip():
        try:
            parsed = json.loads(routine_json)
            if not isinstance(parsed, list):
                raise ValueError("routine_json must be a JSON array")
            supplied_exercises = parsed
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid_routine_json: {exc}")

    if not source_bytes and supplied_exercises is None:
        raise HTTPException(status_code=400, detail="image_or_routine_json_required")

    try:
        manifest = exercise_intake_service.run_infographic_intake(
            source_bytes=source_bytes,
            source_filename=source_filename,
            routine_id=routine_id,
            title=title,
            workspace_id=workspace_id,
            owner_id=owner_id,
            supplied_exercises=supplied_exercises,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return manifest


@router.post("/intake/infographic-to-exercise-player/autonomous")
async def start_autonomous_exercise_infographic_intake(
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
    routine_id: Optional[str] = Form(None),
    generate_gifs: bool = Form(True),
    sync_draft_to_wiki: bool = Form(True),
):
    from app.domain.exercise_intake import _detect_image_ext
    from app.domain.exercise_intake_jobs import dcm_infographic_job_manager, load_dcm_openai_api_key

    raw = await file.read()
    if not raw or len(raw) > 20_000_000:
        raise HTTPException(status_code=400, detail="invalid_or_too_large_image")
    if _detect_image_ext(raw) is None:
        raise HTTPException(status_code=400, detail="unsupported_image_format")
    if not load_dcm_openai_api_key():
        raise HTTPException(status_code=503, detail="OPENAI_API_KEY_not_configured")

    return dcm_infographic_job_manager.start_job(
        source_bytes=raw,
        source_filename=file.filename or "infographic.jpg",
        preferred_title=(title or "").strip() or None,
        preferred_slug=(routine_id or "").strip() or None,
        generate_gifs=bool(generate_gifs),
        sync_draft_to_wiki=bool(sync_draft_to_wiki),
        record_in_dcm_db=True,
    )


@router.get("/intake/infographic-to-exercise-player/jobs")
def list_exercise_infographic_jobs():
    from app.domain.exercise_intake_jobs import dcm_infographic_job_manager

    jobs = dcm_infographic_job_manager.list_jobs()
    return {"count": len(jobs), "jobs": jobs}


@router.get("/intake/infographic-to-exercise-player/jobs/{job_id}")
def get_exercise_infographic_job(job_id: str):
    from app.domain.exercise_intake_jobs import dcm_infographic_job_manager

    job = dcm_infographic_job_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job_not_found")
    return job


@router.get("/intake/infographic-to-exercise-player/{draft_id}")
def get_exercise_intake_draft(draft_id: str):
    from app.domain.exercise_intake import exercise_intake_service

    try:
        manifest = exercise_intake_service.get_draft(draft_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not manifest:
        raise HTTPException(status_code=404, detail="draft_not_found")
    return manifest


@router.post("/intake/infographic-to-exercise-player/{draft_id}/review")
def review_exercise_intake_draft(draft_id: str, req: ExerciseDraftReviewRequest):
    from app.domain.exercise_intake import exercise_intake_service

    try:
        return exercise_intake_service.review_draft(
            draft_id,
            reviewer=req.reviewer,
            approved=req.approved,
            approved_proposed_ids=req.approved_proposed_ids,
            anatomy_approved=req.anatomy_approved,
            notes=req.notes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail="draft_not_found")


@router.post("/intake/infographic-to-exercise-player/{draft_id}/publish")
def publish_exercise_intake_draft(draft_id: str, sync_to_wiki: bool = False):
    from app.domain.exercise_intake import exercise_intake_service

    try:
        return exercise_intake_service.publish_draft(draft_id, sync_to_wiki=sync_to_wiki)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail="draft_not_found")
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))






