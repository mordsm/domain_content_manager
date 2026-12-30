"""Host-side Intelligent Router orchestration for Domain Content Manager.

Owns server-side DCMRouterClient lifecycle, real per-session UI state versions,
current domains.yaml topic/subtopic validation, single-use proposal approval,
and pre-execution rechecks. Never exposes IR tokens to browsers.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from fastapi import HTTPException
from sqlmodel import Session, select

from app.db import database as db_database
from app.db.models import ContentRecord
from app.services.auth import Principal
from app.services.config_service import domain_config_manager
from app.services.intelligent_router import DCMRouterClient, RouterUnavailable

MAX_SESSIONS = 256
MAX_PROPOSALS = 256
PROPOSAL_TTL_SECONDS = 60.0
MAX_AUDIO_BYTES = 10_000_000

DOMAIN_SPOKEN_ALIASES: Dict[str, List[str]] = {
    "health": ["בריאות", "בריאותי"],
    "culinary": ["קולינריה", "בישול"],
    "diet": ["דיאטה", "תזונה"],
    "garden": ["גינון", "גינה"],
    "foraging": ["ליקוט"],
    "mental": ["מנטלי", "נפש"],
    "financial": ["כלכלי", "כלכלה", "פיננסי"],
    "exercise": ["אימון", "אימונים", "כושר"],
    "AI": ["בינה מלאכותית", "איי איי"],
}

_NIQQUD_RE = re.compile(r"[\u0591-\u05C7]")
_PUNCT_RE = re.compile(r"[^\u0590-\u05FFa-z0-9\s]", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")


def normalize_voice_text(text: str) -> str:
    cleaned = _NIQQUD_RE.sub("", str(text or ""))
    cleaned = _PUNCT_RE.sub(" ", cleaned)
    cleaned = _SPACE_RE.sub(" ", cleaned).strip().lower()
    return cleaned


def domains_config_fingerprint(domains_dict: Dict[str, Any]) -> str:
    encoded = json.dumps(domains_dict, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def resolve_topic_against_config(query: str, domains_dict: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """Exact, normalized, unique match against current domains.yaml labels, keys, and spoken aliases."""
    wanted = normalize_voice_text(query)
    if not wanted:
        return None
    matches: List[Dict[str, str]] = []
    for key, info in (domains_dict or {}).items():
        if not isinstance(info, dict):
            continue
        names = [
            info.get("label_he"),
            info.get("label_en"),
            key,
            *DOMAIN_SPOKEN_ALIASES.get(key, []),
        ]
        if any(isinstance(n, str) and normalize_voice_text(n) == wanted for n in names):
            matches.append({"kind": "domain", "key": key, "label": str(info.get("label_he") or key)})
    return matches[0] if len(matches) == 1 else None


def resolve_subtopic_against_config(
    query: str,
    current_domain: str,
    domains_dict: Dict[str, Any],
) -> Optional[Dict[str, str]]:
    """Exact, normalized, unique match against the active domain's sub_topics in domains.yaml."""
    if not current_domain or current_domain == "all":
        return None
    domain_info = (domains_dict or {}).get(current_domain)
    if not isinstance(domain_info, dict):
        return None
    sub_topics = domain_info.get("sub_topics") or {}
    wanted = normalize_voice_text(query)
    if not wanted:
        return None
    matches: List[Dict[str, str]] = []
    for sub_key, sub_info in sub_topics.items():
        if not isinstance(sub_info, dict):
            continue
        names = [
            sub_info.get("label_he"),
            sub_key,
            *(sub_info.get("keywords") or []),
        ]
        if any(isinstance(n, str) and normalize_voice_text(n) == wanted for n in names):
            matches.append(
                {
                    "kind": "subtopic",
                    "domain_key": current_domain,
                    "key": sub_key,
                    "label": str(sub_info.get("label_he") or sub_key),
                }
            )
    return matches[0] if len(matches) == 1 else None


def available_topic_choices(domains_dict: Dict[str, Any]) -> List[Dict[str, str]]:
    return [
        {"kind": "domain", "key": key, "label": str(info.get("label_he") or key)}
        for key, info in (domains_dict or {}).items()
        if isinstance(info, dict)
    ]


def available_subtopic_choices(current_domain: str, domains_dict: Dict[str, Any]) -> List[Dict[str, str]]:
    domain_info = (domains_dict or {}).get(current_domain)
    if not isinstance(domain_info, dict):
        return []
    sub_topics = domain_info.get("sub_topics") or {}
    return [
        {
            "kind": "subtopic",
            "domain_key": current_domain,
            "key": sub_key,
            "label": str(sub_info.get("label_he") or sub_key),
        }
        for sub_key, sub_info in sub_topics.items()
        if isinstance(sub_info, dict)
    ]


@dataclass
class SessionUIState:
    user_id: str
    session_id: str
    sequence: int
    state_version: str
    config_fingerprint: str
    domain: str
    sub_topic: str
    record_ids: List[str]
    focused_index: Optional[int]
    stage_open: bool
    media_index: int
    media_count: int
    fullscreen: bool
    allowed_actions: Set[str]
    updated_at: float = field(default_factory=time.time)


@dataclass
class PendingProposal:
    proposal_id: str
    user_id: str
    session_id: str
    state_version: str
    config_fingerprint: str
    input_mode: str  # "audio" | "text"
    requires_confirmation: bool
    action: Dict[str, Any]
    resolved_target: Optional[Dict[str, Any]]
    transcript: Optional[str]
    expires_at: float
    consumed: bool = False


class DCMIRBridge:
    """Thread-safe host coordinator between authenticated DCM sessions and DCMRouterClient."""

    def __init__(
        self,
        *,
        client_factory: Optional[Callable[[], Optional[DCMRouterClient]]] = None,
        config_loader: Optional[Callable[[], Dict[str, Any]]] = None,
        engine_getter: Optional[Callable[[], Any]] = None,
    ):
        self._lock = Lock()
        self._client: Optional[DCMRouterClient] = None
        self._client_key: Optional[Tuple[str, str]] = None
        self._runtime_url: str = ""
        self._runtime_token: str = ""
        self._capabilities: Dict[str, Any] = {}
        self._client_factory = client_factory
        self._config_loader = config_loader or domain_config_manager.get_domains_dict
        self._engine_getter = engine_getter or (lambda: db_database.engine)
        self._states: Dict[Tuple[str, str], SessionUIState] = {}
        self._sequences: Dict[Tuple[str, str], int] = {}
        self._proposals: Dict[str, PendingProposal] = {}

    def _get_domains(self) -> Dict[str, Any]:
        return self._config_loader() or {}

    def _get_engine(self):
        return self._engine_getter()

    def is_answer_allowed(self) -> bool:
        return os.getenv("DCM_IR_ALLOW_ANSWER", "").strip().lower() in {"1", "true", "yes"}

    def configure_runtime_client(self, url: str, token: str, capabilities: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            self._runtime_url = (url or "").strip()
            self._runtime_token = (token or "").strip()
            self._capabilities = dict(capabilities or {})
            if self._client is not None and self._client_key != (self._runtime_url, self._runtime_token):
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None
                self._client_key = None

    def clear_runtime_client(self) -> None:
        with self._lock:
            self._runtime_url = ""
            self._runtime_token = ""
            self._capabilities = {}
            if self._client_factory is None and self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None
                self._client_key = None

    def get_capabilities(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._capabilities)

    def _effective_credentials_locked(self) -> Tuple[str, str]:
        env_url = os.getenv("DCM_IR_URL", "").strip()
        env_token = os.getenv("DCM_IR_TOKEN", "").strip()
        if env_url and env_token:
            return env_url, env_token
        return self._runtime_url, self._runtime_token

    def get_client(self) -> DCMRouterClient:
        with self._lock:
            if self._client_factory is not None:
                if self._client is None:
                    self._client = self._client_factory()
                if self._client is None:
                    raise HTTPException(status_code=503, detail="Intelligent Router is not configured")
                return self._client

            url, token = self._effective_credentials_locked()
            if not url or not token:
                raise HTTPException(status_code=503, detail="Intelligent Router is not configured")

            key = (url, token)
            if self._client is not None and self._client_key != key:
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None
                self._client_key = None

            if self._client is None:
                try:
                    self._client = DCMRouterClient(url, token)
                    self._client_key = key
                except ValueError as exc:
                    raise HTTPException(status_code=503, detail=f"Invalid Intelligent Router configuration: {exc}") from None
            return self._client

    def is_configured(self) -> bool:
        if self._client_factory is not None:
            return True
        with self._lock:
            url, token = self._effective_credentials_locked()
        return bool(url and len(token) >= 32 and token.isascii())

    def close(self) -> None:
        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None
                self._client_key = None
            self._runtime_url = ""
            self._runtime_token = ""
            self._capabilities = {}

    def _prune_locked(self) -> None:
        now = time.time()
        expired = [pid for pid, prop in self._proposals.items() if prop.expires_at <= now or prop.consumed]
        for pid in expired:
            self._proposals.pop(pid, None)
        while len(self._proposals) > MAX_PROPOSALS:
            oldest = min(self._proposals, key=lambda k: self._proposals[k].expires_at)
            self._proposals.pop(oldest, None)
        while len(self._states) > MAX_SESSIONS:
            oldest_key = min(self._states, key=lambda k: self._states[k].updated_at)
            self._states.pop(oldest_key, None)

    def _filter_accessible_records(self, user_id: str, candidate_ids: List[str]) -> List[str]:
        deduped: List[str] = []
        seen: Set[str] = set()
        for rid in candidate_ids[:200]:
            cleaned = str(rid or "").strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                deduped.append(cleaned)
        if not deduped:
            return []
        with Session(self._get_engine()) as session:
            rows = session.exec(
                select(ContentRecord.id).where(
                    ContentRecord.id.in_(deduped),
                    ContentRecord.owner_id == user_id,
                )
            ).all()
        allowed_set = set(rows)
        return [rid for rid in deduped if rid in allowed_set]

    def _verify_record_accessible(self, user_id: str, record_id: str) -> Optional[ContentRecord]:
        with Session(self._get_engine()) as session:
            return session.exec(
                select(ContentRecord).where(
                    ContentRecord.id == record_id,
                    ContentRecord.owner_id == user_id,
                )
            ).first()

    def _compute_allowed_actions(
        self,
        *,
        domains_dict: Dict[str, Any],
        domain: str,
        record_ids: List[str],
        focused_index: Optional[int],
        stage_open: bool,
        media_index: int,
        media_count: int,
        fullscreen: bool,
    ) -> Set[str]:
        actions: Set[str] = {"content.search", "content.filter"}
        if focused_index is not None and 0 <= focused_index < len(record_ids):
            actions.add("item.open")
            if focused_index + 1 < len(record_ids):
                actions.add("item.next")
            if focused_index > 0:
                actions.add("item.prev")
        if stage_open and media_count > 0:
            if media_index + 1 < media_count:
                actions.add("file.next")
            if media_index > 0:
                actions.add("file.prev")
            actions.add("view.exit_fullscreen" if fullscreen else "view.fullscreen")
        if domains_dict:
            actions.add("topic.open")
        if domain != "all" and isinstance(domains_dict.get(domain), dict) and (domains_dict[domain].get("sub_topics") or {}):
            actions.add("subtopic.open")
        return actions

    def update_state(
        self,
        principal: Principal,
        *,
        domain: str = "all",
        sub_topic: str = "all",
        record_ids: Optional[List[str]] = None,
        focused_index: Optional[int] = None,
        stage_open: bool = False,
        media_index: int = 0,
        media_count: int = 0,
        fullscreen: bool = False,
    ) -> SessionUIState:
        domains_dict = self._get_domains()
        normalized_domain = (domain or "all").strip()
        if normalized_domain != "all" and normalized_domain not in domains_dict:
            raise HTTPException(status_code=400, detail="Unknown domain in UI state")

        normalized_sub = (sub_topic or "all").strip()
        if normalized_sub != "all":
            if normalized_domain == "all":
                raise HTTPException(status_code=400, detail="Sub-topic requires a specific active domain")
            valid_subs = (domains_dict.get(normalized_domain) or {}).get("sub_topics") or {}
            if normalized_sub not in valid_subs:
                raise HTTPException(status_code=400, detail="Unknown sub-topic for active domain")

        accessible_ids = self._filter_accessible_records(principal.user_id, record_ids or [])
        if focused_index is not None:
            if not accessible_ids or focused_index < 0 or focused_index >= len(accessible_ids):
                focused_index = 0 if accessible_ids else None
        elif accessible_ids:
            focused_index = 0

        safe_media_count = max(0, int(media_count))
        safe_media_index = max(0, min(int(media_index), max(0, safe_media_count - 1))) if safe_media_count else 0
        safe_stage_open = bool(stage_open and focused_index is not None)
        safe_fullscreen = bool(fullscreen and safe_stage_open)

        cfg_fp = domains_config_fingerprint(domains_dict)
        allowed_actions = self._compute_allowed_actions(
            domains_dict=domains_dict,
            domain=normalized_domain,
            record_ids=accessible_ids,
            focused_index=focused_index,
            stage_open=safe_stage_open,
            media_index=safe_media_index,
            media_count=safe_media_count,
            fullscreen=safe_fullscreen,
        )

        key = (principal.user_id, principal.session_id)
        with self._lock:
            self._prune_locked()
            seq = self._sequences.get(key, 0) + 1
            self._sequences[key] = seq
            digest_payload = json.dumps(
                {
                    "u": principal.user_id,
                    "s": principal.session_id,
                    "seq": seq,
                    "cfg": cfg_fp,
                    "d": normalized_domain,
                    "st": normalized_sub,
                    "r": accessible_ids,
                    "fi": focused_index,
                    "so": safe_stage_open,
                    "mi": safe_media_index,
                    "mc": safe_media_count,
                    "fs": safe_fullscreen,
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
            state_version = f"v{seq}:{hashlib.sha256(digest_payload).hexdigest()[:16]}"
            state = SessionUIState(
                user_id=principal.user_id,
                session_id=principal.session_id,
                sequence=seq,
                state_version=state_version,
                config_fingerprint=cfg_fp,
                domain=normalized_domain,
                sub_topic=normalized_sub,
                record_ids=accessible_ids,
                focused_index=focused_index,
                stage_open=safe_stage_open,
                media_index=safe_media_index,
                media_count=safe_media_count,
                fullscreen=safe_fullscreen,
                allowed_actions=allowed_actions,
            )
            self._states[key] = state
            return state

    def get_current_state(self, principal: Principal) -> Optional[SessionUIState]:
        with self._lock:
            return self._states.get((principal.user_id, principal.session_id))

    def _require_matching_state(self, principal: Principal, state_version: str) -> Tuple[SessionUIState, Dict[str, Any]]:
        state = self.get_current_state(principal)
        if state is None:
            raise HTTPException(status_code=409, detail="Session UI state has not been synchronized; call /api/v1/ir/state first")
        if not secrets.compare_digest(state.state_version, state_version or ""):
            raise HTTPException(status_code=409, detail="Stale UI state_version; refresh state before retrying")
        domains_dict = self._get_domains()
        live_fp = domains_config_fingerprint(domains_dict)
        if live_fp != state.config_fingerprint:
            raise HTTPException(status_code=409, detail="Domain configuration changed; refresh UI state before retrying")
        return state, domains_dict

    def _resolve_action_target(
        self,
        principal: Principal,
        state: SessionUIState,
        domains_dict: Dict[str, Any],
        action: Dict[str, Any],
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """
        Validates action parameters and resolves an exact target against current config/DB.
        Returns (resolved_target, rejection_payload).
        """
        action_id = action.get("id")
        params = action.get("parameters") or {}

        if action_id == "topic.open":
            resolved = resolve_topic_against_config(params.get("query", ""), domains_dict)
            if not resolved:
                return None, {
                    "status": "clarification",
                    "reason": "unknown_or_ambiguous_topic",
                    "message": "שם הנושא לא זוהה באופן חד-משמעי בתצורת DCM הנוכחית.",
                    "available_targets": available_topic_choices(domains_dict),
                }
            return resolved, None

        if action_id == "subtopic.open":
            resolved = resolve_subtopic_against_config(params.get("query", ""), state.domain, domains_dict)
            if not resolved:
                return None, {
                    "status": "clarification",
                    "reason": "unknown_or_ambiguous_subtopic",
                    "message": "שם תת-הנושא לא זוהה באופן חד-משמעי בתחום הפעיל.",
                    "available_targets": available_subtopic_choices(state.domain, domains_dict),
                }
            return resolved, None

        if action_id == "item.open":
            if state.focused_index is None or not (0 <= state.focused_index < len(state.record_ids)):
                return None, {"status": "unsupported", "reason": "no_focused_item"}
            record_id = state.record_ids[state.focused_index]
            if not self._verify_record_accessible(principal.user_id, record_id):
                return None, {"status": "unsupported", "reason": "target_record_unavailable"}
            return {"kind": "record", "record_id": record_id, "index": state.focused_index}, None

        if action_id in {"item.next", "item.prev"}:
            if state.focused_index is None:
                return None, {"status": "unsupported", "reason": "no_focused_item"}
            next_idx = state.focused_index + (1 if action_id == "item.next" else -1)
            if not (0 <= next_idx < len(state.record_ids)):
                return None, {"status": "unsupported", "reason": "index_out_of_bounds"}
            record_id = state.record_ids[next_idx]
            if not self._verify_record_accessible(principal.user_id, record_id):
                return None, {"status": "unsupported", "reason": "target_record_unavailable"}
            return {"kind": "record", "record_id": record_id, "index": next_idx}, None

        if action_id in {"file.next", "file.prev"}:
            if not state.stage_open or state.media_count <= 0:
                return None, {"status": "unsupported", "reason": "media_stage_closed"}
            next_media = state.media_index + (1 if action_id == "file.next" else -1)
            if not (0 <= next_media < state.media_count):
                return None, {"status": "unsupported", "reason": "media_index_out_of_bounds"}
            return {"kind": "media", "media_index": next_media}, None

        if action_id in {"view.fullscreen", "view.exit_fullscreen"}:
            if not state.stage_open:
                return None, {"status": "unsupported", "reason": "media_stage_closed"}
            return {"kind": "view", "fullscreen": action_id == "view.fullscreen"}, None

        if action_id in {"content.search", "content.filter"}:
            query = str(params.get("query") or "").strip()
            if not query or len(query) > 100:
                return None, {"status": "clarification", "reason": "invalid_query"}
            return {"kind": "query", "query": query}, None

        return None, {"status": "unsupported", "reason": "unknown_action"}

    def propose_intent(
        self,
        principal: Principal,
        *,
        state_version: str,
        text: Optional[str] = None,
        audio: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        if (text is None) == (audio is None):
            raise HTTPException(status_code=400, detail="Provide exactly one of text or audio_base64")
        if audio is not None and not (0 < len(audio) <= MAX_AUDIO_BYTES):
            raise HTTPException(status_code=400, detail="Invalid audio payload size")

        state, domains_dict = self._require_matching_state(principal, state_version)
        client = self.get_client()
        try:
            ir_response = client.intent(
                session_id=principal.session_id,
                state_version=state.state_version,
                allowed_actions=state.allowed_actions,
                text=text,
                audio=audio,
            )
        except RouterUnavailable:
            raise HTTPException(status_code=503, detail="Intelligent Router is currently unavailable") from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        result = ir_response.get("result") or {}
        status = result.get("status")
        transcript = result.get("transcript") or ir_response.get("transcript")

        if status not in {"action", "confirmation_required"}:
            return {
                "status": status or "unsupported",
                "state_version": state.state_version,
                "transcript": transcript,
                "proposal_id": None,
                "requires_confirmation": False,
                "action": None,
                "resolved_target": None,
                "clarification": result.get("clarification"),
            }

        action = result["action"]
        if action.get("id") not in state.allowed_actions:
            return {
                "status": "unsupported",
                "state_version": state.state_version,
                "transcript": transcript,
                "proposal_id": None,
                "requires_confirmation": False,
                "action": None,
                "resolved_target": None,
                "reason": "action_not_allowed_in_current_state",
            }

        resolved_target, rejection = self._resolve_action_target(principal, state, domains_dict, action)
        if rejection is not None:
            return {
                **rejection,
                "state_version": state.state_version,
                "transcript": transcript,
                "proposal_id": None,
                "requires_confirmation": False,
                "action": action,
                "resolved_target": None,
            }

        input_mode = "audio" if audio is not None else "text"
        # Audio proposals MUST always require explicit confirmation; host enforces explicit approval for all proposals.
        requires_confirmation = True if input_mode == "audio" or status == "confirmation_required" else True
        proposal_id = f"prop_{secrets.token_urlsafe(18)}"
        proposal = PendingProposal(
            proposal_id=proposal_id,
            user_id=principal.user_id,
            session_id=principal.session_id,
            state_version=state.state_version,
            config_fingerprint=state.config_fingerprint,
            input_mode=input_mode,
            requires_confirmation=requires_confirmation,
            action=action,
            resolved_target=resolved_target,
            transcript=transcript,
            expires_at=time.time() + PROPOSAL_TTL_SECONDS,
        )
        with self._lock:
            self._prune_locked()
            self._proposals[proposal_id] = proposal

        return {
            "status": "confirmation_required" if requires_confirmation else "action",
            "proposal_id": proposal_id,
            "state_version": state.state_version,
            "transcript": transcript,
            "input_mode": input_mode,
            "requires_confirmation": requires_confirmation,
            "action": action,
            "resolved_target": resolved_target,
            "expires_in_seconds": int(PROPOSAL_TTL_SECONDS),
        }

    def approve_proposal(
        self,
        principal: Principal,
        *,
        proposal_id: str,
        state_version: str,
        confirmed: bool,
    ) -> Dict[str, Any]:
        if confirmed is not True:
            raise HTTPException(status_code=400, detail="Explicit confirmation is required before execution")

        now = time.time()
        with self._lock:
            proposal = self._proposals.get(proposal_id)
            if proposal is None or proposal.consumed:
                raise HTTPException(status_code=404, detail="Proposal not found or already used")
            if proposal.expires_at <= now:
                self._proposals.pop(proposal_id, None)
                raise HTTPException(status_code=409, detail="Proposal expired; submit a new request")
            if proposal.user_id != principal.user_id or proposal.session_id != principal.session_id:
                raise HTTPException(status_code=403, detail="Proposal does not belong to the authenticated session")

            # Recheck current live UI state and domain config immediately before execution.
            live_state = self._states.get((principal.user_id, principal.session_id))
            if live_state is None or not secrets.compare_digest(live_state.state_version, proposal.state_version):
                raise HTTPException(status_code=409, detail="UI state changed since proposal was created")
            if not secrets.compare_digest(state_version or "", proposal.state_version):
                raise HTTPException(status_code=409, detail="Provided state_version does not match current state")

            domains_dict = self._get_domains()
            live_fp = domains_config_fingerprint(domains_dict)
            if live_fp != proposal.config_fingerprint:
                raise HTTPException(status_code=409, detail="Domain configuration changed since proposal was created")

            if proposal.action.get("id") not in live_state.allowed_actions:
                raise HTTPException(status_code=409, detail="Action is no longer allowed in current state")

            rechecked_target, rejection = self._resolve_action_target(
                principal, live_state, domains_dict, proposal.action
            )
            if rejection is not None or rechecked_target != proposal.resolved_target:
                raise HTTPException(status_code=409, detail="Target validation failed immediately before execution")

            # Single-use: mark consumed atomically inside the lock.
            proposal.consumed = True
            self._proposals.pop(proposal_id, None)

        response: Dict[str, Any] = {
            "approved": True,
            "proposal_id": proposal.proposal_id,
            "state_version": live_state.state_version,
            "action": proposal.action,
            "resolved_target": rechecked_target,
        }

        if proposal.action["id"] in {"content.search", "content.filter"}:
            query_text = str(rechecked_target["query"]).lower()
            with Session(self._get_engine()) as session:
                rows = session.exec(
                    select(ContentRecord).where(ContentRecord.owner_id == principal.user_id)
                ).all()
            matches = []
            for rec in rows:
                haystack = " ".join(
                    filter(None, [rec.title, rec.summary, rec.transcript, rec.primary_domain, rec.sub_topics_json, rec.custom_tags_json])
                ).lower()
                if query_text in haystack:
                    matches.append({"id": rec.id, "title": rec.title, "primary_domain": rec.primary_domain})
            response["results"] = matches[:50]

        return response

    def prepare_speech(self, text: str) -> Dict[str, Any]:
        client = self.get_client()
        try:
            return client.prepare(text)
        except RouterUnavailable:
            raise HTTPException(status_code=503, detail="Intelligent Router speech preparation is unavailable") from None

    def synthesize_speech(self, text: str) -> bytes:
        client = self.get_client()
        try:
            return client.synthesize(text)
        except RouterUnavailable:
            raise HTTPException(status_code=503, detail="Intelligent Router speech synthesis is unavailable") from None

    def answer_question(
        self,
        principal: Principal,
        *,
        question: str,
        record_ids: List[str],
        state_version: str,
    ) -> Dict[str, Any]:
        if not self.is_answer_allowed():
            raise HTTPException(
                status_code=503,
                detail="Intelligent Router answer provider is disabled by policy (set DCM_IR_ALLOW_ANSWER=true only with explicit authorization)",
            )
        state, _ = self._require_matching_state(principal, state_version)
        accessible_ids = self._filter_accessible_records(principal.user_id, record_ids[:10])
        if not accessible_ids:
            raise HTTPException(status_code=404, detail="No accessible source records found for the authenticated user")

        with Session(self._get_engine()) as session:
            records = session.exec(
                select(ContentRecord).where(
                    ContentRecord.id.in_(accessible_ids),
                    ContentRecord.owner_id == principal.user_id,
                )
            ).all()
        by_id = {rec.id: rec for rec in records}
        ordered = [by_id[rid] for rid in accessible_ids if rid in by_id]
        if not ordered:
            raise HTTPException(status_code=404, detail="No accessible source records found")

        context_chunks = []
        source_ids = []
        for rec in ordered:
            source_ids.append(rec.id)
            excerpt = (rec.summary or rec.transcript or "").strip()[:1200]
            context_chunks.append(f"[{rec.id}] {rec.title}\n{excerpt}".strip())
        context = "\n\n".join(context_chunks)[:6000]

        client = self.get_client()
        try:
            data = client.answer(
                question=question,
                context=context,
                source_ids=source_ids,
                state_version=state.state_version,
            )
        except RouterUnavailable:
            raise HTTPException(status_code=503, detail="Intelligent Router answer provider is unavailable") from None

        return {
            "text": data.get("text", ""),
            "sources": data["sources"],
            "state_version": data["state_version"],
            "source_ids_validated": True,
            "accuracy_disclaimer": "Source-ID validation confirms provenance binding only and does not prove factual accuracy.",
        }


dcm_ir_bridge = DCMIRBridge()
