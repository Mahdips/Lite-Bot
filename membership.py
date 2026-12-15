"""Multi-channel mandatory membership logic, caching, and fail-open alerts.

Designed to be decoupled from aiogram/FastAPI internals via simple callables
and SQLite connection factory so it is easy to unit-test edge cases cleanly.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from texts import t as tr

SETTING_ENABLED = "required_channels_enabled"
SETTING_CACHE_TTL = "required_channels_cache_ttl"
SETTING_ALERT_COOLDOWN = "required_channels_alert_cooldown"

PUBLIC_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
PRIVATE_CHAT_ID_RE = re.compile(r"^-100\d{6,15}$")
INVITE_URL_RE = re.compile(
    r"^https://(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|joinchat/)[A-Za-z0-9_-]+(?:/[0-9]+)?$",
    re.IGNORECASE,
)
PUBLIC_URL_RE = re.compile(
    r"^https://(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})/?$",
    re.IGNORECASE,
)

VALID_MEMBER_STATUSES = frozenset({"member", "administrator", "creator"})


@dataclass
class ChannelInput:
    chat_id: str
    title: str
    invite_link: str
    is_private: bool


@dataclass
class ChannelVerificationResult:
    ok: bool
    chat_id: str = ""
    title: str = ""
    invite_link: str = ""
    is_private: bool = False
    error_key: str | None = None
    error_detail: str = ""


@dataclass
class MembershipCheckResult:
    passed: bool
    missing_channels: list[dict]
    failed_open_channels: list[dict]  # [{"channel": dict, "error": str}]


def parse_bool_setting(raw: str | None, default: bool = True) -> bool:
    if raw is None or raw == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


def clamp_int_setting(raw: str | None, default: int, low: int, high: int) -> int:
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, val))


def normalize_channel_input(
    raw_chat_id: str,
    raw_title: str = "",
    raw_invite_link: str = "",
    raw_is_private: str | bool | int = "",
) -> ChannelInput:
    """Validate and normalize admin input for a public or private channel."""
    chat_id = (raw_chat_id or "").strip()
    title = re.sub(r"\s+", " ", (raw_title or "").strip())[:100]
    invite_link = (raw_invite_link or "").strip()

    if isinstance(raw_is_private, bool):
        wants_private = raw_is_private
    else:
        s = str(raw_is_private or "").strip().lower()
        wants_private = s in ("1", "true", "yes", "on", "private")

    # Handle t.me URLs or bare public usernames pasted into the chat_id box
    pub_url_match = PUBLIC_URL_RE.match(chat_id)
    if pub_url_match:
        chat_id = "@" + pub_url_match.group(1)
    elif (
        chat_id
        and not chat_id.startswith("@")
        and not chat_id.startswith("-")
        and PUBLIC_USERNAME_RE.match(chat_id)
    ):
        chat_id = "@" + chat_id

    # Private channel detection
    if PRIVATE_CHAT_ID_RE.match(chat_id):
        is_private = True
    elif chat_id.startswith("@") and PUBLIC_USERNAME_RE.match(chat_id[1:]):
        if wants_private:
            # Private channels cannot be addressed by @username unless numeric chat_id is provided
            return ChannelInput(chat_id=chat_id, title=title, invite_link=invite_link, is_private=True)
        is_private = False
        if not invite_link:
            invite_link = f"https://t.me/{chat_id[1:]}"
    else:
        # Invalid chat_id format; keep raw so caller can return a clear validation error
        return ChannelInput(chat_id=chat_id, title=title, invite_link=invite_link, is_private=wants_private)

    if is_private and not invite_link:
        # Try extracting a t.me/+... link if admin pasted it into chat_id by mistake
        if INVITE_URL_RE.match(chat_id):
            invite_link = chat_id
            chat_id = ""

    return ChannelInput(
        chat_id=chat_id,
        title=title,
        invite_link=invite_link,
        is_private=is_private,
    )


def validate_channel_input(ch: ChannelInput) -> str | None:
    """Return an error message key if invalid, or None if valid."""
    if ch.is_private:
        if not PRIVATE_CHAT_ID_RE.match(ch.chat_id):
            return "join_err_invalid_channel"
        if not INVITE_URL_RE.match(ch.invite_link):
            return "join_err_private_needs_link"
        return None

    if not (ch.chat_id.startswith("@") and PUBLIC_USERNAME_RE.match(ch.chat_id[1:])):
        return "join_err_invalid_channel"
    if ch.invite_link and not (
        PUBLIC_URL_RE.match(ch.invite_link) or INVITE_URL_RE.match(ch.invite_link)
    ):
        return "join_err_invalid_channel"
    return None


class MembershipCache:
    """In-memory TTL cache per (user_id, channel_key) with explicit invalidation."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._entries: dict[tuple[int, str], tuple[bool, float]] = {}

    def get(self, user_id: int, channel_key: str) -> bool | None:
        item = self._entries.get((int(user_id), str(channel_key)))
        if not item:
            return None
        is_member, expires_at = item
        if self._clock() >= expires_at:
            self._entries.pop((int(user_id), str(channel_key)), None)
            return None
        return is_member

    def set(self, user_id: int, channel_key: str, is_member: bool, ttl_seconds: int) -> None:
        self._entries[(int(user_id), str(channel_key))] = (
            bool(is_member),
            self._clock() + max(1, int(ttl_seconds)),
        )

    def invalidate_user(self, user_id: int, channel_key: str | None = None) -> None:
        uid = int(user_id)
        if channel_key is None:
            for key in [k for k in self._entries if k[0] == uid]:
                self._entries.pop(key, None)
        else:
            self._entries.pop((uid, str(channel_key)), None)

    def clear(self) -> None:
        self._entries.clear()


class AlertRateLimiter:
    """Rate-limits fail-open admin alerts per channel key."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._last_sent: dict[str, float] = {}

    def should_alert(self, channel_key: str, cooldown_seconds: int = 1800) -> bool:
        now = self._clock()
        last = self._last_sent.get(str(channel_key))
        if last is not None and (now - last) < max(60, int(cooldown_seconds)):
            return False
        self._last_sent[str(channel_key)] = now
        return True

    def clear(self) -> None:
        self._last_sent.clear()


# Process-wide default cache & alert rate limiter
membership_cache = MembershipCache()
alert_rate_limiter = AlertRateLimiter()


def resolve_callback_action(callback_data: str | None) -> str:
    """Map an incoming callback_data to a compact post-join continuation token."""
    if not callback_data:
        return "start"
    data = str(callback_data).strip()
    if data.startswith("check_join:"):
        return data.split(":", 1)[1] or "start"
    if data in ("buy_start", "buy_menu", "open_buy"):
        return "buy"
    if data in ("my_subscriptions", "my_subs", "open_subs"):
        return "subs"
    if data.startswith("buy:"):
        return "bp:" + data.split(":", 1)[1]
    if data.startswith("custom_config:"):
        return "cc:" + data.split(":", 1)[1]
    if data.startswith("discount:") or data == "enter_discount":
        return "discount"
    return "start"


def resolve_message_action(text: str | None) -> str:
    """Map a main menu button text to a compact post-join continuation token."""
    t_val = (text or "").strip()
    if "خرید اشتراک" in t_val:
        return "buy"
    if "کد تخفیف" in t_val:
        return "discount"
    if "اشتراک" in t_val and "من" in t_val:
        return "subs"
    if "تست رایگان" in t_val:
        return "trial"
    if "حساب کاربری" in t_val:
        return "account"
    if "آموزش" in t_val:
        return "tutorials"
    return "start"


def build_channel_button_label(channel: dict, index: int) -> str:
    title = (channel.get("title") or "").strip() or tr("join_channel_fallback_title", index=index)
    icon = "🔒" if channel.get("is_private") else "📢"
    return f"{icon} {title}"


def get_channel_url(channel: dict) -> str | None:
    invite = (channel.get("invite_link") or "").strip()
    if invite.startswith(("https://", "http://")):
        return invite
    chat_id = (channel.get("chat_id") or "").strip()
    if chat_id.startswith("@"):
        return f"https://t.me/{chat_id[1:]}"
    return None


async def verify_bot_is_channel_admin(
    bot_obj,
    ch: ChannelInput,
) -> ChannelVerificationResult:
    """Verify bot can access the channel and is an administrator with member visibility."""
    # Basic chat_id format check (invite link for private channels can be auto-exported below)
    is_valid_id = (
        PRIVATE_CHAT_ID_RE.match(ch.chat_id)
        if ch.is_private
        else (ch.chat_id.startswith("@") and PUBLIC_USERNAME_RE.match(ch.chat_id[1:]))
    )
    if not is_valid_id:
        return ChannelVerificationResult(ok=False, error_key="join_err_invalid_channel")
    if ch.invite_link and not (
        PUBLIC_URL_RE.match(ch.invite_link) or INVITE_URL_RE.match(ch.invite_link)
    ):
        return ChannelVerificationResult(ok=False, error_key="join_err_invalid_channel")

    target_chat: str | int = int(ch.chat_id) if ch.is_private else ch.chat_id

    try:
        me = await bot_obj.get_me()
        bot_id = me.id
    except Exception as exc:
        return ChannelVerificationResult(ok=False, error_key="join_err_bot_not_admin", error_detail=str(exc))

    try:
        chat = await bot_obj.get_chat(target_chat)
    except Exception as exc:
        return ChannelVerificationResult(ok=False, error_key="join_err_bot_not_admin", error_detail=str(exc))

    resolved_chat_id = str(getattr(chat, "id", target_chat))
    if getattr(chat, "id", None) is not None and str(chat.id).startswith("-100"):
        resolved_chat_id = str(chat.id)
        is_private = True
    else:
        is_private = ch.is_private

    resolved_username = getattr(chat, "username", None)
    if not is_private and resolved_username:
        resolved_chat_id = f"@{resolved_username}"

    try:
        member = await bot_obj.get_chat_member(target_chat, bot_id)
    except Exception as exc:
        return ChannelVerificationResult(ok=False, error_key="join_err_bot_not_admin", error_detail=str(exc))

    status = getattr(member, "status", "")
    if status not in ("administrator", "creator"):
        return ChannelVerificationResult(
            ok=False,
            error_key="join_err_bot_not_admin",
            error_detail=f"bot status={status}",
        )

    # If member object exposes can_invite_users / permissions, verify we can check or view
    if status == "administrator" and hasattr(member, "can_post_messages"):
        # Telegram admins can always call getChatMember on their own channel,
        # unless explicitly restricted; still verify by probing chat info cleanly.
        pass

    resolved_title = ch.title or (getattr(chat, "title", None) or "").strip()
    if not resolved_title:
        resolved_title = resolved_chat_id.lstrip("@")

    if is_private:
        resolved_invite = ch.invite_link
        if not resolved_invite:
            try:
                resolved_invite = await bot_obj.export_chat_invite_link(target_chat)
            except Exception:
                resolved_invite = ""
    else:
        resolved_invite = f"https://t.me/{resolved_chat_id.lstrip('@')}"

    if is_private and not resolved_invite:
        return ChannelVerificationResult(
            ok=False,
            error_key="join_err_private_needs_link",
            error_detail="missing invite link for private channel",
        )

    return ChannelVerificationResult(
        ok=True,
        chat_id=resolved_chat_id,
        title=resolved_title,
        invite_link=resolved_invite,
        is_private=is_private,
    )


async def check_user_membership(
    bot_obj,
    user_id: int,
    channels: list[dict],
    *,
    cache: MembershipCache | None = None,
    cache_ttl: int = 45,
    force: bool = False,
) -> MembershipCheckResult:
    """Check whether user_id belongs to every required active channel.

    - Uses short per-(user_id, channel) cache unless `force=True`.
    - Fails open on Telegram/network errors per channel and returns which
      channels errored so the caller can rate-limit admin alerts.
    """
    active_cache = cache if cache is not None else membership_cache
    missing: list[dict] = []
    failed_open: list[dict] = []

    for channel in channels:
        channel_key = str(channel.get("chat_id") or channel.get("id") or "")
        if not channel_key:
            continue

        if not force:
            cached = active_cache.get(user_id, channel_key)
            if cached is True:
                continue
            if cached is False:
                missing.append(channel)
                continue

        target_chat: str | int = int(channel_key) if PRIVATE_CHAT_ID_RE.match(channel_key) else channel_key
        try:
            member = await bot_obj.get_chat_member(chat_id=target_chat, user_id=int(user_id))
            status = getattr(member, "status", "")
            is_member = status in VALID_MEMBER_STATUSES
            active_cache.set(user_id, channel_key, is_member, cache_ttl)
            if not is_member:
                missing.append(channel)
        except Exception as exc:
            # Fail-open: never lock users out when Telegram/network/channel fails
            print(f"[membership] get_chat_member failed for {channel_key} (fail-open): {exc}", flush=True)
            failed_open.append({"channel": channel, "error": f"{type(exc).__name__}: {exc}"})
            continue

    return MembershipCheckResult(
        passed=(len(missing) == 0),
        missing_channels=missing,
        failed_open_channels=failed_open,
    )


def format_fail_open_alert(channel: dict, error_text: str) -> str:
    title = (channel.get("title") or channel.get("chat_id") or "—")
    chat_ref = (channel.get("chat_id") or "—")
    return tr("join_failopen_admin_alert", title=title, chat_ref=chat_ref, error=error_text[:300])


# ─────────────────────────────────────────────────────────────────────────────
# Database CRUD helpers (using caller's get_db + now_text to share connections)
# ─────────────────────────────────────────────────────────────────────────────

def _connect(get_db_fn) -> sqlite3.Connection:
    return get_db_fn()


def list_required_channels(get_db_fn, *, active_only: bool = False) -> list[dict]:
    con = _connect(get_db_fn)
    try:
        sql = (
            "SELECT id, chat_id, title, invite_link, is_private, active, sort_order, created_at, updated_at "
            "FROM required_channels"
        )
        if active_only:
            sql += " WHERE active = 1"
        sql += " ORDER BY sort_order ASC, id ASC"
        return [dict(r) for r in con.execute(sql).fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def get_required_channel(get_db_fn, channel_id: int) -> dict | None:
    con = _connect(get_db_fn)
    try:
        row = con.execute(
            "SELECT id, chat_id, title, invite_link, is_private, active, sort_order, created_at, updated_at "
            "FROM required_channels WHERE id = ?",
            (channel_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def add_required_channel(
    get_db_fn,
    now_fn,
    *,
    chat_id: str,
    title: str,
    invite_link: str,
    is_private: bool,
    active: bool = True,
    sort_order: int = 100,
) -> int | None:
    con = _connect(get_db_fn)
    try:
        ts = now_fn()
        cur = con.execute(
            """
            INSERT INTO required_channels
                (chat_id, title, invite_link, is_private, active, sort_order, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, title, invite_link, 1 if is_private else 0, 1 if active else 0, int(sort_order), ts, ts),
        )
        con.commit()
        return cur.lastrowid
    except sqlite3.IntegrityError:
        return None
    finally:
        con.close()


def toggle_required_channel(get_db_fn, now_fn, channel_id: int) -> bool | None:
    con = _connect(get_db_fn)
    try:
        row = con.execute("SELECT active FROM required_channels WHERE id = ?", (channel_id,)).fetchone()
        if not row:
            return None
        new_val = 0 if row["active"] else 1
        con.execute(
            "UPDATE required_channels SET active = ?, updated_at = ? WHERE id = ?",
            (new_val, now_fn(), channel_id),
        )
        con.commit()
        return bool(new_val)
    finally:
        con.close()


def delete_required_channel(get_db_fn, channel_id: int) -> bool:
    con = _connect(get_db_fn)
    try:
        cur = con.execute("DELETE FROM required_channels WHERE id = ?", (channel_id,))
        con.commit()
        return cur.rowcount > 0
    finally:
        con.close()


def is_membership_globally_enabled(get_setting_fn) -> bool:
    return parse_bool_setting(get_setting_fn(SETTING_ENABLED, "1"), default=True)


def get_membership_cache_ttl(get_setting_fn, env_default: str = "45") -> int:
    raw = get_setting_fn(SETTING_CACHE_TTL, env_default)
    return clamp_int_setting(raw, default=45, low=15, high=120)


def get_membership_alert_cooldown(get_setting_fn, env_default: str = "1800") -> int:
    raw = get_setting_fn(SETTING_ALERT_COOLDOWN, env_default)
    return clamp_int_setting(raw, default=1800, low=60, high=86400)
