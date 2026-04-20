"""One-shot farewell broadcast to all Daily Brief users. Run once then delete."""
import os
import time
import requests
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TOKEN:
    raise EnvironmentError("TELEGRAM_BOT_TOKEN not set.")

MESSAGE = """Hey — a quick note from Rihards.

The Daily Brief is taking a pause. After running for a few weeks and delivering your personalised news every morning, I'm stepping back to figure out where to take it next.

Your briefs will stop arriving as of today. Nothing is deleted — if we bring it back, your settings will still be here.

Thanks for being an early user. It means a lot that you tried it.

— RP"""

def send_message(user_id: int, text: str) -> bool:
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    resp = requests.post(url, json={"chat_id": user_id, "text": text}, timeout=10)
    return resp.ok

# User IDs scrubbed before publishing. Populate from a local database export
# before running — each tuple is (chat_id, username_or_None).
USERS: list[tuple[str, str | None]] = []

print(f"Sending to {len(USERS)} users...")

sent, failed = 0, 0
for uid, username in USERS:
    label = f"@{username}" if username else uid
    ok = send_message(uid, MESSAGE)
    if ok:
        print(f"  ✓ {label}")
        sent += 1
    else:
        print(f"  ✗ {label} (failed)")
        failed += 1
    time.sleep(0.3)

print(f"\nDone. Sent: {sent}, Failed: {failed}")
