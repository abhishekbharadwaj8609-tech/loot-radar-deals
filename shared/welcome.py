"""Reply only to recent private commands. No chat IDs or bot credentials in logs."""
import json
import os
import time
import urllib.error
import urllib.request

CHANNEL = "https://t.me/LootRadar_IN_bot"
MENU = {
    "inline_keyboard": [
        [{"text": "🛍  Open Loot Radar", "url": CHANNEL}],
        [{"text": "📢  Channel info", "url": CHANNEL + "?profile"}],
    ]
}
WELCOME = (
    "📡  <b>Welcome to Loot Radar</b>\n\n"
    "Amazon Now, Flipkart Minutes, Instamart aur Zepto ki deals ek jagah.\n\n"
    "📲 <b>Deal alerts kaise milein?</b>\n"
    "Channel open karein, Join dabayein aur notifications ON rakhein.\n\n"
    "<i>Price aur stock aapke PIN code ke hisaab se badal sakte hain.</i>"
)


def telegram(method, **payload):
    token = os.environ["IN_TELEGRAM_BOT_TOKEN"]
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        if method == "sendMessage" and exc.code == 403:
            return None
        raise RuntimeError(f"{method} returned HTTP {exc.code}") from None
    except Exception:
        raise RuntimeError(f"{method} request failed") from None
    if not data.get("ok"):
        raise RuntimeError(f"{method} not accepted")
    return data["result"]


def run(api=telegram):
    if api("getWebhookInfo").get("url"):
        raise RuntimeError("Webhook active; polling skipped")
    offset = 0
    replied = set()
    cutoff = time.time() - 1800
    for _ in range(5):
        updates = api("getUpdates", offset=offset, timeout=0, limit=100,
                      allowed_updates=["message"])
        if not updates:
            break
        for update in updates:
            msg = update.get("message", {})
            chat = msg.get("chat", {})
            cmd = msg.get("text", "").partition(" ")[0].lower()
            if (chat.get("type") == "private" and msg.get("date", 0) >= cutoff
                    and cmd in ("/start", "/help", "/start@sastaalertin_bot")
                    and not msg.get("forward_origin") and chat["id"] not in replied):
                if api("sendMessage", chat_id=chat["id"], text=WELCOME,
                       parse_mode="HTML", reply_markup=MENU):
                    replied.add(chat["id"])
            offset = update["update_id"] + 1
    else:
        api("getUpdates", offset=offset, limit=1, timeout=0)
    print(f"Welcome replies delivered: {len(replied)}")


if __name__ == "__main__":
    run()
