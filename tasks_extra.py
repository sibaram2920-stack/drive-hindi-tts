"""Extra Google Drive cloud management tasks for main.py.

Supports:
- scan: count TXT/MP3 files & per-folder breakdown
- clean_dupes: remove duplicate MP3 copies like 'Chapter 1 (1).mp3'
- clean_chunks: delete partial/temp chunk files (.tmp, .part, _p0.mp3)
- merge: binary-merge chapter MP3s into <Parent>/<HI_Merge_Audio|EN_Merge_Audio>/<Dest>/<Novel>/
- delete_audio: delete individual MP3s while protecting merged files
- move_merged: move files from merge_audio/ up into parent novel folder
- zip: create uncompressed ZIP backups (15 files/part) and upload to Zipped_Backups on Drive
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from googleapiclient.http import MediaFileUpload

log = logging.getLogger("drive-tts")

FOLDER_MIME = "application/vnd.google-apps.folder"
REPORT_FILE = Path(__file__).resolve().parent / "output_report.json"


def write_report(task: str, summary: str, rows: Optional[List[Dict[str, Any]]] = None, notes: Optional[List[str]] = None) -> None:
    """Writes a tiny JSON report for control.html to display directly."""
    payload = {
        "task": task,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary,
        "rows": rows or [],
        "notes": notes or [],
    }
    try:
        REPORT_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def write_summary(markdown_text: str) -> None:
    """Appends status markdown to GitHub Actions Job Summary if available."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    try:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(markdown_text.rstrip() + "\n\n")
    except OSError:
        pass


def parse_chapter_range(range_str: str) -> Optional[Tuple[int, int]]:
    cleaned = (range_str or "").strip().lower()
    if not cleaned or cleaned == "all":
        return None
    try:
        if "-" in cleaned:
            a, b = cleaned.split("-", 1)
            s, e = int(a.strip()), int(b.strip())
            return (min(s, e), max(s, e))
        n = int(cleaned)
        return (n, n)
    except ValueError:
        return None


def _matches_target_folder(rel_folder: str, target_folder: str) -> bool:
    tf = (target_folder or "").strip()
    if not tf or tf.lower() == "all":
        return True
    norm_rel = rel_folder.strip("/").lower()
    norm_tf = tf.strip("/").lower()
    return norm_rel == norm_tf or norm_rel.startswith(norm_tf + "/")


def _get_parent_folder_id(service, folder_id: str, drive_call_with_retry) -> Optional[str]:
    forced_root = os.environ.get("WORKER_ROOT_ID", "").strip()
    if forced_root:
        return forced_root

    def _get():
        return (
            service.files()
            .get(fileId=folder_id, fields="parents", supportsAllDrives=True)
            .execute()
        )

    parents = drive_call_with_retry(_get, f"get_parents({folder_id})").get("parents", [])
    return parents[0] if parents else None


def _walk_files(service, root_id: str, list_children) -> List[dict]:
    """Recursively lists all files under root_id with rel_folder & parent_id."""
    results: List[dict] = []

    def _walk(fid: str, rel: str) -> None:
        for item in list_children(service, fid):
            if item["mimeType"] == FOLDER_MIME:
                child_rel = f"{rel}/{item['name']}" if rel else item["name"]
                _walk(item["id"], child_rel)
            else:
                item_copy = dict(item)
                item_copy["rel_folder"] = rel
                item_copy["parent_id"] = fid
                results.append(item_copy)

    _walk(root_id, "")
    return results


def _delete_drive_file(service, file_id: str, file_name: str, drive_call_with_retry) -> None:
    def _del():
        service.files().delete(fileId=file_id, supportsAllDrives=True).execute()

    drive_call_with_retry(_del, f"delete({file_name})")


def run_scan_task(service, txt_id: str, audio_id: str, target_folder: str, helpers: dict) -> int:
    list_children = helpers["list_children"]
    natural_sort_key = helpers["natural_sort_key"]
    is_temp = helpers["is_temp_chunk_file"]

    log.info("Scanning Google Drive folders...")
    txt_files = [f for f in _walk_files(service, txt_id, list_children) if f["name"].lower().endswith(".txt")]
    audio_files = [
        f
        for f in _walk_files(service, audio_id, list_children)
        if f["name"].lower().endswith(".mp3") and not is_temp(f["name"]) and int(f.get("size", 0) or 0) > 0
    ]

    txt_by_folder: Dict[str, List[str]] = {}
    for f in txt_files:
        if _matches_target_folder(f["rel_folder"], target_folder):
            key = f["rel_folder"] or "Root_Files"
            txt_by_folder.setdefault(key, []).append(os.path.splitext(f["name"])[0].lower())

    mp3_by_folder: Dict[str, set] = {}
    for f in audio_files:
        if _matches_target_folder(f["rel_folder"], target_folder):
            key = f["rel_folder"] or "Root_Files"
            mp3_by_folder.setdefault(key, set()).add(os.path.splitext(f["name"])[0].lower())

    total_txt = 0
    total_done = 0
    rows = []
    lines = ["### Folder Scan Summary", "", "| Folder | TXT Files | MP3 Completed | Pending |", "|---|---:|---:|---:|"]

    all_folders = sorted(set(txt_by_folder.keys()) | set(mp3_by_folder.keys()), key=natural_sort_key)
    for folder in all_folders:
        t_list = txt_by_folder.get(folder, [])
        m_set = mp3_by_folder.get(folder, set())
        done = sum(1 for base in t_list if base in m_set)
        pend = max(0, len(t_list) - done)
        total_txt += len(t_list)
        total_done += done
        log.info("  [%s] TXT=%d | MP3=%d | Done=%d | Pending=%d", folder, len(t_list), len(m_set), done, pend)
        lines.append(f"| `{folder}` | {len(t_list)} | {done} | {pend} |")
        rows.append({"folder": folder, "txt": len(t_list), "mp3": len(m_set), "done": done, "pending": pend})

    total_pending = max(0, total_txt - total_done)
    log.info("TOTAL: %d TXT | %d Completed | %d Pending", total_txt, total_done, total_pending)
    lines.append(f"| **TOTAL** | **{total_txt}** | **{total_done}** | **{total_pending}** |")
    write_summary("\n".join(lines))
    write_report(
        "scan",
        f"Scan complete: {total_txt} TXT | {total_done} Completed | {total_pending} Pending",
        rows=rows,
    )
    return 0


def run_clean_chunks_task(service, audio_id: str, target_folder: str, helpers: dict) -> int:
    list_children = helpers["list_children"]
    is_temp = helpers["is_temp_chunk_file"]
    retry = helpers["drive_call_with_retry"]

    files = _walk_files(service, audio_id, list_children)
    deleted = 0
    for f in files:
        if not _matches_target_folder(f["rel_folder"], target_folder):
            continue
        if is_temp(f["name"]):
            _delete_drive_file(service, f["id"], f["name"], retry)
            deleted += 1
            log.info("Deleted temp chunk: %s/%s", f["rel_folder"] or "root", f["name"])

    log.info("Clean Chunks complete. Deleted %d temp chunk file(s).", deleted)
    write_summary(f"### Clean Temp Chunks\nDeleted **{deleted}** temporary chunk file(s).")
    write_report("clean_chunks", f"Deleted {deleted} temporary chunk file(s).")
    return 0


def run_clean_dupes_task(service, audio_id: str, target_folder: str, helpers: dict) -> int:
    list_children = helpers["list_children"]
    is_temp = helpers["is_temp_chunk_file"]
    retry = helpers["drive_call_with_retry"]

    files = _walk_files(service, audio_id, list_children)
    groups: Dict[Tuple[str, str], List[dict]] = {}
    for f in files:
        if not _matches_target_folder(f["rel_folder"], target_folder):
            continue
        if not f["name"].lower().endswith(".mp3") or is_temp(f["name"]):
            continue
        stem = os.path.splitext(f["name"])[0]
        base = re.sub(r"(?:\s+\(\d+\)|\s+-\s+Copy|\s+copy)+\s*$", "", stem, flags=re.IGNORECASE).strip()
        groups.setdefault((f["rel_folder"], base.lower()), []).append(f)

    removed = 0
    for file_list in groups.values():
        if len(file_list) > 1:
            file_list.sort(key=lambda x: (len(x["name"]), -int(x.get("size", 0) or 0)))
            for dup in file_list[1:]:
                _delete_drive_file(service, dup["id"], dup["name"], retry)
                removed += 1
                log.info("Deleted duplicate: %s/%s", dup["rel_folder"] or "root", dup["name"])

    log.info("Clean Dupes complete. Removed %d duplicate file(s).", removed)
    write_summary(f"### Clean Duplicate MP3s\nRemoved **{removed}** duplicate file(s).")
    write_report("clean_dupes", f"Removed {removed} duplicate MP3 file(s).")
    return 0


def run_delete_audio_task(service, audio_id: str, target_folder: str, helpers: dict) -> int:
    list_children = helpers["list_children"]
    retry = helpers["drive_call_with_retry"]

    files = _walk_files(service, audio_id, list_children)
    deleted = 0
    protected = 0
    for f in files:
        if not _matches_target_folder(f["rel_folder"], target_folder):
            continue
        name_low = f["name"].lower()
        if not name_low.endswith((".mp3", ".mp4")):
            continue
        is_merged = " to " in name_low or "merge" in name_low or bool(re.search(r"\d+\s*-\s*\d+", name_low))
        if is_merged:
            protected += 1
            continue
        _delete_drive_file(service, f["id"], f["name"], retry)
        deleted += 1

    log.info("Delete Target Audio complete. Deleted=%d | Protected merged=%d", deleted, protected)
    write_summary(
        f"### Delete Target Audio\nDeleted **{deleted}** individual file(s). Safely protected **{protected}** merged file(s)."
    )
    write_report("delete_audio", f"Deleted {deleted} individual file(s). Protected {protected} merged file(s).")
    return 0


def run_move_merged_task(service, audio_id: str, target_folder: str, helpers: dict) -> int:
    list_children = helpers["list_children"]
    retry = helpers["drive_call_with_retry"]

    moved = 0

    def _walk(fid: str, rel: str, parent_id: Optional[str]) -> None:
        nonlocal moved
        for item in list_children(service, fid):
            if item["mimeType"] == FOLDER_MIME:
                child_rel = f"{rel}/{item['name']}" if rel else item["name"]
                _walk(item["id"], child_rel, fid)
            elif item["name"].lower().endswith(".mp3") and rel.endswith("merge_audio") and parent_id:
                parent_rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
                if not _matches_target_folder(parent_rel, target_folder):
                    continue

                def _move():
                    service.files().update(
                        fileId=item["id"],
                        addParents=parent_id,
                        removeParents=fid,
                        supportsAllDrives=True,
                    ).execute()

                retry(_move, f"move({item['name']})")
                moved += 1
                log.info("Moved merged file to parent: %s", item["name"])

    _walk(audio_id, "", None)
    log.info("Move Merged complete. Moved %d file(s).", moved)
    write_summary(f"### Move Merged to Main\nMoved **{moved}** file(s).")
    write_report("move_merged", f"Moved {moved} merged file(s) to parent novel folder.")
    return 0


def run_merge_task(
    service,
    audio_id: str,
    target_folder: str,
    chapter_range_str: str,
    chunk_size: int,
    dest_name: str,
    helpers: dict,
) -> int:
    list_children = helpers["list_children"]
    natural_sort_key = helpers["natural_sort_key"]
    is_temp = helpers["is_temp_chunk_file"]
    retry = helpers["drive_call_with_retry"]
    find_or_create = helpers["find_or_create_subfolder"]
    upload_mp3_file = helpers["upload_mp3_file"]
    extract_ch = helpers["extract_chapter_num"]

    from googleapiclient.http import MediaIoBaseDownload
    import io

    ch_range = parse_chapter_range(chapter_range_str)
    chunk_size = max(1, chunk_size)
    dest_name = (dest_name or "Telegram").strip() or "Telegram"

    parent_id = _get_parent_folder_id(service, audio_id, retry) or audio_id
    cache: Dict[Tuple[str, str], str] = {}
    merge_root = find_or_create(service, parent_id, "HI_Merge_Audio", cache)
    dest_dir = find_or_create(service, merge_root, dest_name, cache)

    all_files = _walk_files(service, audio_id, list_children)
    by_folder: Dict[str, List[dict]] = {}
    for f in all_files:
        if "merge_audio" in f["rel_folder"].lower():
            continue
        if not f["name"].lower().endswith(".mp3") or is_temp(f["name"]):
            continue
        if int(f.get("size", 0) or 0) <= 0:
            continue
        if not _matches_target_folder(f["rel_folder"], target_folder):
            continue
        key = f["rel_folder"] or "Root_Files"
        by_folder.setdefault(key, []).append(f)

    total_merged = 0
    with tempfile.TemporaryDirectory(prefix="drive_merge_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for folder_name in sorted(by_folder.keys(), key=natural_sort_key):
            files = sorted(by_folder[folder_name], key=lambda x: natural_sort_key(x["name"]))
            if ch_range:
                r_start, r_end = ch_range
                files = [f for f in files if (extract_ch(f["name"]) is not None and r_start <= extract_ch(f["name"]) <= r_end)]
            if not files:
                continue

            clean_f_name = re.sub(r"_?[Cc]hapters?$", "", folder_name.replace("/", "_"))
            if clean_f_name == "Root_Files":
                clean_f_name = "Merged_Audio"

            novel_dir = find_or_create(service, dest_dir, clean_f_name, cache)
            existing_names = {x["name"].lower() for x in list_children(service, novel_dir)}

            for i in range(0, len(files), chunk_size):
                chunk = files[i : i + chunk_size]
                s_ch = extract_ch(chunk[0]["name"]) or 0
                e_ch = extract_ch(chunk[-1]["name"]) or s_ch
                out_name = f"Chapter {s_ch} to {e_ch} {clean_f_name}.mp3"

                if out_name.lower() in existing_names:
                    log.info("Skipping existing merged file: %s", out_name)
                    continue

                out_path = tmp_root / out_name
                try:
                    with open(out_path, "wb") as outfile:
                        for f in chunk:
                            def _dl(fid=f["id"]):
                                req = service.files().get_media(fileId=fid, supportsAllDrives=True)
                                buf = io.BytesIO()
                                dl = MediaIoBaseDownload(buf, req)
                                done = False
                                while not done:
                                    _, done = dl.next_chunk()
                                return buf.getvalue()

                            data = retry(_dl, f"download({f['name']})")
                            outfile.write(data)

                    upload_mp3_file(service, out_path, out_name, novel_dir)
                    existing_names.add(out_name.lower())
                    total_merged += 1
                    log.info("Merged & uploaded -> %s", out_name)
                finally:
                    if out_path.exists():
                        try:
                            out_path.unlink()
                        except OSError:
                            pass

    log.info("Fast Merge complete. Created %d merged file(s) in HI_Merge_Audio/%s", total_merged, dest_name)
    write_summary(f"### Fast Merge Audio\nCreated **{total_merged}** merged file(s) inside `HI_Merge_Audio/{dest_name}`.")
    write_report("merge", f"Created {total_merged} merged file(s) inside HI_Merge_Audio/{dest_name}.")
    return 0


def run_zip_task(service, audio_id: str, target_folder: str, helpers: dict) -> int:
    list_children = helpers["list_children"]
    natural_sort_key = helpers["natural_sort_key"]
    is_temp = helpers["is_temp_chunk_file"]
    retry = helpers["drive_call_with_retry"]
    find_or_create = helpers["find_or_create_subfolder"]

    from googleapiclient.http import MediaIoBaseDownload
    import io

    cache: Dict[Tuple[str, str], str] = {}
    zip_dir_id = find_or_create(service, audio_id, "Zipped_Backups", cache)
    existing_zips = {x["name"].lower() for x in list_children(service, zip_dir_id)}

    all_files = _walk_files(service, audio_id, list_children)
    by_folder: Dict[str, List[dict]] = {}
    for f in all_files:
        if "zipped_backups" in f["rel_folder"].lower():
            continue
        if not f["name"].lower().endswith((".mp3", ".mp4")) or is_temp(f["name"]):
            continue
        if int(f.get("size", 0) or 0) <= 0:
            continue
        if not _matches_target_folder(f["rel_folder"], target_folder):
            continue
        key = f["rel_folder"] or "Root_Files"
        by_folder.setdefault(key, []).append(f)

    created = 0
    chunk_size = 15
    with tempfile.TemporaryDirectory(prefix="drive_zip_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for folder_name in sorted(by_folder.keys(), key=natural_sort_key):
            files = sorted(by_folder[folder_name], key=lambda x: natural_sort_key(x["name"]))
            safe_base = folder_name.replace("/", "_").replace("\\", "_")
            for idx in range(0, len(files), chunk_size):
                part_num = (idx // chunk_size) + 1
                zip_name = f"part-{part_num}_{safe_base}.zip"
                if zip_name.lower() in existing_zips:
                    log.info("Skipping existing ZIP: %s", zip_name)
                    continue
                part_files = files[idx : idx + chunk_size]
                zip_path = tmp_root / zip_name
                try:
                    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
                        for f in part_files:
                            def _dl(fid=f["id"]):
                                req = service.files().get_media(fileId=fid, supportsAllDrives=True)
                                buf = io.BytesIO()
                                dl = MediaIoBaseDownload(buf, req)
                                done = False
                                while not done:
                                    _, done = dl.next_chunk()
                                return buf.getvalue()

                            zf.writestr(f["name"], retry(_dl, f"download({f['name']})"))

                    def _upload_zip():
                        media = MediaFileUpload(str(zip_path), mimetype="application/zip", resumable=True)
                        return (
                            service.files()
                            .create(
                                body={"name": zip_name, "parents": [zip_dir_id]},
                                media_body=media,
                                fields="id",
                                supportsAllDrives=True,
                            )
                            .execute()
                        )

                    retry(_upload_zip, f"upload({zip_name})")
                    existing_zips.add(zip_name.lower())
                    created += 1
                    log.info("Created & uploaded ZIP: %s (%d files)", zip_name, len(part_files))
                finally:
                    if zip_path.exists():
                        try:
                            zip_path.unlink()
                        except OSError:
                            pass

    log.info("Zip task complete. Uploaded %d ZIP archive(s) to Zipped_Backups.", created)
    write_summary(f"### Zip to Google Drive\nUploaded **{created}** ZIP file(s) to `Zipped_Backups`.")
    write_report("zip", f"Uploaded {created} ZIP archive(s) to Zipped_Backups.")
    return 0


def run_extract_zip_task(
    service,
    txt_id: str,
    audio_id: str,
    zip_password: str,
    helpers: dict,
) -> int:
    """Extracts ZIP files from <worker1>/zip directly into temp_txt / hindi_temp_txt."""
    import io
    from googleapiclient.http import MediaIoBaseDownload

    list_children = helpers["list_children"]
    retry = helpers["drive_call_with_retry"]
    find_or_create = helpers["find_or_create_subfolder"]

    parent_id = _get_parent_folder_id(service, txt_id, retry) or _get_parent_folder_id(service, audio_id, retry)
    if not parent_id:
        log.error("Could not find parent worker1 folder for zip extraction.")
        write_report("extract_zip", "Error: Could not find parent Drive folder.")
        return 1

    cache: Dict[Tuple[str, str], str] = {}
    siblings = list_children(service, parent_id)
    sib_map = {s["name"]: s["id"] for s in siblings if s["mimeType"] == FOLDER_MIME}

    zip_dir_id = sib_map.get("zip") or find_or_create(service, parent_id, "zip", cache)
    en_txt_root = sib_map.get("temp_txt") or txt_id
    hi_txt_root = sib_map.get("hindi_temp_txt") or txt_id
    en_audio_root = sib_map.get("temp_audio") or audio_id
    hi_audio_root = sib_map.get("hindi_temp_audio") or audio_id

    zip_files = [f for f in list_children(service, zip_dir_id) if f["name"].lower().endswith(".zip")]
    if not zip_files:
        log.info("No ZIP files found inside worker1/zip.")
        write_summary("### Extract ZIPs\nNo `.zip` files found in `worker1/zip`.")
        write_report("extract_zip", "No ZIP files found in worker1/zip.")
        return 0

    pwd_bytes = zip_password.encode("utf-8") if zip_password else None
    extracted_zips = 0
    uploaded_files = 0
    failed_zips = 0
    rows: List[Dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="drive_unzip_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for zf_info in zip_files:
            zip_name = zf_info["name"]
            raw_stem = os.path.splitext(zip_name)[0]
            is_hindi_zip = bool(re.search(r"(?:^|[\s_-])(?:hindi|hi)(?:$|[\s_.-])", raw_stem, re.IGNORECASE))
            folder_name = re.sub(r"[\s_-]*(?:hindi|hi)(?=[\s_-]|$)", "", raw_stem, flags=re.IGNORECASE).strip(" _-") or "Extracted_Novel"

            base_txt_root = hi_txt_root if is_hindi_zip else en_txt_root
            base_audio_root = hi_audio_root if is_hindi_zip else en_audio_root
            novel_txt_dir_id = find_or_create(service, base_txt_root, folder_name, cache)
            find_or_create(service, base_audio_root, folder_name, cache)

            local_zip = tmp_root / zip_name
            extract_dir = tmp_root / f"ext_{extracted_zips + failed_zips}"
            extract_dir.mkdir(parents=True, exist_ok=True)
            this_uploaded = 0

            try:
                log.info("Downloading ZIP: %s", zip_name)

                def _dl_zip(fid=zf_info["id"]):
                    req = service.files().get_media(fileId=fid, supportsAllDrives=True)
                    buf = io.BytesIO()
                    dl = MediaIoBaseDownload(buf, req)
                    done = False
                    while not done:
                        _, done = dl.next_chunk()
                    return buf.getvalue()

                local_zip.write_bytes(retry(_dl_zip, f"download({zip_name})"))

                with zipfile.ZipFile(local_zip, "r") as zref:
                    zref.extractall(extract_dir, pwd=pwd_bytes)

                # Flatten single nested folder matching novel name
                top_items = list(extract_dir.iterdir())
                if len(top_items) == 1 and top_items[0].is_dir() and top_items[0].name.lower() == folder_name.lower():
                    work_root = top_items[0]
                else:
                    work_root = extract_dir

                existing_cache: Dict[str, set] = {}

                def _upload_file_to_dir(local_file: Path, target_dir_id: str) -> bool:
                    if target_dir_id not in existing_cache:
                        existing_cache[target_dir_id] = {x["name"].lower() for x in list_children(service, target_dir_id)}
                    if local_file.name.lower() in existing_cache[target_dir_id]:
                        return False
                    mime = "text/plain" if local_file.suffix.lower() == ".txt" else "application/octet-stream"

                    def _up():
                        media = MediaFileUpload(str(local_file), mimetype=mime, resumable=False)
                        return (
                            service.files()
                            .create(
                                body={"name": local_file.name, "parents": [target_dir_id]},
                                media_body=media,
                                fields="id",
                                supportsAllDrives=True,
                            )
                            .execute()
                        )

                    retry(_up, f"upload({local_file.name})")
                    existing_cache[target_dir_id].add(local_file.name.lower())
                    return True

                hi_novel_txt_id = None
                for root_str, _, files_list in os.walk(work_root):
                    root_path = Path(root_str)
                    in_processed = "_Processed_Outputs" in root_path.parts
                    if in_processed and not is_hindi_zip:
                        if hi_novel_txt_id is None:
                            hi_novel_txt_id = find_or_create(service, hi_txt_root, folder_name, cache)
                        dest_dir_id = hi_novel_txt_id
                    else:
                        rel_parts = [p for p in root_path.relative_to(work_root).parts if p and p != "."]
                        dest_dir_id = novel_txt_dir_id
                        for seg in rel_parts:
                            dest_dir_id = find_or_create(service, dest_dir_id, seg, cache)

                    for fname in files_list:
                        fpath = root_path / fname
                        if _upload_file_to_dir(fpath, dest_dir_id):
                            this_uploaded += 1
                            uploaded_files += 1

                extracted_zips += 1
                rows.append({"folder": folder_name, "txt": this_uploaded, "mp3": 0, "done": this_uploaded, "pending": 0})
                log.info("Extracted %s -> %s (%d new files uploaded)", zip_name, folder_name, this_uploaded)
            except Exception as exc:
                failed_zips += 1
                log.error("Failed to extract %s: %s", zip_name, exc)
            finally:
                if local_zip.exists():
                    try:
                        local_zip.unlink()
                    except OSError:
                        pass
                shutil.rmtree(extract_dir, ignore_errors=True)

    summary = f"Extracted {extracted_zips} ZIP(s) | Uploaded {uploaded_files} new file(s) | Failed: {failed_zips}"
    log.info("Extract ZIPs complete: %s", summary)
    write_summary(f"### Extract ZIPs\n{summary}")
    write_report("extract_zip", summary, rows=rows)
    return 0


def find_completed_novels(
    service,
    txt_id: str,
    audio_id: str,
    target_folder: str,
    helpers: dict,
) -> List[Tuple[str, int]]:
    """Returns list of (rel_folder, total_chapters) for novels where ALL .txt chapters have a valid .mp3."""
    list_children = helpers["list_children"]
    natural_sort_key = helpers["natural_sort_key"]
    is_temp = helpers["is_temp_chunk_file"]

    txt_files = [f for f in _walk_files(service, txt_id, list_children) if f["name"].lower().endswith(".txt")]
    audio_files = [
        f
        for f in _walk_files(service, audio_id, list_children)
        if f["name"].lower().endswith(".mp3") and not is_temp(f["name"]) and int(f.get("size", 0) or 0) > 0
    ]

    txt_by_folder: Dict[str, List[str]] = {}
    for f in txt_files:
        if _matches_target_folder(f["rel_folder"], target_folder) and f["rel_folder"]:
            txt_by_folder.setdefault(f["rel_folder"], []).append(os.path.splitext(f["name"])[0].lower())

    mp3_by_folder: Dict[str, set] = {}
    for f in audio_files:
        if _matches_target_folder(f["rel_folder"], target_folder) and f["rel_folder"]:
            mp3_by_folder.setdefault(f["rel_folder"], set()).add(os.path.splitext(f["name"])[0].lower())

    completed: List[Tuple[str, int]] = []
    for folder in sorted(txt_by_folder.keys(), key=natural_sort_key):
        t_list = txt_by_folder[folder]
        m_set = mp3_by_folder.get(folder, set())
        done = sum(1 for base in t_list if base in m_set)
        if t_list and done >= len(t_list):
            completed.append((folder, len(t_list)))

    return completed


def run_video_task(
    service,
    audio_id: str,
    target_folder: str,
    channel_name: str,
    helpers: dict,
    is_en: bool = False,
    deadline_monotonic: Optional[float] = None,
) -> int:
    """Runs the exact Colab-ported OpenCV + FFmpeg AI Video Batch Processor."""
    import video_maker

    log.info("Starting AI Video Batch Processor | Channel=%s | Target=%s", channel_name, target_folder)
    result = video_maker.run_video_batch(
        service=service,
        audio_root_id=audio_id,
        helpers=helpers,
        target_folder=target_folder,
        channel_name=channel_name,
        is_en=is_en,
        deadline_monotonic=deadline_monotonic,
    )
    summary = result["message"]
    log.info("Video generation complete: %s", summary)
    write_summary(f"### AI Video Generation (`{channel_name}`)\n{summary}")
    write_report("make_video", summary)
    return 0 if result["failed"] == 0 else 0


def run_auto_pipeline_task(
    service,
    txt_id: str,
    audio_id: str,
    target_folder: str,
    helpers: dict,
    telegram_chunk_size: int = 5,
    youtube_chunk_size: int = 10,
    video_channel: str = "YouTube1",
    is_en: bool = False,
    deadline_monotonic: Optional[float] = None,
) -> int:
    """Autonomous Agent Pipeline for completed novels:
    1. Detect every novel where ALL .txt chapters have been converted to .mp3 (0 pending).
    2. Merge 1-5 chapters  -> HI_Merge_Audio/Telegram/<Novel>/
    3. Merge 1-10 chapters -> HI_Merge_Audio/YouTube1/<Novel>/
    4. Render MP4 videos   -> output/hindi_video/<Novel>/ (from YouTube1 merged audio)
    """
    import time
    import video_maker

    log.info("=========================================================")
    log.info("AUTO-AGENT PIPELINE | Checking for completed novels...")
    log.info("Telegram chunk: %d | YouTube1 chunk: %d | Video channel: %s", telegram_chunk_size, youtube_chunk_size, video_channel)
    log.info("=========================================================")

    completed = find_completed_novels(service, txt_id, audio_id, target_folder, helpers)
    if not completed:
        msg = "No fully completed novels found yet (still have pending chapters)."
        log.info(msg)
        write_summary(f"### Auto-Agent Pipeline\n{msg}")
        write_report("auto_pipeline", msg)
        return 0

    rows: List[Dict[str, Any]] = []
    notes: List[str] = []

    for novel_folder, ch_count in completed:
        if deadline_monotonic and time.monotonic() >= deadline_monotonic:
            notes.append(f"Stopped early before '{novel_folder}' (safe runtime limit reached).")
            break

        log.info(">>> COMPLETED NOVEL DETECTED: '%s' (%d chapters)", novel_folder, ch_count)

        # Step 1: Merge 1-5 -> Telegram
        log.info("  [1/4] Merging %d-chapter parts -> HI_Merge_Audio/Telegram ...", telegram_chunk_size)
        run_merge_task(service, audio_id, novel_folder, "all", telegram_chunk_size, "Telegram", helpers)

        if deadline_monotonic and time.monotonic() >= deadline_monotonic:
            notes.append(f"Stopped early after Telegram merge for '{novel_folder}'.")
            break

        # Step 2: Merge 1-10 -> YouTube1
        log.info("  [2/4] Merging %d-chapter parts -> HI_Merge_Audio/%s ...", youtube_chunk_size, video_channel)
        run_merge_task(service, audio_id, novel_folder, "all", youtube_chunk_size, video_channel, helpers)

        if deadline_monotonic and time.monotonic() >= deadline_monotonic:
            notes.append(f"Stopped early after {video_channel} merge for '{novel_folder}'.")
            break

        # Step 3: Render MP4 videos from YouTube1 folder (strict matching cover image)
        clean_novel_name = re.sub(r"_?[Cc]hapters?$", "", novel_folder.replace("/", "_"))
        log.info("  [3/4] Rendering MP4 videos for '%s' from %s ...", clean_novel_name, video_channel)
        vid_res = video_maker.run_video_batch(
            service=service,
            audio_root_id=audio_id,
            helpers=helpers,
            target_folder=clean_novel_name,
            channel_name=video_channel,
            is_en=is_en,
            deadline_monotonic=deadline_monotonic,
        )

        # Step 4: Send merged 1-5 MP3s to Telegram channel (after merges & video are saved)
        tg_summary = "skipped (Telegram secrets not set)"
        if os.environ.get("TG_API_ID", "").strip() and os.environ.get("TG_API_HASH", "").strip() and os.environ.get("TG_SESSION_STRING", "").strip():
            if deadline_monotonic and time.monotonic() >= deadline_monotonic:
                notes.append(f"Stopped early before Telegram upload for '{novel_folder}'.")
                break
            log.info("  [4/4] Sending '%s' (1-%d merged MP3s) to Telegram...", clean_novel_name, telegram_chunk_size)
            try:
                import telegram_uploader

                worker_root_id = _get_parent_folder_id(service, audio_id, helpers["drive_call_with_retry"]) or audio_id
                tg_res = telegram_uploader.run_send_telegram_task(service, worker_root_id, clean_novel_name, helpers)
                tg_summary = f"sent={tg_res['uploaded']}, failed={tg_res['failed']}"
                log.info("  [4/4] Telegram complete for '%s': %s", clean_novel_name, tg_summary)
            except Exception as exc:
                tg_summary = f"error: {exc}"
                log.error("  [4/4] Telegram upload failed for '%s': %s", clean_novel_name, exc)
        else:
            log.warning("  [4/4] Skipping Telegram upload — TG_API_ID/TG_API_HASH/TG_SESSION_STRING not configured.")

        rows.append(
            {
                "folder": novel_folder,
                "txt": ch_count,
                "mp3": ch_count,
                "done": vid_res["rendered"],
                "pending": vid_res["failed"],
            }
        )
        notes.append(
            f"{novel_folder}: merged Telegram ({telegram_chunk_size}) + {video_channel} ({youtube_chunk_size}) | "
            f"{vid_res['message']} | Telegram: {tg_summary}"
        )

    summary = f"Auto-Agent finished for {len(completed)} completed novel(s)."
    log.info("=========================================================")
    log.info(summary)
    log.info("=========================================================")
    write_summary(f"### Auto-Agent Pipeline\n{summary}\n" + "\n".join(f"- {n}" for n in notes))
    write_report("auto_pipeline", summary, rows=rows, notes=notes)
    return 0


def run_setup_worker1_task(service, txt_id: str, audio_id: str, helpers: dict) -> int:
    """Auto-creates the exact worker1 subfolder structure inside worker1/ on Google Drive."""
    list_children = helpers["list_children"]
    retry = helpers["drive_call_with_retry"]
    find_or_create = helpers["find_or_create_subfolder"]

    cache: Dict[Tuple[str, str], str] = {}

    # Try parent of AUDIO_FOLDER_ID or TXT_FOLDER_ID first; otherwise find/create 'worker1' in Drive root
    worker1_id = None
    if audio_id:
        parent_id = _get_parent_folder_id(service, audio_id, retry)
        if parent_id:
            worker1_id = parent_id
    if not worker1_id and txt_id:
        parent_id = _get_parent_folder_id(service, txt_id, retry)
        if parent_id:
            worker1_id = parent_id
    if not worker1_id:
        worker1_id = find_or_create(service, "root", "worker1", cache)

    # Check if that parent folder is literally named 'worker1'; if not, create/use 'worker1' inside Drive root
    def _get_meta():
        return service.files().get(fileId=worker1_id, fields="id,name", supportsAllDrives=True).execute()

    meta = retry(_get_meta, f"get_meta({worker1_id})")
    if meta.get("name", "").lower() != "worker1":
        # Create worker1 at root so we never pollute an unrelated folder
        worker1_id = find_or_create(service, "root", "worker1", cache)
        log.info("Parent folder was '%s'; using Drive root folder 'worker1' (id=%s)", meta.get("name"), worker1_id)
    else:
        log.info("Found existing 'worker1' folder (id=%s)", worker1_id)

    structure = {
        "epub": [],
        "zip": [],
        "temp_txt": [],
        "temp_audio": [],
        "hindi_temp_txt": [],
        "hindi_temp_audio": [],
        "Image": [],
        "hindi_Image": [],
        "temp_image": [],
        "EN_Merge_Audio": ["Telegram", "YouTube1", "YouTube2"],
        "HI_Merge_Audio": ["Telegram", "YouTube1", "YouTube2"],
        "output": ["english_video", "hindi_video"],
    }

    created_ids: Dict[str, str] = {"worker1": worker1_id}
    notes: List[str] = [f"worker1 ID: {worker1_id}"]
    rows: List[Dict[str, Any]] = []

    for top_name, children in structure.items():
        top_id = find_or_create(service, worker1_id, top_name, cache)
        created_ids[top_name] = top_id
        rows.append({"folder": f"worker1/{top_name}", "txt": 1, "mp3": len(children), "done": 1, "pending": 0})
        if top_name in ("hindi_temp_txt", "hindi_temp_audio", "hindi_Image"):
            notes.append(f"{top_name} ID: {top_id}")
        for sub_name in children:
            sub_id = find_or_create(service, top_id, sub_name, cache)
            created_ids[f"{top_name}/{sub_name}"] = sub_id
            rows.append({"folder": f"worker1/{top_name}/{sub_name}", "txt": 1, "mp3": 0, "done": 1, "pending": 0})

    summary = f"worker1 setup complete: {len(rows)} folder(s) verified/created."
    log.info(summary)
    write_summary(f"### Setup `worker1` Folders\n{summary}\n" + "\n".join(f"- `{n}`" for n in notes))
    write_report("setup_worker1", summary, rows=rows, notes=notes)
    return 0


def run_preview_images_task(
    service,
    audio_id: str,
    target_folder: str,
    channel_name: str,
    helpers: dict,
    is_en: bool = False,
) -> int:
    """Scans novel folders & previews which ones have a strict matching cover image for video rendering."""
    import video_maker

    list_children = helpers["list_children"]
    natural_sort_key = helpers["natural_sort_key"]
    retry = helpers["drive_call_with_retry"]
    find_or_create = helpers["find_or_create_subfolder"]

    cache: Dict[Tuple[str, str], str] = {}
    base_dir_id = _get_parent_folder_id(service, audio_id, retry) or audio_id
    merge_folder_name = "EN_Merge_Audio" if is_en else "HI_Merge_Audio"
    image_folder_name = "Image" if is_en else "hindi_Image"
    channel_name = (channel_name or "YouTube1").strip() or "YouTube1"

    image_dir_id = find_or_create(service, base_dir_id, image_folder_name, cache)
    image_items = [
        f["name"]
        for f in list_children(service, image_dir_id)
        if f["mimeType"] != FOLDER_MIME and Path(f["name"]).suffix.lower() in video_maker.IMAGE_EXTS
    ]
    image_items.sort(key=natural_sort_key)

    merge_root_id = find_or_create(service, base_dir_id, merge_folder_name, cache)
    channel_dir_id = find_or_create(service, merge_root_id, channel_name, cache)
    merged_novels = [f for f in list_children(service, channel_dir_id) if f["mimeType"] == FOLDER_MIME]

    # Also include novels found directly in AUDIO_FOLDER_ID if not yet merged
    raw_novels = [f for f in list_children(service, audio_id) if f["mimeType"] == FOLDER_MIME]

    novel_names = sorted({f["name"] for f in merged_novels} | {f["name"] for f in raw_novels}, key=natural_sort_key)
    tf_norm = (target_folder or "all").strip().lower()
    if tf_norm != "all":
        novel_names = [n for n in novel_names if n.lower() == tf_norm]

    merged_map = {f["name"]: f["id"] for f in merged_novels}
    raw_map = {f["name"]: f["id"] for f in raw_novels}

    rows: List[Dict[str, Any]] = []
    notes: List[str] = [f"Images available in worker1/{image_folder_name}/: {len(image_items)}"]
    ready_count = 0
    missing_count = 0

    for novel in novel_names:
        raw_count = 0
        if novel in raw_map:
            raw_count = sum(1 for x in list_children(service, raw_map[novel]) if x["name"].lower().endswith(".mp3"))
        yt_count = 0
        if novel in merged_map:
            yt_count = sum(1 for x in list_children(service, merged_map[novel]) if x["name"].lower().endswith(".mp3"))

        matched_img = video_maker.find_best_image_match(novel, image_items)
        if matched_img:
            ready_count += 1
            notes.append(f"READY | {novel} -> '{matched_img}' ({yt_count} {channel_name} merged, {raw_count} single MP3)")
            rows.append({"folder": f"{novel}  [IMG: {matched_img}]", "txt": raw_count, "mp3": yt_count, "done": 1, "pending": 0})
        else:
            missing_count += 1
            notes.append(f"MISSING IMAGE | {novel} -> no match ({yt_count} {channel_name} merged, {raw_count} single MP3)")
            rows.append({"folder": f"{novel}  [NO MATCHING IMAGE]", "txt": raw_count, "mp3": yt_count, "done": 0, "pending": 1})

    summary = f"Image Match Preview ({channel_name}): {ready_count} ready | {missing_count} missing image | {len(image_items)} image file(s)"
    log.info(summary)
    write_summary(f"### Image Match Preview (`{channel_name}`)\n{summary}\n" + "\n".join(f"- {n}" for n in notes))
    write_report("preview_images", summary, rows=rows, notes=notes)
    return 0


def run_send_telegram_task(service, audio_id: str, target_folder: str, helpers: dict) -> int:
    """Uploads merged 1-5 MP3s from worker1/HI_Merge_Audio/Telegram/ to Telegram channel."""
    import telegram_uploader

    retry = helpers["drive_call_with_retry"]
    worker_root_id = _get_parent_folder_id(service, audio_id, retry) or audio_id
    log.info("Starting Telegram Uploader | worker_root=%s | target=%s", worker_root_id, target_folder)
    res = telegram_uploader.run_send_telegram_task(service, worker_root_id, target_folder, helpers)
    summary = f"Telegram Upload complete: {res['uploaded']} sent | {res['skipped']} skipped | {res['failed']} failed"
    log.info(summary)
    notes = res.get("notes", [])
    write_summary(f"### Send to Telegram\n{summary}\n" + "\n".join(f"- {n}" for n in notes))
    write_report("send_telegram", summary, notes=notes)
    return 0
