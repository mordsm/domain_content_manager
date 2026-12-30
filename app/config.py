import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
env_path = BASE_DIR / ".env"
if env_path.exists():
    with open(env_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip("'").strip('"'))

class Settings:
    PROJECT_NAME: str = "Domain Content Manager"
    BASE_DIR: Path = BASE_DIR
    DATA_DIR: Path = BASE_DIR / "data"
    VAULT_DIR: Path = BASE_DIR / "vault"
    DATABASE_URL: str = os.getenv("DATABASE_URL", f"sqlite:///{BASE_DIR / 'data' / 'domain_content.db'}")
    DEFAULT_WORKSPACE: str = os.getenv("DEFAULT_WORKSPACE", "default_ws")
    DEFAULT_OWNER: str = os.getenv("DEFAULT_OWNER", "default_owner")
    HOST: str = os.getenv("HOST", "0.0.0.0")
    PORT: int = int(os.getenv("PORT", "8070"))
    LOGIN_DAYS: int = int(os.getenv("DCM_LOGIN_DAYS", "60"))
    PUBLIC_ORIGIN: str = os.getenv("DCM_PUBLIC_ORIGIN", "https://domain-content-manager.chef-mind.workers.dev").rstrip("/")

    @property
    def ALLOWED_ORIGINS(self) -> list[str]:
        origins = [
            f"http://127.0.0.1:{self.PORT}",
            f"http://localhost:{self.PORT}",
        ]
        if self.PUBLIC_ORIGIN:
            origins.append(self.PUBLIC_ORIGIN)
        extra = os.getenv("DCM_ALLOWED_ORIGINS", "")
        for raw in extra.split(","):
            cleaned = raw.strip().rstrip("/")
            if cleaned and cleaned not in origins:
                origins.append(cleaned)
        return origins

    def __init__(self):
        self.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.VAULT_DIR.mkdir(parents=True, exist_ok=True)

settings = Settings()
