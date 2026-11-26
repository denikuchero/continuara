#!/usr/bin/env bash
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$project_dir"

if [[ -e .env ]]; then
  echo "Existing .env preserved."
  exit 0
fi

docker run --rm \
  --mount "type=bind,src=$project_dir,dst=/work" \
  --workdir /work \
  -e "CONTINUARA_LOCAL_UID=$(id -u)" \
  -e "CONTINUARA_LOCAL_GID=$(id -g)" \
  python:3.12-slim python -c '
import os
import secrets
from pathlib import Path

source = Path(".env.example").read_text(encoding="utf-8")
local_uid = os.environ["CONTINUARA_LOCAL_UID"]
local_gid = os.environ["CONTINUARA_LOCAL_GID"]
replacements = {
    "CMH_POSTGRES_PASSWORD=replace-with-a-random-password": f"CMH_POSTGRES_PASSWORD={secrets.token_urlsafe(32)}",
    "CMH_POSTGRES_APP_PASSWORD=replace-with-a-different-random-password": f"CMH_POSTGRES_APP_PASSWORD={secrets.token_urlsafe(32)}",
    "CMH_BOOTSTRAP_SECRET=replace-with-a-long-random-value": f"CMH_BOOTSTRAP_SECRET={secrets.token_urlsafe(32)}",
    "CMH_TOKEN_PEPPER=": f"CMH_TOKEN_PEPPER={secrets.token_urlsafe(32)}",
    "CMH_PUBLIC_URL=https://continuara.example": "CMH_PUBLIC_URL=http://127.0.0.1:8765",
    "CMH_ALLOW_REGISTRATION=false": "CMH_ALLOW_REGISTRATION=true",
    "CMH_SECURE_COOKIES=true": "CMH_SECURE_COOKIES=false",
    "CMH_UID=1000": f"CMH_UID={local_uid}",
    "CMH_GID=1000": f"CMH_GID={local_gid}",
}
for old, new in replacements.items():
    source = source.replace(old, new, 1)
target = Path(".env")
target.write_text(source, encoding="utf-8")
target.chmod(0o600)
'

echo "Created local .env with generated credentials (mode 0600)."
