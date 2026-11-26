import os
import requests
from fastapi import FastAPI
from pydantic import BaseModel
from supabase import create_client
from dotenv import load_dotenv
from datetime import datetime
import re
from bs4 import BeautifulSoup

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
SITE_URL = os.getenv("SITE_URL", "https://tamdan.online")

if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
    raise ValueError("Missing SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY in environment.")

supabase = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
TELEGRAM_API_URL = f"https://api.telegram.org/bot{BOT_TOKEN}"

# ---------- FastAPI ----------
app = FastAPI()


class MessageRequest(BaseModel):
    phone_number: str
    message: str


def convert_html_to_telegram(html: str) -> str:
    """
    Converts general HTML to Telegram-compatible HTML tags:
    Supported by Telegram: <b>, <i>, <u>, <s>, <a>, <code>, <pre>, <blockquote>
    """
    if not html:
        return ""

    soup = BeautifulSoup(html, "html.parser")

    # Remove unsupported metadata and media tags entirely
    for tag in soup(["img", "style", "script", "head", "meta", "iframe", "svg"]):
        tag.decompose()

    # Convert headings to bold with clean spacing
    for h in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        text = h.get_text(strip=True)
        if text:
            h.replace_with(f"<b>{text}</b>\n\n")
        else:
            h.decompose()

    # Convert list items to bullet points
    for li in soup.find_all("li"):
        text = li.get_text(strip=True)
        if text:
            li.replace_with(f"• {text}\n")
        else:
            li.decompose()

    # Convert links to standard Telegram <a href="...">text</a> format
    for a in soup.find_all("a", href=True):
        text = a.get_text(strip=True)
        href = a["href"].strip()
        if text and href:
            a.replace_with(f'<a href="{href}">{text}</a>')
        elif text:
            a.replace_with(text)
        else:
            a.decompose()

    # Convert paragraphs and breaks
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for p in soup.find_all("p"):
        text = p.get_text()
        p.replace_with(f"{text}\n\n")
    for div in soup.find_all("div"):
        text = div.get_text()
        div.replace_with(f"{text}\n")

    # Stringify preserving valid tags
    result = str(soup)

    # Strip any tags NOT supported by Telegram
    allowed_pattern = r'<(?!/?(?:b|strong|i|em|u|ins|s|strike|del|a|code|pre|blockquote)(?: [^>]*)?>)[^>]+>'
    cleaned = re.sub(allowed_pattern, '', result)

    # Clean up excessive newlines
    cleaned = re.sub(r'\n{3,}', '\n\n', cleaned).strip()
    return cleaned


MAX_LENGTH = 4096


def split_into_chunks(text: str, max_len: int = MAX_LENGTH) -> list:
    """Splits message into Telegram-safe chunks at newline or word boundaries."""
    chunks = []
    while len(text) > max_len:
        split_pos = text.rfind("\n", 0, max_len)
        if split_pos == -1 or split_pos < max_len // 2:
            split_pos = text.rfind(" ", 0, max_len)
        if split_pos == -1:
            split_pos = max_len
        chunks.append(text[:split_pos].strip())
        text = text[split_pos:].lstrip()
    if text:
        chunks.append(text.strip())
    return [c for c in chunks if c]


@app.post("/send-message")
def send_message(req: MessageRequest):
    try:
        user = (
            supabase.table("users")
            .select("chat_id")
            .eq("phone_number", req.phone_number)
            .maybe_single()
            .execute()
        )
    except Exception as e:
        print(f"Database error in send_message: {e}")
        return {"error": f"Database error: {str(e)}"}

    if not user or not user.data:
        return {"error": "Phone number not registered"}

    chat_id = user.data.get("chat_id")
    if not chat_id:
        return {"error": "User has not connected Telegram"}

    telegram_text = convert_html_to_telegram(req.message)
    chunks = split_into_chunks(telegram_text)

    for i, chunk in enumerate(chunks, start=1):
        # 1. Attempt sending with HTML parsing
        resp = requests.post(
            f"{TELEGRAM_API_URL}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": False,
            },
            timeout=15,
        )

        # 2. Fallback to plain text if HTML entity parsing fails in Telegram
        if resp.status_code != 200:
            print(f"HTML parse failed for chunk {i}: {resp.status_code} - {resp.text}. Retrying with plain text fallback...")
            plain_chunk = re.sub(r'<[^>]+>', '', chunk)
            fallback_resp = requests.post(
                f"{TELEGRAM_API_URL}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": plain_chunk,
                    "disable_web_page_preview": False,
                },
                timeout=15,
            )
            if fallback_resp.status_code != 200:
                print("---- TELEGRAM ERROR ----")
                print("Status:", fallback_resp.status_code)
                print("Response:", fallback_resp.text)
                print("-----------------------")
                return {"error": "Telegram send failed", "chunk": i, "details": fallback_resp.text}

    return {"status": "sent", "chunks": len(chunks)}


# ---------- Telegram Webhook ----------
# Using synchronous def so FastAPI handles each webhook in its worker threadpool
@app.post("/webhook")
def telegram_webhook(update: dict):
    message = update.get("message") or update.get("edited_message")
    if not message:
        return {"status": "no message"}

    chat_id = message["chat"]["id"]
    raw_text = (message.get("text") or "").strip()
    cmd_lower = raw_text.lower()

    # -------- Handle /start --------
    if cmd_lower.startswith("/start"):
        parts = raw_text.split(" ", 1)

        if len(parts) == 2:
            token_or_phone = parts[1].strip()

            # Case A: Token-based linking (generated from website)
            if len(token_or_phone) == 64:
                try:
                    # Look up the token
                    token_result = (
                        supabase.table("telegram_tokens")
                        .select("*")
                        .eq("token", token_or_phone)
                        .maybe_single()
                        .execute()
                    )

                    if not token_result or not token_result.data:
                        requests.post(
                            f"{TELEGRAM_API_URL}/sendMessage",
                            json={
                                "chat_id": chat_id,
                                "text": (
                                    "❌ <b>Invalid Connection Link</b>\n\n"
                                    "This connection link was not found. Please click <b>Connect Telegram</b> on the website to generate a fresh link."
                                ),
                                "parse_mode": "HTML",
                            },
                            timeout=10,
                        )
                        return {"status": "invalid_token"}

                    token_data = token_result.data

                    # Check if already used
                    if token_data.get("used"):
                        requests.post(
                            f"{TELEGRAM_API_URL}/sendMessage",
                            json={
                                "chat_id": chat_id,
                                "text": (
                                    "⚠️ <b>Link Already Used</b>\n\n"
                                    "This connection link has already been used. Please click <b>Connect Telegram</b> on the website to generate a fresh link."
                                ),
                                "parse_mode": "HTML",
                            },
                            timeout=10,
                        )
                        return {"status": "token_already_used"}

                    # Check expiration
                    expires_at = datetime.fromisoformat(token_data["expires_at"].replace("Z", "+00:00"))
                    if datetime.now(expires_at.tzinfo) > expires_at:
                        requests.post(
                            f"{TELEGRAM_API_URL}/sendMessage",
                            json={
                                "chat_id": chat_id,
                                "text": (
                                    "⌛ <b>Link Expired</b>\n\n"
                                    "This connection link has expired (links are valid for 15 minutes). Please generate a fresh link from the website."
                                ),
                                "parse_mode": "HTML",
                            },
                            timeout=10,
                        )
                        return {"status": "token_expired"}

                    phone_number = token_data["phone_number"]

                    # Verify that this phone number exists in users table
                    target_user = (
                        supabase.table("users")
                        .select("id, phone_number, chat_id")
                        .eq("phone_number", phone_number)
                        .maybe_single()
                        .execute()
                    )

                    if not target_user or not target_user.data:
                        requests.post(
                            f"{TELEGRAM_API_URL}/sendMessage",
                            json={
                                "chat_id": chat_id,
                                "text": (
                                    f"❌ <b>Wrong Phone Number</b>\n\n"
                                    f"The phone number associated with this link (<b>{phone_number}</b>) is not registered in our database.\n\n"
                                    f"Please check your Profile at <a href=\"{SITE_URL}/profile\">{SITE_URL}/profile</a> to ensure your phone number is saved correctly."
                                ),
                                "parse_mode": "HTML",
                            },
                            timeout=10,
                        )
                        return {"status": "phone_not_found"}

                    # Check if this Telegram account is already linked to a DIFFERENT phone number
                    existing_user = (
                        supabase.table("users")
                        .select("id, phone_number, chat_id")
                        .eq("chat_id", str(chat_id))
                        .maybe_single()
                        .execute()
                    )

                    if existing_user and existing_user.data:
                        existing_phone = existing_user.data.get("phone_number")
                        if existing_phone and existing_phone != phone_number:
                            requests.post(
                                f"{TELEGRAM_API_URL}/sendMessage",
                                json={
                                    "chat_id": chat_id,
                                    "text": (
                                        f"❌ <b>Wrong Phone Number / Account Mismatch</b>\n\n"
                                        f"Your Telegram account is currently connected to <b>{existing_phone}</b>, but you are trying to link it to <b>{phone_number}</b>.\n\n"
                                        f"• If you want to connect to <b>{phone_number}</b>, send <code>/unlink</code> first to disconnect this Telegram account, then click the link again.\n"
                                        f"• Or make sure you are using the Telegram account registered with that phone number."
                                    ),
                                    "parse_mode": "HTML",
                                },
                                timeout=10,
                            )
                            return {"status": "phone_mismatch"}

                        if existing_phone and existing_phone == phone_number:
                            requests.post(
                                f"{TELEGRAM_API_URL}/sendMessage",
                                json={
                                    "chat_id": chat_id,
                                    "text": (
                                        f"✅ <b>Already Connected!</b>\n\n"
                                        f"Your Telegram account is already linked to <b>{phone_number}</b>.\n\n"
                                        f"Daily news will be sent to you at 7:00 AM every day based on your selected topics."
                                    ),
                                    "parse_mode": "HTML",
                                },
                                timeout=10,
                            )
                            return {"status": "already_linked"}

                    # Link chat_id to user directly in Supabase
                    try:
                        supabase.table("users").update({"chat_id": str(chat_id)}).eq("phone_number", phone_number).execute()
                        print(f"[save_chat_id] Successfully updated chat_id in Supabase for {phone_number}")
                    except Exception as e:
                        print(f"[save_chat_id] Supabase update error: {e}")
                        requests.post(
                            f"{TELEGRAM_API_URL}/sendMessage",
                            json={"chat_id": chat_id, "text": "⚠️ Server error updating connection. Please try again."},
                            timeout=10,
                        )
                        return {"status": "db_error"}

                    # Mark token as used
                    supabase.table("telegram_tokens").update({"used": True}).eq(
                        "token", token_or_phone
                    ).execute()

                    requests.post(
                        f"{TELEGRAM_API_URL}/sendMessage",
                        json={
                            "chat_id": chat_id,
                            "text": (
                                f"✅ <b>Successfully linked to {phone_number}!</b>\n\n"
                                f"You will now receive your daily personalized news summaries here at 7:00 AM.\n\n"
                                f"Type <b>/topics</b> to view your active news topics."
                            ),
                            "parse_mode": "HTML",
                        },
                        timeout=10,
                    )
                    return {"status": "linked_via_token"}

                except Exception as e:
                    print(f"Token verification error: {e}")
                    requests.post(
                        f"{TELEGRAM_API_URL}/sendMessage",
                        json={
                            "chat_id": chat_id,
                            "text": "⚠️ Server error. Please try again.",
                        },
                        timeout=10,
                    )
                    return {"status": "error"}

            # Case B: Fallback manual phone linking
            phone_number = token_or_phone
            try:
                check = (
                    supabase.table("users")
                    .select("*")
                    .eq("phone_number", phone_number)
                    .maybe_single()
                    .execute()
                )
            except Exception as e:
                print(f"Error looking up phone number: {e}")
                requests.post(
                    f"{TELEGRAM_API_URL}/sendMessage",
                    json={"chat_id": chat_id, "text": "⚠️ Server error, try again."},
                    timeout=10,
                )
                return {"status": "db_error"}

            if not check or not getattr(check, "data", None):
                requests.post(
                    f"{TELEGRAM_API_URL}/sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": (
                            f"❌ <b>Wrong Phone Number</b>\n\n"
                            f"The phone number <b>{phone_number}</b> is not registered in our database.\n\n"
                            f"Please sign in first at:\n{SITE_URL}"
                        ),
                        "parse_mode": "HTML",
                    },
                    timeout=10,
                )
                return {"status": "phone_not_found"}

            # Check if this Telegram account is already linked to another number
            existing_user = (
                supabase.table("users")
                .select("id, phone_number, chat_id")
                .eq("chat_id", str(chat_id))
                .maybe_single()
                .execute()
            )

            if existing_user and existing_user.data:
                existing_phone = existing_user.data.get("phone_number")
                if existing_phone and existing_phone != phone_number:
                    requests.post(
                        f"{TELEGRAM_API_URL}/sendMessage",
                        json={
                            "chat_id": chat_id,
                            "text": (
                                f"❌ <b>Wrong Phone Number / Account Mismatch</b>\n\n"
                                f"Your Telegram account is currently connected to <b>{existing_phone}</b>, but you are trying to link it to <b>{phone_number}</b>.\n\n"
                                f"To link to <b>{phone_number}</b>, send <code>/unlink</code> first, then try again."
                            ),
                            "parse_mode": "HTML",
                        },
                        timeout=10,
                    )
                    return {"status": "phone_mismatch"}

            # Save chat_id directly in Supabase
            try:
                supabase.table("users").update({"chat_id": str(chat_id)}).eq("phone_number", phone_number).execute()
                print(f"[save_chat_id] Successfully updated chat_id directly in Supabase for {phone_number}")
            except Exception as e:
                print(f"[save_chat_id] Supabase update error: {e}")

            requests.post(
                f"{TELEGRAM_API_URL}/sendMessage",
                json={"chat_id": chat_id, "text": "✅ <b>Linked successfully!</b>", "parse_mode": "HTML"},
                timeout=10,
            )
            return {"status": "linked"}

        # No parameter provided - check if already linked
        try:
            existing_user = (
                supabase.table("users")
                .select("phone_number")
                .eq("chat_id", str(chat_id))
                .maybe_single()
                .execute()
            )

            if existing_user and existing_user.data:
                requests.post(
                    f"{TELEGRAM_API_URL}/sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": (
                            f"✅ You're already connected to TAMDAN!\n\n"
                            f"Linked phone number: <b>{existing_user.data['phone_number']}</b>\n\n"
                            f"You'll receive news updates here automatically at 7:00 AM every day based on your selected topics.\n\n"
                            f"Type <b>/topics</b> to view your topics, or <b>/unlink</b> to disconnect this account."
                        ),
                        "parse_mode": "HTML",
                    },
                    timeout=10,
                )
                return {"status": "already_linked"}
        except Exception as e:
            print(f"Error checking existing user: {e}")
        requests.post(
            f"{TELEGRAM_API_URL}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": (
                    "👋 Welcome to TAMDAN!\n\n"
                    f"To link your account:\n"
                    f"1. Log in at {SITE_URL}\n"
                    f"2. Click 'Connect Telegram' on the website\n\n"
                    "Or manually send: `/start your_phone_number`"
                ),
                "parse_mode": "Markdown",
            },
            timeout=10,
        )
        return {"status": "start_no_param"}

    # -------- Handle /help --------
    if cmd_lower in ["/help", "help", "/start help"]:
        requests.post(
            f"{TELEGRAM_API_URL}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": (
                    "🤖 <b>TAMDAN News Bot Commands</b>\n\n"
                    "• <b>/topics</b> — View your active news topics\n"
                    "• <b>/start</b> — Check account connection status\n"
                    "• <b>/unlink</b> — Disconnect this Telegram account\n"
                    "• <b>/help</b> — Show this help message\n\n"
                    "📰 <b>About TAMDAN:</b>\n"
                    "We curate AI-summarized news digests every day at 7:00 AM based on your selected interests.\n\n"
                    f"🌐 Manage your topics & profile: <a href=\"{SITE_URL}\">{SITE_URL}</a>"
                ),
                "parse_mode": "HTML",
            },
            timeout=10,
        )
        return {"status": "help_sent"}

    # -------- Handle /unlink --------
    if cmd_lower in ["/unlink", "unlink"]:
        try:
            user_to_unlink = (
                supabase.table("users")
                .select("id, phone_number")
                .eq("chat_id", str(chat_id))
                .maybe_single()
                .execute()
            )

            if not user_to_unlink or not user_to_unlink.data:
                requests.post(
                    f"{TELEGRAM_API_URL}/sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": "ℹ️ This Telegram account is not currently linked to any TAMDAN account.",
                    },
                    timeout=10,
                )
                return {"status": "not_linked"}

            old_phone = user_to_unlink.data.get("phone_number")
            supabase.table("users").update({"chat_id": None}).eq("id", user_to_unlink.data["id"]).execute()

            requests.post(
                f"{TELEGRAM_API_URL}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": (
                        f"✅ <b>Unlinked successfully!</b>\n\n"
                        f"Your Telegram account has been disconnected from <b>{old_phone}</b>.\n\n"
                        f"You can now connect this Telegram account to another phone number from the website: <a href=\"{SITE_URL}\">{SITE_URL}</a>"
                    ),
                    "parse_mode": "HTML",
                },
                timeout=10,
            )
            return {"status": "unlinked"}
        except Exception as e:
            print(f"Unlink error: {e}")
            requests.post(
                f"{TELEGRAM_API_URL}/sendMessage",
                json={"chat_id": chat_id, "text": "⚠️ Failed to unlink account. Please try again."},
                timeout=10,
            )
            return {"status": "error"}

    # -------- Handle /topics --------
    if cmd_lower in ["/topics", "/mytopics", "topics"]:
        try:
            # 1. Lookup user by chat_id
            user = (
                supabase.table("users")
                .select("id, phone_number")
                .eq("chat_id", str(chat_id))
                .maybe_single()
                .execute()
            )

            if not user or not user.data:
                requests.post(
                    f"{TELEGRAM_API_URL}/sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": (
                            "❌ <b>Not Connected</b>\n\n"
                            "Your Telegram account is not linked to TAMDAN yet.\n\n"
                            f"Please sign in and connect at: <a href=\"{SITE_URL}\">{SITE_URL}</a>"
                        ),
                        "parse_mode": "HTML",
                    },
                    timeout=10,
                )
                return {"status": "not_linked"}

            user_id = user.data["id"]

            # 2. Lookup topics for this user
            topics_result = (
                supabase.table("topics")
                .select("topic")
                .eq("user_id", user_id)
                .maybe_single()
                .execute()
            )

            raw_topics = topics_result.data.get("topic") if topics_result and topics_result.data else ""
            cleaned_topics = [
                re.sub(r"^[•\-]\s*", "", line).strip()
                for line in (raw_topics or "").split("\n")
                if line.strip()
            ]

            if cleaned_topics:
                topic_bullets = "\n".join([f"• <b>{t}</b>" for t in cleaned_topics])
                message_text = (
                    "📌 <b>Your Subscribed Topics:</b>\n\n"
                    f"{topic_bullets}\n\n"
                    "⏰ <i>Daily personalized news digests are delivered every morning at 7:00 AM.</i>\n\n"
                    f"👉 <a href=\"{SITE_URL}/interest\">Click here to edit your topics</a>"
                )
            else:
                message_text = (
                    "📌 <b>No Topics Found</b>\n\n"
                    "You haven't added any topics yet!\n\n"
                    f"👉 <a href=\"{SITE_URL}/interest\">Click here to choose your news topics</a>"
                )

            requests.post(
                f"{TELEGRAM_API_URL}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": message_text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=10,
            )
            return {"status": "topics_sent"}

        except Exception as e:
            print(f"Error fetching topics for chat_id {chat_id}: {e}")
            requests.post(
                f"{TELEGRAM_API_URL}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": "⚠️ Failed to fetch your topics. Please try again later.",
                },
                timeout=10,
            )
            return {"status": "error"}

    # -------- Default echo --------
    requests.post(
        f"{TELEGRAM_API_URL}/sendMessage",
        json={
            "chat_id": chat_id,
            "text": (
                f"You said: {raw_text}\n\n"
                "Type /help to see available commands or /topics to view your news interests."
            ),
        },
        timeout=10,
    )

    return {"status": "ok"}


@app.get("/")
def root():
    return {"message": "Telegram bot is running"}
