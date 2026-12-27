"""Telegram command and message handlers."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from codex_common import CodexBackend, CodexResult
from factory_store import FactoryStore
from session_discovery import DiscoveredSession, discover_sessions
import json as _json
import urllib.request as _urlreq
from session_store import SessionStore
from settings import Settings, is_authorized
from text_utils import (
    chunk_text,
    format_codex_status,
    format_recovery_suggestions,
    format_permission_status,
    format_response,
    format_timestamp,
    grant_usage,
    help_text,
)


DEFAULT_IMAGE_PROMPT = "请分析这张图片。"
TYPING_REFRESH_SECONDS = 4
STATUS_UPDATE_SECONDS = 2.0
UPLOAD_DIR_NAME = ".codex-telegram/uploads"
IMAGE_DOCUMENT_EXTENSIONS = {
    ".avif",
    ".bmp",
    ".gif",
    ".heic",
    ".heif",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}


@dataclass(frozen=True)
class DownloadedImage:
    path: Path
    source: str
    note: str


def register_chat_request(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> int:
    request_id = int(context.application.bot_data.get("codex_request_counter", 0)) + 1
    context.application.bot_data["codex_request_counter"] = request_id
    requests_by_chat = context.application.bot_data.setdefault("codex_requests_by_chat", {})
    requests_by_chat.setdefault(chat_id, set()).add(request_id)
    return request_id


def unregister_chat_request(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, request_id: int
) -> None:
    requests_by_chat = context.application.bot_data.setdefault("codex_requests_by_chat", {})
    request_ids = requests_by_chat.get(chat_id)
    if request_ids is not None:
        request_ids.discard(request_id)
        if not request_ids:
            requests_by_chat.pop(chat_id, None)

    stopped_by_chat = context.application.bot_data.setdefault("codex_stopped_requests", {})
    stopped_ids = stopped_by_chat.get(chat_id)
    if stopped_ids is not None:
        stopped_ids.discard(request_id)
        if not stopped_ids:
            stopped_by_chat.pop(chat_id, None)


def stop_chat_requests(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> int:
    requests_by_chat = context.application.bot_data.setdefault("codex_requests_by_chat", {})
    request_ids = set(requests_by_chat.get(chat_id) or ())
    if not request_ids:
        return 0

    stopped_by_chat = context.application.bot_data.setdefault("codex_stopped_requests", {})
    stopped_by_chat.setdefault(chat_id, set()).update(request_ids)
    return len(request_ids)


def is_chat_request_stopped(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, request_id: int
) -> bool:
    stopped_by_chat = context.application.bot_data.setdefault("codex_stopped_requests", {})
    return request_id in stopped_by_chat.get(chat_id, set())


def update_user_id(update: Update) -> int | None:
    return update.effective_user.id if update.effective_user else None


def update_chat_id(update: Update) -> int | None:
    return update.effective_chat.id if update.effective_chat else None


def authorized(settings: Settings, update: Update) -> bool:
    return is_authorized(settings, update_user_id(update))


async def send_text(update: Update, text: str) -> None:
    if update.effective_message is None:
        return
    for chunk in chunk_text(text):
        await update.effective_message.reply_text(chunk, disable_web_page_preview=True)


async def keep_typing(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    while True:
        try:
            await context.bot.send_chat_action(
                chat_id=chat_id, action=ChatAction.TYPING
            )
        except BadRequest:
            logging.exception("Telegram rejected typing action for chat_id=%s", chat_id)
            return
        except TelegramError:
            logging.exception("Failed to send typing action for chat_id=%s", chat_id)
        await asyncio.sleep(TYPING_REFRESH_SECONDS)


async def edit_status_message(message, text: str) -> None:
    try:
        await message.edit_text(text, disable_web_page_preview=True)
    except BadRequest as exc:
        if "Message is not modified" in str(exc):
            return
        logging.exception("Telegram rejected status update")
    except TelegramError:
        logging.exception("Failed to update Telegram status message")


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    user = update.effective_user
    logging.info(
        "Received /start from user_id=%s chat_id=%s",
        user.id if user else "unknown",
        update_chat_id(update) or "unknown",
    )

    if settings.allowed_user_ids:
        auth_status = "authorized" if authorized(settings, update) else "not authorized"
    else:
        auth_status = "not configured"

    text = (
        "Codex Telegram bridge is running.\n\n"
        f"Your Telegram user id: {user.id if user else 'unknown'}\n"
        f"Access status: {auth_status}\n"
        f"Codex backend: {settings.codex_backend}\n\n"
        "Send a plain text message or use /codex followed by your request.\n"
        "Use /help to see all commands."
    )
    if not settings.allowed_user_ids:
        text += "\n\nSet TELEGRAM_ALLOWED_USER_IDS before enabling Codex commands."

    await send_text(update, text)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    logging.info(
        "Received /help from user_id=%s chat_id=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
    )
    await send_text(update, help_text())


async def id_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    logging.info(
        "Received /id from user_id=%s chat_id=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
    )
    await send_text(
        update,
        "User id: {user_id}\nChat id: {chat_id}".format(
            user_id=update_user_id(update) or "unknown",
            chat_id=update_chat_id(update) or "unknown",
        ),
    )


async def new_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    store: SessionStore = context.application.bot_data["session_store"]
    chat = update.effective_chat

    logging.info(
        "Received /new from user_id=%s chat_id=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
    )

    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return

    if chat is None:
        await send_text(update, "No chat is available for this update.")
        return

    store.clear(chat.id)
    await send_text(update, "Started a new Codex session for this chat.")


async def session_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    store: SessionStore = context.application.bot_data["session_store"]
    chat = update.effective_chat

    logging.info(
        "Received /session from user_id=%s chat_id=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
    )

    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return

    if chat is None:
        await send_text(update, "No chat is available for this update.")
        return

    thread_id = store.get_thread_id(chat.id)
    if thread_id:
        await send_text(update, f"Current Codex session:\n{thread_id}")
    else:
        await send_text(update, "No Codex session is stored for this chat yet.")


async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    store: SessionStore = context.application.bot_data["session_store"]
    chat = update.effective_chat

    logging.info(
        "Received /history from user_id=%s chat_id=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
    )

    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return

    if chat is None:
        await send_text(update, "No chat is available for this update.")
        return

    current_thread_id = store.get_thread_id(chat.id)
    rows = store.list_history(chat.id)
    if not rows:
        await send_text(update, "No Codex session history is stored for this chat yet.")
        return

    lines = ["Recent Codex sessions:"]
    for index, (thread_id, created_at, updated_at) in enumerate(rows, start=1):
        marker = " current" if thread_id == current_thread_id else ""
        lines.append(
            f"{index}. {thread_id}{marker}\n"
            f"   created: {format_timestamp(created_at)}\n"
            f"   updated: {format_timestamp(updated_at)}"
        )
    lines.append("\nUse /resume <session_id> to switch sessions.")
    await send_text(update, "\n".join(lines))


async def resume_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    store: SessionStore = context.application.bot_data["session_store"]
    chat = update.effective_chat
    thread_id = context.args[0].strip() if context.args else ""

    logging.info(
        "Received /resume from user_id=%s chat_id=%s thread_id_len=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
        len(thread_id),
    )

    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return

    if chat is None:
        await send_text(update, "No chat is available for this update.")
        return

    if not thread_id:
        await send_text(update, "Usage: /resume <session_id>")
        return

    store.set_thread_id(chat.id, update_user_id(update), thread_id)
    await send_text(update, f"Switched current Codex session to:\n{thread_id}")



async def sessions_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    store: SessionStore = context.application.bot_data["session_store"]
    chat = update.effective_chat
    logging.info("Received /sessions from user_id=%s chat_id=%s", update_user_id(update) or "unknown", update_chat_id(update) or "unknown")
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    if chat is None:
        await send_text(update, "No chat is available for this update.")
        return
    query = " ".join(context.args).strip().lower()
    sessions = discover_sessions(settings.codex_home, limit=25)
    if query:
        sessions = [s for s in sessions if query in (s.name or "").lower() or query in s.thread_id.lower()]
    if not sessions:
        await send_text(update, "No Codex sessions found on this laptop." + (f" (filter: {query})" if query else ""))
        return
    current_thread_id = store.get_thread_id(chat.id)
    lines = ["Recent Codex sessions on this laptop (newest first):"]
    for index, session in enumerate(sessions, start=1):
        marker = "  <-- current" if session.thread_id == current_thread_id else ""
        label = session.name or "(unnamed)"
        lines.append(
            f"{index}. [{session.status}] {label}{marker}\n"
            f"   {session.thread_id}\n"
            f"   cwd: {session.cwd or 'unknown'}  updated: {format_timestamp(session.updated_at)}"
        )
    lines.append("\nUse /use <number> or /use <session_id> to switch to one.")
    await send_text(update, "\n".join(lines))


async def use_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    store: SessionStore = context.application.bot_data["session_store"]
    chat = update.effective_chat
    arg = context.args[0].strip() if context.args else ""
    logging.info("Received /use from user_id=%s chat_id=%s arg_len=%s", update_user_id(update) or "unknown", update_chat_id(update) or "unknown", len(arg))
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    if chat is None:
        await send_text(update, "No chat is available for this update.")
        return
    if not arg:
        await send_text(update, "Usage: /use <number from /sessions> or /use <session_id>")
        return
    sessions = discover_sessions(settings.codex_home, limit=25)
    chosen: DiscoveredSession | None = None
    if arg.isdigit() and 1 <= int(arg) <= len(sessions):
        chosen = sessions[int(arg) - 1]
    else:
        chosen = next((s for s in sessions if s.thread_id == arg), None)
    if chosen is None:
        await send_text(update, f"No session matches {arg!r}. Run /sessions first.")
        return
    if chosen.status == "working":
        await send_text(
            update,
            f"Refusing to switch to {chosen.thread_id} ({chosen.name or 'unnamed'}): "
            "it already has an active writer (likely open in a terminal). "
            "Use /new for a fresh session, or pick an idle session from /sessions.",
        )
        return
    store.set_thread_id(chat.id, update_user_id(update), chosen.thread_id)
    await send_text(update, f"Switched current Codex session to:\n{chosen.thread_id}\n({chosen.name or 'unnamed'})")

async def grant_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    mode = context.args[0].strip().lower() if context.args else "status"

    logging.info(
        "Received /grant from user_id=%s chat_id=%s mode=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
        mode,
    )

    if not authorized(settings, update):
        await send_text(update, "You are not authorized to change Codex permissions.")
        return

    if mode in {"status", "show"}:
        await send_text(update, grant_usage(settings))
        return

    if mode in {"workspace", "workspace-write", "safe"}:
        new_settings = replace(
            settings,
            codex_sandbox="workspace-write",
            codex_approval="never",
            codex_dangerously_bypass=False,
        )
    elif mode in {"read-only", "readonly", "ro"}:
        new_settings = replace(
            settings,
            codex_sandbox="read-only",
            codex_approval="never",
            codex_dangerously_bypass=False,
        )
    elif mode in {"full", "danger", "danger-full-access", "bypass"}:
        new_settings = replace(
            settings,
            codex_sandbox="danger-full-access",
            codex_approval="never",
            codex_dangerously_bypass=True,
        )
    else:
        await send_text(update, grant_usage(settings))
        return

    context.application.bot_data["settings"] = new_settings
    await send_text(
        update,
        "Codex permission mode updated.\n\n"
        f"{format_permission_status(new_settings)}",
    )


async def codex_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    prompt = " ".join(context.args).strip()
    logging.info(
        "Received /codex from user_id=%s chat_id=%s prompt_len=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
        len(prompt),
    )
    if not prompt:
        await send_text(update, "Usage: /codex <your request>")
        return
    await handle_codex_prompt(update, context, prompt)


async def steer_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    backend: CodexBackend = context.application.bot_data["codex_backend"]
    chat = update.effective_chat
    text = " ".join(context.args).strip()

    logging.info(
        "Received /steer from user_id=%s chat_id=%s text_len=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
        len(text),
    )

    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    if chat is None:
        await send_text(update, "No chat is available for this update.")
        return
    if not text:
        await send_text(update, "Usage: /steer <instruction>")
        return

    try:
        message = await backend.steer(chat.id, text)
    except Exception as exc:
        logging.exception("Failed to steer Codex turn")
        message = f"Failed to steer Codex: {exc}"
    await send_text(update, message)


async def stop_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    backend: CodexBackend = context.application.bot_data["codex_backend"]
    chat = update.effective_chat

    logging.info(
        "Received /stop from user_id=%s chat_id=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
    )

    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    if chat is None:
        await send_text(update, "No chat is available for this update.")
        return

    stopped_requests = stop_chat_requests(context, chat.id)
    try:
        message = await backend.stop(chat.id)
    except Exception as exc:
        logging.exception("Failed to stop Codex turn")
        message = f"Failed to stop Codex: {exc}"

    if stopped_requests and message.startswith("No running Codex"):
        message = (
            f"Stop requested. Cancelled {stopped_requests} queued Codex "
            "request(s) for this chat."
        )
    elif stopped_requests:
        message = (
            f"{message}\n\n"
            f"Also marked {stopped_requests} queued/current Codex request(s) "
            "for this chat as stopped."
        )
    await send_text(update, message)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None or not message.text:
        return
    logging.info(
        "Received text from user_id=%s chat_id=%s text_len=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
        len(message.text),
    )
    await handle_codex_prompt(update, context, message.text.strip())


def sanitize_filename(name: str) -> str:
    sanitized = "".join(
        char if char.isalnum() or char in {".", "-", "_"} else "_" for char in name
    ).strip("._")
    return sanitized or "image"


def is_supported_image_document(document) -> bool:
    mime_type = document.mime_type or ""
    if mime_type.startswith("image/"):
        return True
    suffix = Path(document.file_name or "").suffix.lower()
    return suffix in IMAGE_DOCUMENT_EXTENSIONS


def format_uploaded_image_context(images: Iterable[DownloadedImage]) -> str:
    lines = [
        "",
        "Telegram uploaded image files are available on disk for this turn:",
    ]
    for index, image in enumerate(images, start=1):
        lines.append(f"{index}. {image.path} ({image.source}; {image.note})")
    lines.append(
        "If the user asks to use or copy the original image file, use these local paths directly."
    )
    return "\n".join(lines)


async def download_message_images(message, target_dir: Path) -> list[DownloadedImage]:
    target_dir.mkdir(parents=True, exist_ok=True)
    images: list[DownloadedImage] = []

    if message.photo:
        image_path = target_dir / f"telegram-photo-{message.message_id}.jpg"
        photo = message.photo[-1]
        telegram_file = await photo.get_file()
        await telegram_file.download_to_drive(custom_path=str(image_path))
        dimensions = (
            f"{photo.width}x{photo.height}"
            if photo.width and photo.height
            else "unknown size"
        )
        images.append(
            DownloadedImage(
                image_path,
                "Telegram photo",
                f"largest available Telegram photo variant, usually compressed, {dimensions}",
            )
        )

    document = message.document
    if document and is_supported_image_document(document):
        suffix = Path(document.file_name or "").suffix
        if not suffix:
            suffix = mimetypes.guess_extension(document.mime_type or "") or ".img"
        filename = sanitize_filename(
            document.file_name or f"telegram-image-{message.message_id}{suffix}"
        )
        image_path = target_dir / filename
        telegram_file = await document.get_file()
        await telegram_file.download_to_drive(custom_path=str(image_path))
        images.append(
            DownloadedImage(
                image_path,
                "Telegram document",
                "original uploaded file when the sender used Telegram file/document mode",
            )
        )

    return images


async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None:
        return
    settings: Settings = context.application.bot_data["settings"]

    logging.info(
        "Received image from user_id=%s chat_id=%s has_caption=%s",
        update_user_id(update) or "unknown",
        update_chat_id(update) or "unknown",
        bool(message.caption),
    )

    if not settings.allowed_user_ids:
        logging.warning("Rejected image request because TELEGRAM_ALLOWED_USER_IDS is empty")
        await send_text(
            update,
            "Codex access is disabled until TELEGRAM_ALLOWED_USER_IDS is configured. "
            "Use /id to get your Telegram user id.",
        )
        return

    if not authorized(settings, update):
        logging.warning(
            "Rejected unauthorized image from user_id=%s chat_id=%s",
            update_user_id(update) or "unknown",
            update_chat_id(update) or "unknown",
        )
        await send_text(update, "You are not authorized to use this bot.")
        return

    chat = update.effective_chat
    chat_dir = str(chat.id) if chat is not None else "unknown-chat"
    target_dir = settings.codex_workdir / UPLOAD_DIR_NAME / chat_dir / str(message.message_id)
    try:
        images = await download_message_images(message, target_dir)
    except TelegramError:
        logging.exception("Failed to download Telegram image")
        await send_text(update, "Failed to download the image from Telegram.")
        return

    if not images:
        await send_text(update, "No supported image was found in this message.")
        return

    prompt = (message.caption or "").strip() or DEFAULT_IMAGE_PROMPT
    prompt = f"{prompt}\n{format_uploaded_image_context(images)}"
    await handle_codex_prompt(
        update,
        context,
        prompt,
        image_paths=[image.path for image in images],
    )


async def handle_codex_prompt(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    prompt: str,
    image_paths: Iterable[Path] = (),
) -> None:
    settings: Settings = context.application.bot_data["settings"]
    semaphore: asyncio.Semaphore = context.application.bot_data["codex_semaphore"]
    store: SessionStore = context.application.bot_data["session_store"]
    backend: CodexBackend = context.application.bot_data["codex_backend"]

    if not settings.allowed_user_ids:
        logging.warning("Rejected Codex request because TELEGRAM_ALLOWED_USER_IDS is empty")
        await send_text(
            update,
            "Codex access is disabled until TELEGRAM_ALLOWED_USER_IDS is configured. "
            "Use /id to get your Telegram user id.",
        )
        return

    if not authorized(settings, update):
        logging.warning(
            "Rejected unauthorized user_id=%s chat_id=%s",
            update_user_id(update) or "unknown",
            update_chat_id(update) or "unknown",
        )
        await send_text(update, "You are not authorized to use this bot.")
        return

    image_paths = tuple(image_paths)
    if not prompt and not image_paths:
        await send_text(update, "Send a non-empty Codex request.")
        return

    message = update.effective_message
    chat = update.effective_chat
    factory = context.application.bot_data.get('factory_store')
    thread_id = store.get_thread_id(chat.id) if chat else None
    if factory is not None and chat is not None:
        factory.record_task(chat.id, prompt, thread_id, 'running')
    chat_request_id = (
        register_chat_request(context, chat.id) if chat is not None else None
    )
    status_message = None
    stopped_after_run = False
    try:
        if message is not None:
            status_message = await message.reply_text(
                format_codex_status("Queued. Waiting for an available Codex slot...")
            )

        last_status_text = ""
        last_status_at = 0.0
        pending_status_text: str | None = None
        status_lock = asyncio.Lock()

        async def publish_status(text: str, force: bool = False) -> None:
            nonlocal last_status_at, last_status_text, pending_status_text
            async with status_lock:
                if status_message is None:
                    return

                pending_status_text = text
                now = time.monotonic()
                if not force and now - last_status_at < STATUS_UPDATE_SECONDS:
                    return
                if pending_status_text == last_status_text:
                    return

                await edit_status_message(status_message, pending_status_text)
                last_status_text = pending_status_text
                last_status_at = now

        typing_task = (
            asyncio.create_task(keep_typing(context, chat.id))
            if chat is not None
            else None
        )
        try:
            async with semaphore:
                if (
                    chat is not None
                    and chat_request_id is not None
                    and is_chat_request_stopped(context, chat.id, chat_request_id)
                ):
                    await publish_status(
                        format_codex_status("Stopped before Codex started."),
                        True,
                    )
                    result = CodexResult(
                        130,
                        "Codex request was stopped before it started.",
                        "",
                        thread_id,
                    )
                else:
                    await publish_status(
                        format_codex_status("Starting Codex..."),
                        True,
                    )
                    run_workdir = None
                    if factory is not None and chat is not None and not thread_id:
                        project_name = factory.get_chat_project(chat.id)
                        project = factory.get_project(project_name) if project_name else None
                        if project and Path(project[2]).is_dir():
                            run_workdir = Path(project[2])
                    result = await backend.run(
                        settings,
                        prompt,
                        chat_id=chat.id if chat else None,
                        thread_id=thread_id,
                        image_paths=image_paths,
                        status_callback=publish_status,
                        workdir=run_workdir,
                    )
        finally:
            if typing_task is not None:
                typing_task.cancel()
                try:
                    await typing_task
                except asyncio.CancelledError:
                    pass
    finally:
        stopped_after_run = (
            chat is not None
            and chat_request_id is not None
            and is_chat_request_stopped(context, chat.id, chat_request_id)
        )
        if chat is not None and chat_request_id is not None:
            unregister_chat_request(context, chat.id, chat_request_id)

    if stopped_after_run and result.returncode == 0:
        result = CodexResult(
            130,
            "Codex request was stopped.",
            "",
            result.thread_id or thread_id,
        )

    if result.returncode == 0 and chat is not None and result.thread_id:
        store.set_thread_id(chat.id, update_user_id(update), result.thread_id)

    if factory is not None and chat is not None:
        factory.record_task(chat.id, prompt, result.thread_id or thread_id, "done" if result.returncode == 0 else "failed", result.returncode)
    logging.info(
        "Codex completed for user_id=%s chat_id=%s returncode=%s thread_id=%s images=%s",
        update_user_id(update) or "unknown",
        chat.id if chat else "unknown",
        result.returncode,
        result.thread_id or thread_id or "none",
        len(image_paths),
    )
    await send_text(update, format_response(result.returncode, result.answer, result.stderr))



async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    store: SessionStore = context.application.bot_data["session_store"]
    chat = update.effective_chat
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    def _fetch():
        with _urlreq.urlopen(settings.splash_status_url, timeout=5) as resp:
            return _json.load(resp)
    try:
        data = await asyncio.to_thread(_fetch)
    except Exception as exc:
        await send_text(update, f"Splash status unavailable: {exc}")
        return
    admission = data.get("admission", {})
    text = (
        f"Splash: {'ready' if data.get('ready') else 'not ready'} · "
        f"thermal {data.get('thermal_state')} · memory {data.get('memory_pressure')}\n"
        f"max context: {data.get('maximum_context_tokens')} · "
        f"waiting: {admission.get('waiting')} · gpu share: {data.get('gpu_share', {}).get('percent')}%\n"
        f"backend: {settings.codex_backend} · workdir: {settings.codex_workdir}\n"
        f"current session: {store.get_thread_id(chat.id) if chat else 'n/a'}"
    )
    await send_text(update, text)


async def agents_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    factory: FactoryStore = context.application.bot_data["factory_store"]
    lines = ["Agents (local Splash backend):"]
    for agent_id, name, role, target, backend in factory.list_agents():
        lines.append(f"- {agent_id} ({name}) · {role} · context {target} · {backend}")
    lines.append("\nRoles are advisory: set the role via /project and use /new for a fresh session per role.")
    await send_text(update, "\n".join(lines))


async def project_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    chat = update.effective_chat
    if not authorized(settings, update) or chat is None:
        await send_text(update, "You are not authorized to use this bot.")
        return
    factory: FactoryStore = context.application.bot_data["factory_store"]
    if not context.args:
        current = factory.get_chat_project(chat.id) or "(default)"
        lines = [f"Projects (current: {current}):"]
        for name, path, workdir in factory.list_projects():
            lines.append(f"- {name}: {workdir} (repo: {path})")
        lines.append("\nUse /project <name> to select one; it applies to the next /new session.")
        await send_text(update, "\n".join(lines))
        return
    name = context.args[0].strip()
    project = factory.get_project(name)
    if project is None:
        await send_text(update, f"Unknown project {name!r}. Run /project to list registered projects.")
        return
    factory.set_chat_project(chat.id, name)
    await send_text(update, f"Project set to {name} ({project[2]}). Send /new, then your prompt runs there.")


async def queue_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    factory: FactoryStore = context.application.bot_data["factory_store"]
    rows = factory.list_recent_tasks(10)
    if not rows:
        await send_text(update, "No tasks recorded yet.")
        return
    lines = ["Recent tasks:"]
    for task_id, prompt, status, created in rows:
        lines.append(f"#{task_id} [{status}] {prompt}")
    await send_text(update, "\n".join(lines))


async def diff_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    chat = update.effective_chat
    if not authorized(settings, update) or chat is None:
        await send_text(update, "You are not authorized to use this bot.")
        return
    factory: FactoryStore = context.application.bot_data["factory_store"]
    workdir = settings.codex_workdir
    project_name = factory.get_chat_project(chat.id)
    project = factory.get_project(project_name) if project_name else None
    if project and Path(project[2]).is_dir():
        workdir = Path(project[2])
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", str(workdir), "diff", "--stat", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=10)
        status = await asyncio.create_subprocess_exec(
            "git", "-C", str(workdir), "status", "--short", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        status_out, _ = await asyncio.wait_for(status.communicate(), timeout=10)
    except Exception as exc:
        await send_text(update, f"git diff failed in {workdir}: {exc}")
        return
    text = f"git diff --stat in {workdir}:\n{out.decode(errors='replace').strip() or '(no unstaged changes)'}\n\nstatus:\n{status_out.decode(errors='replace').strip() or '(clean)'}"
    await send_text(update, text[:3500])


async def logs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    log_path = settings.codex_session_db.parent / "logs" / "codex-telegram.err.log"
    try:
        lines = log_path.read_text(errors="replace").splitlines()[-20:]
    except OSError as exc:
        await send_text(update, f"Log unavailable: {exc}")
        return
    await send_text(update, "\n".join(lines)[-3500:] or "(log empty)")


async def local_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    await send_text(update, f"Local backend active: {settings.codex_binary} ({settings.codex_backend}), Splash at 127.0.0.1:8000.")


async def cloud_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    await send_text(update, "Cloud routing is not enabled in this build: the bridge is pinned to the local Splash backend (CODEX_HOME=~/.local/share/splash-search/codex). Cloud Codex uses ~/.codex and a separate binary; enable it only with a separate bot instance to avoid session conflicts.")


async def submit_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    chat = update.effective_chat
    if not authorized(settings, update) or chat is None:
        await send_text(update, "You are not authorized to use this bot.")
        return
    if len(context.args) < 2:
        await send_text(update, "Usage: /submit <agent> <prompt>  (agents: impl, research, testing, review)")
        return
    scheduler = context.application.bot_data.get("scheduler")
    if scheduler is None:
        await send_text(update, "Scheduler is not running.")
        return
    agent, prompt = context.args[0].strip(), " ".join(context.args[1:])
    factory: FactoryStore = context.application.bot_data["factory_store"]
    project = factory.get_chat_project(chat.id) or "ai-factory"
    job_id = scheduler.submit(agent, project, prompt)
    await send_text(update, f"Queued job #{job_id} for {agent} ({project}). Use /jobs to track it.")


async def jobs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    scheduler = context.application.bot_data.get("scheduler")
    if scheduler is None:
        await send_text(update, "Scheduler is not running.")
        return
    rows = scheduler.list_jobs(15)
    if not rows:
        await send_text(update, "No jobs yet. Use /submit <agent> <prompt>.")
        return
    lines = ["Jobs (newest first):"]
    for job_id, agent, project, prompt, status, thread_id, attempts, created in rows:
        lines.append(f"#{job_id} [{status}] {agent}/{project} attempts={attempts} thread={thread_id or '-'}: {prompt}")
    await send_text(update, "\n".join(lines))


async def cancel_job_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    settings: Settings = context.application.bot_data["settings"]
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    scheduler = context.application.bot_data.get("scheduler")
    if scheduler is None or not context.args or not context.args[0].isdigit():
        await send_text(update, "Usage: /cancel <job_id>")
        return
    ok = scheduler.cancel(int(context.args[0]))
    await send_text(update, f"Cancel requested for job #{context.args[0]}." if ok else f"Job #{context.args[0]} is not queued/running.")

async def searchstatus_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Deterministic provider-health report from the research cache DB. No LLM."""
    settings: Settings = context.application.bot_data["settings"]
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    def _read():
        import sqlite3 as _sq
        db = Path.home() / ".cache/local-ai/research-cache.db"
        if not db.exists():
            return None
        conn = _sq.connect(f"file:{db}?mode=ro", uri=True)
        try:
            providers = conn.execute("SELECT name, status, cooldown_until, failures, last_error FROM providers ORDER BY name").fetchall()
            cache = conn.execute("SELECT COUNT(*) FROM hybrid_cache").fetchone()[0]
        except Exception:
            providers, cache = [], 0
        conn.close()
        return providers, cache
    try:
        result = await asyncio.to_thread(_read)
    except Exception as exc:
        await send_text(update, f"Search status unavailable: {exc}")
        return
    if not result:
        await send_text(update, "Search status: no provider health data yet (no hybrid searches run).")
        return
    import time as _time
    lines = ["AI Factory - Search status"]
    for name, status, until, failures, err in result[0]:
        left = max(0, int(until) - int(_time.time())) if until else 0
        lines.append(f"- {name}: {status}" + (f" (cooldown {left}s)" if left else "") +
                     (f" · failures {failures}" if failures else "") +
                     (f" · {str(err)[:60]}" if err else ""))
    lines.append(f"- hybrid cache: {result[1]} entries")
    bench = Path.home() / "git-repos/elkhand/local-ai/benchmarks/last_results.json"
    if bench.exists():
        try:
            import json as _j
            d = _j.loads(bench.read_text())
            lines.append(f"- last benchmark: precision@5 {d.get('precision_at_5', '?')} · failures {d.get('failures', '?')}/{d.get('queries', '?')}")
        except Exception:
            pass
    await send_text(update, "\n".join(lines))


async def checkpoint_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Write an incremental .agent checkpoint for the current workdir. No LLM."""
    settings: Settings = context.application.bot_data["settings"]
    store: SessionStore = context.application.bot_data["session_store"]
    chat = update.effective_chat
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "tools"))
    try:
        from checkpoint import write_checkpoint
    except Exception as exc:
        await send_text(update, f"Checkpoint unavailable: {exc}")
        return
    workdir = Path(settings.codex_workdir)
    note = (context.args or [""])[0] if context.args else ""
    path = write_checkpoint(workdir, objective=note or "manual checkpoint",
                            session_id=store.get_thread_id(chat.id) if chat else None,
                            status="checkpoint")
    await send_text(update, f"Checkpoint written: {path}")


async def performance_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Deterministic performance dashboard: live Splash + scheduler state,
    plus historical benchmark numbers clearly labelled as such. No LLM."""
    settings: Settings = context.application.bot_data["settings"]
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    def _fetch():
        import json as _j, urllib.request as _u
        try:
            with _u.urlopen(settings.splash_status_url, timeout=5) as r:
                return _j.load(r)
        except Exception:
            return None
    data = await asyncio.to_thread(_fetch)
    lines = ["AI Factory - Performance"]
    if data:
        adm = data.get("admission", {})
        lines.append(f"LIVE: Splash {'ready' if data.get('ready') else 'not ready'} · thermal {data.get('thermal_state')} · "
                     f"memory {data.get('memory_pressure')} · waiting {adm.get('waiting')} · max context {data.get('maximum_context_tokens')}")
    else:
        lines.append("LIVE: Splash status unavailable")
    try:
        scheduler = context.application.bot_data.get("scheduler")
        if scheduler is not None:
            jobs = scheduler.list_jobs(5)
            lines.append(f"LIVE: recent jobs {len(jobs)} · heavy admission gate >{scheduler.HEAVY_UNCACHED_TOKENS} uncached tokens (max 1)")
    except Exception:
        pass
    warm = Path.home() / "git-repos/elkhand/local-ai/benchmarks/warm_cache_results.json"
    if warm.exists():
        try:
            import json as _j
            d = _j.loads(warm.read_text())
            for ctx, entry in d.items():
                cell = entry["cells"][0]
                lines.append(f"HISTORICAL warm {ctx}: TTFT {cell['ttft_s'][0]}s (cold prime {entry['prime']['ttft_s']}s)")
        except Exception:
            pass
    lines.append("HISTORICAL cold TTFT: 8K 13.0s · 32K 64.3s · 128K 322.7s (benchmarks/concurrency_results.json)")
    await send_text(update, "\n".join(lines))


async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Deterministic historical performance summary from analytics.db. No LLM."""
    settings: Settings = context.application.bot_data["settings"]
    if not authorized(settings, update):
        await send_text(update, "You are not authorized to use this bot.")
        return
    window = (context.args or ["24h"])[0]
    if window not in ("1h", "24h", "7d"):
        await send_text(update, "Usage: /report [1h|24h|7d]")
        return
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "tools"))
    try:
        from analytics import summary as _summary
        d = await asyncio.to_thread(_summary, window)
    except Exception as exc:
        await send_text(update, f"Analytics unavailable: {exc}")
        return
    await send_text(update,
        f"Performance report ({window})\n"
        f"samples: {d['samples']} · ready {d['ready_fraction']} · avg waiting {d['avg_waiting']} (max {d['max_waiting']})\n"
        f"thermal: {d['thermal_breakdown']}\nevents: {d['events']}\n"
        f"Note: {d['note']}")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logging.exception("Unhandled Telegram bot error", exc_info=context.error)

    if isinstance(update, Update) and update.effective_message is not None:
        try:
            await update.effective_message.reply_text(
                "Internal bot error.\n\n"
                f"{format_recovery_suggestions(1, str(context.error or ''))}"
            )
        except BadRequest:
            pass
