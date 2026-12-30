import uuid
from datetime import datetime, timezone
from typing import Optional
from sqlmodel import SQLModel, Field
from app.config import settings

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

class ContentRecord(SQLModel, table=True):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()), primary_key=True)
    workspace_id: str = Field(default_factory=lambda: settings.DEFAULT_WORKSPACE)
    owner_id: str = Field(default_factory=lambda: settings.DEFAULT_OWNER)

    # Layer A: Universal Metadata
    title: str
    source_url: Optional[str] = None
    source_type: str = "note"  # video, podcast, article, image, voice, note, infographic
    capture_date: str = Field(default_factory=now_str)
    status: str = "inbox"  # inbox, tagged, in_use, archived
    original_media_url: Optional[str] = None
    transcript: Optional[str] = None
    summary: Optional[str] = None
    keywords_json: str = "[]"  # JSON list string
    why_saved: Optional[str] = None
    personal_rating: Optional[int] = None
    ready_for_output: bool = False
    risk_level: str = "none"  # none, low, medium, high

    primary_domain: str = "general"  # health, hair, diet, garden, foraging, culinary, exercise, general
    domains_json: str = "[]"  # JSON list string for multi/cross domains
    sub_topics_json: str = "[]"  # JSON list string for sub-topics/sub-domains
    custom_tags_json: str = "[]"  # JSON list string for user-defined custom tags
    seasonality: Optional[str] = None  # spring, summer, autumn, winter, year_round
    reliability_layer: str = "personal"  # research, traditional, personal, doubt
    is_cross_domain: bool = False
    domain_data_json: str = "{}"  # JSON dict string for domain specific fields

    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)

class ContentRelation(SQLModel, table=True):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()), primary_key=True)
    source_id: str = Field(foreign_key="contentrecord.id")
    target_id: str = Field(foreign_key="contentrecord.id")
    relation_type: str = "related"  # summary_of, derived_from, infographic_of, related
    created_at: str = Field(default_factory=now_iso)


# ==============================================================================
# Visual Books & Normalized Infographic Entities (Additive & Backward-Compatible)
# ==============================================================================

class Infographic(SQLModel, table=True):
    """
    Canonical Single Source of Truth for an infographic asset.
    One infographic = one stable ID = one asset_ref.
    Items, Books, Chapters, and Wiki notes reference this ID without duplicating title/description.
    """
    id: str = Field(default_factory=lambda: f"inf_{uuid.uuid4().hex[:12]}", primary_key=True)
    asset_ref: str = Field(index=True)  # e.g. /data/uploads/...
    title: str
    description: Optional[str] = None
    revision: int = 1
    content_hash: str = ""
    primary_domain: str = "general"
    sub_topics_json: str = "[]"
    tags_json: str = "[]"
    status: str = "active"  # active | deleted
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class ItemInfographic(SQLModel, table=True):
    """
    Normalized many-to-many link between an existing ContentRecord (Item) and an Infographic.
    """
    id: str = Field(default_factory=lambda: f"ii_{uuid.uuid4().hex[:12]}", primary_key=True)
    item_id: str = Field(foreign_key="contentrecord.id", index=True)
    infographic_id: str = Field(foreign_key="infographic.id", index=True)
    sort_key: float = 10.0
    created_at: str = Field(default_factory=now_iso)


class InfographicAnalysis(SQLModel, table=True):
    """
    Cached AI/heuristic analysis of an infographic, keyed by (infographic_id, source_revision, content_hash, model_version).
    """
    id: str = Field(default_factory=lambda: f"ia_{uuid.uuid4().hex[:12]}", primary_key=True)
    infographic_id: str = Field(foreign_key="infographic.id", index=True)
    source_revision: int = 1
    content_hash: str = ""
    model_version: str = "dcm-visual-analyzer-v1"
    extracted_text: str = ""
    concepts_json: str = "[]"
    proposed_chapter_topic: str = ""
    uncertainty_notes: str = ""
    confidence: float = 0.85
    analyzed_at: str = Field(default_factory=now_iso)


class Book(SQLModel, table=True):
    """
    Visual Book organizing infographics into a hierarchical tree of chapters and sub-chapters.
    """
    id: str = Field(default_factory=lambda: f"book_{uuid.uuid4().hex[:12]}", primary_key=True)
    title: str
    domain: str = "general"
    scope_json: str = "{}"
    revision: int = 1
    status: str = "active"  # draft | active | archived
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class Chapter(SQLModel, table=True):
    """
    Chapter or sub-chapter inside a Visual Book.
    parent_id must belong to the same book_id and form an acyclic tree.
    """
    id: str = Field(default_factory=lambda: f"ch_{uuid.uuid4().hex[:12]}", primary_key=True)
    book_id: str = Field(foreign_key="book.id", index=True)
    parent_id: Optional[str] = Field(default=None, index=True)
    title: str
    goal: Optional[str] = None
    sort_key: float = 10.0
    coverage_status: str = "unassessed"  # covered | partial | missing | unassessed
    is_skeleton: bool = False
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class BookEntry(SQLModel, table=True):
    """
    Placement of an Infographic inside a Chapter of a Book.
    Deliberately does NOT store title or description to enforce zero metadata duplication.
    """
    id: str = Field(default_factory=lambda: f"be_{uuid.uuid4().hex[:12]}", primary_key=True)
    book_id: str = Field(foreign_key="book.id", index=True)
    chapter_id: str = Field(foreign_key="chapter.id", index=True)
    infographic_id: str = Field(foreign_key="infographic.id", index=True)
    sort_key: float = 10.0
    is_primary_occurrence: bool = True
    created_at: str = Field(default_factory=now_iso)


class KnowledgeGap(SQLModel, table=True):
    """
    Knowledge gap and missing-infographic recommendation for a Book or Chapter.
    Separates coverage_status from proposal_status.
    """
    id: str = Field(default_factory=lambda: f"gap_{uuid.uuid4().hex[:12]}", primary_key=True)
    book_id: str = Field(foreign_key="book.id", index=True)
    chapter_id: Optional[str] = Field(default=None, index=True)
    topic_title: str
    coverage_status: str = "missing"  # covered | partial | missing | unassessed
    proposal_status: str = "pending"  # pending | approved | rejected
    rationale: str = ""
    priority: str = "medium"  # high | medium | low
    missing_aspects_json: str = "[]"
    recommended_infographics_json: str = "[]"
    evidence_source: str = "domains.yaml + content_analysis"
    confidence: float = 0.85
    evidence_hash: str = ""
    created_at: str = Field(default_factory=now_iso)
    updated_at: str = Field(default_factory=now_iso)


class ChangeSet(SQLModel, table=True):
    """
    Proposed structural change to a Book against a known base_revision.
    Requires explicit user approval before modifying an active book.
    """
    id: str = Field(default_factory=lambda: f"cs_{uuid.uuid4().hex[:12]}", primary_key=True)
    book_id: str = Field(foreign_key="book.id", index=True)
    base_revision: int = 1
    change_type: str = "auto_build"  # auto_build | gap_analysis | new_infographic_assignment
    title: str = ""
    rationale: str = ""
    operations_json: str = "{}"
    status: str = "pending_approval"  # draft | pending_approval | approved | rejected | stale
    created_at: str = Field(default_factory=now_iso)
    decided_at: Optional[str] = None


class BookRevisionHistory(SQLModel, table=True):
    """
    Immutable snapshot of a Book's tree structure at each revision, supporting atomic rollback.
    """
    id: str = Field(default_factory=lambda: f"rev_{uuid.uuid4().hex[:12]}", primary_key=True)
    book_id: str = Field(foreign_key="book.id", index=True)
    revision: int = 1
    snapshot_json: str = "{}"
    changeset_id: Optional[str] = None
    reason: str = ""
    created_at: str = Field(default_factory=now_iso)


class UserReadingState(SQLModel, table=True):
    """
    Persists the user's last reading position and view mode per book.
    """
    id: str = Field(default_factory=lambda: f"urs_{uuid.uuid4().hex[:12]}", primary_key=True)
    user_id: str = Field(default="default_owner", index=True)
    book_id: str = Field(foreign_key="book.id", index=True)
    last_chapter_id: Optional[str] = None
    last_entry_id: Optional[str] = None
    view_mode: str = "embedded"  # standalone | embedded
    updated_at: str = Field(default_factory=now_iso)


class AuthSession(SQLModel, table=True):
    """
    Server-side authenticated browser session.
    Stores only the SHA-256 digest of the session cookie token.
    """
    token_hash: str = Field(primary_key=True)
    session_id: str = Field(index=True)
    user_id: str = Field(index=True)
    expires_at: float
    revoked: bool = False
    created_at: str = Field(default_factory=now_iso)


