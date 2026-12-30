"""Read the latest local swipe. The browser never sees the vision token."""
import json
import os
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

TOKEN_FILE = Path(r"C:\workspace\vision_engine\.runtime\agent-token")


def vision_endpoint():
    url = os.environ.get("VISION_ENGINE_URL", "http://127.0.0.1:8780").rstrip("/")
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.username or parsed.password:
        return None, None
    token = os.environ.get("VISION_ENGINE_TOKEN", "").strip()
    if len(token) < 32 and TOKEN_FILE.is_file():
        token = TOKEN_FILE.read_text(encoding="utf-8").strip()
    if len(token) < 32:
        return None, None
    return url, token


def _call(method, path, body=None):
    url, token = vision_endpoint()
    if not url:
        return None
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": "Bearer " + token}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=1.5) as response:
            if response.status != 200:
                return None
            payload = json.loads(response.read(16384).decode())
    except (URLError, TimeoutError, json.JSONDecodeError, OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def latest_swipe():
    payload = _call("GET", "/v1/receipts/latest")
    receipt = payload.get("receipt") if isinstance(payload, dict) else None
    if not isinstance(receipt, dict) or receipt.get("executed") is not False:
        return None
    return {"id": receipt.get("id"), "action": receipt.get("action"), "executed": False}


def page_state():
    payload = _call("GET", "/v1/page")
    if not payload or payload.get("stores_video") is not False:
        return None
    return payload


def set_armed(armed):
    if not isinstance(armed, bool):
        return None
    payload = _call("POST", "/v1/control", {"armed": armed})
    if not payload or payload.get("executes") is not False or payload.get("stores_video") is not False:
        return None
    return {"armed": payload.get("armed") is True, "profile": payload.get("profile"), "executes": False}
