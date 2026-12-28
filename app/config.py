from pathlib import Path
import os
from dotenv import dotenv_values, load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

def load_registration_env() -> None:
    reference = ROOT.parent / "artingai2api" / ".env"
    if reference.exists():
        values=dotenv_values(reference)
        for name in ("WORKER_DOMAIN","EMAIL_DOMAIN","EMAIL_DOMAINS","ADMIN_PASSWORD","POLL_TIMEOUT","POLL_INTERVAL"):
            if values.get(name): os.environ.setdefault(name,str(values[name]))

def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}
