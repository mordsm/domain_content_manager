"""Protected browser-facing API endpoints for Domain Content Manager -> Intelligent Router."""

from __future__ import annotations

import base64
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.services.auth import Principal, require_authenticated_user
from app.services.ir_service import MAX_AUDIO_BYTES, dcm_ir_bridge

ir_router = APIRouter(prefix="/api/v1/ir", tags=["intelligent-router"])


class IRStateSyncRequest(BaseModel):
    domain: str = "all"
    sub_topic: str = "all"
    record_ids: List[str] = Field(default_factory=list, max_length=200)
    focused_index: Optional[int] = None
    stage_open: bool = False
    media_index: int = 0
    media_count: int = 0
    fullscreen: bool = False


class IRIntentRequest(BaseModel):
    state_version: str = Field(min_length=1, max_length=128)
    text: Optional[str] = Field(default=None, min_length=1, max_length=500)
    audio_base64: Optional[str] = Field(default=None, min_length=1, max_length=14_000_000)


class IRApproveRequest(BaseModel):
    proposal_id: str = Field(min_length=1, max_length=128)
    state_version: str = Field(min_length=1, max_length=128)
    confirmed: bool = False


class IRSpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=900)


class IRAnswerRequest(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    record_ids: List[str] = Field(min_length=1, max_length=10)
    state_version: str = Field(min_length=1, max_length=128)


@ir_router.get("/status")
def ir_status(principal: Principal = Depends(require_authenticated_user)):
    state = dcm_ir_bridge.get_current_state(principal)
    caps = dcm_ir_bridge.get_capabilities()
    return {
        "configured": dcm_ir_bridge.is_configured(),
        "transcription": bool(caps.get("transcription")),
        "speech": bool(caps.get("speech")),
        "answer_enabled": dcm_ir_bridge.is_answer_allowed(),
        "user_id": principal.user_id,
        "session_id": principal.session_id,
        "state_version": state.state_version if state else None,
        "allowed_actions": sorted(state.allowed_actions) if state else [],
    }


@ir_router.post("/state")
def sync_ir_state(
    body: IRStateSyncRequest,
    principal: Principal = Depends(require_authenticated_user),
):
    state = dcm_ir_bridge.update_state(
        principal,
        domain=body.domain,
        sub_topic=body.sub_topic,
        record_ids=body.record_ids,
        focused_index=body.focused_index,
        stage_open=body.stage_open,
        media_index=body.media_index,
        media_count=body.media_count,
        fullscreen=body.fullscreen,
    )
    return {
        "session_id": state.session_id,
        "state_version": state.state_version,
        "domain": state.domain,
        "sub_topic": state.sub_topic,
        "allowed_actions": sorted(state.allowed_actions),
    }


@ir_router.post("/intent")
def propose_ir_intent(
    body: IRIntentRequest,
    principal: Principal = Depends(require_authenticated_user),
):
    audio_bytes: Optional[bytes] = None
    if body.audio_base64 is not None:
        try:
            audio_bytes = base64.b64decode(body.audio_base64, validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid base64 audio payload") from None
        if not (0 < len(audio_bytes) <= MAX_AUDIO_BYTES):
            raise HTTPException(status_code=400, detail="Invalid audio payload size")
    return dcm_ir_bridge.propose_intent(
        principal,
        state_version=body.state_version,
        text=body.text,
        audio=audio_bytes,
    )


@ir_router.post("/approve")
def approve_ir_proposal(
    body: IRApproveRequest,
    principal: Principal = Depends(require_authenticated_user),
):
    return dcm_ir_bridge.approve_proposal(
        principal,
        proposal_id=body.proposal_id,
        state_version=body.state_version,
        confirmed=body.confirmed,
    )


@ir_router.post("/speech/prepare")
def prepare_ir_speech(
    body: IRSpeechRequest,
    principal: Principal = Depends(require_authenticated_user),
):
    return dcm_ir_bridge.prepare_speech(body.text)


@ir_router.post("/speech/synthesize")
def synthesize_ir_speech(
    body: IRSpeechRequest,
    principal: Principal = Depends(require_authenticated_user),
):
    wav_bytes = dcm_ir_bridge.synthesize_speech(body.text)
    return Response(content=wav_bytes, media_type="audio/wav")


@ir_router.post("/answer")
def answer_ir_question(
    body: IRAnswerRequest,
    principal: Principal = Depends(require_authenticated_user),
):
    return dcm_ir_bridge.answer_question(
        principal,
        question=body.question,
        record_ids=body.record_ids,
        state_version=body.state_version,
    )
