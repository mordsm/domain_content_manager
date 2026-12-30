"""Logged-in browser reads the swipe and the page effect. The vision token stays on this server."""
from pathlib import Path

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import FileResponse

from app.services.auth import Principal, require_authenticated_user
from app.services.vision_client import latest_swipe, page_state, set_armed

EMBED_JS = Path(r"C:\workspace\vision_engine\embed\vision-page.js")
vision_router = APIRouter(prefix="/api/v1/vision", tags=["vision"])


def _quiet_page():
    return {
        "available": False, "hand": False, "pinch": False, "landmarks": [],
        "displacement": 0.0, "distance": 0.0, "hold": "WAIT", "armed": False,
        "profile": None, "flash_id": None, "stores_video": False,
    }


@vision_router.get("/embed.js")
def embed_js():
    if not EMBED_JS.is_file():
        raise HTTPException(status_code=404, detail="vision page script is missing")
    return FileResponse(EMBED_JS, media_type="application/javascript")


@vision_router.get("/latest")
def latest(principal: Principal = Depends(require_authenticated_user)):
    return {"receipt": latest_swipe(), "user_id": principal.user_id}


@vision_router.get("/page")
def page(principal: Principal = Depends(require_authenticated_user)):
    state = page_state()
    if state is None:
        return _quiet_page()
    state = dict(state)
    state["available"] = True
    state["stores_video"] = False
    return state


@vision_router.post("/control")
def control(body: dict = Body(...), principal: Principal = Depends(require_authenticated_user)):
    if not isinstance(body, dict) or set(body) != {"armed"} or not isinstance(body.get("armed"), bool):
        raise HTTPException(status_code=400, detail="armed is the only field")
    result = set_armed(body["armed"])
    if result is None:
        raise HTTPException(status_code=503, detail="vision engine is not running")
    return result
