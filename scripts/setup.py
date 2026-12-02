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
    keys = [s.split("=")[0] for s in (root / ".env.example").read_text(encoding="utf-8").splitlines()
            if s and not s.startswith("#")]
    with os.fdopen(fd, "w") as output:
        for key in keys:
            print(f"{key}={secrets.token_hex(24)}", file=output)
    print("Created .env")
