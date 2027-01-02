"""Cloud Telegram Channel Uploader (Telethon StringSession).

Uploads merged 1-5 MP3 audiobooks from:
    My Drive > worker1 > HI_Merge_Audio > Telegram > <Novel>/*.mp3
directly to your Telegram channel (e.g. Novel Explainer Hub: -1003898711647)
matching your exact caption/hashtag + playlist summary format.

Supports files up to 2 GB via Telethon StringSession (no 50 MB Bot API limit).
Required GitHub Repository Secrets:
- TG_API_ID         (integer from https://my.telegram.org)
- TG_API_HASH       (hash from https://my.telegram.org)
- TG_SESSION_STRING (from ~/telegram_shared/tg_session_string.txt)
- TG_CHANNEL_ID     (optional override, defaults to -1003898711647)
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from googleapiclient.http import MediaIoBaseDownload

log = logging.getLogger("drive-tts")

FOLDER_MIME = "application/vnd.google-apps.folder"
DEFAULT_TG_CHANNEL_ID = -1003898711647  # Novel Explainer Hub
_RE_ALNUM = re.compile(r"[A-Za-z0-9]+")
_RE_CH_TAG = re.compile(r"\(((?:ch|chapter|ep)[^)]+)\)", flags=re.I)


def make_novel_hashtag(novel_name: str) -> str:
    """Exact hashtag helper ported from telegram_sender/sender_web.py."""
    tokens = _RE_ALNUM.findall(_RE_CH_TAG.sub(" ", str(novel_name or "")))
    if not tokens:
        return "#Novel_Audio"
    body = "_".join(tokens)
    if not body[0].isalpha():
        body = f"N_{body}"
    return f"#{body[:200]}"


def build_channel_link(entity: Any, chat_id: int, msg_id: int) -> str:
    """Exact message link builder ported from sender_web.py."""
    username = getattr(entity, "username", None)
    if username:
        return f"https://t.me/{username}/{msg_id}"
    ent_id = getattr(entity, "id", None)
    if ent_id:
        clean_id = str(abs(int(ent_id)))
    else:
        s = str(abs(int(chat_id)))
        clean_id = s[3:] if s.startswith("100") else s
    return f"https://t.me/c/{clean_id}/{msg_id}"


def _parse_range_from_files(file_names: List[str]) -> Tuple[int, int]:
    nums: List[int] = []
    for name in file_names:
        found = [int(n) for n in re.findall(r"\d+", os.path.splitext(name)[0])]
        nums.extend(found[:2] if len(found) >= 2 else found[:1])
    if not nums:
        return (1, len(file_names))
    return (min(nums), max(nums))


def _download_drive_audio(service, file_id: str, dest_path: Path, retry: Callable) -> None:
    def _dl() -> bytes:
        req = service.files().get_media(fileId=file_id, supportsAllDrives=True)
        buf = io.BytesIO()
        dl = MediaIoBaseDownload(buf, req)
        done = False
        while not done:
            _, done = dl.next_chunk()
        return buf.getvalue()

    dest_path.write_bytes(retry(_dl, f"download({dest_path.name})"))


def _get_tg_config() -> Tuple[int, str, str, int]:
    api_id_raw = os.environ.get("TG_API_ID", "").strip()
    api_hash = os.environ.get("TG_API_HASH", "").strip()
    session_str = os.environ.get("TG_SESSION_STRING", "").strip()
    chan_raw = os.environ.get("TG_CHANNEL_ID", "").strip()

    missing = []
    if not api_id_raw:
        missing.append("TG_API_ID")
    if not api_hash:
        missing.append("TG_API_HASH")
    if not session_str:
        missing.append("TG_SESSION_STRING")
    if missing:
        raise RuntimeError(
            "Missing Telegram GitHub Secrets: " + ", ".join(missing)
            + ". Add them under GitHub Repo -> Settings -> Secrets and variables -> Actions."
        )

    channel_id = int(chan_raw) if chan_raw else DEFAULT_TG_CHANNEL_ID
    return int(api_id_raw), api_hash, session_str, channel_id


async def _upload_all_async(
    service,
    worker_root_id: str,
    target_folder: str,
    helpers: dict,
    api_id: int,
    api_hash: str,
    session_str: str,
    channel_id: int,
) -> Dict[str, Any]:
    from telethon import TelegramClient
    from telethon.errors import FloodWaitError
    from telethon.sessions import StringSession
    from telethon.tl.types import DocumentAttributeAudio

    list_children = helpers["list_children"]
    natural_sort_key = helpers["natural_sort_key"]
    retry = helpers["drive_call_with_retry"]
    find_or_create = helpers["find_or_create_subfolder"]

    cache: Dict[Tuple[str, str], str] = {}
    merge_root_id = find_or_create(service, worker_root_id, "HI_Merge_Audio", cache)
    tg_dir_id = find_or_create(service, merge_root_id, "Telegram", cache)

    tf_norm = (target_folder or "all").strip().lower()
    novel_folders = [
        f for f in list_children(service, tg_dir_id)
        if f["mimeType"] == FOLDER_MIME and (tf_norm == "all" or f["name"].lower() == tf_norm)
    ]
    novel_folders.sort(key=lambda x: natural_sort_key(x["name"]))

    if not novel_folders:
        return {"uploaded": 0, "skipped": 0, "failed": 0, "notes": ["No novel folders found in worker1/HI_Merge_Audio/Telegram/"]}

    client = TelegramClient(StringSession(session_str), api_id, api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("TG_SESSION_STRING is expired or not authorized. Re-export from ~/telegram_shared/tg_session_string.txt.")

    uploaded = 0
    skipped = 0
    failed = 0
    notes: List[str] = []

    def _emit_tg_progress(
        chapter_name: str,
        idx: int,
        total_files: int,
        file_pct: float,
        overall_pct: float,
        message: str,
        force: bool = False,
    ) -> None:
        try:
            import main as main_mod

            main_mod.publish_live_progress(
                {
                    "state": "telegram_uploading",
                    "chapter_name": chapter_name,
                    "chapter_idx": idx,
                    "total_pending": total_files,
                    "chunk_done": int(round(file_pct)),
                    "chunk_total": 100,
                    "chapter_pct": round(file_pct, 1),
                    "overall_pct": round(min(100.0, max(0.0, overall_pct)), 1),
                    "converted": uploaded,
                    "skipped": skipped,
                    "failed": failed,
                    "message": message,
                },
                force=force,
            )
        except Exception:
            pass

    def _norm_title(s: str) -> str:
        return re.sub(r"[^a-z0-9]+", "_", str(s or "").lower()).strip("_")

    try:
        entity = await client.get_entity(channel_id)
        log.info("Connected to Telegram channel: %s (id=%s)", getattr(entity, "title", channel_id), channel_id)

        # Scan existing messages directly in the Telegram channel (zero Drive JSON needed)
        existing_titles: Dict[str, int] = {}
        try:
            from telethon.tl.types import DocumentAttributeFilename

            async for m in client.iter_messages(entity, limit=600):
                if not m.document:
                    continue
                for attr in m.document.attributes or []:
                    if isinstance(attr, DocumentAttributeAudio) and getattr(attr, "title", None):
                        existing_titles.setdefault(_norm_title(attr.title), int(m.id))
                    elif isinstance(attr, DocumentAttributeFilename) and getattr(attr, "file_name", None):
                        stem = os.path.splitext(attr.file_name)[0]
                        existing_titles.setdefault(_norm_title(stem), int(m.id))
            log.info("Channel scan complete: found %d existing audio title(s) (duplicates will be skipped).", len(existing_titles))
        except Exception as exc:
            log.warning("Could not pre-scan Telegram channel for duplicates (%s); continuing.", exc)

        with tempfile.TemporaryDirectory(prefix="tg_up_") as tmp_dir:
            tmp_root = Path(tmp_dir)

            for novel in novel_folders:
                novel_name = novel["name"]
                mp3s = [
                    f for f in list_children(service, novel["id"])
                    if f["mimeType"] != FOLDER_MIME and f["name"].lower().endswith(".mp3") and int(f.get("size", 0) or 0) > 0
                ]
                if not mp3s:
                    continue
                mp3s.sort(key=lambda x: natural_sort_key(x["name"]))

                hashtag = make_novel_hashtag(novel_name)
                first_msg_id: Optional[int] = None
                newly_sent = 0

                log.info("Telegram [%s]: %d merged MP3 file(s) found | tag=%s", novel_name, len(mp3s), hashtag)

                for idx, f in enumerate(mp3s, start=1):
                    fname = f["name"]
                    title_clean = os.path.splitext(fname)[0].replace(" ", "_")
                    norm_key = _norm_title(title_clean)
                    if norm_key in existing_titles:
                        skipped += 1
                        if first_msg_id is None:
                            first_msg_id = existing_titles[norm_key]
                        log.info("  [%d/%d] SKIPPED (already in Telegram) -> %s", idx, len(mp3s), fname)
                        continue
                    local_mp3 = tmp_root / fname.replace(" ", "_")
                    try:
                        _download_drive_audio(service, f["id"], local_mp3, retry)
                        caption = f"{hashtag}"

                        size_mb = local_mp3.stat().st_size / (1024.0 * 1024.0)
                        _emit_tg_progress(
                            f"TG: {fname}",
                            idx,
                            len(mp3s),
                            0.0,
                            ((idx - 1) / max(1, len(mp3s))) * 100.0,
                            f"[TG {idx}/{len(mp3s)}] Starting upload: {fname} ({size_mb:.1f} MB)",
                            force=True,
                        )

                        def _upload_cb(current: int, total: int, _idx=idx, _fname=fname, _total_f=len(mp3s)) -> None:
                            if total <= 0:
                                return
                            f_pct = (current / total) * 100.0
                            ov_pct = (((_idx - 1) + (current / total)) / max(1, _total_f)) * 100.0
                            cur_mb = current / (1024.0 * 1024.0)
                            tot_mb = total / (1024.0 * 1024.0)
                            _emit_tg_progress(
                                f"TG: {_fname}",
                                _idx,
                                _total_f,
                                f_pct,
                                ov_pct,
                                f"[TG {_idx}/{_total_f}] Uploading {_fname}: {cur_mb:.1f}/{tot_mb:.1f} MB ({f_pct:.0f}%)",
                            )

                        for attempt in range(4):
                            try:
                                msg = await client.send_file(
                                    entity,
                                    str(local_mp3),
                                    caption=caption,
                                    attributes=[DocumentAttributeAudio(duration=0, title=title_clean, performer=novel_name)],
                                    force_document=False,
                                    supports_streaming=True,
                                    progress_callback=_upload_cb,
                                )
                                break
                            except FloodWaitError as fw:
                                wait_s = int(getattr(fw, "seconds", 10)) + 2
                                log.warning("Telegram FloodWait: sleeping %ds...", wait_s)
                                await asyncio.sleep(wait_s)
                        else:
                            raise RuntimeError("Exceeded FloodWait retries")

                        if first_msg_id is None:
                            first_msg_id = int(msg.id)
                        existing_titles[norm_key] = int(msg.id)
                        uploaded += 1
                        newly_sent += 1
                        _emit_tg_progress(
                            f"TG: {fname}",
                            idx,
                            len(mp3s),
                            100.0,
                            (idx / max(1, len(mp3s))) * 100.0,
                            f"[TG {idx}/{len(mp3s)}] Sent '{fname}' ({size_mb:.1f} MB) — 100%",
                            force=True,
                        )
                        log.info("  [%d/%d] Sent to Telegram -> %s (msg_id=%s)", idx, len(mp3s), fname, msg.id)
                    except Exception as exc:
                        failed += 1
                        log.error("  -> FAILED sending '%s' to Telegram: %s", fname, exc)
                    finally:
                        if local_mp3.exists():
                            try:
                                local_mp3.unlink()
                            except OSError:
                                pass

                if newly_sent > 0 and first_msg_id:
                    s_ch, e_ch = _parse_range_from_files([x["name"] for x in mp3s])
                    first_link = build_channel_link(entity, channel_id, first_msg_id)
                    summary_text = (
                        f"{hashtag} (Chapter {s_ch}-{e_ch} -> {first_link})\n\n"
                        f"Playlist: {novel_name}\n"
                        f"Chapters: Chapter {s_ch}-{e_ch}\n"
                        f"First Audio Link: {first_link}"
                    )
                    try:
                        await client.send_message(entity, summary_text, link_preview=False)
                        log.info("  -> Posted playlist summary for '%s' (Ch %d-%d)", novel_name, s_ch, e_ch)
                    except Exception as exc:
                        log.warning("Could not post playlist summary for '%s': %s", novel_name, exc)

                notes.append(f"{novel_name}: sent={newly_sent}, skipped={len(mp3s) - newly_sent}")
    finally:
        await client.disconnect()

    return {"uploaded": uploaded, "skipped": skipped, "failed": failed, "notes": notes}


def run_send_telegram_task(
    service,
    worker_root_id: str,
    target_folder: str,
    helpers: dict,
) -> Dict[str, Any]:
    api_id, api_hash, session_str, channel_id = _get_tg_config()
    return asyncio.run(
        _upload_all_async(
            service=service,
            worker_root_id=worker_root_id,
            target_folder=target_folder,
            helpers=helpers,
            api_id=api_id,
            api_hash=api_hash,
            session_str=session_str,
            channel_id=channel_id,
        )
    )
