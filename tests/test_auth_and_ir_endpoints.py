"""Isolated tests for DCM authentication boundary and protected Intelligent Router endpoints.

Uses an isolated in-memory SQLite engine and in-process Intelligent Router API with
mocked providers; never touches DCM's live database or conftest.
"""

from __future__ import annotations

import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.api.main import app
from app.db import database as db_database
from app.db.models import ContentRecord
from app.services.intelligent_router import DCMRouterClient
from app.services.ir_service import dcm_ir_bridge
from intelligent_router.api import create_app as create_ir_app
from intelligent_router.pilot import dcm_match

OWNER_TOKEN = "owner_" + ("a" * 32)
OTHER_TOKEN = "other_" + ("b" * 32)
IR_TOKEN = "ir_" + ("x" * 32)


@pytest.fixture()
def isolated_env(monkeypatch):
    mem_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(mem_engine)
    monkeypatch.setattr(db_database, "engine", mem_engine)

    with Session(mem_engine) as session:
        session.add(
            ContentRecord(
                id="rec_1",
                owner_id="owner_1",
                title="מדריך תזונה מאוזנת",
                summary="תזונה מאוזנת מבוססת חלבון וירקות.",
                primary_domain="diet",
            )
        )
        session.add(
            ContentRecord(
                id="rec_2",
                owner_id="owner_1",
                title="מרק ירקות חורפי",
                summary="מרק חם עם עשבי תיבול.",
                primary_domain="culinary",
            )
        )
        session.add(
            ContentRecord(
                id="rec_other",
                owner_id="owner_2",
                title="פריט פרטי של משתמש אחר",
                summary="תוכן חסוי.",
                primary_domain="health",
            )
        )
        session.commit()

    monkeypatch.delenv("DCM_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("DCM_AUTH_TOKENS", raising=False)
    monkeypatch.delenv("DCM_AUTH_REQUIRED", raising=False)
    monkeypatch.setenv("DCM_AUTH_DISABLED", "false")
    monkeypatch.delenv("DCM_IR_URL", raising=False)
    monkeypatch.delenv("DCM_IR_TOKEN", raising=False)
    monkeypatch.delenv("DCM_IR_ALLOW_ANSWER", raising=False)

    # Reset bridge in-memory state cleanly for each test
    dcm_ir_bridge.close()
    dcm_ir_bridge._states.clear()
    dcm_ir_bridge._sequences.clear()
    dcm_ir_bridge._proposals.clear()
    monkeypatch.setattr(dcm_ir_bridge, "_client_factory", None)
    monkeypatch.setattr(dcm_ir_bridge, "_engine_getter", lambda: mem_engine)

    yield mem_engine

    dcm_ir_bridge.close()
    dcm_ir_bridge._states.clear()
    dcm_ir_bridge._sequences.clear()
    dcm_ir_bridge._proposals.clear()


def _attach_in_process_ir(monkeypatch):
    class Transcriber:
        def transcribe(self, audio, *, language):
            assert audio == b"fake-wav-audio" and language == "he"
            return "הפריט הבא"

    class Speaker:
        def synthesize(self, text, *, language):
            assert language == "he"
            return b"RIFFfakewave"

    class Answerer:
        def answer(self, *, question, context, source_ids):
            return {"text": f"תשובה מתוך {source_ids[0]}", "source_ids": [source_ids[0]]}

    ir_api = create_ir_app(
        app_tokens={"domain_content_manager": IR_TOKEN},
        matchers={"domain_content_manager": dcm_match},
        transcriber=Transcriber(),
        speaker=Speaker(),
        answerer=Answerer(),
    )
    server = TestClient(ir_api)
    server.__enter__()

    def forward(request):
        resp = server.request(
            request.method,
            request.url.path,
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(resp.status_code, content=resp.content, headers=dict(resp.headers))

    client = DCMRouterClient(
        "http://127.0.0.1:8770",
        IR_TOKEN,
        transport=httpx.MockTransport(forward),
    )
    monkeypatch.setattr(dcm_ir_bridge, "_client_factory", lambda: client)
    return server, client


def test_fail_closed_auth_and_cookie_session_lifecycle(isolated_env, monkeypatch):
    with TestClient(app) as client:
        # Health is always public for Cloudflare gateway checks
        assert client.get("/api/health").status_code == 200
        # IR fails closed even when auth is not configured locally
        assert client.get("/api/v1/ir/status").status_code == 503
        # External forwarded request fails closed even when auth is not configured
        ext_res = client.get(
            "/api/v1/config/domains",
            headers={"x-forwarded-proto": "https", "host": "domain-content-manager.chef-mind.workers.dev"},
        )
        assert ext_res.status_code == 503

        # Configure strong owner tokens
        monkeypatch.setenv("DCM_AUTH_TOKENS", json.dumps({OWNER_TOKEN: "owner_1", OTHER_TOKEN: "owner_2"}))

        # Unauthenticated API & IR rejected with 401
        assert client.get("/api/v1/config/domains").status_code == 401
        assert client.get("/api/v1/ir/status").status_code == 401

        status = client.get("/api/v1/auth/status").json()
        assert status["auth_required"] is True and status["authenticated"] is False

        # Wrong access key rejected
        assert client.post("/api/v1/auth/login", json={"access_key": "wrong" * 10}).status_code == 401

        # Valid HTTPS-forwarded login issues HttpOnly + Secure cookie
        https_login = client.post(
            "/api/v1/auth/login",
            json={"access_key": OWNER_TOKEN},
            headers={"x-forwarded-proto": "https"},
        )
        assert https_login.status_code == 200
        https_cookie = https_login.headers.get("set-cookie", "").lower()
        assert "dcm_session=" in https_cookie and "httponly" in https_cookie and "secure" in https_cookie

        # Valid loopback HTTP login issues HttpOnly cookie usable on HTTP loopback
        login = client.post(
            "/api/v1/auth/login",
            json={"access_key": OWNER_TOKEN},
        )
        assert login.status_code == 200
        set_cookie = login.headers.get("set-cookie", "").lower()
        assert "dcm_session=" in set_cookie and "httponly" in set_cookie and "samesite=lax" in set_cookie

        # Authenticated GET succeeds
        assert client.get("/api/v1/config/domains").status_code == 200
        me = client.get("/api/v1/auth/status").json()
        assert me["authenticated"] is True and me["user_id"] == "owner_1"

        # Cross-site POST with cookie rejected (CSRF protection)
        csrf = client.post(
            "/api/v1/ir/state",
            json={"domain": "all"},
            headers={"origin": "https://evil.example"},
        )
        assert csrf.status_code == 403

        # Save cookie before logout to verify server-side revocation
        old_cookie = client.cookies.get("dcm_session")
        assert old_cookie
        assert client.post("/api/v1/auth/logout").status_code == 200
        assert client.get("/api/v1/config/domains").status_code == 401

        # Replaying revoked cookie fails
        client.cookies.set("dcm_session", old_cookie)
        assert client.get("/api/v1/config/domains").status_code == 401


def test_protected_ir_flow_validation_approval_and_isolation(isolated_env, monkeypatch):
    monkeypatch.setenv("DCM_AUTH_TOKENS", json.dumps({OWNER_TOKEN: "owner_1", OTHER_TOKEN: "owner_2"}))
    ir_server, _ = _attach_in_process_ir(monkeypatch)
    try:
        with TestClient(app) as client:
            assert client.post("/api/v1/auth/login", json={"access_key": OWNER_TOKEN}).status_code == 200

            # Sync real UI state (rec_other belongs to owner_2 and must be filtered out!)
            state_res = client.post(
                "/api/v1/ir/state",
                json={
                    "domain": "all",
                    "sub_topic": "all",
                    "record_ids": ["rec_1", "rec_2", "rec_other"],
                    "focused_index": 0,
                    "stage_open": False,
                },
            )
            assert state_res.status_code == 200
            state_data = state_res.json()
            state_v1 = state_data["state_version"]
            assert "item.next" in state_data["allowed_actions"]
            assert "topic.open" in state_data["allowed_actions"]
            assert "subtopic.open" not in state_data["allowed_actions"]

            # 1) Valid Hebrew topic alias ('תזונה' -> 'diet') creates proposal requiring approval
            prop_res = client.post(
                "/api/v1/ir/intent",
                json={"state_version": state_v1, "text": "עבור לנושא תזונה"},
            )
            assert prop_res.status_code == 200
            prop = prop_res.json()
            assert prop["status"] == "confirmation_required"
            assert prop["proposal_id"]
            assert prop["action"] == {"id": "topic.open", "parameters": {"query": "תזונה"}}
            assert prop["resolved_target"] == {"kind": "domain", "key": "diet", "label": "דיאטה"}

            # 2) Unknown topic is rejected safely (no executable proposal_id)
            bad_topic = client.post(
                "/api/v1/ir/intent",
                json={"state_version": state_v1, "text": "עבור לנושא אסטרולוגיה"},
            )
            assert bad_topic.status_code == 200
            bad_data = bad_topic.json()
            assert bad_data["status"] == "clarification"
            assert bad_data["reason"] == "unknown_or_ambiguous_topic"
            assert bad_data["proposal_id"] is None
            assert len(bad_data["available_targets"]) > 0

            # 3) Audio intent requires explicit confirmation; unconfirmed rejected, confirmed approved once
            audio_b64 = base64.b64encode(b"fake-wav-audio").decode("ascii")
            voice_res = client.post(
                "/api/v1/ir/intent",
                json={"state_version": state_v1, "audio_base64": audio_b64},
            )
            assert voice_res.status_code == 200
            voice_prop = voice_res.json()
            assert voice_prop["status"] == "confirmation_required"
            assert voice_prop["requires_confirmation"] is True
            assert voice_prop["action"]["id"] == "item.next"
            assert voice_prop["resolved_target"]["record_id"] == "rec_2"

            # Reject if confirmed=False
            assert client.post(
                "/api/v1/ir/approve",
                json={"proposal_id": voice_prop["proposal_id"], "state_version": state_v1, "confirmed": False},
            ).status_code == 400

            # Another authenticated user cannot approve owner_1's proposal (403)
            other_approve = client.post(
                "/api/v1/ir/approve",
                json={"proposal_id": voice_prop["proposal_id"], "state_version": state_v1, "confirmed": True},
                headers={"Authorization": f"Bearer {OTHER_TOKEN}"},
            )
            assert other_approve.status_code == 403

            # Owner approves successfully, then replay is rejected (404)
            ok_approve = client.post(
                "/api/v1/ir/approve",
                json={"proposal_id": voice_prop["proposal_id"], "state_version": state_v1, "confirmed": True},
            )
            assert ok_approve.status_code == 200
            assert ok_approve.json()["approved"] is True
            assert ok_approve.json()["resolved_target"]["record_id"] == "rec_2"

            replay = client.post(
                "/api/v1/ir/approve",
                json={"proposal_id": voice_prop["proposal_id"], "state_version": state_v1, "confirmed": True},
            )
            assert replay.status_code == 404

            # 4) State change invalidates earlier pending topic proposal (409)
            state_v2 = client.post(
                "/api/v1/ir/state",
                json={"domain": "diet", "sub_topic": "all", "record_ids": ["rec_1"], "focused_index": 0},
            ).json()["state_version"]
            assert state_v2 != state_v1
            stale = client.post(
                "/api/v1/ir/approve",
                json={"proposal_id": prop["proposal_id"], "state_version": state_v1, "confirmed": True},
            )
            assert stale.status_code == 409

            # 5) Speech prepare & synthesize work when authenticated
            prep = client.post("/api/v1/ir/speech/prepare", json={"text": "שלום"})
            assert prep.status_code == 200 and prep.json()["original"] == "שלום"
            synth = client.post("/api/v1/ir/speech/synthesize", json={"text": "שלום"})
            assert synth.status_code == 200 and synth.headers["content-type"].startswith("audio/wav")
            assert synth.content == b"RIFFfakewave"

            # 6) Answer is disabled by default (503) and enforces ownership & provenance when opted in
            ans_disabled = client.post(
                "/api/v1/ir/answer",
                json={"question": "מה יש ברשומה?", "record_ids": ["rec_1"], "state_version": state_v2},
            )
            assert ans_disabled.status_code == 503

            monkeypatch.setenv("DCM_IR_ALLOW_ANSWER", "true")
            # Cannot query another user's record
            ans_other = client.post(
                "/api/v1/ir/answer",
                json={"question": "מה יש?", "record_ids": ["rec_other"], "state_version": state_v2},
            )
            assert ans_other.status_code == 404

            ans_ok = client.post(
                "/api/v1/ir/answer",
                json={"question": "מה יש ברשומה?", "record_ids": ["rec_1"], "state_version": state_v2},
            )
            assert ans_ok.status_code == 200
            ans_body = ans_ok.json()
            assert ans_body["sources"] == ["rec_1"]
            assert ans_body["state_version"] == state_v2
            assert ans_body["source_ids_validated"] is True
            assert "does not prove factual accuracy" in ans_body["accuracy_disclaimer"]

            # 7) Short natural Hebrew commands "הבא" / "הקודם" adapt to gallery vs open multi-file stage
            gal_state = client.post(
                "/api/v1/ir/state",
                json={"domain": "all", "sub_topic": "all", "record_ids": ["rec_1", "rec_2"], "focused_index": 0, "stage_open": False},
            ).json()["state_version"]
            short_next = client.post("/api/v1/ir/intent", json={"state_version": gal_state, "text": "הבא"}).json()
            assert short_next["action"] == {"id": "item.next", "parameters": {}}
            assert short_next["resolved_target"]["record_id"] == "rec_2"

            # On item 0, "הקודם" is safely unsupported (cannot go before index 0)
            short_prev_blocked = client.post("/api/v1/ir/intent", json={"state_version": gal_state, "text": "הקודם"}).json()
            assert short_prev_blocked["status"] == "unsupported"

            # Negation is rejected
            neg_next = client.post("/api/v1/ir/intent", json={"state_version": gal_state, "text": "אל תעבור להבא"}).json()
            assert neg_next["status"] == "unsupported"

            # Inside multi-file media stage (media_index=1 of 3), "הבא" / "הקודם" target file.next / file.prev
            stage_state = client.post(
                "/api/v1/ir/state",
                json={
                    "domain": "all",
                    "sub_topic": "all",
                    "record_ids": ["rec_1", "rec_2"],
                    "focused_index": 1,
                    "stage_open": True,
                    "media_index": 1,
                    "media_count": 3,
                    "fullscreen": False,
                },
            ).json()["state_version"]
            stage_next = client.post("/api/v1/ir/intent", json={"state_version": stage_state, "text": "הבא"}).json()
            assert stage_next["action"] == {"id": "file.next", "parameters": {}}
            assert stage_next["resolved_target"] == {"kind": "media", "media_index": 2}
            stage_prev = client.post("/api/v1/ir/intent", json={"state_version": stage_state, "text": "הקודם"}).json()
            assert stage_prev["action"] == {"id": "file.prev", "parameters": {}}
            assert stage_prev["resolved_target"] == {"kind": "media", "media_index": 0}
    finally:
        ir_server.__exit__(None, None, None)
