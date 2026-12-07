"""
scripts/whatsapp_coexistence_sync.py — Request contacts + history sync after coexistence onboarding.

Usage (run on the server, where the WHATSAPP_* env vars are set):
    python scripts/whatsapp_coexistence_sync.py                  # contacts, then history
    python scripts/whatsapp_coexistence_sync.py --type contacts
    python scripts/whatsapp_coexistence_sync.py --type history

Meta's limits:
  - Must run within 24 hours of onboarding the Business app number.
  - Each sync type can be requested only ONCE per onboarding.

Before running, deploy this backend and subscribe the webhook fields
smb_app_state_sync and history, otherwise the synced data is lost.

Reads WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_ACCESS_TOKEN and WHATSAPP_API_VERSION
from the environment / .env. Tokens are never printed.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# Add backend directory to path
BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.services.whatsapp.client import WhatsAppClient  # noqa: E402
from app.services.whatsapp.exceptions import WhatsAppError  # noqa: E402

SYNC_TYPES = {"contacts": "smb_app_state_sync", "history": "history"}


async def run(selected: str) -> int:
    names = list(SYNC_TYPES) if selected == "all" else [selected]
    # No automatic retries: the request is one-time only
    async with WhatsAppClient(max_retries=0) as client:
        for name in names:
            try:
                request_id = await client.request_smb_sync(SYNC_TYPES[name])
            except WhatsAppError as exc:
                print(f"{name} sync FAILED: {exc}", file=sys.stderr)
                return 1
            print(f"{name} sync requested, request_id={request_id}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Request WhatsApp coexistence data sync")
    parser.add_argument("--type", choices=["all", *SYNC_TYPES], default="all")
    sys.exit(asyncio.run(run(parser.parse_args().type)))
