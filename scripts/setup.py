"""Create project-local settings on first use, without printing their values."""
import os
from pathlib import Path
import secrets

root = Path(__file__).resolve().parents[1]
try:
    fd = os.open(root / ".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    print("Using existing .env")
else:
    settings = [s.split("=", 1) for s in (root / ".env.example").read_text(encoding="utf-8").splitlines()
            if s and not s.startswith("#")]
    with os.fdopen(fd, "w") as output:
        for key, default in settings:
            value = secrets.token_hex(24) if key in {"POSTGRES_PASSWORD", "WORKFLOW_DB_PASSWORD", "GRAFANA_DB_PASSWORD", "GRAFANA_ADMIN_PASSWORD", "N8N_ENCRYPTION_KEY"} else default
            print(f"{key}={value}", file=output)
    print("Created .env")
