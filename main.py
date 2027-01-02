"""Cloud batch converter: Google Drive .txt novel chapters -> Hindi .mp3 via edge-tts.

Designed to run 100% in GitHub Actions (ubuntu-latest) with:
- OAuth 2.0 refresh token loaded from DRIVE_TOKEN_JSON env var
- Full pagination for 1,000+ / 5,000+ Drive files
- Recursive subfolder scanning (supports both flat folders and <Novel>/Chapter X.txt)
- Natural chapter sorting (Chapter 1, 2, 10 — not 1, 10, 2)
- Duplicate prevention + skipping partial/temp/0-byte/merged-range files
- Text cleaning compatible with Novel Explainer chapters
- Word-boundary chunking (4,500 chars) + exponential backoff retry logic
- Immediate deletion of temporary local .mp3/.part files after upload
- Clean 5.5-hour safe execution timer before GitHub Actions' 6-hour hard timeout
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

import edge_tts
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

# ==========================================
# --- CONFIGURATION ---
# ==========================================

SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"

DEFAULT_VOICE = "hi-IN-MadhurNeural"
DEFAULT_RATE = "+12%"  # Matches Colab Hindi speed 112 (100 = +0%)
DEFAULT_WORKER_ROOT_ID = "18ZMx7CsyWcP7tR91AXroU8GQHE7hwSVf"  # My Drive > worker1
MAX_SAFE_RUNTIME_SECONDS = int(5.5 * 60 * 60)  # 5.5 hours
MAX_CHUNK_CHARS = 1800  # Smaller chunks = more parallelism & 3-5x faster edge-tts
DEFAULT_TTS_CONCURRENCY = 16
DEFAULT_CHAPTER_CONCURRENCY = 1  # Single chapter at a time for clean sequential logs (16x parallel chunks inside each chapter)
TTS_RETRY_DELAYS = (2, 5, 12, 20)
DRIVE_RETRY_DELAYS = (2, 5, 10, 20)
SHUTDOWN_BUFFER_SECONDS = 30  # Reserve time to clean up and exit cleanly

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("drive-tts")


@dataclass(frozen=True)
class ChapterTask:
    file_id: str
    file_name: str
    base_name: str
    rel_folder: str  # "" for root, or "NovelA/Sub"
    audio_folder_id: str


# ==========================================
# --- HELPER FUNCTIONS ---
# ==========================================


def natural_sort_key(text: str) -> List[object]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def is_temp_chunk_file(filename: str) -> bool:
    """Matches partial/temp chunk files (.tmp, .part, _p0.mp3, .tmp_p1.mp3, etc.)."""
    f_low = os.path.basename(filename).lower()
    return bool(re.search(r"(\.tmp(?:_p\d+)?(?:\.mp3|\.part)?|_p\d+\.(?:mp3|part)|\.part)$", f_low))


def extract_chapter_num(name: str) -> Optional[int]:
    stem = os.path.splitext(os.path.basename(name))[0]
    nums = re.findall(r"\d+", stem)
    return int(nums[0]) if nums else None


def normalize_rate(raw_rate: str) -> str:
    """Accepts '+12%', '-5%', '112' (Colab 100=normal), or empty string."""
    val = (raw_rate or "").strip()
    if not val:
        return DEFAULT_RATE
    if val.endswith("%"):
        num_part = val[:-1].strip()
        if re.fullmatch(r"[+-]?\d+", num_part):
            return f"{int(num_part):+d}%"
        return DEFAULT_RATE
    if re.fullmatch(r"[+-]\d+", val):
        return f"{int(val):+d}%"
    if val.isdigit():
        # Treat Colab-style 50..200 slider values (100 = normal)
        slider = int(val)
        return f"{slider - 100:+d}%"
    return DEFAULT_RATE


def clean_chapter_text(raw_text: str) -> str:
    """Cleans chapter text using the same rules as the Colab batch processor."""
    text = raw_text.strip()
    text = (
        text.replace("novelxplianer", "Novel Explainer")
        .replace("Novelxplianer", "Novel Explainer")
        .replace("|", " ")
        .replace("_", " ")
        .replace("-", " ")
    )
    return re.sub(r"\s+", " ", text).strip()


def split_text_chunks(text: str, max_chars: int = MAX_CHUNK_CHARS) -> List[str]:
    """Splits text on word boundaries into chunks <= max_chars."""
    if len(text) <= max_chars:
        return [text]

    chunks: List[str] = []
    current: List[str] = []
    current_len = 0

    for word in text.split():
        add_len = len(word) + (1 if current else 0)
        if current and current_len + add_len > max_chars:
            chunks.append(" ".join(current))
            current = [word]
            current_len = len(word)
        else:
            current.append(word)
            current_len += add_len

    if current:
        chunks.append(" ".join(current))
    return chunks


def extract_folder_id(raw_value: str) -> str:
    """Accepts either a raw Drive folder ID or a full Drive folder URL."""
    val = (raw_value or "").strip()
    if not val:
        return ""
    match = re.search(r"/folders/([a-zA-Z0-9_-]+)", val)
    if match:
        return match.group(1)
    match = re.search(r"[?&]id=([a-zA-Z0-9_-]+)", val)
    if match:
        return match.group(1)
    return val


def format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h}h {m}m {s}s"
    return f"{m}m {s}s"


def is_retryable_http_error(exc: Exception) -> bool:
    if isinstance(exc, HttpError):
        return exc.resp.status in {408, 429, 500, 502, 503, 504}
    return isinstance(exc, (OSError, ConnectionError, TimeoutError))


# ==========================================
# --- GOOGLE DRIVE CLIENT ---
# ==========================================


def load_drive_credentials() -> Credentials:
    raw = os.environ.get("DRIVE_TOKEN_JSON", "").strip()
    if not raw:
        raise RuntimeError("Missing required environment variable: DRIVE_TOKEN_JSON")

    try:
        token_info = json.loads(raw)
    except json.JSONDecodeError:
        # Also allow base64-encoded token.json if someone stored it that way
        decoded = base64.b64decode(raw).decode("utf-8")
        token_info = json.loads(decoded)

    creds = Credentials.from_authorized_user_info(token_info, SCOPES)
    if not creds.valid:
        if creds.refresh_token:
            log.info("Access token expired or missing — refreshing via refresh_token...")
            creds.refresh(Request())
            log.info("Google Drive OAuth token refreshed successfully.")
        else:
            raise RuntimeError(
                "DRIVE_TOKEN_JSON is invalid and has no refresh_token. "
                "Re-run generate_token.py locally and update the GitHub secret."
            )
    return creds


def build_drive_service(creds: Credentials):
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def drive_call_with_retry(fn, label: str):
    last_err: Optional[Exception] = None
    for attempt in range(len(DRIVE_RETRY_DELAYS) + 1):
        try:
            return fn()
        except Exception as exc:
            last_err = exc
            if not is_retryable_http_error(exc) or attempt >= len(DRIVE_RETRY_DELAYS):
                raise
            delay = DRIVE_RETRY_DELAYS[attempt]
            log.warning("Drive API transient error on %s (retry %d/%d in %ds): %s", label, attempt + 1, len(DRIVE_RETRY_DELAYS), delay, exc)
            time.sleep(delay)
    raise last_err  # pragma: no cover


def list_children(service, folder_id: str) -> List[dict]:
    """Lists ALL non-trashed children inside a Drive folder with full pagination."""
    items: List[dict] = []
    page_token: Optional[str] = None
    query = f"'{folder_id}' in parents and trashed = false"

    while True:
        def _execute():
            return (
                service.files()
                .list(
                    q=query,
                    pageSize=1000,
                    fields="nextPageToken, files(id, name, mimeType, size)",
                    pageToken=page_token,
                    supportsAllDrives=True,
                    includeItemsFromAllDrives=True,
                )
                .execute()
            )

        resp = drive_call_with_retry(_execute, f"list_children({folder_id})")
        items.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return items


def find_or_create_subfolder(service, parent_id: str, name: str, cache: Dict[Tuple[str, str], str]) -> str:
    key = (parent_id, name)
    if key in cache:
        return cache[key]

    safe_name = name.replace("\\", "\\\\").replace("'", "\\'")
    query = (
        f"'{parent_id}' in parents and name = '{safe_name}' "
        f"and mimeType = '{FOLDER_MIME}' and trashed = false"
    )

    def _find():
        return (
            service.files()
            .list(
                q=query,
                pageSize=10,
                fields="files(id, name)",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )

    existing = drive_call_with_retry(_find, f"find_folder({name})").get("files", [])
    if existing:
        folder_id = existing[0]["id"]
    else:
        def _create():
            return (
                service.files()
                .create(
                    body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                    fields="id",
                    supportsAllDrives=True,
                )
                .execute()
            )

        folder_id = drive_call_with_retry(_create, f"create_folder({name})")["id"]
        log.info("Created Drive subfolder '%s' (id=%s)", name, folder_id)

    cache[key] = folder_id
    return folder_id


def scan_existing_audio(service, audio_root_id: str) -> Tuple[Dict[str, Set[str]], Dict[str, List[Tuple[int, int]]], Dict[Tuple[str, str], str]]:
    """Scans AUDIO_FOLDER_ID recursively for finished (>0 byte) MP3s and merged ranges."""
    existing_mp3s: Dict[str, Set[str]] = {}
    merged_ranges: Dict[str, List[Tuple[int, int]]] = {}
    folder_cache: Dict[Tuple[str, str], str] = {}

    def _walk(folder_id: str, rel_folder: str) -> None:
        children = list_children(service, folder_id)
        for item in children:
            name = item["name"]
            mime = item["mimeType"]
            if mime == FOLDER_MIME:
                folder_cache[(folder_id, name)] = item["id"]
                child_rel = f"{rel_folder}/{name}" if rel_folder else name
                _walk(item["id"], child_rel)
                continue

            if not name.lower().endswith(".mp3") or is_temp_chunk_file(name):
                continue

            size_val = int(item.get("size", 0) or 0)
            if size_val <= 0:
                continue

            # Track valid MP3 base names (case-insensitive for reliable duplicate detection)
            logical_folder = rel_folder
            if rel_folder.endswith("/merge_audio") or rel_folder == "merge_audio":
                parent_rel = rel_folder.rsplit("/", 1)[0] if "/" in rel_folder else ""
                range_nums = [int(n) for n in re.findall(r"\d+", name)]
                if len(range_nums) >= 2:
                    merged_ranges.setdefault(parent_rel, []).append((range_nums[0], range_nums[1]))
                continue

            existing_mp3s.setdefault(logical_folder, set()).add(os.path.splitext(name)[0].lower())

    _walk(audio_root_id, "")
    return existing_mp3s, merged_ranges, folder_cache


def is_covered_by_merge(base_name: str, rel_folder: str, merged_ranges: Dict[str, List[Tuple[int, int]]]) -> bool:
    ch_num = extract_chapter_num(base_name)
    if ch_num is None:
        return False
    for check_folder in (rel_folder, ""):
        for start_num, end_num in merged_ranges.get(check_folder, []):
            if start_num <= ch_num <= end_num:
                return True
    return False


def scan_txt_files(
    service,
    txt_root_id: str,
    audio_root_id: str,
    folder_cache: Dict[Tuple[str, str], str],
    existing_mp3s: Dict[str, Set[str]],
    merged_ranges: Dict[str, List[Tuple[int, int]]],
) -> Tuple[List[ChapterTask], int, int]:
    """Recursively collects all .txt files, sorts naturally, and filters already converted chapters."""
    raw_tasks: List[Tuple[str, str, str, str]] = []  # (rel_folder, file_name, file_id, base_name)

    def _walk(folder_id: str, rel_folder: str) -> None:
        for item in list_children(service, folder_id):
            name = item["name"]
            if item["mimeType"] == FOLDER_MIME:
                child_rel = f"{rel_folder}/{name}" if rel_folder else name
                _walk(item["id"], child_rel)
            elif name.lower().endswith(".txt"):
                raw_tasks.append((rel_folder, name, item["id"], os.path.splitext(name)[0]))

    _walk(txt_root_id, "")
    raw_tasks.sort(key=lambda t: (natural_sort_key(t[0]), natural_sort_key(t[1])))

    pending: List[ChapterTask] = []
    skipped = 0

    for rel_folder, file_name, file_id, base_name in raw_tasks:
        existing_set = existing_mp3s.get(rel_folder, set())
        if base_name.lower() in existing_set or is_covered_by_merge(base_name, rel_folder, merged_ranges):
            skipped += 1
            continue
        pending.append(
            ChapterTask(
                file_id=file_id,
                file_name=file_name,
                base_name=base_name,
                rel_folder=rel_folder,
                audio_folder_id=audio_root_id,  # Resolved lazily when uploading so empty folders aren't created
            )
        )

    return pending, len(raw_tasks), skipped


def download_txt_to_memory(service, file_id: str) -> str:
    """Downloads a Drive .txt file directly into memory and decodes UTF-8 safely."""
    def _download() -> bytes:
        request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()

    raw_bytes = drive_call_with_retry(_download, f"download({file_id})")
    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw_bytes.decode("utf-8", errors="replace")


def upload_mp3_file(service, local_path: Path, file_name: str, parent_folder_id: str) -> str:
    """Uploads a finished MP3 file to Drive with retry backoff."""
    def _upload() -> str:
        media = MediaFileUpload(str(local_path), mimetype="audio/mpeg", resumable=True)
        created = (
            service.files()
            .create(
                body={"name": file_name, "parents": [parent_folder_id]},
                media_body=media,
                fields="id, size",
                supportsAllDrives=True,
            )
            .execute()
        )
        return created["id"]

    return drive_call_with_retry(_upload, f"upload({file_name})")


def resolve_audio_folder_id(
    service,
    audio_root_id: str,
    rel_folder: str,
    folder_cache: Dict[Tuple[str, str], str],
) -> str:
    if not rel_folder:
        return audio_root_id
    current_id = audio_root_id
    for segment in rel_folder.split("/"):
        if segment:
            current_id = find_or_create_subfolder(service, current_id, segment, folder_cache)
    return current_id


# ==========================================
# --- EDGE-TTS SYNTHESIS ---
# ==========================================


async def fetch_tts_chunk(
    text: str,
    voice: str,
    rate: str,
    out_file: Path,
    chunk_sem: asyncio.Semaphore,
) -> None:
    last_err: Optional[Exception] = None
    for attempt in range(len(TTS_RETRY_DELAYS) + 1):
        try:
            async with chunk_sem:
                comm = edge_tts.Communicate(text, voice, rate=rate)
                await comm.save(str(out_file))
            if out_file.exists() and out_file.stat().st_size > 0:
                return
            raise OSError(f"edge-tts produced empty file: {out_file.name}")
        except Exception as exc:
            last_err = exc
            if out_file.exists():
                try:
                    out_file.unlink()
                except OSError:
                    pass
            if attempt < len(TTS_RETRY_DELAYS):
                delay = TTS_RETRY_DELAYS[attempt]
                log.warning(
                    "TTS chunk error (retry %d/%d in %ds): %s",
                    attempt + 1,
                    len(TTS_RETRY_DELAYS),
                    delay,
                    str(exc)[:140],
                )
                await asyncio.sleep(delay)
    raise last_err  # pragma: no cover


_progress_state = {
    "last_push": 0.0,
    "sha": None,
    "lock": threading.Lock(),
}


def publish_live_progress(payload: dict, force: bool = False) -> None:
    """Publishes progress.json to the GitHub `status` branch via Contents API
    so the Netlify Admin Panel shows real-time chapter & chunk progress bars.
    Zero git checkout overhead; safe no-op when running locally."""
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        return

    now = time.monotonic()
    with _progress_state["lock"]:
        if not force and (now - _progress_state["last_push"]) < 3.0:
            return
        _progress_state["last_push"] = now

    payload_copy = dict(payload)
    payload_copy["updated_at"] = datetime.now(timezone.utc).isoformat()
    raw_bytes = json.dumps(payload_copy, ensure_ascii=False).encode("utf-8")
    b64_content = base64.b64encode(raw_bytes).decode("ascii")
    api_url = f"https://api.github.com/repos/{repo}/contents/progress.json"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "drive-hindi-tts-progress",
    }

    def _do_push() -> None:
        try:
            sha = _progress_state.get("sha")
            if not sha:
                req_get = urllib.request.Request(f"{api_url}?ref=status", headers=headers, method="GET")
                try:
                    with urllib.request.urlopen(req_get, timeout=6) as resp:
                        sha = json.loads(resp.read().decode("utf-8")).get("sha")
                        _progress_state["sha"] = sha
                except Exception:
                    sha = None

            body = {
                "message": "Update live progress",
                "content": b64_content,
                "branch": "status",
            }
            if sha:
                body["sha"] = sha

            req_put = urllib.request.Request(
                api_url,
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="PUT",
            )
            with urllib.request.urlopen(req_put, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                new_sha = data.get("content", {}).get("sha")
                if new_sha:
                    _progress_state["sha"] = new_sha
        except Exception:
            # Reset sha cache on conflict/409 so next tick re-syncs cleanly
            _progress_state["sha"] = None

    threading.Thread(target=_do_push, daemon=True).start()


async def synthesize_chapter_to_mp3(
    text: str,
    voice: str,
    rate: str,
    final_mp3_path: Path,
    chunk_sem: asyncio.Semaphore,
    chapter_label: str = "",
    progress_cb=None,
) -> None:
    """Converts cleaned chapter text to a single local MP3 using word-boundary chunking
    with live per-chunk completion percentage logs & callback."""
    chunks = split_text_chunks(text, MAX_CHUNK_CHARS)
    total_chunks = len(chunks)

    if total_chunks == 1:
        await fetch_tts_chunk(chunks[0], voice, rate, final_mp3_path, chunk_sem)
        if chapter_label:
            log.info("  [%s] chunk 1/1 (100%%)", chapter_label)
        if progress_cb:
            progress_cb(1, 1, 100.0)
        return

    done_chunks = 0
    done_lock = asyncio.Lock()
    part_files = [final_mp3_path.with_name(f"{final_mp3_path.stem}_p{i}.part") for i in range(total_chunks)]

    async def _run_one(i: int, chunk_text: str) -> None:
        nonlocal done_chunks
        await fetch_tts_chunk(chunk_text, voice, rate, part_files[i], chunk_sem)
        async with done_lock:
            done_chunks += 1
            pct = (done_chunks / total_chunks) * 100.0
            if chapter_label:
                log.info("  [%s] chunk %d/%d (%.0f%%)", chapter_label, done_chunks, total_chunks, pct)
            if progress_cb:
                progress_cb(done_chunks, total_chunks, pct)

    try:
        await asyncio.gather(*(_run_one(i, chunk_text) for i, chunk_text in enumerate(chunks)))

        with open(final_mp3_path, "wb") as outfile:
            for part_file in part_files:
                with open(part_file, "rb") as infile:
                    shutil.copyfileobj(infile, outfile, length=1024 * 1024)
    finally:
        for part_file in part_files:
            if part_file.exists():
                try:
                    part_file.unlink()
                except OSError:
                    pass


# ==========================================
# --- MAIN RUNNER ---
# ==========================================


def main() -> int:
    start_time = time.monotonic()

    txt_folder_id = extract_folder_id(os.environ.get("TXT_FOLDER_ID", ""))
    audio_folder_id = extract_folder_id(os.environ.get("AUDIO_FOLDER_ID", ""))
    task = (os.environ.get("TASK", "generate") or "generate").strip().lower()
    target_folder = (os.environ.get("TARGET_FOLDER", "all") or "all").strip()
    chapter_range_str = (os.environ.get("CHAPTER_RANGE", "all") or "all").strip()
    merge_dest = (os.environ.get("MERGE_DEST", "Telegram") or "Telegram").strip()
    try:
        merge_chunk_size = max(1, int(os.environ.get("MERGE_CHUNK_SIZE", "5") or "5"))
    except ValueError:
        merge_chunk_size = 5
    voice = os.environ.get("VOICE", DEFAULT_VOICE).strip() or DEFAULT_VOICE
    rate = normalize_rate(os.environ.get("RATE", DEFAULT_RATE))

    try:
        chunk_concurrency = max(1, int(os.environ.get("TTS_CONCURRENCY", str(DEFAULT_TTS_CONCURRENCY))))
    except ValueError:
        chunk_concurrency = DEFAULT_TTS_CONCURRENCY

    try:
        chapter_concurrency = max(1, min(6, int(os.environ.get("CHAPTER_CONCURRENCY", str(DEFAULT_CHAPTER_CONCURRENCY)))))
    except ValueError:
        chapter_concurrency = DEFAULT_CHAPTER_CONCURRENCY

    try:
        max_runtime = int(float(os.environ.get("MAX_RUNTIME_SECONDS", str(MAX_SAFE_RUNTIME_SECONDS))))
    except ValueError:
        max_runtime = MAX_SAFE_RUNTIME_SECONDS

    if not txt_folder_id and not os.environ.get("WORKER_ROOT_ID", "").strip() and task in ("generate", "scan"):
        log.warning("TXT_FOLDER_ID not set — will resolve worker1/hindi_temp_txt automatically.")
    if not audio_folder_id and not os.environ.get("WORKER_ROOT_ID", "").strip():
        log.warning("AUDIO_FOLDER_ID not set — will resolve worker1/hindi_temp_audio automatically.")

    worker_root_id = extract_folder_id(os.environ.get("WORKER_ROOT_ID", "")) or DEFAULT_WORKER_ROOT_ID

    log.info("=========================================================")
    log.info("Cloud Audiobook Controller | Task: %s", task.upper())
    log.info("Worker Root ID: %s (worker1)", worker_root_id)
    log.info(
        "Voice: %s | Rate: %s | Chunk: %d chars | TTS Concurrency: %d | Parallel Chapters: %d",
        voice,
        rate,
        MAX_CHUNK_CHARS,
        chunk_concurrency,
        chapter_concurrency,
    )
    log.info("Target Folder: %s | Range: %s", target_folder, chapter_range_str)
    log.info("Safe runtime limit: %s", format_duration(max_runtime))
    log.info("=========================================================")

    try:
        creds = load_drive_credentials()
        service = build_drive_service(creds)
    except Exception as exc:
        log.error("Google Drive authentication failed: %s", exc)
        return 1

    # Always resolve TXT_FOLDER_ID and AUDIO_FOLDER_ID strictly inside worker1
    # (unless an explicit override was provided via workflow input)
    os.environ["WORKER_ROOT_ID"] = worker_root_id
    try:
        _init_cache: Dict[Tuple[str, str], str] = {}
        resolved_txt_id = find_or_create_subfolder(service, worker_root_id, "hindi_temp_txt", _init_cache)
        resolved_audio_id = find_or_create_subfolder(service, worker_root_id, "hindi_temp_audio", _init_cache)
        txt_folder_id = resolved_txt_id
        audio_folder_id = resolved_audio_id
        log.info("Locked to worker1 -> hindi_temp_txt=%s | hindi_temp_audio=%s", txt_folder_id, audio_folder_id)
    except Exception as exc:
        log.error("Failed to resolve subfolders inside worker1 (%s): %s", worker_root_id, exc)
        return 1

    if task != "generate":
        import tasks_extra

        helpers = {
            "list_children": list_children,
            "natural_sort_key": natural_sort_key,
            "is_temp_chunk_file": is_temp_chunk_file,
            "drive_call_with_retry": drive_call_with_retry,
            "find_or_create_subfolder": find_or_create_subfolder,
            "upload_mp3_file": upload_mp3_file,
            "extract_chapter_num": extract_chapter_num,
        }
        deadline = start_time + max_runtime - SHUTDOWN_BUFFER_SECONDS
        if task == "scan":
            return tasks_extra.run_scan_task(service, txt_folder_id, audio_folder_id, target_folder, helpers)
        if task == "clean_dupes":
            return tasks_extra.run_clean_dupes_task(service, audio_folder_id, target_folder, helpers)
        if task == "clean_chunks":
            return tasks_extra.run_clean_chunks_task(service, audio_folder_id, target_folder, helpers)
        if task == "merge":
            return tasks_extra.run_merge_task(
                service, audio_folder_id, target_folder, chapter_range_str, merge_chunk_size, merge_dest, helpers
            )
        if task == "delete_audio":
            return tasks_extra.run_delete_audio_task(service, audio_folder_id, target_folder, helpers)
        if task == "move_merged":
            return tasks_extra.run_move_merged_task(service, audio_folder_id, target_folder, helpers)
        if task == "zip":
            return tasks_extra.run_zip_task(service, audio_folder_id, target_folder, helpers)
        if task == "extract_zip":
            zip_password = os.environ.get("ZIP_PASSWORD", "")
            return tasks_extra.run_extract_zip_task(service, txt_folder_id, audio_folder_id, zip_password, helpers)
        if task == "make_video":
            return tasks_extra.run_video_task(
                service, audio_folder_id, target_folder, merge_dest or "YouTube1", helpers, deadline_monotonic=deadline
            )
        if task == "setup_worker1":
            return tasks_extra.run_setup_worker1_task(service, txt_folder_id, audio_folder_id, helpers)
        if task == "preview_images":
            return tasks_extra.run_preview_images_task(
                service, audio_folder_id, target_folder, merge_dest or "YouTube1", helpers
            )
        if task == "send_telegram":
            return tasks_extra.run_send_telegram_task(service, audio_folder_id, target_folder, helpers)
        if task == "auto_pipeline":
            tg_chunk = max(1, int(os.environ.get("TELEGRAM_CHUNK_SIZE", "5") or "5"))
            yt_chunk = max(1, int(os.environ.get("YOUTUBE_CHUNK_SIZE", "10") or "10"))
            yt_dest = (os.environ.get("VIDEO_CHANNEL", "YouTube1") or "YouTube1").strip()
            return tasks_extra.run_auto_pipeline_task(
                service,
                txt_folder_id,
                audio_folder_id,
                target_folder,
                helpers,
                telegram_chunk_size=tg_chunk,
                youtube_chunk_size=yt_chunk,
                video_channel=yt_dest,
                deadline_monotonic=deadline,
            )
        log.error("Unknown TASK: %s", task)
        return 1

    log.info("Scanning existing MP3 files in AUDIO_FOLDER_ID...")
    existing_mp3s, merged_ranges, folder_cache = scan_existing_audio(service, audio_folder_id)
    total_existing = sum(len(s) for s in existing_mp3s.values())
    log.info("Found %d existing finished MP3 file(s) across %d folder(s).", total_existing, len(existing_mp3s))

    log.info("Scanning .txt chapters in TXT_FOLDER_ID...")
    pending, total_txt, skipped = scan_txt_files(
        service,
        txt_folder_id,
        audio_folder_id,
        folder_cache,
        existing_mp3s,
        merged_ranges,
    )
    log.info("Scan complete: %d total .txt | %d already done (skipped) | %d pending.", total_txt, skipped, len(pending))

    if not pending:
        log.info("All chapters are already converted!")
        auto_agent = (os.environ.get("AUTO_AGENT", "true") or "true").strip().lower() in ("1", "true", "yes", "on")
        if auto_agent:
            import tasks_extra

            helpers = {
                "list_children": list_children,
                "natural_sort_key": natural_sort_key,
                "is_temp_chunk_file": is_temp_chunk_file,
                "drive_call_with_retry": drive_call_with_retry,
                "find_or_create_subfolder": find_or_create_subfolder,
                "upload_mp3_file": upload_mp3_file,
                "extract_chapter_num": extract_chapter_num,
            }
            tg_chunk = max(1, int(os.environ.get("TELEGRAM_CHUNK_SIZE", "5") or "5"))
            yt_chunk = max(1, int(os.environ.get("YOUTUBE_CHUNK_SIZE", "10") or "10"))
            yt_dest = (os.environ.get("VIDEO_CHANNEL", "YouTube1") or "YouTube1").strip()
            deadline = start_time + max_runtime - SHUTDOWN_BUFFER_SECONDS
            return tasks_extra.run_auto_pipeline_task(
                service,
                txt_folder_id,
                audio_folder_id,
                target_folder,
                helpers,
                telegram_chunk_size=tg_chunk,
                youtube_chunk_size=yt_chunk,
                video_channel=yt_dest,
                deadline_monotonic=deadline,
            )
        return 0

    converted = 0
    empty_skipped = 0
    failed = 0
    stopped_early = False
    total_pending = len(pending)

    async def _run_parallel_chapters(tmp_root: Path) -> None:
        nonlocal converted, empty_skipped, failed, stopped_early
        chunk_sem = asyncio.Semaphore(max(1, chunk_concurrency))
        chapter_sem = asyncio.Semaphore(max(1, chapter_concurrency))
        folder_lock = threading.Lock()
        stats_lock = asyncio.Lock()
        thread_local = threading.local()

        def _thread_service():
            svc = getattr(thread_local, "service", None)
            if svc is None:
                svc = build_drive_service(creds)
                thread_local.service = svc
            return svc

        def _download_sync(file_id: str) -> str:
            return download_txt_to_memory(_thread_service(), file_id)

        def _upload_sync(local_path: Path, rel_folder: str, out_name: str) -> None:
            svc = _thread_service()
            with folder_lock:
                target_id = resolve_audio_folder_id(svc, audio_folder_id, rel_folder, folder_cache)
            upload_mp3_file(svc, local_path, out_name, target_id)

        async def _process_one(idx: int, task_item: ChapterTask) -> None:
            nonlocal converted, empty_skipped, failed, stopped_early
            async with chapter_sem:
                elapsed = time.monotonic() - start_time
                if elapsed >= max_runtime - SHUTDOWN_BUFFER_SECONDS:
                    if not stopped_early:
                        log.info(
                            "Reached 5.5-hour safe runtime limit (%s elapsed). Stopping cleanly; next scheduled run will resume.",
                            format_duration(elapsed),
                        )
                    stopped_early = True
                    return

                label = f"{task_item.rel_folder}/{task_item.file_name}" if task_item.rel_folder else task_item.file_name
                log.info("[%d/%d] Starting: %s", idx, total_pending, label)

                local_mp3 = tmp_root / f"chapter_{idx}.mp3"
                try:
                    raw_text = await asyncio.to_thread(_download_sync, task_item.file_id)
                    cleaned_text = clean_chapter_text(raw_text)
                    if not cleaned_text:
                        log.warning("  -> Skipping empty chapter: %s", label)
                        async with stats_lock:
                            empty_skipped += 1
                        return

                    n_chunks = len(split_text_chunks(cleaned_text, MAX_CHUNK_CHARS))
                    log.info("  [%s] Split into %d chunk(s) (%d chars/chunk)", task_item.file_name, n_chunks, MAX_CHUNK_CHARS)

                    def _emit_chunk(done_c: int, total_c: int, ch_pct: float) -> None:
                        done_all = converted + empty_skipped + failed
                        overall_now = ((done_all + (done_c / max(1, total_c))) / max(1, total_pending)) * 100.0
                        publish_live_progress(
                            {
                                "state": "running",
                                "chapter_name": label,
                                "chapter_idx": idx,
                                "total_pending": total_pending,
                                "chunk_done": done_c,
                                "chunk_total": total_c,
                                "chapter_pct": round(ch_pct, 1),
                                "overall_pct": round(min(100.0, overall_now), 1),
                                "converted": converted,
                                "skipped": skipped,
                                "failed": failed,
                                "message": f"[{idx}/{total_pending}] {task_item.file_name} — chunk {done_c}/{total_c} ({ch_pct:.0f}%)",
                            },
                            force=(done_c == total_c),
                        )

                    _emit_chunk(0, n_chunks, 0.0)
                    t0 = time.monotonic()
                    await synthesize_chapter_to_mp3(
                        cleaned_text,
                        voice,
                        rate,
                        local_mp3,
                        chunk_sem,
                        chapter_label=task_item.file_name,
                        progress_cb=_emit_chunk,
                    )

                    if not local_mp3.exists() or local_mp3.stat().st_size == 0:
                        raise RuntimeError("Generated MP3 file is missing or 0 bytes.")

                    size_mb = local_mp3.stat().st_size / (1024.0 * 1024.0)
                    out_name = f"{task_item.base_name}.mp3"
                    await asyncio.to_thread(_upload_sync, local_mp3, task_item.rel_folder, out_name)

                    async with stats_lock:
                        existing_mp3s.setdefault(task_item.rel_folder, set()).add(task_item.base_name.lower())
                        converted += 1
                        done_now = converted + empty_skipped + failed
                        overall_pct = (done_now / total_pending) * 100.0 if total_pending else 100.0

                    publish_live_progress(
                        {
                            "state": "running",
                            "chapter_name": label,
                            "chapter_idx": idx,
                            "total_pending": total_pending,
                            "chunk_done": n_chunks,
                            "chunk_total": n_chunks,
                            "chapter_pct": 100.0,
                            "overall_pct": round(overall_pct, 1),
                            "converted": converted,
                            "skipped": skipped,
                            "failed": failed,
                            "message": f"Uploaded '{out_name}' ({size_mb:.2f} MB) | Overall: {done_now}/{total_pending} ({overall_pct:.1f}%)",
                        },
                        force=True,
                    )

                    log.info(
                        "  -> Uploaded '%s' (%.2f MB) in %.1fs | Overall: %d/%d (%.1f%%)",
                        out_name,
                        size_mb,
                        time.monotonic() - t0,
                        done_now,
                        total_pending,
                        overall_pct,
                    )
                except Exception as exc:
                    async with stats_lock:
                        failed += 1
                    log.error("  -> FAILED '%s': %s", label, exc)
                finally:
                    if local_mp3.exists():
                        try:
                            local_mp3.unlink()
                        except OSError:
                            pass

        await asyncio.gather(*(_process_one(idx, t) for idx, t in enumerate(pending, start=1)))

    with tempfile.TemporaryDirectory(prefix="drive_tts_") as tmp_dir:
        asyncio.run(_run_parallel_chapters(Path(tmp_dir)))

    total_elapsed = format_duration(time.monotonic() - start_time)
    log.info("=========================================================")
    log.info(
        "Run summary | Elapsed: %s | Converted: %d | Empty skipped: %d | Already done: %d | Failed: %d | Stopped early (5.5h timer): %s",
        total_elapsed,
        converted,
        empty_skipped,
        skipped,
        failed,
        "YES" if stopped_early else "NO",
    )
    log.info("=========================================================")
    try:
        import tasks_extra

        tasks_extra.write_report(
            "generate",
            f"Converted: {converted} | Already done: {skipped} | Empty skipped: {empty_skipped} | Failed: {failed} | Elapsed: {total_elapsed}",
        )
    except Exception:
        pass

    auto_agent = (os.environ.get("AUTO_AGENT", "true") or "true").strip().lower() in ("1", "true", "yes", "on")
    if auto_agent and not stopped_early:
        try:
            import tasks_extra

            helpers = {
                "list_children": list_children,
                "natural_sort_key": natural_sort_key,
                "is_temp_chunk_file": is_temp_chunk_file,
                "drive_call_with_retry": drive_call_with_retry,
                "find_or_create_subfolder": find_or_create_subfolder,
                "upload_mp3_file": upload_mp3_file,
                "extract_chapter_num": extract_chapter_num,
            }
            tg_chunk = max(1, int(os.environ.get("TELEGRAM_CHUNK_SIZE", "5") or "5"))
            yt_chunk = max(1, int(os.environ.get("YOUTUBE_CHUNK_SIZE", "10") or "10"))
            yt_dest = (os.environ.get("VIDEO_CHANNEL", "YouTube1") or "YouTube1").strip()
            deadline = start_time + max_runtime - SHUTDOWN_BUFFER_SECONDS
            log.info("AUTO_AGENT enabled -> triggering Telegram (1-%d) + %s (1-%d) + Video pipeline...", tg_chunk, yt_dest, yt_chunk)
            tasks_extra.run_auto_pipeline_task(
                service,
                txt_folder_id,
                audio_folder_id,
                target_folder,
                helpers,
                telegram_chunk_size=tg_chunk,
                youtube_chunk_size=yt_chunk,
                video_channel=yt_dest,
                deadline_monotonic=deadline,
            )
        except Exception as exc:
            log.error("AUTO_AGENT post-generation pipeline failed: %s", exc)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
