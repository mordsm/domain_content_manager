import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from sqlmodel import Session, select
from app.config import settings
from app.db.database import engine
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
    now_iso,
)
from app.services.config_service import domain_config_manager
from app.services.llm_service import llm_service

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".bmp")
TEXT_FILE_EXTENSIONS = (".txt", ".md", ".csv", ".json", ".rtf", ".log", ".yaml", ".yml", ".html", ".htm")

DIAGRAM_TYPES_BY_SUBTOPIC = {
    "preparations": "תרשים זרימה ותהליך שלבי (Flowchart)",
    "meats": "טבלת השוואה ומידות עשייה (Comparison Matrix)",
    "fish": "צ'ק-ליסט וזמני הכנה (Checklist)",
    "baking": "ציר זמן וטמפרטורות (Timeline)",
    "soil": "אנטומיה של מערכת ושכבות קרקע (System Anatomy)",
    "irrigation": "תרשים זרימה ומשטר השקיה (Flowchart)",
    "planting": "מפת העמדה ועונתיות (Concept & Layout Map)",
    "herbs": "מפת מושגים ושימושים (Concept Map)",
    "gut": "אנטומיה של מערכת העיכול וציר מעי-מוח (System Anatomy)",
    "sleep": "ציר זמן מחזורי (Timeline)",
    "fasting": "ציר זמן מטבולי (Timeline)",
}


def _extract_image_urls_from_record(record: ContentRecord) -> List[str]:
    """Extracts all image/infographic URLs from a ContentRecord's source_url and original_media_url."""
    urls: List[str] = []
    raw = (record.source_url or "").strip()
    if raw:
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    for u in parsed:
                        if isinstance(u, str) and u.strip():
                            urls.append(u.strip())
            except Exception:
                urls.append(raw)
        else:
            urls.append(raw)

    if record.original_media_url and record.original_media_url.strip():
        u = record.original_media_url.strip()
        if u not in urls:
            urls.append(u)

    image_urls = []
    for u in urls:
        u_lower = u.lower().split("?")[0]
        if any(u_lower.endswith(ext) for ext in TEXT_FILE_EXTENSIONS):
            continue

        # If PDF file, resolve all page images (so user can flip through all pages)
        if u_lower.endswith(".pdf"):
            pdf_filename = u.split("/")[-1]
            pdf_disk_path = settings.DATA_DIR / "uploads" / pdf_filename
            if pdf_disk_path.exists():
                from app.services.pdf_service import extract_pdf_all_page_images

                page_paths = extract_pdf_all_page_images(pdf_disk_path)
                if page_paths:
                    for p in page_paths:
                        p_url = f"/data/uploads/{p.name}"
                        if p_url not in image_urls:
                            image_urls.append(p_url)
                    continue

        if (
            u.startswith("/data/uploads/")
            or any(u_lower.endswith(ext) for ext in IMAGE_EXTENSIONS)
            or record.source_type in ("infographic", "image")
        ):
            if not any(v in u_lower for v in ("youtube.com", "youtu.be", "vimeo.com", "tiktok.com")):
                if u not in image_urls:
                    image_urls.append(u)
    return image_urls


def _infographic_sequence_key(title: str, asset_ref: str = "") -> tuple:
    """Orders numbered infographics by part (א, ב, ג) and the number in the file name or title."""
    part_order = "אבגדהוזחטיכלמנסעפצקרשת"
    part = 99
    part_match = re.search(r"חלק\s+([א-ת])", title or "")
    if part_match:
        found = part_order.find(part_match.group(1))
        if found >= 0:
            part = found
    file_match = re.search(r"-(\d+)(?:\.[a-z0-9]+)?$", (asset_ref or "").lower().split("?")[0])
    title_match = re.search(r"#\s*(\d+)", title or "")
    if file_match:
        number = int(file_match.group(1))
    elif title_match:
        number = int(title_match.group(1))
    else:
        number = 1_000_000
    return (part, number, title or "")


def _extract_text_file_urls_from_record(record: ContentRecord) -> List[str]:
    """Extracts all attached text file URLs (.txt, .md, etc.) from a ContentRecord's source_url."""
    urls: List[str] = []
    raw = (record.source_url or "").strip()
    if raw:
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    for u in parsed:
                        if isinstance(u, str) and u.strip():
                            urls.append(u.strip())
            except Exception:
                urls.append(raw)
        else:
            urls.append(raw)

    text_urls = []
    for u in urls:
        u_lower = u.lower().split("?")[0]
        if any(u_lower.endswith(ext) for ext in TEXT_FILE_EXTENSIONS):
            if u not in text_urls:
                text_urls.append(u)
    return text_urls


def _resolve_infographic_text_attachments(session: Session, infographic_id: str) -> Dict[str, Any]:
    """Finds attached text files and full transcript text from any ContentRecord linked to this Infographic."""
    item_links = session.exec(
        select(ItemInfographic).where(ItemInfographic.infographic_id == infographic_id)
    ).all()
    text_file_urls: List[str] = []
    text_chunks: List[str] = []
    item_ids: List[str] = []
    for lnk in item_links:
        item_ids.append(lnk.item_id)
        rec = session.get(ContentRecord, lnk.item_id)
        if not rec:
            continue
        for tu in _extract_text_file_urls_from_record(rec):
            if tu not in text_file_urls:
                text_file_urls.append(tu)
        tr = (rec.transcript or "").strip()
        if tr and not tr.startswith("קבצי אינפוגרפיקה הועלו:"):
            if tr not in text_chunks:
                text_chunks.append(tr)
    return {
        "item_ids": item_ids,
        "text_file_urls": text_file_urls,
        "full_text": "\n\n".join(text_chunks),
    }


def _compute_asset_hash(asset_ref: str, title: str, description: Optional[str]) -> str:
    """Computes a deterministic SHA-256 content hash for an infographic asset and its metadata."""
    h = hashlib.sha256()
    if asset_ref.startswith("/data/uploads/"):
        rel = asset_ref.replace("/data/uploads/", "", 1)
        fpath = settings.DATA_DIR / "uploads" / rel
        if fpath.exists() and fpath.is_file():
            try:
                h.update(fpath.read_bytes())
            except Exception:
                h.update(asset_ref.encode("utf-8"))
        else:
            h.update(asset_ref.encode("utf-8"))
    else:
        h.update(asset_ref.encode("utf-8"))
    h.update(f"|{title}|{description or ''}".encode("utf-8"))
    return h.hexdigest()


class VisualBooksEngine:
    """
    Canonical engine for normalized Infographics, Visual Books, Chapters, BookEntries,
    InfographicAnalysis caching, KnowledgeGaps, and atomic ChangeSet approvals.
    """

    # --------------------------------------------------------------------------
    # 1. Non-Destructive Infographic Normalization & Sync
    # --------------------------------------------------------------------------

    def sync_infographics_from_records(self, session: Optional[Session] = None) -> Dict[str, int]:
        """
        Scans all ContentRecord rows and ensures every infographic image has a canonical
        Infographic entity and an ItemInfographic link.
        Completely non-destructive to existing ContentRecord rows.
        """
        own_session = False
        if session is None:
            session = Session(engine)
            own_session = True

        created_infographics = 0
        created_links = 0
        try:
            records = session.exec(select(ContentRecord)).all()
            existing_infographics = {
                inf.asset_ref: inf for inf in session.exec(select(Infographic)).all()
            }
            existing_links = {
                (lnk.item_id, lnk.infographic_id): lnk
                for lnk in session.exec(select(ItemInfographic)).all()
            }

            for rec in records:
                img_urls = _extract_image_urls_from_record(rec)
                if not img_urls:
                    continue

                for idx, asset_ref in enumerate(img_urls):
                    inf = existing_infographics.get(asset_ref)
                    if not inf:
                        title = rec.title if len(img_urls) == 1 else f"{rec.title} (#{idx + 1})"
                        desc = rec.summary or rec.transcript or ""
                        content_hash = _compute_asset_hash(asset_ref, title, desc)
                        inf = Infographic(
                            asset_ref=asset_ref,
                            title=title,
                            description=desc,
                            revision=1,
                            content_hash=content_hash,
                            primary_domain=rec.primary_domain or "general",
                            sub_topics_json=rec.sub_topics_json or "[]",
                            tags_json=rec.custom_tags_json or rec.keywords_json or "[]",
                            status="active",
                        )
                        session.add(inf)
                        session.flush()
                        existing_infographics[asset_ref] = inf
                        created_infographics += 1

                    if (rec.id, inf.id) not in existing_links:
                        lnk = ItemInfographic(
                            item_id=rec.id,
                            infographic_id=inf.id,
                            sort_key=float((idx + 1) * 10),
                        )
                        session.add(lnk)
                        existing_links[(rec.id, inf.id)] = lnk
                        created_links += 1

            session.commit()
            return {
                "created_infographics": created_infographics,
                "created_links": created_links,
                "total_infographics": len(existing_infographics),
            }
        finally:
            if own_session:
                session.close()

    def serialize_infographic(
        self, inf: Infographic, session: Session, include_locations: bool = True
    ) -> Dict[str, Any]:
        """Serializes an Infographic entity with optional book/chapter and item locations."""
        try:
            sub_topics = json.loads(inf.sub_topics_json or "[]")
        except Exception:
            sub_topics = []
        try:
            tags = json.loads(inf.tags_json or "[]")
        except Exception:
            tags = []

        data: Dict[str, Any] = {
            "id": inf.id,
            "asset_ref": inf.asset_ref,
            "title": inf.title,
            "description": inf.description or "",
            "revision": inf.revision,
            "content_hash": inf.content_hash,
            "primary_domain": inf.primary_domain,
            "sub_topics": sub_topics,
            "tags": tags,
            "status": inf.status,
            "created_at": inf.created_at,
            "updated_at": inf.updated_at,
        }

        if include_locations:
            att = _resolve_infographic_text_attachments(session, inf.id)
            data["item_ids"] = att["item_ids"]
            data["text_file_urls"] = att["text_file_urls"]
            data["full_text"] = att["full_text"]

            entries = session.exec(
                select(BookEntry).where(BookEntry.infographic_id == inf.id)
            ).all()
            placements = []
            for entry in entries:
                book = session.get(Book, entry.book_id)
                chapter = session.get(Chapter, entry.chapter_id)
                if book and chapter:
                    placements.append(
                        {
                            "entry_id": entry.id,
                            "book_id": book.id,
                            "book_title": book.title,
                            "chapter_id": chapter.id,
                            "chapter_title": chapter.title,
                            "is_primary_occurrence": entry.is_primary_occurrence,
                            "sort_key": entry.sort_key,
                        }
                    )
            data["book_placements"] = placements
        return data

    def list_infographics(
        self,
        domain: Optional[str] = None,
        include_deleted: bool = False,
    ) -> List[Dict[str, Any]]:
        with Session(engine) as session:
            self.sync_infographics_from_records(session)
            stmt = select(Infographic)
            if not include_deleted:
                stmt = stmt.where(Infographic.status == "active")
            if domain and domain not in ("all", ""):
                stmt = stmt.where(Infographic.primary_domain == domain)
            stmt = stmt.order_by(Infographic.updated_at.desc())
            rows = session.exec(stmt).all()
            if domain == "garden":
                rows = sorted(rows, key=lambda inf: _infographic_sequence_key(inf.title, inf.asset_ref))
            return [self.serialize_infographic(r, session) for r in rows]

    def get_infographic(self, infographic_id: str) -> Optional[Dict[str, Any]]:
        with Session(engine) as session:
            self.sync_infographics_from_records(session)
            inf = session.get(Infographic, infographic_id)
            if not inf:
                return None
            return self.serialize_infographic(inf, session, include_locations=True)

    def create_infographic(
        self,
        asset_ref: str,
        title: str,
        description: Optional[str] = None,
        primary_domain: str = "general",
        sub_topics: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        item_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        with Session(engine) as session:
            content_hash = _compute_asset_hash(asset_ref, title, description)
            inf = Infographic(
                asset_ref=asset_ref,
                title=title,
                description=description or "",
                revision=1,
                content_hash=content_hash,
                primary_domain=primary_domain or "general",
                sub_topics_json=json.dumps(sub_topics or [], ensure_ascii=False),
                tags_json=json.dumps(tags or [], ensure_ascii=False),
                status="active",
            )
            session.add(inf)
            session.flush()

            if item_id:
                rec = session.get(ContentRecord, item_id)
                if rec:
                    lnk = ItemInfographic(
                        item_id=rec.id,
                        infographic_id=inf.id,
                        sort_key=10.0,
                    )
                    session.add(lnk)
            session.commit()
            session.refresh(inf)
            return self.serialize_infographic(inf, session)

    def update_infographic(
        self,
        infographic_id: str,
        title: Optional[str] = None,
        description: Optional[str] = None,
        primary_domain: Optional[str] = None,
        sub_topics: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Updates the canonical Infographic entity in one place.
        Because BookEntry and LLM Wiki resolve title/description live from Infographic,
        the change immediately reflects across the Gallery, all Book Chapters, and LLM Wiki.
        """
        with Session(engine) as session:
            inf = session.get(Infographic, infographic_id)
            if not inf:
                raise ValueError(f"Infographic not found: {infographic_id}")

            changed = False
            if title is not None and title != inf.title:
                inf.title = title
                changed = True
            if description is not None and description != inf.description:
                inf.description = description
                changed = True
            if primary_domain is not None and primary_domain != inf.primary_domain:
                inf.primary_domain = primary_domain
                changed = True
            if sub_topics is not None:
                inf.sub_topics_json = json.dumps(sub_topics, ensure_ascii=False)
                changed = True
            if tags is not None:
                inf.tags_json = json.dumps(tags, ensure_ascii=False)
                changed = True
            if status is not None and status != inf.status:
                inf.status = status
                changed = True

            if changed:
                inf.revision += 1
                inf.content_hash = _compute_asset_hash(inf.asset_ref, inf.title, inf.description)
                inf.updated_at = now_iso()
                session.add(inf)

                # Keep single-image ContentRecord title synchronized so the Gallery view reflects it too
                links = session.exec(
                    select(ItemInfographic).where(ItemInfographic.infographic_id == inf.id)
                ).all()
                for lnk in links:
                    rec = session.get(ContentRecord, lnk.item_id)
                    if rec:
                        all_item_links = session.exec(
                            select(ItemInfographic).where(ItemInfographic.item_id == rec.id)
                        ).all()
                        if len(all_item_links) == 1:
                            if title is not None:
                                rec.title = title
                            if description is not None:
                                rec.summary = description
                            if primary_domain is not None:
                                rec.primary_domain = primary_domain
                            if sub_topics is not None:
                                rec.sub_topics_json = json.dumps(sub_topics, ensure_ascii=False)
                            rec.updated_at = now_iso()
                            session.add(rec)

                session.commit()
                session.refresh(inf)

            return self.serialize_infographic(inf, session)

    # --------------------------------------------------------------------------
    # 2. Infographic Analysis with Version/Hash Cache
    # --------------------------------------------------------------------------

    def analyze_infographic(
        self,
        inf: Infographic,
        session: Session,
        model_version: str = "dcm-visual-analyzer-v1",
    ) -> InfographicAnalysis:
        """
        Returns cached InfographicAnalysis if (infographic_id, source_revision, content_hash, model_version)
        matches. Otherwise executes analysis and stores it in InfographicAnalysis.
        """
        cached = session.exec(
            select(InfographicAnalysis).where(
                InfographicAnalysis.infographic_id == inf.id,
                InfographicAnalysis.source_revision == inf.revision,
                InfographicAnalysis.content_hash == inf.content_hash,
                InfographicAnalysis.model_version == model_version,
            )
        ).first()
        if cached:
            return cached

        # Gather context from Infographic and any linked ContentRecord
        text_parts = [inf.title or "", inf.description or ""]
        links = session.exec(
            select(ItemInfographic).where(ItemInfographic.infographic_id == inf.id)
        ).all()
        for lnk in links:
            rec = session.get(ContentRecord, lnk.item_id)
            if rec:
                if rec.transcript:
                    text_parts.append(rec.transcript)
                if rec.summary:
                    text_parts.append(rec.summary)
                if rec.why_saved:
                    text_parts.append(rec.why_saved)

        combined_text = " ".join(p for p in text_parts if p).strip()
        analysis_res = llm_service.analyze_content(combined_text)
        keywords = analysis_res.get("keywords", [])

        try:
            explicit_sub_topics = json.loads(inf.sub_topics_json or "[]")
        except Exception:
            explicit_sub_topics = []

        detected_sub_topics = explicit_sub_topics or analysis_res.get("sub_topics", [])
        domains_dict = domain_config_manager.get_domains_dict()
        domain_info = domains_dict.get(inf.primary_domain, {})
        sub_topics_map = domain_info.get("sub_topics", {})

        proposed_topic = ""
        if detected_sub_topics:
            first_st = detected_sub_topics[0]
            proposed_topic = sub_topics_map.get(first_st, {}).get("label_he", first_st)
        elif keywords:
            proposed_topic = keywords[0].replace("_", " ")
        else:
            proposed_topic = domain_info.get("label_he", "מבוא וסקירה כללית")

        uncertainty_notes = ""
        confidence = 0.9
        if len(combined_text) < 20 or not detected_sub_topics:
            confidence = 0.6
            uncertainty_notes = "טקסט קצר או ללא תת-נושא מפורש — מומלץ לאשר שיבוץ פרק מול המשתמש."

        analysis = InfographicAnalysis(
            infographic_id=inf.id,
            source_revision=inf.revision,
            content_hash=inf.content_hash,
            model_version=model_version,
            extracted_text=combined_text[:1000],
            concepts_json=json.dumps(keywords, ensure_ascii=False),
            proposed_chapter_topic=proposed_topic,
            uncertainty_notes=uncertainty_notes,
            confidence=confidence,
        )
        session.add(analysis)
        session.flush()
        return analysis

    # --------------------------------------------------------------------------
    # 3. Books, Chapters, BookEntries & Tree Integrity
    # --------------------------------------------------------------------------

    def _validate_chapter_parent(
        self,
        session: Session,
        book_id: str,
        chapter_id: Optional[str],
        parent_id: Optional[str],
    ) -> None:
        """
        Ensures parent_id belongs to the exact same book_id and does not create a cycle.
        """
        if not parent_id:
            return
        if chapter_id and parent_id == chapter_id:
            raise ValueError("פרק אינו יכול להיות תת-פרק של עצמו (מעגל בעץ הפרקים)")

        parent = session.get(Chapter, parent_id)
        if not parent:
            raise ValueError(f"פרק אב לא נמצא: {parent_id}")
        if parent.book_id != book_id:
            raise ValueError("פרק אב חייב להשתייך לאותו ספר (book_id mismatch)")

        # Traverse ancestors to prevent cycles
        visited = {chapter_id} if chapter_id else set()
        curr = parent
        while curr:
            if curr.id in visited:
                raise ValueError("זוהתה תלות מעגלית בעץ הפרקים (Cycle detected)")
            visited.add(curr.id)
            if not curr.parent_id:
                break
            curr = session.get(Chapter, curr.parent_id)

    def _capture_book_snapshot(self, session: Session, book: Book) -> Dict[str, Any]:
        """Captures a serializable snapshot of chapters and entries for revision history / rollback."""
        chapters = session.exec(
            select(Chapter).where(Chapter.book_id == book.id).order_by(Chapter.sort_key, Chapter.id)
        ).all()
        entries = session.exec(
            select(BookEntry).where(BookEntry.book_id == book.id).order_by(BookEntry.sort_key, BookEntry.id)
        ).all()
        return {
            "book_id": book.id,
            "title": book.title,
            "domain": book.domain,
            "revision": book.revision,
            "chapters": [
                {
                    "id": ch.id,
                    "parent_id": ch.parent_id,
                    "title": ch.title,
                    "goal": ch.goal,
                    "sort_key": ch.sort_key,
                    "coverage_status": ch.coverage_status,
                    "is_skeleton": ch.is_skeleton,
                }
                for ch in chapters
            ],
            "entries": [
                {
                    "id": en.id,
                    "chapter_id": en.chapter_id,
                    "infographic_id": en.infographic_id,
                    "sort_key": en.sort_key,
                    "is_primary_occurrence": en.is_primary_occurrence,
                }
                for en in entries
            ],
        }

    def _save_revision_history(
        self,
        session: Session,
        book: Book,
        reason: str,
        changeset_id: Optional[str] = None,
    ) -> BookRevisionHistory:
        snapshot = self._capture_book_snapshot(session, book)
        hist = BookRevisionHistory(
            book_id=book.id,
            revision=book.revision,
            snapshot_json=json.dumps(snapshot, ensure_ascii=False),
            changeset_id=changeset_id,
            reason=reason,
        )
        session.add(hist)
        return hist

    def create_book(
        self,
        title: str,
        domain: str = "general",
        scope: Optional[Dict[str, Any]] = None,
        status: str = "active",
    ) -> Dict[str, Any]:
        with Session(engine) as session:
            self.sync_infographics_from_records(session)
            book = Book(
                title=title,
                domain=domain or "general",
                scope_json=json.dumps(scope or {}, ensure_ascii=False),
                revision=1,
                status=status,
            )
            session.add(book)
            session.flush()
            self._save_revision_history(session, book, reason="יצירת ספר ראשונית")
            session.commit()
            session.refresh(book)
            return self.get_book_tree(book.id)

    def list_books(self, domain: Optional[str] = None) -> List[Dict[str, Any]]:
        with Session(engine) as session:
            self.sync_infographics_from_records(session)
            stmt = select(Book)
            if domain and domain not in ("all", ""):
                stmt = stmt.where(Book.domain == domain)
            stmt = stmt.order_by(Book.updated_at.desc())
            books = session.exec(stmt).all()
            result = []
            for b in books:
                chapters_count = len(
                    session.exec(select(Chapter).where(Chapter.book_id == b.id)).all()
                )
                entries_count = len(
                    session.exec(select(BookEntry).where(BookEntry.book_id == b.id)).all()
                )
                pending_cs_count = len(
                    session.exec(
                        select(ChangeSet).where(
                            ChangeSet.book_id == b.id,
                            ChangeSet.status == "pending_approval",
                        )
                    ).all()
                )
                gaps_count = len(
                    session.exec(
                        select(KnowledgeGap).where(
                            KnowledgeGap.book_id == b.id,
                            KnowledgeGap.proposal_status == "pending",
                        )
                    ).all()
                )
                result.append(
                    {
                        "id": b.id,
                        "title": b.title,
                        "domain": b.domain,
                        "revision": b.revision,
                        "status": b.status,
                        "chapters_count": chapters_count,
                        "entries_count": entries_count,
                        "pending_changesets_count": pending_cs_count,
                        "pending_gaps_count": gaps_count,
                        "created_at": b.created_at,
                        "updated_at": b.updated_at,
                    }
                )
            return result

    def create_chapter(
        self,
        book_id: str,
        title: str,
        parent_id: Optional[str] = None,
        goal: Optional[str] = None,
        sort_key: Optional[float] = None,
        coverage_status: str = "unassessed",
        is_skeleton: bool = False,
    ) -> Dict[str, Any]:
        with Session(engine) as session:
            book = session.get(Book, book_id)
            if not book:
                raise ValueError(f"Book not found: {book_id}")
            self._validate_chapter_parent(session, book_id, None, parent_id)

            if sort_key is None:
                siblings = session.exec(
                    select(Chapter).where(
                        Chapter.book_id == book_id, Chapter.parent_id == parent_id
                    )
                ).all()
                sort_key = float((len(siblings) + 1) * 10)

            ch = Chapter(
                book_id=book_id,
                parent_id=parent_id,
                title=title,
                goal=goal,
                sort_key=sort_key,
                coverage_status=coverage_status,
                is_skeleton=is_skeleton,
            )
            session.add(ch)
            book.revision += 1
            book.updated_at = now_iso()
            session.add(book)
            session.flush()
            self._save_revision_history(session, book, reason=f"הוספת פרק: {title}")
            session.commit()
            session.refresh(ch)
            return {
                "id": ch.id,
                "book_id": ch.book_id,
                "parent_id": ch.parent_id,
                "title": ch.title,
                "goal": ch.goal,
                "sort_key": ch.sort_key,
                "coverage_status": ch.coverage_status,
                "is_skeleton": ch.is_skeleton,
                "book_revision": book.revision,
            }

    def update_chapter(
        self,
        chapter_id: str,
        title: Optional[str] = None,
        parent_id: Optional[str] = "__UNSET__",
        goal: Optional[str] = None,
        sort_key: Optional[float] = None,
        coverage_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        with Session(engine) as session:
            ch = session.get(Chapter, chapter_id)
            if not ch:
                raise ValueError(f"Chapter not found: {chapter_id}")
            book = session.get(Book, ch.book_id)
            if not book:
                raise ValueError(f"Book not found: {ch.book_id}")

            if parent_id != "__UNSET__":
                self._validate_chapter_parent(session, ch.book_id, ch.id, parent_id)
                ch.parent_id = parent_id

            if title is not None:
                ch.title = title
            if goal is not None:
                ch.goal = goal
            if sort_key is not None:
                ch.sort_key = sort_key
            if coverage_status is not None:
                ch.coverage_status = coverage_status

            ch.updated_at = now_iso()
            session.add(ch)
            book.revision += 1
            book.updated_at = now_iso()
            session.add(book)
            session.flush()
            self._save_revision_history(session, book, reason=f"עדכון פרק: {ch.title}")
            session.commit()
            session.refresh(ch)
            return {
                "id": ch.id,
                "book_id": ch.book_id,
                "parent_id": ch.parent_id,
                "title": ch.title,
                "goal": ch.goal,
                "sort_key": ch.sort_key,
                "coverage_status": ch.coverage_status,
                "is_skeleton": ch.is_skeleton,
                "book_revision": book.revision,
            }

    def add_book_entry(
        self,
        book_id: str,
        chapter_id: str,
        infographic_id: str,
        sort_key: Optional[float] = None,
        is_primary_occurrence: Optional[bool] = None,
    ) -> Dict[str, Any]:
        with Session(engine) as session:
            book = session.get(Book, book_id)
            if not book:
                raise ValueError(f"Book not found: {book_id}")
            chapter = session.get(Chapter, chapter_id)
            if not chapter or chapter.book_id != book_id:
                raise ValueError("Chapter does not exist or does not belong to this book")
            inf = session.get(Infographic, infographic_id)
            if not inf:
                raise ValueError(f"Infographic not found: {infographic_id}")

            # Check if already in the exact same chapter
            same_ch_entry = session.exec(
                select(BookEntry).where(
                    BookEntry.book_id == book_id,
                    BookEntry.chapter_id == chapter_id,
                    BookEntry.infographic_id == infographic_id,
                )
            ).first()
            if same_ch_entry:
                raise ValueError("האינפוגרפיקה כבר משובצת בפרק זה")

            # Check existing occurrences in this book to enforce single primary occurrence
            existing_occurrences = session.exec(
                select(BookEntry).where(
                    BookEntry.book_id == book_id,
                    BookEntry.infographic_id == infographic_id,
                )
            ).all()

            if is_primary_occurrence is None:
                is_primary = len(existing_occurrences) == 0
            else:
                is_primary = is_primary_occurrence
                if is_primary:
                    for occ in existing_occurrences:
                        occ.is_primary_occurrence = False
                        session.add(occ)

            if sort_key is None:
                ch_entries = session.exec(
                    select(BookEntry).where(BookEntry.chapter_id == chapter_id)
                ).all()
                sort_key = float((len(ch_entries) + 1) * 10)

            entry = BookEntry(
                book_id=book_id,
                chapter_id=chapter_id,
                infographic_id=infographic_id,
                sort_key=sort_key,
                is_primary_occurrence=is_primary,
            )
            session.add(entry)

            # Update chapter skeleton status if it now has an infographic
            if chapter.is_skeleton:
                chapter.is_skeleton = False
            if chapter.coverage_status == "missing":
                chapter.coverage_status = "partial"
            session.add(chapter)

            book.revision += 1
            book.updated_at = now_iso()
            session.add(book)
            session.flush()
            self._save_revision_history(
                session, book, reason=f"שיבוץ אינפוגרפיקה '{inf.title}' בפרק '{chapter.title}'"
            )
            session.commit()
            session.refresh(entry)
            return {
                "id": entry.id,
                "book_id": entry.book_id,
                "chapter_id": entry.chapter_id,
                "infographic_id": entry.infographic_id,
                "sort_key": entry.sort_key,
                "is_primary_occurrence": entry.is_primary_occurrence,
                "book_revision": book.revision,
            }

    def update_book_entry(
        self,
        book_id: str,
        entry_id: str,
        chapter_id: Optional[str] = None,
        sort_key: Optional[float] = None,
        is_primary_occurrence: Optional[bool] = None,
    ) -> Dict[str, Any]:
        with Session(engine) as session:
            entry = session.get(BookEntry, entry_id)
            if not entry or entry.book_id != book_id:
                raise ValueError(f"BookEntry not found in book {book_id}: {entry_id}")
            book = session.get(Book, book_id)

            if chapter_id is not None and chapter_id != entry.chapter_id:
                target_ch = session.get(Chapter, chapter_id)
                if not target_ch or target_ch.book_id != book_id:
                    raise ValueError("Target chapter does not belong to this book")
                entry.chapter_id = chapter_id

            if sort_key is not None:
                entry.sort_key = sort_key

            if is_primary_occurrence is not None:
                if is_primary_occurrence:
                    others = session.exec(
                        select(BookEntry).where(
                            BookEntry.book_id == book_id,
                            BookEntry.infographic_id == entry.infographic_id,
                        )
                    ).all()
                    for o in others:
                        o.is_primary_occurrence = (o.id == entry.id)
                        session.add(o)
                entry.is_primary_occurrence = is_primary_occurrence

            session.add(entry)
            book.revision += 1
            book.updated_at = now_iso()
            session.add(book)
            session.flush()
            self._save_revision_history(session, book, reason=f"עדכון מיקום אינפוגרפיקה ({entry.id})")
            session.commit()
            session.refresh(entry)
            return {
                "id": entry.id,
                "book_id": entry.book_id,
                "chapter_id": entry.chapter_id,
                "infographic_id": entry.infographic_id,
                "sort_key": entry.sort_key,
                "is_primary_occurrence": entry.is_primary_occurrence,
                "book_revision": book.revision,
            }

    def delete_book_entry(self, book_id: str, entry_id: str) -> Dict[str, Any]:
        with Session(engine) as session:
            entry = session.get(BookEntry, entry_id)
            if not entry or entry.book_id != book_id:
                raise ValueError(f"BookEntry not found: {entry_id}")
            book = session.get(Book, book_id)
            inf_id = entry.infographic_id
            was_primary = entry.is_primary_occurrence
            session.delete(entry)
            session.flush()

            if was_primary:
                remaining = session.exec(
                    select(BookEntry).where(
                        BookEntry.book_id == book_id,
                        BookEntry.infographic_id == inf_id,
                    )
                ).first()
                if remaining:
                    remaining.is_primary_occurrence = True
                    session.add(remaining)

            book.revision += 1
            book.updated_at = now_iso()
            session.add(book)
            session.flush()
            self._save_revision_history(session, book, reason=f"הסרת שיבוץ אינפוגרפיקה ({entry_id})")
            session.commit()
            return {"status": "DELETED", "entry_id": entry_id, "book_revision": book.revision}

    def get_book_tree(self, book_id: str, user_id: str = "default_owner") -> Dict[str, Any]:
        """
        Builds the complete hierarchical chapter tree for a Visual Book, resolving
        each BookEntry live from the canonical Infographic entity and computing
        dynamic sequential page numbers (1..N) and prev/next navigation pointers.
        """
        with Session(engine) as session:
            self.sync_infographics_from_records(session)
            book = session.get(Book, book_id)
            if not book:
                raise ValueError(f"Book not found: {book_id}")

            chapters = session.exec(
                select(Chapter)
                .where(Chapter.book_id == book_id)
                .order_by(Chapter.sort_key, Chapter.created_at)
            ).all()

            entries = session.exec(
                select(BookEntry)
                .where(BookEntry.book_id == book_id)
                .order_by(BookEntry.sort_key, BookEntry.created_at)
            ).all()

            inf_ids = list({e.infographic_id for e in entries})
            inf_map: Dict[str, Infographic] = {}
            for iid in inf_ids:
                inf_obj = session.get(Infographic, iid)
                if inf_obj:
                    inf_map[iid] = inf_obj

            # Count occurrences of each infographic in this book
            occ_chapters: Dict[str, List[Dict[str, Any]]] = {}
            ch_title_map = {c.id: c.title for c in chapters}
            for e in entries:
                occ_chapters.setdefault(e.infographic_id, []).append(
                    {
                        "entry_id": e.id,
                        "chapter_id": e.chapter_id,
                        "chapter_title": ch_title_map.get(e.chapter_id, ""),
                        "is_primary_occurrence": e.is_primary_occurrence,
                    }
                )

            # Group chapters by parent_id
            children_by_parent: Dict[Optional[str], List[Chapter]] = {}
            for ch in chapters:
                children_by_parent.setdefault(ch.parent_id, []).append(ch)

            # Group entries by chapter_id
            entries_by_chapter: Dict[str, List[BookEntry]] = {}
            for e in entries:
                entries_by_chapter.setdefault(e.chapter_id, []).append(e)

            flat_pages: List[Dict[str, Any]] = []

            def build_chapter_node(ch: Chapter, depth: int = 0) -> Dict[str, Any]:
                ch_entries_raw = list(entries_by_chapter.get(ch.id, []))
                if book.domain == "garden":
                    ch_entries_raw.sort(
                        key=lambda entry: _infographic_sequence_key(
                            inf_map[entry.infographic_id].title if entry.infographic_id in inf_map else "",
                            inf_map[entry.infographic_id].asset_ref if entry.infographic_id in inf_map else "",
                        )
                    )
                serialized_entries = []
                for e in ch_entries_raw:
                    inf = inf_map.get(e.infographic_id)
                    page_num = len(flat_pages) + 1
                    if inf and inf.status == "active":
                        try:
                            sub_topics = json.loads(inf.sub_topics_json or "[]")
                        except Exception:
                            sub_topics = []
                        try:
                            tags = json.loads(inf.tags_json or "[]")
                        except Exception:
                            tags = []
                        att = _resolve_infographic_text_attachments(session, inf.id)
                        entry_dict = {
                            "entry_id": e.id,
                            "book_id": book.id,
                            "chapter_id": ch.id,
                            "chapter_title": ch.title,
                            "infographic_id": inf.id,
                            "sort_key": e.sort_key,
                            "is_primary_occurrence": e.is_primary_occurrence,
                            "page_number": page_num,
                            # Live resolved from canonical Infographic (SSOT)
                            "title": inf.title,
                            "description": inf.description or "",
                            "asset_ref": inf.asset_ref,
                            "infographic_revision": inf.revision,
                            "infographic_status": inf.status,
                            "primary_domain": inf.primary_domain,
                            "sub_topics": sub_topics,
                            "tags": tags,
                            "item_ids": att["item_ids"],
                            "text_file_urls": att["text_file_urls"],
                            "full_text": att["full_text"],
                            "other_occurrences_in_book": [
                                o
                                for o in occ_chapters.get(inf.id, [])
                                if o["entry_id"] != e.id
                            ],
                        }
                    else:
                        # Controlled graceful handling for deleted or missing infographic
                        entry_dict = {
                            "entry_id": e.id,
                            "book_id": book.id,
                            "chapter_id": ch.id,
                            "chapter_title": ch.title,
                            "infographic_id": e.infographic_id,
                            "sort_key": e.sort_key,
                            "is_primary_occurrence": e.is_primary_occurrence,
                            "page_number": page_num,
                            "title": "⚠️ אינפוגרפיקה הוסרה או אינה זמינה",
                            "description": "הרשומה הקנונית סומנה כמחוקה או הועברה.",
                            "asset_ref": "",
                            "infographic_revision": inf.revision if inf else 0,
                            "infographic_status": "deleted",
                            "primary_domain": book.domain,
                            "sub_topics": [],
                            "tags": [],
                            "other_occurrences_in_book": [],
                        }
                    flat_pages.append(entry_dict)
                    serialized_entries.append(entry_dict)

                sub_chapters = [
                    build_chapter_node(child, depth + 1)
                    for child in children_by_parent.get(ch.id, [])
                ]

                return {
                    "id": ch.id,
                    "book_id": ch.book_id,
                    "parent_id": ch.parent_id,
                    "title": ch.title,
                    "goal": ch.goal or "",
                    "sort_key": ch.sort_key,
                    "coverage_status": ch.coverage_status,
                    "is_skeleton": ch.is_skeleton,
                    "depth": depth,
                    "entries_count": len(serialized_entries),
                    "entries": serialized_entries,
                    "sub_chapters": sub_chapters,
                }

            root_chapters = [
                build_chapter_node(ch, 0) for ch in children_by_parent.get(None, [])
            ]

            # Populate prev_entry_id / next_entry_id on flat_pages
            total_pages = len(flat_pages)
            for idx, p in enumerate(flat_pages):
                p["total_pages"] = total_pages
                p["prev_entry_id"] = flat_pages[idx - 1]["entry_id"] if idx > 0 else None
                p["next_entry_id"] = (
                    flat_pages[idx + 1]["entry_id"] if idx < total_pages - 1 else None
                )

            # Identify unassigned active infographics in the same domain
            assigned_inf_ids = {e.infographic_id for e in entries}
            domain_infs = session.exec(
                select(Infographic).where(
                    Infographic.status == "active",
                    Infographic.primary_domain == book.domain,
                )
            ).all()
            unassigned_infs = [
                {
                    "id": inf.id,
                    "title": inf.title,
                    "asset_ref": inf.asset_ref,
                    "primary_domain": inf.primary_domain,
                }
                for inf in domain_infs
                if inf.id not in assigned_inf_ids
            ]

            # Reading state
            reading_state = session.exec(
                select(UserReadingState).where(
                    UserReadingState.book_id == book.id,
                    UserReadingState.user_id == user_id,
                )
            ).first()

            # Pending ChangeSets & KnowledgeGaps
            pending_changesets = session.exec(
                select(ChangeSet)
                .where(ChangeSet.book_id == book.id)
                .order_by(ChangeSet.created_at.desc())
            ).all()
            gaps = session.exec(
                select(KnowledgeGap)
                .where(KnowledgeGap.book_id == book.id)
                .order_by(KnowledgeGap.created_at.desc())
            ).all()

            return {
                "id": book.id,
                "title": book.title,
                "domain": book.domain,
                "scope": json.loads(book.scope_json or "{}"),
                "revision": book.revision,
                "status": book.status,
                "total_pages": total_pages,
                "chapters": root_chapters,
                "flat_pages": flat_pages,
                "unassigned_infographics": unassigned_infs,
                "reading_state": {
                    "last_chapter_id": reading_state.last_chapter_id if reading_state else None,
                    "last_entry_id": reading_state.last_entry_id if reading_state else None,
                    "view_mode": reading_state.view_mode if reading_state else "embedded",
                },
                "changesets": [self._serialize_changeset(cs) for cs in pending_changesets],
                "knowledge_gaps": [self._serialize_gap(g) for g in gaps],
                "created_at": book.created_at,
                "updated_at": book.updated_at,
            }

    # --------------------------------------------------------------------------
    # 4. Reading State Persistence
    # --------------------------------------------------------------------------

    def save_reading_state(
        self,
        book_id: str,
        last_chapter_id: Optional[str] = None,
        last_entry_id: Optional[str] = None,
        view_mode: str = "embedded",
        user_id: str = "default_owner",
    ) -> Dict[str, Any]:
        with Session(engine) as session:
            state = session.exec(
                select(UserReadingState).where(
                    UserReadingState.book_id == book_id,
                    UserReadingState.user_id == user_id,
                )
            ).first()
            if not state:
                state = UserReadingState(
                    user_id=user_id,
                    book_id=book_id,
                    last_chapter_id=last_chapter_id,
                    last_entry_id=last_entry_id,
                    view_mode=view_mode,
                )
            else:
                if last_chapter_id is not None:
                    state.last_chapter_id = last_chapter_id
                if last_entry_id is not None:
                    state.last_entry_id = last_entry_id
                if view_mode:
                    state.view_mode = view_mode
                state.updated_at = now_iso()
            session.add(state)
            session.commit()
            session.refresh(state)
            return {
                "book_id": state.book_id,
                "user_id": state.user_id,
                "last_chapter_id": state.last_chapter_id,
                "last_entry_id": state.last_entry_id,
                "view_mode": state.view_mode,
                "updated_at": state.updated_at,
            }

    # --------------------------------------------------------------------------
    # 5. Automatic Book Proposal & ChangeSet Queue (Phase 3)
    # --------------------------------------------------------------------------

    def _serialize_changeset(self, cs: ChangeSet) -> Dict[str, Any]:
        try:
            ops = json.loads(cs.operations_json or "{}")
        except Exception:
            ops = {}
        return {
            "id": cs.id,
            "book_id": cs.book_id,
            "base_revision": cs.base_revision,
            "change_type": cs.change_type,
            "title": cs.title,
            "rationale": cs.rationale,
            "operations": ops,
            "status": cs.status,
            "created_at": cs.created_at,
            "decided_at": cs.decided_at,
        }

    def create_book_proposal(
        self,
        domain: str,
        title: Optional[str] = None,
        book_id: Optional[str] = None,
        infographic_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        Analyzes infographics in the target domain/scope (using InfographicAnalysis cache)
        and produces a ChangeSet proposal in status='pending_approval' WITHOUT modifying
        any approved active book structure until explicit user approval.
        """
        with Session(engine) as session:
            self.sync_infographics_from_records(session)
            domains_dict = domain_config_manager.get_domains_dict()
            domain_meta = domains_dict.get(domain, {})
            domain_label = domain_meta.get("label_he", domain)

            if book_id:
                book = session.get(Book, book_id)
                if not book:
                    raise ValueError(f"Book not found: {book_id}")
            else:
                book_title = title or f"ספר ויזואלי: {domain_label}"
                book = Book(
                    title=book_title,
                    domain=domain,
                    scope_json=json.dumps({"domain": domain}, ensure_ascii=False),
                    revision=1,
                    status="draft",
                )
                session.add(book)
                session.flush()
                self._save_revision_history(session, book, reason="יצירת טיוטת ספר להצעה אוטומטית")

            # Gather candidate infographics
            stmt = select(Infographic).where(Infographic.status == "active")
            if infographic_ids:
                stmt = stmt.where(Infographic.id.in_(infographic_ids))
            elif domain and domain != "all":
                stmt = stmt.where(Infographic.primary_domain == domain)
            candidates = session.exec(stmt.order_by(Infographic.created_at)).all()
            if domain == "garden":
                candidates = sorted(candidates, key=lambda inf: _infographic_sequence_key(inf.title, inf.asset_ref))

            # Group candidates into chapters based on sub-topics and cached InfographicAnalysis
            sub_topics_cfg = domain_meta.get("sub_topics", {})
            grouped: Dict[str, Dict[str, Any]] = {}
            low_confidence_items: List[str] = []

            # Pre-seed chapters from domains.yaml sub-topics so ordering is pedagogical
            for idx, (st_key, st_info) in enumerate(sub_topics_cfg.items()):
                st_label = st_info.get("label_he", st_key)
                grouped[st_key] = {
                    "temp_id": f"prop_ch_{st_key}",
                    "sub_topic_key": st_key,
                    "title": f"פרק {idx + 1}: {st_label}",
                    "goal": f"ריכוז אינפוגרפיקות, מדריכים חזותיים וידע מעשי בנושא {st_label}.",
                    "sort_key": float((idx + 1) * 10),
                    "entries": [],
                }

            general_key = "_general_intro"
            grouped[general_key] = {
                "temp_id": "prop_ch_intro",
                "sub_topic_key": general_key,
                "title": f"מבוא ויסודות — {domain_label}",
                "goal": f"עקרונות יסוד ואינפוגרפיקות רוחביות בתחום {domain_label}.",
                "sort_key": 5.0,
                "entries": [],
            }

            placed_primary: set = set()
            for inf in candidates:
                analysis = self.analyze_infographic(inf, session)
                if analysis.confidence < 0.7:
                    low_confidence_items.append(inf.title)

                try:
                    inf_sub_topics = json.loads(inf.sub_topics_json or "[]")
                except Exception:
                    inf_sub_topics = []

                matching_keys = [k for k in inf_sub_topics if k in grouped]
                if not matching_keys:
                    # Try matching via analysis proposed_chapter_topic
                    for st_key, st_info in sub_topics_cfg.items():
                        if st_info.get("label_he") == analysis.proposed_chapter_topic:
                            matching_keys.append(st_key)
                            break

                if not matching_keys:
                    matching_keys = [general_key]

                for m_idx, m_key in enumerate(matching_keys):
                    is_primary = (inf.id not in placed_primary) and (m_idx == 0)
                    if is_primary:
                        placed_primary.add(inf.id)
                    grouped[m_key]["entries"].append(
                        {
                            "infographic_id": inf.id,
                            "title": inf.title,
                            "asset_ref": inf.asset_ref,
                            "is_primary_occurrence": is_primary,
                            "sort_key": float((len(grouped[m_key]["entries"]) + 1) * 10),
                            "confidence": analysis.confidence,
                        }
                    )

            if domain == "garden":
                for ch_data in grouped.values():
                    ch_data["entries"].sort(
                        key=lambda entry: _infographic_sequence_key(entry.get("title", ""), entry.get("asset_ref", ""))
                    )
                    for index, entry in enumerate(ch_data["entries"]):
                        entry["sort_key"] = float((index + 1) * 10)

            proposed_chapters = []
            for key, ch_data in sorted(grouped.items(), key=lambda kv: kv[1]["sort_key"]):
                entries_list = ch_data["entries"]
                # Keep chapter if it has entries OR is a defined domain sub-topic
                if not entries_list and key == general_key and len(grouped) > 1:
                    continue
                if len(entries_list) >= 2:
                    cov = "covered"
                elif len(entries_list) == 1:
                    cov = "partial"
                else:
                    cov = "missing"
                ch_data["coverage_status"] = cov
                ch_data["is_skeleton"] = len(entries_list) == 0
                proposed_chapters.append(ch_data)

            before_snapshot = self._capture_book_snapshot(session, book)
            operations = {
                "mode": "replace_structure",
                "before_snapshot": before_snapshot,
                "proposed_chapters": proposed_chapters,
                "total_infographics_analyzed": len(candidates),
                "low_confidence_items": low_confidence_items,
            }

            rationale = (
                f"הצעת מבנה ספר אוטומטית עבור '{book.title}' על בסיס {len(candidates)} אינפוגרפיקות וטקסונומיית התחום '{domain_label}'. "
                f"המבנה כולל {len(proposed_chapters)} פרקים מסודרים מהיסודות אל תתי-הנושאים."
            )
            if low_confidence_items:
                rationale += f" ({len(low_confidence_items)} אינפוגרפיקות בעלות ביטחון סיווג נמוך סומנו לבדיקתך בתור האישורים)."

            cs = ChangeSet(
                book_id=book.id,
                base_revision=book.revision,
                change_type="auto_build",
                title=f"הצעת בניית ספר אוטומטית: {book.title}",
                rationale=rationale,
                operations_json=json.dumps(operations, ensure_ascii=False),
                status="pending_approval",
            )
            session.add(cs)
            session.commit()
            session.refresh(cs)
            return self._serialize_changeset(cs)

    def create_new_infographic_assignment_proposal(
        self, book_id: str, infographic_id: str, target_chapter_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Creates a ChangeSet proposal for assigning a newly added infographic to an existing book
        without automatically altering the approved book structure.
        """
        with Session(engine) as session:
            book = session.get(Book, book_id)
            if not book:
                raise ValueError(f"Book not found: {book_id}")
            inf = session.get(Infographic, infographic_id)
            if not inf:
                raise ValueError(f"Infographic not found: {infographic_id}")

            analysis = self.analyze_infographic(inf, session)
            chapters = session.exec(
                select(Chapter).where(Chapter.book_id == book_id).order_by(Chapter.sort_key)
            ).all()

            chosen_ch = None
            if target_chapter_id:
                chosen_ch = session.get(Chapter, target_chapter_id)
            if not chosen_ch and chapters:
                for ch in chapters:
                    if analysis.proposed_chapter_topic and analysis.proposed_chapter_topic in ch.title:
                        chosen_ch = ch
                        break
                if not chosen_ch:
                    chosen_ch = chapters[0]

            before_snapshot = self._capture_book_snapshot(session, book)
            operations = {
                "mode": "assign_infographic",
                "before_snapshot": before_snapshot,
                "infographic_id": inf.id,
                "infographic_title": inf.title,
                "target_chapter_id": chosen_ch.id if chosen_ch else None,
                "target_chapter_title": chosen_ch.title if chosen_ch else f"פרק חדש: {analysis.proposed_chapter_topic or inf.title}",
                "proposed_new_chapter_title": None if chosen_ch else f"פרק: {analysis.proposed_chapter_topic or inf.title}",
            }

            cs = ChangeSet(
                book_id=book.id,
                base_revision=book.revision,
                change_type="new_infographic_assignment",
                title=f"הצעת שיבוץ אינפוגרפיקה חדשה: {inf.title}",
                rationale=f"האינפוגרפיקה '{inf.title}' נוספה לתחום. מוצע לשבצה בפרק '{operations['target_chapter_title']}' (רמת ביטחון: {int(analysis.confidence * 100)}%).",
                operations_json=json.dumps(operations, ensure_ascii=False),
                status="pending_approval",
            )
            session.add(cs)
            session.commit()
            session.refresh(cs)
            return self._serialize_changeset(cs)

    def get_changeset(self, changeset_id: str) -> Optional[Dict[str, Any]]:
        with Session(engine) as session:
            cs = session.get(ChangeSet, changeset_id)
            if not cs:
                return None
            return self._serialize_changeset(cs)

    def approve_changeset(
        self,
        changeset_id: str,
        expected_base_revision: Optional[int] = None,
        modified_operations: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Atomically applies a ChangeSet to its Book after verifying base_revision matches Book.revision.
        If Book.revision has advanced since ChangeSet.base_revision, marks ChangeSet as 'stale'
        and raises a ValueError (mapped to HTTP 409 Conflict).
        """
        with Session(engine) as session:
            cs = session.get(ChangeSet, changeset_id)
            if not cs:
                raise ValueError(f"ChangeSet not found: {changeset_id}")
            if cs.status == "approved":
                raise ValueError("ChangeSet כבר אושר בעבר")

            book = session.get(Book, cs.book_id)
            if not book:
                raise ValueError(f"Book not found: {cs.book_id}")

            check_rev = expected_base_revision if expected_base_revision is not None else cs.base_revision
            if book.revision != cs.base_revision or book.revision != check_rev:
                cs.status = "stale"
                cs.decided_at = now_iso()
                session.add(cs)
                session.commit()
                raise RuntimeError(
                    f"STALE_REVISION: גרסת הספר הנוכחית ({book.revision}) שונה מגרסת הבסיס של ההצעה ({cs.base_revision}). יש לרענן את ההצעה."
                )

            ops = modified_operations if modified_operations is not None else json.loads(cs.operations_json or "{}")
            mode = ops.get("mode", "replace_structure")

            if mode == "replace_structure":
                # Delete existing entries and chapters of this book inside the atomic transaction
                old_entries = session.exec(select(BookEntry).where(BookEntry.book_id == book.id)).all()
                for e in old_entries:
                    session.delete(e)
                old_chapters = session.exec(select(Chapter).where(Chapter.book_id == book.id)).all()
                for c in old_chapters:
                    session.delete(c)
                session.flush()

                placed_primary: set = set()
                for idx, ch_spec in enumerate(ops.get("proposed_chapters", [])):
                    ch = Chapter(
                        book_id=book.id,
                        parent_id=None,
                        title=ch_spec.get("title", f"פרק {idx + 1}"),
                        goal=ch_spec.get("goal", ""),
                        sort_key=float(ch_spec.get("sort_key", (idx + 1) * 10)),
                        coverage_status=ch_spec.get("coverage_status", "unassessed"),
                        is_skeleton=bool(ch_spec.get("is_skeleton", False)),
                    )
                    session.add(ch)
                    session.flush()

                    for e_idx, e_spec in enumerate(ch_spec.get("entries", [])):
                        inf_id = e_spec["infographic_id"]
                        is_prim = e_spec.get("is_primary_occurrence", inf_id not in placed_primary)
                        if is_prim:
                            placed_primary.add(inf_id)
                        entry = BookEntry(
                            book_id=book.id,
                            chapter_id=ch.id,
                            infographic_id=inf_id,
                            sort_key=float(e_spec.get("sort_key", (e_idx + 1) * 10)),
                            is_primary_occurrence=is_prim,
                        )
                        session.add(entry)

            elif mode == "assign_infographic":
                inf_id = ops["infographic_id"]
                target_ch_id = ops.get("target_chapter_id")
                target_ch = session.get(Chapter, target_ch_id) if target_ch_id else None
                if not target_ch:
                    target_ch = Chapter(
                        book_id=book.id,
                        parent_id=None,
                        title=ops.get("proposed_new_chapter_title") or "פרק חדש",
                        goal="",
                        sort_key=100.0,
                        coverage_status="partial",
                        is_skeleton=False,
                    )
                    session.add(target_ch)
                    session.flush()

                existing_occs = session.exec(
                    select(BookEntry).where(
                        BookEntry.book_id == book.id,
                        BookEntry.infographic_id == inf_id,
                    )
                ).all()
                entry = BookEntry(
                    book_id=book.id,
                    chapter_id=target_ch.id,
                    infographic_id=inf_id,
                    sort_key=float((len(existing_occs) + 1) * 10),
                    is_primary_occurrence=(len(existing_occs) == 0),
                )
                session.add(entry)
                if target_ch.is_skeleton:
                    target_ch.is_skeleton = False
                if target_ch.coverage_status == "missing":
                    target_ch.coverage_status = "partial"
                session.add(target_ch)

            elif mode == "add_skeleton_chapter":
                ch = Chapter(
                    book_id=book.id,
                    parent_id=ops.get("parent_id"),
                    title=ops.get("title", "פרק שלד חדש"),
                    goal=ops.get("goal", ""),
                    sort_key=float(ops.get("sort_key", 990.0)),
                    coverage_status="missing",
                    is_skeleton=True,
                )
                session.add(ch)
                session.flush()
                gap_id = ops.get("gap_id")
                if gap_id:
                    gap = session.get(KnowledgeGap, gap_id)
                    if gap:
                        gap.chapter_id = ch.id
                        gap.proposal_status = "approved"
                        gap.updated_at = now_iso()
                        session.add(gap)

            book.revision += 1
            book.status = "active"
            book.updated_at = now_iso()
            session.add(book)

            cs.status = "approved"
            cs.decided_at = now_iso()
            session.add(cs)
            session.flush()

            self._save_revision_history(
                session,
                book,
                reason=f"אישור הצעת שינוי: {cs.title}",
                changeset_id=cs.id,
            )
            session.commit()
            return {
                "status": "APPROVED",
                "changeset_id": cs.id,
                "book_id": book.id,
                "new_revision": book.revision,
            }

    def reject_changeset(self, changeset_id: str) -> Dict[str, Any]:
        with Session(engine) as session:
            cs = session.get(ChangeSet, changeset_id)
            if not cs:
                raise ValueError(f"ChangeSet not found: {changeset_id}")
            cs.status = "rejected"
            cs.decided_at = now_iso()
            session.add(cs)
            session.commit()
            return {"status": "REJECTED", "changeset_id": cs.id, "book_id": cs.book_id}

    def rollback_book_revision(self, book_id: str, target_revision: int) -> Dict[str, Any]:
        """Atomically restores a Book's chapters and entries to a previous revision snapshot."""
        with Session(engine) as session:
            book = session.get(Book, book_id)
            if not book:
                raise ValueError(f"Book not found: {book_id}")
            hist = session.exec(
                select(BookRevisionHistory).where(
                    BookRevisionHistory.book_id == book_id,
                    BookRevisionHistory.revision == target_revision,
                )
            ).first()
            if not hist:
                raise ValueError(f"Revision {target_revision} not found for book {book_id}")

            snap = json.loads(hist.snapshot_json)
            old_entries = session.exec(select(BookEntry).where(BookEntry.book_id == book.id)).all()
            for e in old_entries:
                session.delete(e)
            old_chapters = session.exec(select(Chapter).where(Chapter.book_id == book.id)).all()
            for c in old_chapters:
                session.delete(c)
            session.flush()

            for ch_data in snap.get("chapters", []):
                ch = Chapter(
                    id=ch_data["id"],
                    book_id=book.id,
                    parent_id=ch_data.get("parent_id"),
                    title=ch_data["title"],
                    goal=ch_data.get("goal"),
                    sort_key=float(ch_data.get("sort_key", 10.0)),
                    coverage_status=ch_data.get("coverage_status", "unassessed"),
                    is_skeleton=bool(ch_data.get("is_skeleton", False)),
                )
                session.add(ch)
            session.flush()

            for en_data in snap.get("entries", []):
                en = BookEntry(
                    id=en_data["id"],
                    book_id=book.id,
                    chapter_id=en_data["chapter_id"],
                    infographic_id=en_data["infographic_id"],
                    sort_key=float(en_data.get("sort_key", 10.0)),
                    is_primary_occurrence=bool(en_data.get("is_primary_occurrence", True)),
                )
                session.add(en)

            book.revision += 1
            book.updated_at = now_iso()
            session.add(book)
            session.flush()
            self._save_revision_history(
                session, book, reason=f"שחזור (Rollback) לגרסה {target_revision}"
            )
            session.commit()
            return {
                "status": "ROLLED_BACK",
                "book_id": book.id,
                "restored_from_revision": target_revision,
                "new_revision": book.revision,
            }

    # --------------------------------------------------------------------------
    # 6. Knowledge Gap Analysis & Recommendations (Phase 4)
    # --------------------------------------------------------------------------

    def _serialize_gap(self, gap: KnowledgeGap) -> Dict[str, Any]:
        try:
            missing_aspects = json.loads(gap.missing_aspects_json or "[]")
        except Exception:
            missing_aspects = []
        try:
            recs = json.loads(gap.recommended_infographics_json or "[]")
        except Exception:
            recs = []
        return {
            "id": gap.id,
            "book_id": gap.book_id,
            "chapter_id": gap.chapter_id,
            "topic_title": gap.topic_title,
            "coverage_status": gap.coverage_status,
            "proposal_status": gap.proposal_status,
            "rationale": gap.rationale,
            "priority": gap.priority,
            "missing_aspects": missing_aspects,
            "recommended_infographics": recs,
            "evidence_source": gap.evidence_source,
            "confidence": gap.confidence,
            "evidence_hash": gap.evidence_hash,
            "created_at": gap.created_at,
            "updated_at": gap.updated_at,
        }

    def run_gap_analysis(self, book_id: str) -> Dict[str, Any]:
        """
        Evaluates coverage across a Book's chapters and the domain's expected sub-topics
        from domains.yaml. Updates chapter coverage_status ('covered', 'partial', 'missing')
        and creates structured KnowledgeGap cards with detailed missing-infographic recommendations.
        """
        with Session(engine) as session:
            book = session.get(Book, book_id)
            if not book:
                raise ValueError(f"Book not found: {book_id}")

            chapters = session.exec(
                select(Chapter).where(Chapter.book_id == book_id).order_by(Chapter.sort_key)
            ).all()
            entries = session.exec(
                select(BookEntry).where(BookEntry.book_id == book_id)
            ).all()

            entries_by_ch: Dict[str, List[BookEntry]] = {}
            for e in entries:
                entries_by_ch.setdefault(e.chapter_id, []).append(e)

            domains_dict = domain_config_manager.get_domains_dict()
            domain_meta = domains_dict.get(book.domain, {})
            domain_label = domain_meta.get("label_he", book.domain)
            sub_topics_cfg = domain_meta.get("sub_topics", {})

            # Clear old pending gaps for fresh assessment while keeping approved/rejected decisions
            existing_gaps = session.exec(
                select(KnowledgeGap).where(KnowledgeGap.book_id == book_id)
            ).all()
            decided_topics = {}
            for g in existing_gaps:
                if g.proposal_status in ("approved", "rejected"):
                    decided_topics[g.topic_title] = g
                else:
                    session.delete(g)
            session.flush()

            created_gaps: List[KnowledgeGap] = []
            covered_titles_lower = []

            # 1. Assess every existing chapter in the book
            for ch in chapters:
                ch_entries = entries_by_ch.get(ch.id, [])
                covered_titles_lower.append(ch.title.lower())
                if len(ch_entries) >= 2:
                    ch.coverage_status = "covered"
                elif len(ch_entries) == 1:
                    ch.coverage_status = "partial"
                else:
                    ch.coverage_status = "missing"
                ch.updated_at = now_iso()
                session.add(ch)

                if ch.coverage_status in ("missing", "partial") and ch.title not in decided_topics:
                    is_missing = ch.coverage_status == "missing"
                    priority = "high" if is_missing else "medium"
                    missing_aspects = (
                        [
                            f"הגדרת יסודות ומושגי מפתח עבור {ch.title}",
                            f"תרשים תהליך מעשי וטעויות נפוצות ב-{ch.title}",
                        ]
                        if is_missing
                        else [
                            f"אינפוגרפיקת השוואה או צ'ק-ליסט משלים לפרק '{ch.title}' (כרגע קיימת אינפוגרפיקה אחת בלבד)"
                        ]
                    )
                    recs = [
                        {
                            "proposed_title": f"מדריך ויזואלי מסכם: {ch.title}",
                            "target_chapter_id": ch.id,
                            "target_chapter_title": ch.title,
                            "rationale": (
                                f"הפרק '{ch.title}' הוא פרק שלד ללא אינפוגרפיקות משובצות."
                                if is_missing
                                else f"לפרק '{ch.title}' יש אינפוגרפיקה בודדת וחסר מבט השוואתי/יישומי משלים."
                            ),
                            "visual_key_points": [
                                f"עקרונות ליבה ודגשים מעשיים ב-{ch.title}",
                                "שלבי ביצוע או מינונים מומלצים",
                                "סימני אזהרה וטעויות נפוצות שיש להימנע מהן",
                                "מדדי הצלחה ובקרה מהירה",
                            ],
                            "diagram_type": "תרשים זרימה וצ'ק-ליסט מעשי (Flowchart & Checklist)",
                            "focus_question": f"כיצד מיישמים נכון את עקרונות '{ch.title}' צעד-אחר-צעד?",
                            "priority": priority,
                        }
                    ]
                    ev_hash = hashlib.sha256(
                        f"{book.id}|{ch.id}|{ch.coverage_status}|{len(ch_entries)}".encode("utf-8")
                    ).hexdigest()[:16]
                    gap = KnowledgeGap(
                        book_id=book.id,
                        chapter_id=ch.id,
                        topic_title=ch.title,
                        coverage_status=ch.coverage_status,
                        proposal_status="pending",
                        rationale=recs[0]["rationale"],
                        priority=priority,
                        missing_aspects_json=json.dumps(missing_aspects, ensure_ascii=False),
                        recommended_infographics_json=json.dumps(recs, ensure_ascii=False),
                        evidence_source=f"ניתוח כיסוי פרקים בספר '{book.title}'",
                        confidence=0.9,
                        evidence_hash=ev_hash,
                    )
                    session.add(gap)
                    created_gaps.append(gap)

            # 2. Check domain sub-topics from domains.yaml that have no matching chapter yet
            for st_key, st_info in sub_topics_cfg.items():
                st_label = st_info.get("label_he", st_key)
                if any(st_label.lower() in t or st_key.lower() in t for t in covered_titles_lower):
                    continue
                topic_title = f"נושא חסר בתחום {domain_label}: {st_label}"
                if topic_title in decided_topics:
                    continue

                diag_type = DIAGRAM_TYPES_BY_SUBTOPIC.get(
                    st_key, "מפת מושגים וצ'ק-ליסט יישומי (Concept Map & Checklist)"
                )
                missing_aspects = [
                    f"חסר פרק ייעודי עבור תת-הנושא '{st_label}' המוגדר בטקסונומיית '{domain_label}'",
                    f"חסרה אינפוגרפיקת ליבה המסכמת את {st_label}",
                ]
                recs = [
                    {
                        "proposed_title": f"אינפוגרפיקת יסוד: {st_label} ({domain_label})",
                        "target_chapter_id": None,
                        "target_chapter_title": f"פרק מוצע: {st_label}",
                        "rationale": f"תת-הנושא '{st_label}' הוא חלק מרכזי מתחום '{domain_label}', אך אינו מיוצג באף פרק בספר.",
                        "visual_key_points": [
                            f"מיפוי עקרונות היסוד של {st_label}",
                            "השוואת אפשרויות וכללי אצבע לבחירה נכונה",
                            "רצף פעולות מומלץ ליישום יומיומי",
                            "דגשי בטיחות ושימור איכות",
                        ],
                        "diagram_type": diag_type,
                        "focus_question": f"מהם כללי המפתח והשלבים המעשיים שחייבים להכיר בנושא {st_label}?",
                        "priority": "high",
                    }
                ]
                ev_hash = hashlib.sha256(
                    f"{book.id}|subtopic|{st_key}".encode("utf-8")
                ).hexdigest()[:16]
                gap = KnowledgeGap(
                    book_id=book.id,
                    chapter_id=None,
                    topic_title=topic_title,
                    coverage_status="missing",
                    proposal_status="pending",
                    rationale=recs[0]["rationale"],
                    priority="high",
                    missing_aspects_json=json.dumps(missing_aspects, ensure_ascii=False),
                    recommended_infographics_json=json.dumps(recs, ensure_ascii=False),
                    evidence_source=f"טקסונומיית domains.yaml ({book.domain}.{st_key})",
                    confidence=0.92,
                    evidence_hash=ev_hash,
                )
                session.add(gap)
                created_gaps.append(gap)

            session.commit()
            all_gaps = session.exec(
                select(KnowledgeGap)
                .where(KnowledgeGap.book_id == book_id)
                .order_by(KnowledgeGap.created_at.desc())
            ).all()

            summary_counts = {"covered": 0, "partial": 0, "missing": 0, "unassessed": 0}
            for ch in chapters:
                summary_counts[ch.coverage_status] = summary_counts.get(ch.coverage_status, 0) + 1
            summary_counts["missing_domain_topics"] = len(
                [g for g in all_gaps if g.chapter_id is None and g.coverage_status == "missing"]
            )

            return {
                "book_id": book.id,
                "book_title": book.title,
                "book_revision": book.revision,
                "coverage_summary": summary_counts,
                "gaps": [self._serialize_gap(g) for g in all_gaps],
            }

    def decide_knowledge_gap(
        self,
        gap_id: str,
        decision: str,  # "approved" | "rejected"
        edited_title: Optional[str] = None,
        edited_rationale: Optional[str] = None,
        create_skeleton_chapter: bool = True,
    ) -> Dict[str, Any]:
        """
        Approves or rejects a KnowledgeGap recommendation.
        Maintains strict separation between coverage_status (still 'missing'/'partial' until an
        actual infographic is added) and proposal_status ('approved'/'rejected').
        When approved and create_skeleton_chapter=True (and gap has no chapter_id yet),
        creates a skeleton chapter in the book and increments Book.revision with history snapshot.
        """
        with Session(engine) as session:
            gap = session.get(KnowledgeGap, gap_id)
            if not gap:
                raise ValueError(f"KnowledgeGap not found: {gap_id}")
            book = session.get(Book, gap.book_id)
            if not book:
                raise ValueError(f"Book not found: {gap.book_id}")

            if edited_title:
                gap.topic_title = edited_title
            if edited_rationale:
                gap.rationale = edited_rationale

            gap.proposal_status = decision
            gap.updated_at = now_iso()

            created_chapter_id = gap.chapter_id
            if decision == "approved" and create_skeleton_chapter and not gap.chapter_id:
                existing_chapters = session.exec(
                    select(Chapter).where(Chapter.book_id == book.id)
                ).all()
                clean_ch_title = gap.topic_title.split(":", 1)[-1].strip() if ":" in gap.topic_title else gap.topic_title
                new_ch = Chapter(
                    book_id=book.id,
                    parent_id=None,
                    title=f"פרק שלד: {clean_ch_title}",
                    goal=gap.rationale,
                    sort_key=float((len(existing_chapters) + 1) * 10),
                    coverage_status="missing",  # Remains 'missing' because no infographic is placed yet!
                    is_skeleton=True,
                )
                session.add(new_ch)
                session.flush()
                gap.chapter_id = new_ch.id
                created_chapter_id = new_ch.id

                book.revision += 1
                book.updated_at = now_iso()
                session.add(book)
                session.flush()
                self._save_revision_history(
                    session,
                    book,
                    reason=f"אישור פער ידע והוספת פרק שלד: {new_ch.title}",
                )

            session.add(gap)
            session.commit()
            session.refresh(gap)
            res = self._serialize_gap(gap)
            res["created_skeleton_chapter_id"] = created_chapter_id
            res["book_revision"] = book.revision
            return res


visual_books_engine = VisualBooksEngine()
