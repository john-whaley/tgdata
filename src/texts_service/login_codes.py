"""Login-code inbox: in-memory only, 5-minute TTL, never persisted to the DB.

auto-sign instances report a code they extracted from Telegram's official
service account (777000). Codes live in process memory, are shown on the
admin page, optionally pushed via a Telegram bot, and disappear after
``TTL_SECONDS``. Nothing here touches the text pool.
"""

import json
import logging
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TTL_SECONDS = 300
PUSH_MODES = {"off", "remind", "code"}


class LoginCodeStore:
    """Thread-safe in-memory store with per-entry expiry."""

    def __init__(self, ttl_seconds: int = TTL_SECONDS) -> None:
        self.ttl = ttl_seconds
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = []

    def _prune(self, now: float) -> None:
        self._items = [item for item in self._items if item["expires_at"] > now]

    def add(self, code: str, source: str) -> dict[str, Any]:
        now = time.time()
        item = {
            "code": code,
            "source": source,
            "received_at": now,
            "expires_at": now + self.ttl,
        }
        with self._lock:
            self._prune(now)
            self._items.insert(0, item)
            del self._items[50:]
        return item

    def list(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._prune(now)
            return [
                {
                    "code": item["code"],
                    "source": item["source"],
                    "received_at": item["received_at"],
                    "expires_in": max(0, int(item["expires_at"] - now)),
                }
                for item in self._items
            ]

    def count(self) -> int:
        now = time.time()
        with self._lock:
            self._prune(now)
            return len(self._items)


class BotSettings:
    """Push mode + bound chat id, persisted next to the database file.

    Only these two small settings are persisted; codes themselves are not.
    """

    def __init__(self, path: Path, default_chat_id: str = "") -> None:
        self.path = path
        self._lock = threading.Lock()
        self.push_mode = "remind"
        self.chat_id = default_chat_id.strip()
        self.group_chat_id = ""
        self.token = ""
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if data.get("push_mode") in PUSH_MODES:
            self.push_mode = data["push_mode"]
        if not self.chat_id and data.get("chat_id"):
            self.chat_id = str(data["chat_id"])
        if data.get("token"):
            self.token = str(data["token"])
        if data.get("group_chat_id"):
            self.group_chat_id = str(data["group_chat_id"])

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps({"push_mode": self.push_mode, "chat_id": self.chat_id,
                            "group_chat_id": self.group_chat_id, "token": self.token}),
                encoding="utf-8",
            )
        except OSError:
            logger.exception("failed to persist login-code bot settings")

    def set_push_mode(self, mode: str) -> str:
        if mode not in PUSH_MODES:
            raise ValueError(f"push_mode must be one of {sorted(PUSH_MODES)}")
        with self._lock:
            self.push_mode = mode
            self._save()
        return self.push_mode

    def set_token(self, token: str) -> None:
        with self._lock:
            self.token = token.strip()
            if not self.token:
                self.chat_id = ""
            self._save()

    def bind_chat(self, chat_id: str) -> None:
        with self._lock:
            self.chat_id = str(chat_id)
            self._save()

    @property
    def target_chat_id(self) -> str:
        return self.group_chat_id or self.chat_id

    def set_group_chat_id(self, group_chat_id: str) -> None:
        with self._lock:
            self.group_chat_id = group_chat_id.strip()
            self._save()

    def twofa_for(self, source: str) -> str:
        """Look up the account 2FA password by report source label.

        Mapping lives in login_code_2fa.json next to the settings file,
        generated from the account ledger; never committed to the repo.
        """
        try:
            data = json.loads((self.path.parent / "login_code_2fa.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return ""
        return str(data.get(source, "") or "")


def _bot_api(token: str, method: str, payload: dict[str, Any], timeout: int = 10) -> dict[str, Any]:
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def push_code(token: str, settings: BotSettings, code: str, source: str) -> None:
    """Fire-and-forget bot push; failures never affect the report endpoint."""
    if not token or not settings.target_chat_id or settings.push_mode == "off":
        return
    text = code if settings.push_mode == "code" else f"{source} 有新码"
    twofa = settings.twofa_for(source)
    if twofa:
        text += f"\n二次验证：{twofa}"
    try:
        _bot_api(token, "sendMessage", {"chat_id": settings.target_chat_id, "text": text}, timeout=5)
    except Exception:
        logger.exception("login-code bot push failed")


def push_code_async(token: str, settings: BotSettings, code: str, source: str) -> None:
    threading.Thread(
        target=push_code, args=(token, settings, code, source), daemon=True
    ).start()


def start_bind_poller(token: str, settings: BotSettings) -> None:
    """Wait for the first /start and bind that chat as the push target.

    Runs only when a bot token is configured and no chat is bound yet.
    Stops after binding so it never competes with anything else.
    """
    if not token or settings.chat_id:
        return

    def poll() -> None:
        offset = 0
        while not settings.chat_id:
            try:
                data = _bot_api(
                    token, "getUpdates", {"offset": offset, "timeout": 25}, timeout=35
                )
            except Exception:
                logger.exception("login-code bot getUpdates failed; retrying in 10s")
                time.sleep(10)
                continue
            for update in data.get("result", []):
                offset = max(offset, int(update.get("update_id", 0)) + 1)
                message = update.get("message") or {}
                text = str(message.get("text", "")).strip()
                chat = message.get("chat") or {}
                if text.startswith("/start") and chat.get("id") is not None:
                    settings.bind_chat(str(chat["id"]))
                    try:
                        _bot_api(
                            token,
                            "sendMessage",
                            {"chat_id": settings.chat_id, "text": "已绑定，验证码提醒会发到这里。"},
                            timeout=5,
                        )
                    except Exception:
                        logger.exception("login-code bot bind confirmation failed")
                    logger.info("login-code bot bound to chat %s", settings.chat_id)
                    return

    threading.Thread(target=poll, daemon=True).start()
