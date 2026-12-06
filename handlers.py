"""Обработчики сообщений: поиск музыки и скачивание медиа по ссылке."""
from __future__ import annotations

import asyncio
import html
import logging
import math
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    LinkPreviewOptions,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

import runtime
import storage
from config import BUILD, DOWNLOADS_DIR, MAX_UPLOAD_MB, OWNER_IDS
from downloader import (
    AUDIO_EXTS,
    SEMAPHORE as _semaphore,
    DownloadCancelled,
    DownloadError,
    Track,
    cobalt_services_report,
    download_audio,
    download_media,
    download_vk,
    download_x,
    fa_diagnose,
    is_music_link,
    is_soundcloud,
    is_vk,
    is_x,
    is_youtube,
    resolve_music_link_detailed,
    search,
    service_name,
    vk_diagnose,
    yt_diagnose,
)

log = logging.getLogger(__name__)
router = Router()

PAGE_SIZE = 8
SEARCH_LIMIT = 40  # ~5 страниц по 8 кнопок: оригинал обычно ниже каверов
SESSION_TTL = 30 * 60  # полчаса — потом меню считается устаревшим

NO_KB = InlineKeyboardMarkup(inline_keyboard=[])

# Активные скачивания: token → событие отмены. Кнопка «⏹ Остановить»
# появляется только у долгих загрузок, чтобы не мелькать зря.
_stop_jobs: dict[str, tuple[threading.Event, float]] = {}
_services_cache: tuple[float, str] | None = None
SERVICES_TTL = 5 * 60

URL_RE = re.compile(r"https?://[^\s<>\"']+")
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
VIDEO_EXTS = {".mp4", ".webm", ".mkv", ".mov", ".m4v", ".gif"}

START_TEXT = (
    "👋 <b>Привет! Я умею две вещи:</b>\n\n"
    "🎵 <b>Музыка</b> — пришли название трека или «исполнитель - название», "
    "я найду варианты (Hitmo, Zvyki, SoundCloud, YouTube) и пришлю mp3.\n\n"
    "📥 <b>Медиа по ссылке</b> — кинь ссылку на YouTube, TikTok, VK, Twitter/X, "
    "Instagram, Reddit, Rutube, Vimeo, SoundCloud, Pinterest, FurAffinity и "
    "многое другое — пришлю файл.\n\n"
    "🖼 <b>Посты X и VK с фото</b> — X: до 20 картинок, можно склеить их "
    "в одну ленту; VK: все фото поста приходят сразу, без склейки.\n\n"
    "💬 <b>В любом чате</b> — набери <code>@имя_бота</code> и ссылку или название трека, "
    "не добавляя меня в чат.\n\n"
    "🧩 <b>Сервисы</b> — кнопка ниже покажет всё, что умеет бот: какие сайты "
    "качаются через cobalt, а какие — своим путём.\n\n"
    "⚙️ <b>Настройки</b> — <code>/settings</code>: отправлять файлом без сжатия "
    "или обычно, оставлять ли ссылку на источник.\n\n"
    "Долгое скачивание можно прервать кнопкой «⏹ Остановить», она появляется "
    "под сообщением через несколько секунд.\n\n"
    "Лимит Telegram — 50 МБ на файл, поэтому видео автоматически ужимается по качеству."
)

HELP_TEXT = (
    "<b>Как пользоваться</b>\n\n"
    "• <code>девочка с дайвинчика</code> — поиск музыки\n"
    "• <code>https://www.tiktok.com/...</code> — скачать видео\n"
    "• <code>https://youtu.be/...</code> — видео или mp3 с YouTube\n"
    "• <code>instagram.com/p/...</code>, <code>reddit.com/r/...</code>, "
    "<code>rutube.ru/video/...</code>, <code>pinterest.com/pin/...</code> — сервисы\n"
    "• <code>https://vk.ru/video...</code> или <code>vk.ru/wall...</code> — видео "
    "и все фото из поста VK\n"
    "• <code>https://www.furaffinity.net/view/12345678/</code> — картинка с FurAffinity\n"
    "• <code>@имя_бота https://tiktok.com/...</code> — прямо в любом чате\n"
    "• <code>https://x.com/…/status/…</code> — до 20 фото и видео поста, "
    "с кнопками «склеить в ленту»/«все фото»\n"
    "• <code>/services</code> или кнопка «🧩 Сервисы» — все доступные сервисы\n"
    "• <code>/settings</code> или кнопка «⚙️ Настройки» — «как файл»/«обычно» "
    "и ссылка на источник\n"
    "• <code>/ping</code> — жив ли бот и доходят ли сообщения\n"
    "• <code>/id</code> — ваш Telegram ID (для приватного режима)\n"
    "• <code>/yt_debug https://youtu.be/...</code> — почему YouTube не качается\n"
    "• <code>/vk_debug https://vk.com/wall-...</code> — принял ли VK куки "
    "и видит ли фото в посте\n"
    "• <code>/fa_bind ссылка_на_работу прямая_ссылка_на_картинку</code> — "
    "если FurAffinity закрыт Cloudflare, привязать работу к файлу один раз\n"
    "• <code>/fa_unbind ссылка_на_работу</code> — удалить такую привязку\n\n"
    "YouTube качается напрямую (yt-dlp + cookies из COOKIES_FILE). VK и X —\n"
    "своим путём (без cobalt). Остальные сервисы сначала идут через cobalt, а\n"
    "если он не справился — через yt-dlp.\n"
    "Если сервис просит вход, добавьте COBALT_API (свой cobalt) или cookies.\n"
    "Ссылки на посты Telegram не поддерживаются: для них нужен юзербот.\n\n"
    "Если скачивание затянулось, под сообщением появится «⏹ Остановить» — "
    "нажмите её, чтобы прервать загрузку."
)


@dataclass
class SearchSession:
    user_id: int
    query: str
    tracks: list[Track]
    created_at: float


_sessions: dict[str, SearchSession] = {}


@dataclass
class XPost:
    """Скачанный пост X: файлы лежат в своей папке, пока пользователь выбирает."""

    user_id: int
    url: str
    folder: Path
    files: list[Path]
    info: dict
    created_at: float


X_POST_TTL = 60 * 60  # час на выбор «склеить» / «все фото»
_x_posts: dict[str, XPost] = {}
_x_busy: set[str] = set()


def _gc_x_posts() -> None:
    now = time.time()
    for token, post in list(_x_posts.items()):
        if now - post.created_at > X_POST_TTL:
            _drop_x_post(token)


def _new_x_post(user_id: int, url: str, folder: Path, files: list[Path], info: dict) -> str:
    _gc_x_posts()
    token = uuid.uuid4().hex[:10]
    _x_posts[token] = XPost(
        user_id=user_id,
        url=url,
        folder=folder,
        files=files,
        info=info,
        created_at=time.time(),
    )
    return token


def _drop_x_post(token: str) -> None:
    post = _x_posts.pop(token, None)
    _x_busy.discard(token)
    if post is not None:
        shutil.rmtree(post.folder, ignore_errors=True)



# ---------------------------------------------------------------- утилиты


def fmt_duration(seconds: int) -> str:
    if not seconds:
        return ""
    minutes, sec = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes}:{sec:02d}"


def safe_filename(name: str, ext: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return f"{cleaned[:120]}{ext}"


def _gc_sessions() -> None:
    now = time.time()
    for sid in [s for s, v in _sessions.items() if now - v.created_at > SESSION_TTL]:
        _sessions.pop(sid, None)


def _new_session(user_id: int, query: str, tracks: list[Track]) -> str:
    _gc_sessions()
    sid = uuid.uuid4().hex[:10]
    _sessions[sid] = SearchSession(user_id=user_id, query=query, tracks=tracks, created_at=time.time())
    return sid


def _track_label(track: Track, limit: int = 60) -> str:
    """«2:36 СТИНТ — Телепорт»: исполнитель виден сразу, название режется первым."""
    duration = fmt_duration(track.duration)
    title = " ".join(track.title.split())
    artist = " ".join((track.uploader or "").split())
    dur = f"{duration} " if duration else ""

    # у SoundCloud и Hitmo исполнитель часто уже внутри названия
    if not artist or artist.lower() in title.lower():
        text = f"{dur}{title}"
        if len(text) <= limit:
            return text
        return f"{dur}{title[: limit - len(dur) - 1]}…"

    head = f"{dur}{artist} — "
    if len(head) + len(title) <= limit:
        return head + title

    room = limit - len(head) - 1
    if room >= 12:
        return f"{head}{title[:room]}…"
    # очень длинный исполнитель — режем всю строку
    return f"{head}{title}"[: limit - 1] + "…"


def results_keyboard(sid: str, page: int, tracks: list[Track]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    start = page * PAGE_SIZE
    for offset, track in enumerate(tracks[start : start + PAGE_SIZE]):
        idx = start + offset
        kb.row(
            InlineKeyboardButton(
                text=_track_label(track),
                callback_data=f"tr:{sid}:{idx}",
            )
        )

    total_pages = max(1, (len(tracks) + PAGE_SIZE - 1) // PAGE_SIZE)
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="«", callback_data=f"pg:{sid}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(text="»", callback_data=f"pg:{sid}:{page + 1}"))
        kb.row(*nav)

    return kb.as_markup()


def _get_session(cb: CallbackQuery, sid: str) -> SearchSession | None:
    session = _sessions.get(sid)
    if not session or session.user_id != cb.from_user.id:
        return None
    return session


async def _cleanup_notice(target: Message, text: str) -> None:
    try:
        await target.edit_text(text, reply_markup=NO_KB)
    except Exception:  # noqa: BLE001 — сообщение могли удалить
        pass


def _start_job() -> tuple[str, threading.Event]:
    """Регистрирует скачивание и возвращает токен с событием отмены."""
    token = uuid.uuid4().hex[:12]
    event = threading.Event()
    now = time.time()
    for old, (_, created) in list(_stop_jobs.items()):
        if now - created > 2 * 60 * 60:
            _stop_jobs.pop(old, None)
    _stop_jobs[token] = (event, now)
    return token, event


def _finish_job(token: str) -> None:
    _stop_jobs.pop(token, None)


def _stop_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏹ Остановить", callback_data=f"stop:{token}")]
        ]
    )


async def _show_stop_button(
    status: Message,
    token: str,
    progress: "ProgressBar | None" = None,
    delay: float = 8.0,
) -> None:
    """Показывает кнопку отмены, только если скачивание затянулось."""
    await asyncio.sleep(delay)
    markup = _stop_kb(token)
    if progress is not None:
        # прогресс-бар перерисовывает текст — пусть сохраняет нашу кнопку
        progress.reply_markup = markup
    try:
        await status.edit_reply_markup(reply_markup=markup)
    except Exception:  # noqa: BLE001 — сообщение могли удалить
        pass


async def _services_text() -> str:
    """Список сервисов cobalt с небольшим кэшем, чтобы не дёргать инстанс."""
    global _services_cache
    now = time.time()
    if _services_cache and now - _services_cache[0] < SERVICES_TTL:
        return _services_cache[1]
    report = await asyncio.to_thread(cobalt_services_report)
    _services_cache = (now, report)
    return report


class ProgressBar:
    """Прогресс скачивания в сообщении «Скачиваю…».

    Обновляем текст не чаще раза в 2 секунды, чтобы не упереться в лимиты
    Telegram. ``update()`` вызывается из потока загрузки и только меняет числа.
    """

    BAR_LEN = 10

    def __init__(self, status: Message, header: str, interval: float = 2.0) -> None:
        self.status = status
        self.header = header
        self.interval = interval
        self.done = 0
        self.total: int | None = None
        self.reply_markup: InlineKeyboardMarkup | None = None
        self._stopped = False
        self._task = asyncio.create_task(self._run())

    def update(self, done: int, total: int | None) -> None:
        self.done = done
        # куски HLS/DASH отдают «свой» маленький total — берём максимальный,
        # иначе полоска прыгает с 6% на 100% и обратно
        if total and (self.total is None or total > self.total):
            self.total = total

    def _text(self) -> str:
        done_mb = f"{self.done / 1048576:.1f}".replace(".", ",")
        if not self.total:
            return f"{self.header}\n{done_mb} МБ"

        pct = min(99, int(self.done * 100 / self.total))
        filled = int(pct / 100 * self.BAR_LEN)
        bar = "▰" * filled + "▱" * (self.BAR_LEN - filled)
        total_mb = f"{self.total / 1048576:.1f}".replace(".", ",")
        return f"{self.header}\n{bar} {pct}%\n{done_mb} из {total_mb} МБ"

    async def _run(self) -> None:
        while not self._stopped:
            await asyncio.sleep(self.interval)
            if self._stopped or not self.done:
                continue
            try:
                kwargs = (
                    {"reply_markup": self.reply_markup}
                    if self.reply_markup is not None
                    else {}
                )
                await self.status.edit_text(self._text(), **kwargs)
            except Exception:  # noqa: BLE001 — «message is not modified» и подобное
                pass

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass


def _remember(message: Message, key: str, title: str) -> None:
    """Запоминает file_id, чтобы потом отдавать этот файл в inline-режиме."""
    kind = file_id = thumb = None
    if message.video:
        kind, file_id = "video", message.video.file_id
        thumb = message.video.thumbnail.file_id if message.video.thumbnail else None
    elif message.audio:
        kind, file_id = "audio", message.audio.file_id
        thumb = message.audio.thumbnail.file_id if message.audio.thumbnail else None
    elif message.document:
        kind, file_id = "document", message.document.file_id
    elif message.photo:
        kind, file_id = "photo", message.photo[-1].file_id

    if kind and file_id:
        storage.save_media(key, kind, file_id, title, thumb)


# ---------------------------------------------------------------- доставка файла


def _build_media(
    path: Path,
    caption: str,
    title: str,
    performer: str,
    duration: int | None,
    as_file: bool = False,
):
    """InputMedia для edit_media — им же статус превращается в готовый файл."""
    ext = path.suffix.lower()
    file = FSInputFile(path, filename=safe_filename(title, ext))
    if ext in AUDIO_EXTS:
        return InputMediaAudio(
            media=file, caption=caption, title=title, performer=performer or None, duration=duration
        ), file
    if as_file and ext in IMAGE_EXTS | VIDEO_EXTS:
        # «как файл»: Telegram не пережимает картинку/видео.
        return InputMediaDocument(media=file, caption=caption), file
    if ext in IMAGE_EXTS:
        return InputMediaPhoto(media=file, caption=caption), file
    if ext in VIDEO_EXTS:
        return InputMediaVideo(
            media=file, caption=caption, duration=duration, supports_streaming=True
        ), file
    return InputMediaDocument(media=file, caption=caption), file


async def _send_new(
    status: Message,
    path: Path,
    caption: str,
    title: str,
    performer: str,
    duration: int | None,
    as_file: bool = False,
) -> Message:
    ext = path.suffix.lower()
    file = FSInputFile(path, filename=safe_filename(title, ext))
    if ext in AUDIO_EXTS:
        return await status.answer_audio(
            audio=file, caption=caption, title=title, performer=performer or None, duration=duration
        )
    if as_file and ext in IMAGE_EXTS | VIDEO_EXTS:
        return await status.answer_document(document=file, caption=caption)
    if ext in IMAGE_EXTS:
        return await status.answer_photo(photo=file, caption=caption)
    if ext in VIDEO_EXTS:
        return await status.answer_video(
            video=file, caption=caption, duration=duration, supports_streaming=True
        )
    return await status.answer_document(document=file, caption=caption)


def _track_caption(title: str, performer: str) -> str:
    """Подпись у музыки — только исполнитель и название, без ссылки на источник."""
    parts = [html.escape(p.strip()) for p in (performer, title) if p and p.strip()]
    return " — ".join(parts)


def _media_caption(
    path: Path, title: str, performer: str, source_url: str, keep_source: bool = True
) -> str:
    if path.suffix.lower() in AUDIO_EXTS:
        return _track_caption(title, performer)
    if keep_source and source_url:
        return f'<a href="{html.escape(source_url)}">ссылка на источник</a>'
    return ""


async def deliver(
    status: Message,
    path: Path,
    info: dict,
    source_url: str,
    cache_key: str,
    fallback_title: str = "",
    fallback_performer: str = "",
    user_id: int | None = None,
) -> Message | None:
    """Как у cobold: сообщение «скачиваю» превращается в готовое медиа.

    Если Telegram не даёт отредактировать текстовое сообщение в медиа —
    отправляем файл отдельным сообщением, а статус удаляем.
    """
    ext = path.suffix.lower()
    title = (info.get("track") or info.get("title") or fallback_title or path.stem)[:180]
    performer = (info.get("artist") or info.get("uploader") or fallback_performer or "")[:120]
    duration = int(info.get("duration") or 0) or None
    settings = storage.get_settings(user_id)
    as_file = settings["send_as_file"]
    caption = _media_caption(
        path, title, performer, source_url, settings["keep_source"]
    )
    cache_title = f"{performer} - {title}" if performer else title

    media, _ = _build_media(path, caption, title, performer, duration, as_file)
    try:
        sent = await status.edit_media(media, reply_markup=NO_KB)
        _remember(sent, cache_key, cache_title)
        return sent
    except Exception as exc:  # noqa: BLE001
        log.warning("edit_media failed (%s), falling back to new message", exc)

    sent = await _send_new(
        status, path, caption, title, performer, duration, as_file
    )
    _remember(sent, cache_key, cache_title)
    try:
        await status.delete()
    except Exception:  # noqa: BLE001
        pass
    return sent


# ---------------------------------------------------------------- команды


@router.message(CommandStart(deep_link=True))
async def cmd_start_deep(message: Message, command: CommandObject) -> None:
    payload = (command.args or "").strip()
    if payload.startswith("dl_"):
        item = storage.pop_pending(payload[3:])
        if not item:
            await message.answer("Ссылка устарела — отправь её ещё раз.")
            return
        await handle_link(message, item["url"])
    elif payload.startswith("q_"):
        item = storage.pop_pending(payload[2:])
        if not item:
            await message.answer("Запрос устарел — напиши название трека ещё раз.")
            return
        await handle_music(message, item["query"])
    else:
        await cmd_start(message)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    await message.answer(START_TEXT, reply_markup=_start_kb())


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(HELP_TEXT)


@router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    """Показывает Telegram ID: его нужно вписать в OWNER_IDS."""
    user = message.from_user
    uid = user.id if user else 0
    lines = [f"🪪 Ваш Telegram ID: <code>{uid}</code>"]
    if not OWNER_IDS:
        lines.append(
            "\nЧтобы ботом пользовались только вы: Render → Environment → "
            f"добавить <code>OWNER_IDS={uid}</code> → Save → перезапуск."
        )
    elif uid in OWNER_IDS:
        lines.append("\n✅ Вы в списке OWNER_IDS — бот пускает только вас.")
    else:
        lines.append("\n⚠️ Вас нет в OWNER_IDS — бот вас не пустит.")
    await message.answer("\n".join(lines))


@router.message(Command("ping"))
async def cmd_ping(message: Message) -> None:
    """Жив ли бот, доходят ли апдейты и не копит ли их Telegram."""
    _gc_x_posts()
    stats = runtime.STATS
    lines = [
        "🫀 <b>Пинг</b>",
        f"Сборка: <code>{BUILD}</code>",
        f"Аптайм: <b>{runtime.human_age(runtime.uptime())}</b> "
        f"(старт {runtime.started_text()})",
        f"Последний апдейт: <b>{runtime.last_update_text()}</b>",
        f"Апдейтов: {stats['updates']} (сообщений {stats['messages']}, "
        f"кнопок {stats['callbacks']}, inline {stats['inline']}), "
        f"отказов по доступу: {stats['blocked']}",
        "",
    ]
    try:
        info = await message.bot.get_webhook_info()
        lines.append(
            f"Вебхук: <code>{html.escape(info.url)}</code>"
            if info.url
            else "Вебхук: не задан (long polling)"
        )
        lines.append(f"В очереди Telegram: {info.pending_update_count or 0}")
        if info.last_error_message:
            when = ""
            if info.last_error_date is not None:
                try:
                    when = f" ({runtime.human_age(time.time() - info.last_error_date.timestamp())} назад)"
                except AttributeError:
                    when = ""
            lines.append(
                f"⚠️ Последняя ошибка доставки{when}: "
                f"{html.escape(str(info.last_error_message)[:200])}"
            )
        else:
            lines.append("Ошибок доставки нет.")
    except Exception as exc:  # noqa: BLE001
        lines.append(f"Вебхук: не удалось узнать ({html.escape(str(exc)[:120])})")

    lines.append("")
    lines.append(
        "<i>Render free засыпает через ~15 минут без входящих запросов. "
        "Внешний пингер должен открывать /health каждые 5–10 минут; "
        "после сна первый ответ бывает с задержкой до минуты.</i>"
    )
    await message.answer("\n".join(lines))


@router.message(Command("services"))
async def cmd_services(message: Message) -> None:
    """Показывает все сервисы, которые умеет cobalt, и что включено в боте."""
    status = await message.answer("🧩 Собираю список сервисов…")
    try:
        text = await _services_text()
    except Exception as exc:  # noqa: BLE001
        log.exception("services report failed")
        await _cleanup_notice(status, f"❌ Не удалось получить список: {html.escape(str(exc)[:160])}")
        return
    try:
        await status.edit_text(text)
    except Exception:  # noqa: BLE001
        await message.answer(text)


@router.message(Command("settings"))
async def cmd_settings(message: Message) -> None:
    settings = storage.get_settings(message.from_user.id if message.from_user else None)
    await message.answer(
        _settings_text(settings), reply_markup=_settings_kb(settings)
    )


def _settings_text(settings: dict[str, bool]) -> str:
    send_as_file = settings.get("send_as_file")
    keep_source = settings.get("keep_source")
    return (
        "⚙️ <b>Настройки</b>\n\n"
        "📤 <b>Отправка:</b> "
        + ("как файл (без сжатия)" if send_as_file else "обычно")
        + "\n"
        "🔗 <b>Ссылка на источник:</b> "
        + ("да" if keep_source else "нет")
        + "\n\n"
        "<i>Нажмите на пункт, чтобы переключить. Настройки личные — "
        "у каждого пользователя свои.</i>"
    )


def _settings_kb(settings: dict[str, bool]) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=(
                "📤 Отправка: как файл (без сжатия)"
                if settings.get("send_as_file")
                else "📤 Отправка: обычно"
            ),
            callback_data="set:file",
        )
    )
    kb.row(
        InlineKeyboardButton(
            text=(
                "🔗 Ссылка на источник: да"
                if settings.get("keep_source")
                else "🔗 Ссылка на источник: нет"
            ),
            callback_data="set:src",
        )
    )
    kb.row(InlineKeyboardButton(text="✖️ Закрыть", callback_data="set:close"))
    return kb.as_markup()


@router.callback_query(F.data.startswith("set:"))
async def cb_settings(callback: CallbackQuery) -> None:
    action = (callback.data or "").split(":", 1)[1]
    user_id = callback.from_user.id if callback.from_user else None

    if action == "close":
        await callback.answer()
        try:
            await callback.message.delete()
        except Exception:  # noqa: BLE001 — сообщение могли уже удалить
            pass
        return

    if action == "menu":
        await callback.answer()
        settings = storage.get_settings(user_id)
        await callback.message.answer(
            _settings_text(settings), reply_markup=_settings_kb(settings)
        )
        return

    key = {"file": "send_as_file", "src": "keep_source"}.get(action)
    if key is None or user_id is None:
        await callback.answer()
        return

    value = storage.toggle_setting(user_id, key)
    settings = storage.get_settings(user_id)
    try:
        await callback.message.edit_text(
            _settings_text(settings), reply_markup=_settings_kb(settings)
        )
    except Exception as exc:  # noqa: BLE001 — «message is not modified» и т.п.
        log.debug("settings edit failed: %s", exc)
    await callback.answer("Включено" if value else "Выключено")


@router.message(Command("fa_debug"))
async def cmd_fa_debug(message: Message) -> None:
    """Диагностика FurAffinity: что серверу отдаёт Cloudflare и как прошёл вход."""
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or "furaffinity" not in parts[1].lower():
        await message.answer(
            "Пришлите ссылку на работу или картинку:\n"
            "<code>/fa_debug https://www.furaffinity.net/view/123456/</code>\n"
            "<code>/fa_debug https://d.furaffinity.net/art/…/…jpg</code>"
        )
        return
    status = await message.answer("🔎 Проверяю FurAffinity…")
    try:
        report = await asyncio.wait_for(fa_diagnose(parts[1].strip()), timeout=240)
    except asyncio.TimeoutError:
        report = "Не успел: FurAffinity отвечал дольше 240 секунд."
    except Exception as exc:  # noqa: BLE001
        report = f"{type(exc).__name__}: {exc}"
    text = html.escape(report)
    # Диагностика бывает длиннее лимита Telegram: режем по строкам и шлём
    # несколькими сообщениями, чтобы «Итог» в конце не потерялся.
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > 3800:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    chunks = chunks or [""]
    body = f"<pre>{chunks[0]}</pre>"
    try:
        await status.edit_text(body)
    except Exception:  # noqa: BLE001
        await message.answer(body)
    for chunk in chunks[1:]:
        await message.answer(f"<pre>{chunk}</pre>")


@router.message(Command("fa_bind"))
async def cmd_fa_bind(message: Message, command: CommandObject) -> None:
    """Привязать работу FA к прямой ссылке на файл, если CF не пускает к странице."""
    args = (command.args or "").split()
    if len(args) < 2:
        await message.answer(
            "Пришлите ссылку на работу и прямую ссылку на картинку через пробел:\n"
            "<code>/fa_bind https://www.furaffinity.net/view/67197390/ "
            "https://d.furaffinity.net/art/.../...png</code>\n\n"
            "Прямую ссылку берите в браузере: ПКМ по картинке → "
            "«Копировать адрес изображения»."
        )
        return
    work_url, image_url = args[0], args[1]
    if "furaffinity" not in work_url.lower() or "furaffinity" not in image_url.lower():
        await message.answer("Нужны две ссылки FurAffinity: работа и картинка.")
        return
    if not image_url.lower().startswith("http"):
        await message.answer("Вторая ссылка должна начинаться с http.")
        return
    storage.fa_bind_set(work_url, image_url)
    log.info("FA: привязал %s → %s", work_url[:70], image_url[:70])
    await message.answer(
        "✅ Готово. Теперь пришлите ссылку на работу — бот возьмёт "
        "сохранённую картинку, даже если Cloudflare не пускает к странице.\n"
        "Отменить: <code>/fa_unbind " + html.escape(work_url) + "</code>"
    )


@router.message(Command("fa_unbind"))
async def cmd_fa_unbind(message: Message, command: CommandObject) -> None:
    """Убрать привязку работы FurAffinity."""
    work_url = (command.args or "").strip()
    if not work_url:
        await message.answer(
            "Пришлите ссылку на работу, которую нужно отвязать:\n"
            "<code>/fa_unbind https://www.furaffinity.net/view/67197390/</code>\n"
            f"Сейчас привязано: {storage.fa_bind_count()}."
        )
        return
    removed = storage.fa_bind_delete(work_url)
    await message.answer("✅ Привязка удалена." if removed else "Такой привязки нет.")


@router.message(Command("vk_debug"))
async def cmd_vk_debug(message: Message) -> None:
    """Диагностика VK: приняты ли куки и что отдаёт страница поста."""
    parts = (message.text or "").split(maxsplit=1)
    url = parts[1].strip() if len(parts) > 1 else ""
    if not url or not is_vk(url):
        await message.answer(
            "Пришлите ссылку VK:\n"
            "<code>/vk_debug https://vk.com/wall-201163359_12398</code>"
        )
        return
    status = await message.answer("🔎 Проверяю VK: куки и страницу поста…")
    try:
        report = await asyncio.wait_for(
            asyncio.to_thread(vk_diagnose, url), timeout=150
        )
    except asyncio.TimeoutError:
        report = "Не успел: VK отвечал дольше 150 секунд."
    except Exception as exc:  # noqa: BLE001
        report = f"{type(exc).__name__}: ошибка диагностики"
        log.warning("vk_debug failed: %s", type(exc).__name__)
    body = f"<pre>{html.escape(report)[:3900]}</pre>"
    try:
        await status.edit_text(body)
    except Exception:  # noqa: BLE001 — сообщение могли удалить
        await message.answer(body)


@router.message(Command("yt_debug"))
async def cmd_yt_debug(message: Message) -> None:
    """Диагностика YouTube: какой player_client работает с IP сервера."""
    parts = (message.text or "").split(maxsplit=1)
    url = (
        parts[1].strip()
        if len(parts) > 1
        else "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    )
    if not is_youtube(url):
        await message.answer(
            "Пришлите ссылку YouTube:\n"
            "<code>/yt_debug https://youtu.be/...</code>"
        )
        return
    status = await message.answer("🔎 Проверяю YouTube: перебираю player_client…")
    try:
        report = await asyncio.wait_for(yt_diagnose(url), timeout=240)
    except asyncio.TimeoutError:
        report = "Не успел за 240 секунд: YouTube отвечал слишком долго."
    except Exception as exc:  # noqa: BLE001
        report = f"{type(exc).__name__}: {exc}"
    text = html.escape(report)
    # Диагностика бывает длиннее лимита Telegram: режем по строкам и шлём
    # несколькими сообщениями, чтобы «Итог» в конце не потерялся.
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > 3800:
            chunks.append(current)
            current = ""
        current += line
    if current:
        chunks.append(current)
    chunks = chunks or [""]
    body = f"<pre>{chunks[0]}</pre>"
    try:
        await status.edit_text(body)
    except Exception:  # noqa: BLE001
        await message.answer(body)
    for chunk in chunks[1:]:
        await message.answer(f"<pre>{chunk}</pre>")


def _start_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🎵 Найти музыку", callback_data="hint:music"))
    kb.row(InlineKeyboardButton(text="📥 Скачать по ссылке", callback_data="hint:link"))
    kb.row(InlineKeyboardButton(text="🧩 Сервисы", callback_data="svc:show"))
    kb.row(InlineKeyboardButton(text="⚙️ Настройки", callback_data="set:menu"))
    return kb.as_markup()


@router.callback_query(F.data == "svc:show")
async def cb_services(callback: CallbackQuery) -> None:
    await callback.answer("Собираю список…")
    try:
        text = await _services_text()
    except Exception as exc:  # noqa: BLE001
        log.exception("services report failed")
        await callback.message.answer(
            f"❌ Не удалось получить список сервисов: {html.escape(str(exc)[:160])}"
        )
        return
    await callback.message.answer(text)


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("stop:"))
async def cb_stop(callback: CallbackQuery) -> None:
    """Кнопка «⏹ Остановить»: поднимает событие, загрузчик сам прервётся."""
    token = (callback.data or "")[5:]
    job = _stop_jobs.get(token)
    if not job:
        await callback.answer("Это скачивание уже завершилось.", show_alert=False)
        return
    event, _ = job
    event.set()
    await callback.answer("Останавливаю…")
    try:
        await callback.message.edit_reply_markup(reply_markup=NO_KB)
    except Exception:  # noqa: BLE001
        pass


@router.callback_query(F.data.startswith("hint:"))
async def cb_hint(callback: CallbackQuery) -> None:
    if callback.data == "hint:music":
        await callback.answer("Просто напиши название трека 🙂", show_alert=True)
    else:
        await callback.answer("Кинь ссылку на видео — TikTok, VK, X и т.д.", show_alert=True)


# ---------------------------------------------------------------- текст


@router.message(F.text)
async def on_text(message: Message) -> None:
    text = (message.text or "").strip()
    if not text or text.startswith("/") or message.from_user is None:
        return

    # сообщение, отправленное через inline-бота (наш же плейсхолдер «Скачиваю…»),
    # нельзя принимать за поисковый запрос
    if message.via_bot is not None:
        return

    match = URL_RE.search(text)
    if match:
        url = match.group(0).rstrip(".,;:!?)\"'»]")
        if is_music_link(url):
            await handle_music_link(message, url)
        else:
            await handle_link(message, url)
        return

    await handle_music(message, text)


async def handle_audio_link(message: Message, url: str) -> None:
    """Прямая ссылка на аудиосервис (SoundCloud): сразу качаем mp3."""
    track = Track(
        provider="sc",
        video_id="",
        url=url,
        title="SoundCloud",
        uploader="",
    )
    await download_track(
        message, track, message.from_user.id if message.from_user else None
    )


async def handle_music_link(message: Message, url: str) -> None:
    """Spotify/Apple Music/Яндекс.Музыка → ищем трек по «исполнитель название»."""
    status = await message.answer("🔗 Разбираю ссылку…")
    query, reason = await resolve_music_link_detailed(url)
    if not query:
        service = service_name(url)
        hint = f"\nПричина: {html.escape(reason[:160])}" if reason else ""
        await _cleanup_notice(
            status,
            f"❌ {service}: не удалось разобрать ссылку.{hint}\n"
            "Напишите «исполнитель - название» текстом — найду вручную.",
        )
        return
    await handle_music(message, query, status=status)


# ---------------------------------------------------------------- музыка


async def handle_music(message: Message, query: str, status: Message | None = None) -> None:
    if len(query) < 2:
        await message.answer("Слишком короткий запрос — напишите хотя бы пару слов.")
        return
    query = query[:300]

    if status is None:
        status = await message.answer(f"🔎 Ищу «{html.escape(query)}»…")
    else:
        try:
            await status.edit_text(f"🔎 Ищу «{html.escape(query)}»…")
        except Exception:  # noqa: BLE001
            pass

    try:
        tracks = await search(query, limit=SEARCH_LIMIT)
    except Exception:  # noqa: BLE001
        log.exception("search failed: %s", query)
        await _cleanup_notice(status, "❌ Поиск сломался. Попробуйте ещё раз.")
        return

    if not tracks:
        await _cleanup_notice(status, "Ничего не нашлось. Попробуйте другой запрос.")
        return

    sid = _new_session(message.from_user.id, query, tracks)
    text = (
        f"🎵 <b>Аудиозаписи по запросу «{html.escape(query)}»</b>\n"
        "<i>Нажмите на трек — пришлю mp3.</i>"
    )
    try:
        await status.edit_text(text, reply_markup=results_keyboard(sid, 0, tracks))
    except Exception:  # noqa: BLE001
        await message.answer(text, reply_markup=results_keyboard(sid, 0, tracks))


async def download_track(
    message: Message, track: Track, user_id: int | None = None
) -> None:
    status = await message.answer(f"⬇️ Качаю «{html.escape(track.title)}»…")

    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(dir=DOWNLOADS_DIR))
    progress = ProgressBar(status, f"⬇️ Качаю «{html.escape(track.title)}»")
    token, cancel = _start_job()
    stop_task = asyncio.create_task(_show_stop_button(status, token, progress))
    try:
        error_text: str | None = None
        try:
            async with _semaphore:
                path, info = await asyncio.wait_for(
                    download_audio(
                        track, tmp_dir, on_progress=progress.update, cancel=cancel
                    ),
                    timeout=240,
                )
        except DownloadCancelled:
            error_text = "⏹ Остановлено."
        except DownloadError as exc:
            error_text = f"❌ {html.escape(str(exc))}"
        except asyncio.TimeoutError:
            error_text = "❌ Слишком долго. Попробуйте другой трек."
        except Exception:  # noqa: BLE001
            log.exception("track download failed: %s", track.url)
            error_text = "❌ Не получилось скачать трек."
        finally:
            await progress.stop()

        if error_text:
            await _cleanup_notice(status, error_text)
            return

        size_mb = path.stat().st_size / (1024 * 1024)
        if size_mb > MAX_UPLOAD_MB:
            raise DownloadError(f"Файл {size_mb:.0f} МБ — больше лимита Telegram.")

        await deliver(
            status,
            path,
            info,
            track.url,
            storage.normalize_url(track.url),
            fallback_title=track.title,
            fallback_performer=track.uploader,
            user_id=user_id,
        )
    except DownloadError as exc:
        await _cleanup_notice(status, f"❌ {html.escape(str(exc))}")
    except Exception:  # noqa: BLE001
        log.exception("track send failed: %s", track.url)
        await _cleanup_notice(status, "❌ Не получилось отправить трек.")
    finally:
        stop_task.cancel()
        _finish_job(token)
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.callback_query(F.data.startswith("pg:"))
async def cb_page(callback: CallbackQuery) -> None:
    _, sid, raw_page = callback.data.split(":", 2)
    session = _get_session(callback, sid)
    if not session:
        await callback.answer("Это меню устарело — отправьте запрос заново.", show_alert=True)
        return

    page = int(raw_page)
    try:
        await callback.message.edit_reply_markup(
            reply_markup=results_keyboard(sid, page, session.tracks)
        )
    except Exception:  # noqa: BLE001 — «message is not modified» и подобное
        pass
    await callback.answer()


@router.callback_query(F.data.startswith("tr:"))
async def cb_track(callback: CallbackQuery) -> None:
    _, sid, raw_idx = callback.data.split(":", 2)
    session = _get_session(callback, sid)
    if not session:
        await callback.answer("Это меню устарело — отправьте запрос заново.", show_alert=True)
        return

    idx = int(raw_idx)
    if idx >= len(session.tracks):
        await callback.answer("Трек не найден.", show_alert=True)
        return

    await callback.answer("Качаю…")
    await download_track(
        callback.message,
        session.tracks[idx],
        callback.from_user.id if callback.from_user else None,
    )


# ---------------------------------------------------------------- медиа по ссылке


async def _fa_preview(status: Message, url: str, detail: str) -> None:
    """FurAffinity закрыт Cloudflare — просим Telegram показать картинку.

    Сервер Telegram FurAffinity пускает, поэтому ссылку можно отдать ему:
    `sendPhoto` с URL скачивает файл на стороне Telegram, а не на Render.
    Если и это не выйдет — остаётся большое превью ссылки.
    """
    text = (
        f"🖼 {html.escape(detail)}\n"
        "Картинку загрузил сервер Telegram — сохранить можно из неё."
    )
    try:
        await status.answer_photo(photo=url, caption=text)
        try:
            await status.delete()
        except Exception:  # noqa: BLE001 — сообщение могли удалить
            pass
        return
    except Exception:  # noqa: BLE001
        log.debug("FurAffinity: sendPhoto по URL не сработал", exc_info=True)

    text = f"🖼 {html.escape(detail)}\nПревью ниже подгружает сам Telegram."
    try:
        await status.edit_text(
            text,
            link_preview_options=LinkPreviewOptions(
                url=url, prefer_large_media=True, show_above_text=False
            ),
        )
        return
    except Exception:  # noqa: BLE001
        log.debug("FurAffinity: превью не отправилось", exc_info=True)
    await _cleanup_notice(status, text)


# ---------------------------------------------------------------- X (Twitter)


X_COLLAGE_MAX = 20
# Шире Telegram не примет картинку, поэтому лента ужимается по высоте.
X_COLLAGE_MAX_WIDTH = 10_000


def _x_menu_kb(token: str, photos: int, videos: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if photos >= 2:
        kb.row(
            InlineKeyboardButton(
                text=f"🖼 Склеить все фото в одно ({photos})",
                callback_data=f"xp:{token}:col",
            )
        )
    if photos:
        kb.row(
            InlineKeyboardButton(
                text=f"📎 Скачать все фото ({photos})",
                callback_data=f"xp:{token}:all",
            )
        )
    if videos:
        kb.row(
            InlineKeyboardButton(
                text=f"🎬 Скачать видео ({videos})",
                callback_data=f"xp:{token}:vid",
            )
        )
    kb.row(InlineKeyboardButton(text="✖️ Закрыть", callback_data=f"xp:{token}:close"))
    return kb.as_markup()


def _x_panel_size(path: Path) -> tuple[int, int] | None:
    """Размер картинки с учётом EXIF-поворота (читается только заголовок)."""
    try:
        from PIL import Image

        with Image.open(path) as src:
            width, height = src.size
            try:
                orientation = int(src.getexif().get(274, 1) or 1)
            except Exception:  # noqa: BLE001
                orientation = 1
    except Exception as exc:  # noqa: BLE001 — одно битое фото не отменяет всё
        log.warning("склейка: пропускаю %s (%s)", path, exc)
        return None
    if orientation in (5, 6, 7, 8):
        width, height = height, width
    if width <= 0 or height <= 0:
        return None
    return width, height


def _collage_sync(files: list[Path], dest: Path, layout: str | None = None) -> Path:
    """Склеивает до 20 фото в одну ленту без промежутков (Pillow, в потоке).

    Так собирают работу, которую автор разрезал на панели для поста X:
    панели прижаты друг к другу, слева направо. `layout` больше не влияет
    на результат — оставлен, чтобы старые меню продолжали работать.
    """
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:  # noqa: F841
        raise DownloadError(
            "Для склейки нужен Pillow — в образе он ставится из requirements.txt."
        ) from None

    files = files[:X_COLLAGE_MAX]
    panels: list[tuple[Path, tuple[int, int]]] = []
    for file in files:
        size = _x_panel_size(file)
        if size is not None:
            panels.append((file, size))
    if not panels:
        raise DownloadError("Не удалось прочитать картинки для склейки.")

    count = len(panels)
    height = 1000 if count <= 4 else 800 if count <= 9 else 680
    widths = [max(1, round(w * height / h)) for _, (w, h) in panels]
    if sum(widths) > X_COLLAGE_MAX_WIDTH:
        height = max(1, height * X_COLLAGE_MAX_WIDTH // sum(widths))
        widths = [max(1, round(w * height / h)) for _, (w, h) in panels]

    canvas = Image.new("RGB", (max(1, sum(widths)), height), (255, 255, 255))
    x = 0
    for (file, _size), width in zip(panels, widths):
        try:
            with Image.open(file) as src:
                img = ImageOps.exif_transpose(src).convert("RGB")
                if img.size != (width, height):
                    img = img.resize((width, height), Image.LANCZOS)
                canvas.paste(img, (x, 0))
        except Exception as exc:  # noqa: BLE001 — панель пропускаем, лента остаётся
            log.warning("склейка: не вставилась %s (%s)", file, exc)
            continue
        x += width

    if x <= 0:
        raise DownloadError("Не удалось прочитать картинки для склейки.")
    if x < canvas.width:  # если панель выпала, убираем белый хвост
        canvas = canvas.crop((0, 0, x, height))

    # держим файл в пределах лимита фото Telegram (10 МБ): сначала качество,
    # потом уже размер полотна
    limit = 9 * 1024 * 1024
    quality = 88
    canvas.save(dest, "JPEG", quality=quality, optimize=True, progressive=True)
    while dest.stat().st_size > limit and quality > 72:
        quality -= 6
        canvas.save(dest, "JPEG", quality=quality, optimize=True, progressive=True)
    while dest.stat().st_size > limit and canvas.width > 1200:
        canvas = canvas.resize(
            (int(canvas.width * 0.8), int(canvas.height * 0.8)), Image.LANCZOS
        )
        canvas.save(dest, "JPEG", quality=82, optimize=True, progressive=True)
    return dest


def _x_caption(post: "XPost", keep_source: bool) -> str:
    if not keep_source:
        return ""
    return f'<a href="{html.escape(post.url)}">ссылка на источник</a>'


async def _send_photos(
    status: Message, images: list[Path], caption: str, as_file: bool
) -> None:
    """Все фото поста: альбомами по 10 (или документами при «как файл»)."""
    used_caption = False
    pending = list(images)

    if not as_file:
        # у фото в Telegram лимит 10 МБ, у документа — 50: крупные шлём файлом
        big = [p for p in pending if p.stat().st_size > 9 * 1024 * 1024]
        if big:
            pending = [p for p in pending if p not in big]
            for path in big:
                await status.answer_document(
                    document=FSInputFile(path, filename=safe_filename(path.stem, path.suffix)),
                    caption=None if used_caption else caption,
                )
                used_caption = True

    for start in range(0, len(pending), 10):
        chunk = pending[start : start + 10]
        chunk_caption = None if used_caption else caption
        if as_file:
            for index, path in enumerate(chunk):
                await status.answer_document(
                    document=FSInputFile(path, filename=safe_filename(path.stem, path.suffix)),
                    caption=chunk_caption if index == 0 else None,
                )
            used_caption = True
            continue
        if len(chunk) == 1:
            await status.answer_photo(
                photo=FSInputFile(chunk[0], filename=safe_filename(chunk[0].stem, chunk[0].suffix)),
                caption=chunk_caption,
            )
            used_caption = True
            continue
        await status.answer_media_group(
            [
                InputMediaPhoto(
                    media=FSInputFile(p, filename=safe_filename(p.stem, p.suffix)),
                    caption=chunk_caption if index == 0 else None,
                )
                for index, p in enumerate(chunk)
            ]
        )
        used_caption = True


async def handle_x(message: Message, url: str) -> None:
    """Пост X: качаем всё и предлагаем «склеить фото» или «скачать все»."""
    status = await message.answer("⬇️ Скачиваю пост X…")
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(dir=DOWNLOADS_DIR))
    progress = ProgressBar(status, "⬇️ Скачиваю пост X…")
    token, cancel = _start_job()
    stop_task = asyncio.create_task(_show_stop_button(status, token, progress))
    keep = False
    user_id = message.from_user.id if message.from_user else None
    try:
        try:
            async with _semaphore:
                files, info = await asyncio.wait_for(
                    download_x(url, tmp_dir, on_progress=progress.update, cancel=cancel),
                    timeout=300,
                )
        except DownloadCancelled:
            await _cleanup_notice(status, "⏹ Остановлено.")
            return
        except DownloadError as exc:
            await _cleanup_notice(status, f"❌ {html.escape(str(exc))}")
            return
        except asyncio.TimeoutError:
            await _cleanup_notice(status, "❌ X отвечал слишком долго. Попробуйте ещё раз.")
            return
        except Exception:  # noqa: BLE001
            log.exception("X download failed: %s", url)
            await _cleanup_notice(status, "❌ Не получилось скачать пост X.")
            return
        finally:
            await progress.stop()

        images = [p for p in files if p.suffix.lower() in IMAGE_EXTS]
        videos = [p for p in files if p.suffix.lower() in VIDEO_EXTS]

        if len(files) == 1:
            path = files[0]
            size_mb = path.stat().st_size / (1024 * 1024)
            if size_mb > MAX_UPLOAD_MB:
                await _cleanup_notice(
                    status,
                    f"❌ Файл {size_mb:.0f} МБ — больше лимита Telegram "
                    f"({MAX_UPLOAD_MB} МБ).",
                )
                return
            await deliver(
                status,
                path,
                info,
                url,
                storage.normalize_url(url),
                user_id=user_id,
            )
            return

        xid = _new_x_post(user_id or 0, url, tmp_dir, files, info)
        keep = True
        title = " ".join(str(info.get("title") or "").split())[:160]
        counts = f"Фото: <b>{len(images)}</b>"
        if videos:
            counts += f", видео: <b>{len(videos)}</b>"
        body = "🖼 <b>Пост X скачан</b>\n"
        if title:
            body += f"<i>{html.escape(title)}</i>\n"
        body += f"{counts}\n\nСклеить все фото в одну ленту или скачать по отдельности?"
        try:
            await status.edit_text(
                body, reply_markup=_x_menu_kb(xid, len(images), len(videos))
            )
        except Exception:  # noqa: BLE001
            await message.answer(
                body, reply_markup=_x_menu_kb(xid, len(images), len(videos))
            )
    finally:
        stop_task.cancel()
        _finish_job(token)
        if not keep:
            shutil.rmtree(tmp_dir, ignore_errors=True)


@router.callback_query(F.data.startswith("xp:"))
async def cb_x_post(callback: CallbackQuery) -> None:
    """Меню под постом X: склейка, все фото, видео, закрыть."""
    try:
        _, token, action = (callback.data or "").split(":", 2)
    except ValueError:
        await callback.answer()
        return

    post = _x_posts.get(token)
    user_id = callback.from_user.id if callback.from_user else 0
    if not post or post.user_id != user_id:
        await callback.answer("Меню устарело — пришлите ссылку заново.", show_alert=True)
        return

    status = callback.message
    if action == "close":
        if status is not None:
            try:
                await status.delete()
            except Exception:  # noqa: BLE001
                pass
        _drop_x_post(token)
        await callback.answer()
        return

    if token in _x_busy:
        await callback.answer("Уже отправляю…")
        return

    _x_busy.add(token)
    await callback.answer("Отправляю…")
    settings = storage.get_settings(post.user_id)
    images = [p for p in post.files if p.suffix.lower() in IMAGE_EXTS]
    videos = [p for p in post.files if p.suffix.lower() in VIDEO_EXTS]
    caption = _x_caption(post, settings["keep_source"])

    try:
        if status is None:
            return
        if action in {"col", "row"}:  # row — старое меню, теперь та же лента
            dest = post.folder / "collage.jpg"
            try:
                await asyncio.to_thread(_collage_sync, images, dest)
            except Exception as exc:  # noqa: BLE001
                log.exception("X: склейка не удалась")
                await status.answer(f"❌ Не получилось склеить: {html.escape(str(exc)[:160])}")
                return
            send_as_file = settings["send_as_file"]
            if not send_as_file:
                try:
                    from PIL import Image

                    with Image.open(dest) as img:
                        # Telegram photo: сумма сторон и соотношение ограничены
                        ratio = max(img.width, img.height) / max(min(img.width, img.height), 1)
                        if img.width + img.height > 10000 or ratio > 20:
                            send_as_file = True
                except Exception:  # noqa: BLE001
                    pass
            try:
                sent = await _send_new(
                    status,
                    dest,
                    caption,
                    "Коллаж",
                    post.info.get("uploader") or "",
                    None,
                    send_as_file,
                )
            except Exception:
                if not send_as_file:
                    log.warning("X: отправка коллажа фото не удалась, пробую файлом", exc_info=True)
                    sent = await _send_new(
                        status,
                        dest,
                        caption,
                        "Коллаж",
                        post.info.get("uploader") or "",
                        None,
                        True,
                    )
                else:
                    raise
            _remember(sent, f"{storage.normalize_url(post.url)}#collage", "Коллаж")
        else:
            if action == "all" and images:
                await _send_photos(status, images, caption, settings["send_as_file"])
            if action in {"all", "vid"} and videos:
                for index, path in enumerate(videos):
                    await status.answer_video(
                        video=FSInputFile(path, filename=safe_filename(path.stem, path.suffix)),
                        caption=caption if index == 0 else None,
                        supports_streaming=True,
                    )
        try:
            await status.edit_text("✅ Готово.")
        except Exception:  # noqa: BLE001 — сообщение могли удалить
            pass
    except Exception:  # noqa: BLE001
        log.exception("X: не удалось отправить файлы поста")
        if status is not None:
            try:
                await status.answer("❌ Не получилось отправить файлы — пришлите ссылку заново.")
            except Exception:  # noqa: BLE001
                pass
    finally:
        _drop_x_post(token)


async def handle_vk(message: Message, url: str) -> None:
    """Пост VK: отдаём все фото сразу альбомами — без склейки, как в X."""
    status = await message.answer("⬇️ Скачиваю пост VK…")
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(dir=DOWNLOADS_DIR))
    progress = ProgressBar(status, "⬇️ Скачиваю пост VK…")
    token, cancel = _start_job()
    stop_task = asyncio.create_task(_show_stop_button(status, token, progress))
    user_id = message.from_user.id if message.from_user else None
    try:
        try:
            async with _semaphore:
                files, info = await asyncio.wait_for(
                    download_vk(url, tmp_dir, on_progress=progress.update, cancel=cancel),
                    timeout=600,
                )
        except DownloadCancelled:
            await _cleanup_notice(status, "⏹ Остановлено.")
            return
        except DownloadError as exc:
            await _cleanup_notice(status, f"❌ {html.escape(str(exc))}")
            return
        except asyncio.TimeoutError:
            await _cleanup_notice(status, "❌ VK отвечал слишком долго. Попробуйте ещё раз.")
            return
        except Exception:  # noqa: BLE001
            log.exception("VK download failed: %s", url)
            await _cleanup_notice(status, "❌ Не получилось скачать пост VK.")
            return
        finally:
            await progress.stop()

        images = [p for p in files if p.suffix.lower() in IMAGE_EXTS]
        videos = [p for p in files if p.suffix.lower() in VIDEO_EXTS]

        if len(files) == 1:
            path = files[0]
            size_mb = path.stat().st_size / (1024 * 1024)
            if size_mb > MAX_UPLOAD_MB:
                await _cleanup_notice(
                    status,
                    f"❌ Файл {size_mb:.0f} МБ — больше лимита Telegram "
                    f"({MAX_UPLOAD_MB} МБ).",
                )
                return
            await deliver(
                status,
                path,
                info,
                url,
                storage.normalize_url(url),
                user_id=user_id,
            )
            return

        if not files:
            await _cleanup_notice(status, "❌ В посте не нашлось медиа.")
            return

        settings = storage.get_settings(user_id)
        caption = ""
        if settings["keep_source"]:
            caption = f'<a href="{html.escape(url)}">ссылка на источник</a>'
        if images:
            await _send_photos(status, images, caption, settings["send_as_file"])
        for path in videos:
            await status.answer_video(
                video=FSInputFile(path, filename=safe_filename(path.stem, path.suffix)),
                supports_streaming=True,
            )
        try:
            await status.edit_text("✅ Готово.")
        except Exception:  # noqa: BLE001 — сообщение могли удалить
            pass
    finally:
        stop_task.cancel()
        _finish_job(token)
        shutil.rmtree(tmp_dir, ignore_errors=True)


async def handle_link(message: Message, url: str) -> None:
    if any(host in url for host in ("t.me/", "telegram.me/", "telegram.dog/")):
        await message.answer(
            "Ссылки на посты Telegram я не открываю: для этого нужен юзербот "
            "с доступом к аккаунту, а это отдельная история.\n"
            "Пришлите прямую ссылку на видео (TikTok, VK, X и т.д.)."
        )
        return

    # SoundCloud — аудиосервис: страницы с видео у него нет, поэтому ссылку
    # сразу качаем в mp3, а не гоняем через «видео»-путь с выбором форматов.
    if is_soundcloud(url):
        await handle_audio_link(message, url)
        return

    # X: свой путь — посты с несколькими фото получают меню «склеить/все»
    if is_x(url):
        await handle_x(message, url)
        return

    # VK: посты с фото — все фото сразу альбомами, без склейки
    if is_vk(url):
        await handle_vk(message, url)
        return

    # FurAffinity: если работа привязана к прямой ссылке, качаем файл напрямую,
    # минуя страницу, которую может резать Cloudflare. В подписи остаётся та
    # ссылка на работу, которую прислал пользователь.
    bound_image = storage.fa_bind_get(url) if "furaffinity" in url.lower() else None
    download_url = bound_image or url

    status = await message.answer("⬇️ Скачиваю…")
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(dir=DOWNLOADS_DIR))
    progress = ProgressBar(status, "⬇️ Скачиваю…")
    token, cancel = _start_job()
    stop_task = asyncio.create_task(_show_stop_button(status, token, progress))

    try:
        error_text: str | None = None
        preview_url: str | None = None
        try:
            async with _semaphore:
                path, info = await asyncio.wait_for(
                    download_media(
                        download_url, tmp_dir, on_progress=progress.update, cancel=cancel
                    ),
                    timeout=600,
                )
        except DownloadCancelled:
            error_text = "⏹ Остановлено."
        except DownloadError as exc:
            # FA: файл не отдался, но ссылка на картинку есть — превью
            # подтянет сам Telegram, его краулер FurAffinity пускает
            preview_url = getattr(exc, "image_url", None)
            error_text = f"❌ {html.escape(str(exc))}"
        except asyncio.TimeoutError:
            error_text = "❌ Скачивание зависло. Попробуйте ещё раз."
        except Exception:  # noqa: BLE001
            log.exception("media download failed: %s", url)
            error_text = "❌ Не получилось скачать. Проверьте ссылку."
        finally:
            await progress.stop()

        if preview_url:
            await _fa_preview(status, preview_url, error_text or "")
            return
        if error_text:
            await _cleanup_notice(status, error_text)
            return

        size_mb = path.stat().st_size / (1024 * 1024)
        if size_mb > MAX_UPLOAD_MB:
            raise DownloadError(
                f"Файл {size_mb:.0f} МБ — больше лимита Telegram ({MAX_UPLOAD_MB} МБ)."
            )

        await deliver(
            status,
            path,
            info,
            url,
            storage.normalize_url(url),
            user_id=message.from_user.id if message.from_user else None,
        )
    except DownloadError as exc:
        await _cleanup_notice(status, f"❌ {html.escape(str(exc))}")
    except Exception:  # noqa: BLE001
        log.exception("media send failed: %s", url)
        await _cleanup_notice(status, "❌ Не получилось отправить файл.")
    finally:
        stop_task.cancel()
        _finish_job(token)
        shutil.rmtree(tmp_dir, ignore_errors=True)
