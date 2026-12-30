import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from app.db.database import init_db
from app.api.routes import router
from app.api.ir_routes import ir_router
from app.api.vision_routes import vision_router
from app.config import settings
from app.services.auth import (
    PUBLIC_EXACT_PATHS,
    auth_router,
    authenticate_request,
    default_local_principal,
    is_auth_configured,
    is_auth_disabled,
    is_auth_enforced_for_request,
)
from app.services.ir_service import dcm_ir_bridge
from app.services.ir_supervisor import LocalDCMRouterSupervisor

class _QuietVisionPoll(logging.Filter):
    """The gesture overlay polls several times a second. Those lines are not events."""

    _paths = ("/api/v1/vision/page", "/api/v1/vision/latest")

    def filter(self, record):
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            if args[2].split("?", 1)[0] in self._paths:
                return False
        return True


def _quiet_vision_access_log():
    logger = logging.getLogger("uvicorn.access")
    if any(isinstance(item, _QuietVisionPoll) for item in logger.filters):
        return
    logger.addFilter(_QuietVisionPoll())


app = FastAPI(title="Domain Content Manager API", version="0.1.0")
ir_supervisor = LocalDCMRouterSupervisor(
    on_ready=dcm_ir_bridge.configure_runtime_client,
    on_down=dcm_ir_bridge.clear_runtime_client,
)


@app.middleware("http")
async def auth_boundary_middleware(request: Request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or path in PUBLIC_EXACT_PATHS:
        return await call_next(request)

    if is_auth_disabled():
        request.state.principal = default_local_principal()
        return await call_next(request)

    must_auth = path.startswith("/api/v1/ir/") or path == "/api/v1/ir" or is_auth_enforced_for_request(request)
    if must_auth:
        if not is_auth_configured():
            return JSONResponse(
                {"detail": "DCM authentication boundary is not configured on the server"},
                status_code=503,
            )
        try:
            principal = authenticate_request(request)
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        if principal is None:
            return JSONResponse({"detail": "Authentication required"}, status_code=401)
        request.state.principal = principal

    return await call_next(request)


# Restrict CORS to explicit trusted origins when credentials are enabled
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup():
    _quiet_vision_access_log()
    init_db()
    ir_supervisor.start_background()


@app.on_event("shutdown")
def on_shutdown():
    ir_supervisor.stop()
    dcm_ir_bridge.close()


# Mount vault and data directories to serve any file path over HTTP
if settings.VAULT_DIR.exists():
    app.mount("/vault", StaticFiles(directory=str(settings.VAULT_DIR)), name="vault")

if settings.DATA_DIR.exists():
    app.mount("/data", StaticFiles(directory=str(settings.DATA_DIR)), name="data")

app.include_router(auth_router)
app.include_router(ir_router)
app.include_router(vision_router)
app.include_router(router)

ICONS_DIR = Path(__file__).resolve().parent.parent / "static" / "icons"


def _serve_icon(filename: str, media_type: str):
    icon_path = ICONS_DIR / filename
    if not icon_path.is_file():
        raise HTTPException(status_code=404, detail="Icon not found")
    return FileResponse(
        icon_path,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/health", include_in_schema=False)
def get_health():
    return {"status": "ok"}


@app.get("/ready", include_in_schema=False)
def get_ready():
    return {"ready": True}


@app.get("/favicon.ico")
def get_favicon():
    return _serve_icon("favicon.ico", "image/x-icon")


@app.get("/icon-192.png")
def get_icon_192():
    return _serve_icon("icon-192.png", "image/png")


@app.get("/icon-512.png")
def get_icon_512():
    return _serve_icon("icon-512.png", "image/png")


@app.get("/icon-maskable-512.png")
def get_icon_maskable_512():
    return _serve_icon("icon-maskable-512.png", "image/png")


@app.get("/apple-touch-icon.png")
def get_apple_touch_icon():
    return _serve_icon("apple-touch-icon.png", "image/png")


@app.get("/manifest.json")
def get_manifest():
    return {
        "name": "Domain Content Manager",
        "short_name": "DCM",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#041836",
        "theme_color": "#041836",
        "icons": [
            {
                "src": "/icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any"
            },
            {
                "src": "/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any"
            },
            {
                "src": "/icon-maskable-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable"
            }
        ],
        "share_target": {
            "action": "/",
            "method": "GET",
            "params": {
                "title": "title",
                "text": "text",
                "url": "url"
            }
        }
    }

@app.get("/api/health")
def health():
    return {"service": "domain-content-manager"}

@app.get("/", response_class=HTMLResponse)
def root():
    template_path = Path(__file__).parent.parent / "templates" / "index.html"
    if template_path.exists():
        return HTMLResponse(content=template_path.read_text(encoding="utf-8"))
    return HTMLResponse(content="<h1>Domain Content Manager API</h1>")

@app.get("/cook-pilot", response_class=HTMLResponse)
def cook_pilot_app():
    template_path = Path(__file__).parent.parent / "templates" / "cook_pilot.html"
    if template_path.exists():
        return HTMLResponse(content=template_path.read_text(encoding="utf-8"))
    return HTMLResponse(content="<h1>Cook Pilot</h1>")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.api.main:app",
        host=settings.HOST,
        port=settings.PORT,
        reload=True,
    )
