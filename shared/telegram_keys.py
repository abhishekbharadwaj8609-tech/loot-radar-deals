"""Telegram settings for instamart.py on GitHub Actions.

instamart.py calls telegram_target / env_file to find the bot. They read environment variables
set from the repo's encrypted Actions secrets, so no token is ever stored in the repo.
"""
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path | None = None) -> None:
    """Populate os.environ from repo .env without overriding already-set variables (CI secrets always win)."""
    p = path or (BASE / ".env")
    if not p.is_file():
        return
    try:
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k:
                os.environ.setdefault(k, v)
    except OSError:
        pass


def env_file(path=None) -> dict:
    load_dotenv(Path(path) if path else None)
    return {k: os.environ[k] for k in ("IN_TELEGRAM_BOT_TOKEN", "IN_TELEGRAM_CHAT_ID") if os.environ.get(k)}


def telegram_target(cfg: dict) -> tuple[str | None, str | None, str]:
    if cfg.get("IN_TELEGRAM_BOT_TOKEN") and cfg.get("IN_TELEGRAM_CHAT_ID"):
        return cfg["IN_TELEGRAM_BOT_TOKEN"], cfg["IN_TELEGRAM_CHAT_ID"], "in bot"
    return None, None, "none"

def city_label(text: str) -> str:
    city = os.getenv("DEAL_CITY", "").strip()
    if not city or text.startswith("Zepto login expired:"):
        return text
    return f"📍 {city}  ·  #{city.replace(' ', '')}Deals\n\n{text}"


def mirror_deal(token: str, primary: str, text: str, log) -> None:
    """A secondary delivery failure must not cause another post to the primary."""
    import httpx
    import time

    target = os.getenv("DEALS_SECOND_CHAT_ID", "").strip()
    if not target or target == str(primary) or text.startswith("Zepto login expired:"):
        return
    for attempt in range(2):
        try:
            response = httpx.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": target, "text": text, "disable_web_page_preview": False},
                timeout=15,
            )
            if response.status_code == 200:
                log.info("secondary_deal_sent")
                return
            log.warn("secondary_deal_error", status=response.status_code)
            if attempt or (response.status_code != 429 and response.status_code < 500):
                return
            delay = 5
            if response.status_code == 429:
                delay = int(response.json().get("parameters", {}).get("retry_after", delay))
                if not 0 < delay <= 30:
                    return
            time.sleep(delay)
        except Exception as exc:
            log.warn("secondary_deal_error", error=type(exc).__name__)
            return
