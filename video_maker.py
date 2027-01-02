"""Cloud AI Video Batch Processor (exact headless port of Colab script).

Uses Google Drive API v3 + OpenCV + NumPy + FFmpeg to render still-image MP4 videos
from merged audio files (e.g. worker1/HI_Merge_Audio/YouTube1/<Novel>/*.mp3).

Folder layout (under worker1/):
- settings.json            -> optional JSON settings exported from Colab UI
- hindi_Image/ (or Image/) -> base cover images auto-matched by novel name
- HI_Merge_Audio/YouTube1/ -> merged audio input channel (configurable)
- temp_image/              -> cached rendered title overlay JPGs
- output/hindi_video/      -> final rendered MP4 videos (english_video/ for EN)
"""

from __future__ import annotations

import concurrent.futures
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

log = logging.getLogger("drive-tts")

FOLDER_MIME = "application/vnd.google-apps.folder"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a"}

# Exact OpenCV fonts dictionary from the Colab AI Video Batch Processor
OPENCV_FONTS: Dict[str, int] = {
    "Simplex": cv2.FONT_HERSHEY_SIMPLEX,
    "Plain": cv2.FONT_HERSHEY_PLAIN,
    "Duplex": cv2.FONT_HERSHEY_DUPLEX,
    "Complex": cv2.FONT_HERSHEY_COMPLEX,
    "Triplex": cv2.FONT_HERSHEY_TRIPLEX,
    "Complex Small": cv2.FONT_HERSHEY_COMPLEX_SMALL,
    "Script Simplex": cv2.FONT_HERSHEY_SCRIPT_SIMPLEX,
    "Script Complex": cv2.FONT_HERSHEY_SCRIPT_COMPLEX,
    "Simplex Italic": cv2.FONT_HERSHEY_SIMPLEX | cv2.FONT_ITALIC,
    "Plain Italic": cv2.FONT_HERSHEY_PLAIN | cv2.FONT_ITALIC,
    "Duplex Italic": cv2.FONT_HERSHEY_DUPLEX | cv2.FONT_ITALIC,
    "Complex Italic": cv2.FONT_HERSHEY_COMPLEX | cv2.FONT_ITALIC,
    "Triplex Italic": cv2.FONT_HERSHEY_TRIPLEX | cv2.FONT_ITALIC,
    "Complex Small Italic": cv2.FONT_HERSHEY_COMPLEX_SMALL | cv2.FONT_ITALIC,
    "Script Simplex Italic": cv2.FONT_HERSHEY_SCRIPT_SIMPLEX | cv2.FONT_ITALIC,
    "Script Complex Italic": cv2.FONT_HERSHEY_SCRIPT_COMPLEX | cv2.FONT_ITALIC,
    "Modern Sans": cv2.FONT_HERSHEY_SIMPLEX,
    "Classic Serif": cv2.FONT_HERSHEY_COMPLEX,
    "Elegant Script": cv2.FONT_HERSHEY_SCRIPT_COMPLEX,
    "Typewriter": cv2.FONT_HERSHEY_PLAIN,
    "Bold Impact": cv2.FONT_HERSHEY_TRIPLEX,
    "Small Caps": cv2.FONT_HERSHEY_COMPLEX_SMALL,
    "Handwriting": cv2.FONT_HERSHEY_SCRIPT_SIMPLEX,
    "Futuristic": cv2.FONT_HERSHEY_DUPLEX,
    "Modern Sans Italic": cv2.FONT_HERSHEY_SIMPLEX | cv2.FONT_ITALIC,
    "Classic Serif Italic": cv2.FONT_HERSHEY_COMPLEX | cv2.FONT_ITALIC,
}

DEFAULT_SETTINGS: Dict[str, Any] = {
    "channel": "YouTube1",
    "resolution": 1080,
    "aspect_ratio": "16:9",
    "speed": 1.0,
    "workers": 2,
    "naming_style": "Original Audio Name",
    "framerate": 0.1,
    "icon_style": "Speech Bubble (Tail Right)",
    "icon_color": "#ffffff",
    "text_color": "#000000",
    "text_thickness": 2.0,
    "has_shadow": False,
    "add_text": True,
    "blur_bg": True,
    "sort_desc": False,
    "master_scale": 1.0,
    "pos_x": 95,
    "pos_y": 5,
    "font_name": "Modern Sans",
}

_drive_lock = threading.Lock()


# ==========================================
# --- EXACT COLAB IMAGE & TEXT HELPERS ---
# ==========================================


def hex_to_bgr(hex_color: str) -> Tuple[int, int, int]:
    h = (hex_color or "#ffffff").lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        return (255, 255, 255)
    return int(h[4:6], 16), int(h[2:4], 16), int(h[0:2], 16)


def extract_chapter_text(filename: str) -> str:
    match = re.search(r"(?i)(?:chapter|ch|c)?[\s_\-]*(\d+)(?:[\s_\-]*(?:to|-|_)[\s_\-]*(\d+))?", filename)
    if match:
        start_num = match.group(1)
        end_num = match.group(2)
        if end_num:
            return f"Chapter {start_num} to {end_num}"
        return f"Chapter {start_num}"
    return filename.replace("_", " ").capitalize()


def extract_chapter_number(filename: str) -> int:
    match = re.search(r"\d+", filename)
    return int(match.group()) if match else 0


def find_best_image_match(audio_folder_name: str, image_names: List[str]) -> Optional[str]:
    """Exact matching logic from Colab AI Video Batch Processor."""
    if not image_names:
        return None

    audio_lower = audio_folder_name.lower()
    audio_stem = Path(audio_folder_name).stem.lower()

    for img in image_names:
        if audio_stem == Path(img).stem.lower():
            return img

    audio_words = re.findall(r"\w+", audio_lower)
    if not audio_words:
        return image_names[0]

    best_match: Optional[str] = None
    max_consecutive = 0

    for img in image_names:
        img_words = re.findall(r"\w+", img.lower())
        match_count = 0
        for i in range(min(len(audio_words), len(img_words))):
            if audio_words[i] == img_words[i]:
                match_count += 1
            else:
                break
        if match_count > max_consecutive:
            max_consecutive = match_count
            best_match = img

    if max_consecutive > 0 and best_match:
        return best_match

    audio_words_set = set(audio_words)
    max_common = 0
    for img in image_names:
        img_words = set(re.findall(r"\w+", img.lower()))
        common = len(audio_words_set.intersection(img_words))
        if common > max_common:
            max_common = common
            best_match = img

    if max_common > 0 and best_match:
        return best_match

    # Strict check: do NOT fall back to an unrelated novel's image
    return None


def format_output_stem(original_stem: str, naming_style: str) -> str:
    if naming_style == "Format: Chapter X to Y":
        temp_stem = f"Chapter {original_stem.strip()}" if re.match(r"^\d", original_stem.strip()) else original_stem
        match_range = re.search(r"(?i)(?:chapter|ch|c)?[\s_\-]*(\d+)[\s_\-]*(?:to|-|_)[\s_\-]*(\d+)", temp_stem)
        return f"Chapter {match_range.group(1)} to {match_range.group(2)}" if match_range else temp_stem
    if naming_style == "Format: Chapter X":
        match_num = re.search(r"\d+", original_stem)
        return f"Chapter {match_num.group()}" if match_num else original_stem
    return original_stem


def prepare_base_image(image_path: Path, resolution: int, apply_blur: bool, aspect_ratio: str) -> np.ndarray:
    """Exact base image resizing, padding, and hollow Gaussian blur from Colab."""
    orig_img = cv2.imread(str(image_path))
    if orig_img is None:
        raise ValueError(f"Could not load image (corrupted or unsupported): {image_path}")

    orig_h, orig_w = orig_img.shape[:2]

    if aspect_ratio == "Exact Original Size":
        target_h = orig_h
        target_w = orig_w
    else:
        target_h = int(resolution)
        if aspect_ratio == "16:9":
            target_w = int(target_h * 16 / 9)
        else:  # "Original Ratio"
            target_w = int(target_h * (orig_w / orig_h))

    # FFmpeg requires dimensions divisible by 2
    target_w, target_h = (target_w // 2) * 2, (target_h // 2) * 2

    if aspect_ratio in ("Exact Original Size", "Original Ratio"):
        return cv2.resize(orig_img, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4)

    # Standard 16:9 logic
    if apply_blur:
        bg = cv2.resize(orig_img, (target_w, target_h), interpolation=cv2.INTER_LANCZOS4)
        blur_kernel = (max(1, (target_w // 20) * 2 + 1), max(1, (target_h // 20) * 2 + 1))
        bg = cv2.GaussianBlur(bg, blur_kernel, 0)
        black_bg = np.zeros_like(bg)
        bg = cv2.addWeighted(bg, 0.5, black_bg, 0.5, 0)

        scale = min(target_w / orig_w, target_h / orig_h)
        new_w, new_h = (int(orig_w * scale) // 2) * 2, (int(orig_h * scale) // 2) * 2
        fg = cv2.resize(orig_img, (new_w, new_h), interpolation=cv2.INTER_LANCZOS4)
        x_offset, y_offset = (target_w - new_w) // 2, (target_h - new_h) // 2
        bg[y_offset : y_offset + new_h, x_offset : x_offset + new_w] = fg
        return bg

    scale = min(target_w / orig_w, target_h / orig_h)
    new_w, new_h = (int(orig_w * scale) // 2) * 2, (int(orig_h * scale) // 2) * 2
    resized_img = cv2.resize(orig_img, (new_w, new_h), interpolation=cv2.INTER_LANCZOS4)
    canvas = np.zeros((target_h, target_w, 3), dtype=np.uint8)
    x_offset, y_offset = (target_w - new_w) // 2, (target_h - new_h) // 2
    canvas[y_offset : y_offset + new_h, x_offset : x_offset + new_w] = resized_img
    return canvas


def create_title_overlay(
    base_image: np.ndarray,
    title_text: str,
    resolution: int,
    master_scale: float,
    pos_x: int,
    pos_y: int,
    icon_style: str,
    icon_color_hex: str,
    text_color_hex: str,
    text_thickness: float,
    has_shadow: bool,
    font_type: int,
) -> np.ndarray:
    """Exact 21-style title box & text overlay from Colab AI Video Batch Processor."""
    img_with_text = base_image.copy()
    if not title_text:
        return img_with_text

    font = font_type
    font_scale = (int(resolution) / 700.0) * master_scale
    thickness = max(1, int(font_scale * text_thickness))

    bg_c = hex_to_bgr(icon_color_hex)
    txt_c = hex_to_bgr(text_color_hex)
    shadow_c = (20, 20, 20)
    shadow_offset = max(2, int(font_scale * 2.5))

    lines = (
        title_text.split(" ", 1)
        if title_text.lower().startswith("chapter") and len(title_text.split(" ", 1)) > 1
        else [title_text]
    )

    max_tw, total_th = 0, 0
    line_metrics = []
    for line in lines:
        (tw, th), _ = cv2.getTextSize(line, font, font_scale, thickness)
        max_tw = max(max_tw, tw)
        line_metrics.append((tw, th))
        total_th += th

    line_spacing = int(total_th * 0.2) if len(lines) > 1 else 0
    total_text_height = total_th + line_spacing * (len(lines) - 1)

    box_padding_x = max(15, int(max_tw * 0.15))
    box_padding_y = max(15, int(total_text_height * 0.3))
    box_w = max_tw + box_padding_x * 2
    box_h = total_text_height + box_padding_y * 2

    img_h, img_w = img_with_text.shape[:2]
    max_x, max_y = max(0, img_w - box_w), max(0, img_h - box_h)

    top_left_x = int(max_x * (pos_x / 100.0))
    top_left_y = int(max_y * (pos_y / 100.0))
    bottom_right_x = top_left_x + box_w
    bottom_right_y = top_left_y + box_h

    if "Minimalist" not in icon_style:
        if "Speech Bubble" in icon_style:
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
            if "Tail Right" in icon_style:
                pt1 = (bottom_right_x - int(box_w * 0.35), bottom_right_y)
                pt2 = (bottom_right_x - int(box_w * 0.15), bottom_right_y)
                pt3 = (bottom_right_x - int(box_w * 0.20), bottom_right_y + int(box_h * 0.35))
                cv2.fillPoly(img_with_text, [np.array([pt1, pt2, pt3])], bg_c, lineType=cv2.LINE_AA)
            elif "Tail Left" in icon_style:
                pt1 = (top_left_x + int(box_w * 0.15), bottom_right_y)
                pt2 = (top_left_x + int(box_w * 0.35), bottom_right_y)
                pt3 = (top_left_x + int(box_w * 0.20), bottom_right_y + int(box_h * 0.35))
                cv2.fillPoly(img_with_text, [np.array([pt1, pt2, pt3])], bg_c, lineType=cv2.LINE_AA)
            elif "Center" in icon_style:
                pt1 = (top_left_x + int(box_w * 0.40), bottom_right_y)
                pt2 = (top_left_x + int(box_w * 0.60), bottom_right_y)
                pt3 = (top_left_x + int(box_w * 0.50), bottom_right_y + int(box_h * 0.35))
                cv2.fillPoly(img_with_text, [np.array([pt1, pt2, pt3])], bg_c, lineType=cv2.LINE_AA)
        elif "Standard Rectangle" in icon_style:
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Rounded Pill" in icon_style:
            radius = box_h // 2
            cv2.circle(img_with_text, (top_left_x + radius, top_left_y + radius), radius, bg_c, -1, lineType=cv2.LINE_AA)
            cv2.circle(img_with_text, (bottom_right_x - radius, top_left_y + radius), radius, bg_c, -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (top_left_x + radius, top_left_y), (bottom_right_x - radius, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Ribbon to Left" in icon_style:
            cv2.rectangle(img_with_text, (0, top_left_y), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Ribbon to Right" in icon_style:
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (img_w, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Modern Underline" in icon_style:
            line_thickness = max(4, int(box_h * 0.1))
            cv2.rectangle(img_with_text, (top_left_x, bottom_right_y - line_thickness), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Top Border Box" in icon_style:
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, bottom_right_y), (230, 230, 230), -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, top_left_y + max(4, int(box_h * 0.15))), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Double Outline" in icon_style:
            outline_thick = max(2, int(box_h * 0.05))
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, bottom_right_y), bg_c, outline_thick, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (top_left_x + 8, top_left_y + 8), (bottom_right_x - 8, bottom_right_y - 8), bg_c, max(1, outline_thick - 1), lineType=cv2.LINE_AA)
        elif "Left Border Box" in icon_style:
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, bottom_right_y), (230, 230, 230), -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (top_left_x + max(4, int(box_w * 0.05)), bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Right Border Box" in icon_style:
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, bottom_right_y), (230, 230, 230), -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (bottom_right_x - max(4, int(box_w * 0.05)), top_left_y), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Bottom Border Box" in icon_style:
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, bottom_right_y), (230, 230, 230), -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (top_left_x, bottom_right_y - max(4, int(box_h * 0.15))), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Floating Shadow Box" in icon_style:
            shadow_off = max(4, int(box_h * 0.1))
            cv2.rectangle(img_with_text, (top_left_x + shadow_off, top_left_y + shadow_off), (bottom_right_x + shadow_off, bottom_right_y + shadow_off), (30, 30, 30), -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Oval / Ellipse" in icon_style:
            center = (top_left_x + box_w // 2, top_left_y + box_h // 2)
            axes = (box_w // 2 + max(5, int(box_w * 0.05)), box_h // 2 + max(5, int(box_h * 0.05)))
            cv2.ellipse(img_with_text, center, axes, 0, 0, 360, bg_c, -1, lineType=cv2.LINE_AA)
        elif "Corner Brackets" in icon_style:
            thick, length = max(2, int(box_h * 0.05)), max(10, int(box_w * 0.15))
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (top_left_x + length, top_left_y + thick), bg_c, -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (top_left_x + thick, top_left_y + length), bg_c, -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (bottom_right_x - length, top_left_y), (bottom_right_x, top_left_y + thick), bg_c, -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (bottom_right_x - thick, top_left_y), (bottom_right_x, top_left_y + length), bg_c, -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (top_left_x, bottom_right_y - thick), (top_left_x + length, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (top_left_x, bottom_right_y - length), (top_left_x + thick, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (bottom_right_x - length, bottom_right_y - thick), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (bottom_right_x - thick, bottom_right_y - length), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
        elif "Hexagon Box" in icon_style:
            pts = np.array(
                [
                    [top_left_x + box_w // 5, top_left_y],
                    [bottom_right_x - box_w // 5, top_left_y],
                    [bottom_right_x, top_left_y + box_h // 2],
                    [bottom_right_x - box_w // 5, bottom_right_y],
                    [top_left_x + box_w // 5, bottom_right_y],
                    [top_left_x, top_left_y + box_h // 2],
                ],
                np.int32,
            )
            cv2.fillPoly(img_with_text, [pts], bg_c, lineType=cv2.LINE_AA)
        elif "Diamond Box" in icon_style:
            pts = np.array(
                [
                    [top_left_x + box_w // 2, top_left_y - int(box_h * 0.3)],
                    [bottom_right_x + int(box_w * 0.1), top_left_y + box_h // 2],
                    [top_left_x + box_w // 2, bottom_right_y + int(box_h * 0.3)],
                    [top_left_x - int(box_w * 0.1), top_left_y + box_h // 2],
                ],
                np.int32,
            )
            cv2.fillPoly(img_with_text, [pts], bg_c, lineType=cv2.LINE_AA)
        elif "Notepad Sheet" in icon_style:
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (top_left_x + 10, top_left_y + 5), (bottom_right_x - 10, top_left_y + max(8, int(box_h * 0.1))), (100, 100, 100), -1, lineType=cv2.LINE_AA)
        elif "Filled Brackets" in icon_style:
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (bottom_right_x, bottom_right_y), (230, 230, 230), -1, lineType=cv2.LINE_AA)
            thick = max(4, int(box_w * 0.05))
            cv2.rectangle(img_with_text, (top_left_x, top_left_y), (top_left_x + thick, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)
            cv2.rectangle(img_with_text, (bottom_right_x - thick, top_left_y), (bottom_right_x, bottom_right_y), bg_c, -1, lineType=cv2.LINE_AA)

    current_y = top_left_y + box_padding_y
    for i, line in enumerate(lines):
        tw, th = line_metrics[i]
        text_x = top_left_x + (box_w - tw) // 2
        text_y = current_y + th
        if has_shadow:
            cv2.putText(img_with_text, line, (text_x + shadow_offset, text_y + shadow_offset), font, font_scale, shadow_c, thickness, cv2.LINE_AA)
        cv2.putText(img_with_text, line, (text_x, text_y), font, font_scale, txt_c, thickness, cv2.LINE_AA)
        current_y += th + line_spacing

    return img_with_text


# ==========================================
# --- GOOGLE DRIVE HELPERS ---
# ==========================================


def _download_file(service, file_id: str, dest_path: Path, retry: Callable) -> None:
    def _dl() -> bytes:
        req = service.files().get_media(fileId=file_id, supportsAllDrives=True)
        buf = io.BytesIO()
        downloader = MediaIoBaseDownload(buf, req)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        return buf.getvalue()

    with _drive_lock:
        data = retry(_dl, f"download({dest_path.name})")
    dest_path.write_bytes(data)


def _upload_file(service, local_path: Path, name: str, parent_id: str, mimetype: str, retry: Callable) -> str:
    def _up() -> str:
        media = MediaFileUpload(str(local_path), mimetype=mimetype, resumable=True)
        created = (
            service.files()
            .create(
                body={"name": name, "parents": [parent_id]},
                media_body=media,
                fields="id",
                supportsAllDrives=True,
            )
            .execute()
        )
        return created["id"]

    with _drive_lock:
        return retry(_up, f"upload({name})")


def _load_drive_settings(service, base_dir_id: str, list_children: Callable, retry: Callable) -> Dict[str, Any]:
    """Loads worker1/settings.json if present, merged over DEFAULT_SETTINGS."""
    settings = DEFAULT_SETTINGS.copy()
    try:
        items = list_children(service, base_dir_id)
        settings_file = next((x for x in items if x["name"] == "settings.json"), None)
        if not settings_file:
            return settings

        def _dl() -> bytes:
            req = service.files().get_media(fileId=settings_file["id"], supportsAllDrives=True)
            buf = io.BytesIO()
            dl = MediaIoBaseDownload(buf, req)
            done = False
            while not done:
                _, done = dl.next_chunk()
            return buf.getvalue()

        raw = retry(_dl, "download(settings.json)").decode("utf-8", errors="replace")
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            settings.update(loaded)
            log.info("Loaded video settings from worker1/settings.json")
    except Exception as exc:
        log.warning("Could not load settings.json (using defaults): %s", exc)
    return settings


def _get_parent_folder_id(service, folder_id: str, retry: Callable) -> Optional[str]:
    forced_root = os.environ.get("WORKER_ROOT_ID", "").strip()
    if forced_root:
        return forced_root

    def _get():
        return service.files().get(fileId=folder_id, fields="parents", supportsAllDrives=True).execute()

    parents = retry(_get, f"get_parents({folder_id})").get("parents", [])
    return parents[0] if parents else None


def _render_single_video(
    service,
    audio_info: dict,
    new_stem: str,
    base_img: np.ndarray,
    settings: Dict[str, Any],
    temp_image_dir_id: str,
    existing_temp_images: Dict[str, str],
    target_output_dir_id: str,
    tmp_root: Path,
    retry: Callable,
) -> str:
    local_audio = tmp_root / f"aud_{audio_info['id']}{Path(audio_info['name']).suffix or '.mp3'}"
    local_img = tmp_root / f"img_{audio_info['id']}.jpg"
    local_mp4 = tmp_root / f"vid_{audio_info['id']}.mp4"
    img_drive_name = f"{new_stem}.jpg"
    mp4_drive_name = f"{new_stem}.mp4"

    resolution = int(settings.get("resolution", 1080))
    master_scale = float(settings.get("master_scale", 1.0))
    pos_x = int(settings.get("pos_x", 95))
    pos_y = int(settings.get("pos_y", 5))
    icon_style = str(settings.get("icon_style", "Speech Bubble (Tail Right)"))
    icon_color = str(settings.get("icon_color", "#ffffff"))
    text_color = str(settings.get("text_color", "#000000"))
    text_thickness = float(settings.get("text_thickness", 2.0))
    has_shadow = bool(settings.get("has_shadow", False))
    add_text = bool(settings.get("add_text", True))
    font_name = str(settings.get("font_name", "Modern Sans"))
    font_type = OPENCV_FONTS.get(font_name, cv2.FONT_HERSHEY_SIMPLEX)
    speed = float(settings.get("speed", 1.0))
    framerate = float(settings.get("framerate", 0.1))

    try:
        # 1. Reuse cached title image from Drive temp_image/, or generate & upload
        if img_drive_name.lower() in existing_temp_images:
            _download_file(service, existing_temp_images[img_drive_name.lower()], local_img, retry)
        else:
            display_title = extract_chapter_text(new_stem)
            img_out = (
                create_title_overlay(
                    base_img,
                    display_title,
                    resolution,
                    master_scale,
                    pos_x,
                    pos_y,
                    icon_style,
                    icon_color,
                    text_color,
                    text_thickness,
                    has_shadow,
                    font_type,
                )
                if add_text
                else base_img.copy()
            )
            cv2.imwrite(str(local_img), img_out)
            img_id = _upload_file(service, local_img, img_drive_name, temp_image_dir_id, "image/jpeg", retry)
            existing_temp_images[img_drive_name.lower()] = img_id

        # 2. Download merged audio
        _download_file(service, audio_info["id"], local_audio, retry)

        # 3. Render with exact FFmpeg settings from Colab
        target_h, target_w = base_img.shape[:2]
        target_w, target_h = (target_w // 2) * 2, (target_h // 2) * 2
        fps_str = str(framerate)

        ffmpeg_cmd = [
            "ffmpeg",
            "-y",
            "-loop",
            "1",
            "-framerate",
            fps_str,
            "-i",
            str(local_img),
            "-i",
            str(local_audio),
        ]

        if abs(speed - 1.0) > 1e-4:
            ffmpeg_cmd.extend(
                [
                    "-filter_complex",
                    f"[1:a]atempo={speed}[a]",
                    "-map",
                    "0:v",
                    "-map",
                    "[a]",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-ar",
                    "44100",
                ]
            )
        else:
            ffmpeg_cmd.extend(["-c:a", "copy"])

        ffmpeg_cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "stillimage",
                "-crf",
                "18",
                "-pix_fmt",
                "yuv420p",
                "-s",
                f"{target_w}x{target_h}",
                "-r",
                fps_str,
                "-movflags",
                "+faststart",
                "-shortest",
                str(local_mp4),
            ]
        )

        t0 = time.monotonic()
        proc = subprocess.run(ffmpeg_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if proc.returncode != 0 or not local_mp4.exists() or local_mp4.stat().st_size == 0:
            tail = (proc.stdout or "").splitlines()[-6:]
            raise RuntimeError(f"FFmpeg failed (rc={proc.returncode}): {' '.join(tail)}")

        # 4. Upload MP4 to Google Drive output/<hindi_video|english_video>/<Novel>/
        _upload_file(service, local_mp4, mp4_drive_name, target_output_dir_id, "video/mp4", retry)
        size_mb = local_mp4.stat().st_size / (1024 * 1024)
        return f"OK: {mp4_drive_name} ({size_mb:.1f} MB in {time.monotonic() - t0:.1f}s)"
    finally:
        for p in (local_audio, local_img, local_mp4):
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass


def run_video_batch(
    service,
    audio_root_id: str,
    helpers: dict,
    target_folder: str = "all",
    channel_name: str = "YouTube1",
    is_en: bool = False,
    max_workers_override: Optional[int] = None,
    deadline_monotonic: Optional[float] = None,
) -> Dict[str, Any]:
    """Renders MP4 videos for all pending merged audio files in <Merge_Audio>/<channel_name>/."""
    list_children = helpers["list_children"]
    retry = helpers["drive_call_with_retry"]
    find_or_create = helpers["find_or_create_subfolder"]

    base_dir_id = _get_parent_folder_id(service, audio_root_id, retry) or audio_root_id
    cache: Dict[Tuple[str, str], str] = {}

    settings = _load_drive_settings(service, base_dir_id, list_children, retry)
    channel_name = (channel_name or str(settings.get("channel", "YouTube1")) or "YouTube1").strip()
    resolution = int(settings.get("resolution", 1080))
    apply_blur = bool(settings.get("blur_bg", True))
    aspect_ratio = str(settings.get("aspect_ratio", "16:9"))
    naming_style = str(settings.get("naming_style", "Original Audio Name"))
    sort_desc = bool(settings.get("sort_desc", False))
    workers = max(1, min(4, int(max_workers_override or settings.get("workers", 2))))

    merge_folder_name = "EN_Merge_Audio" if is_en else "HI_Merge_Audio"
    image_folder_name = "Image" if is_en else "hindi_Image"
    video_folder_name = "english_video" if is_en else "hindi_video"

    merge_root_id = find_or_create(service, base_dir_id, merge_folder_name, cache)
    channel_dir_id = find_or_create(service, merge_root_id, channel_name, cache)
    image_dir_id = find_or_create(service, base_dir_id, image_folder_name, cache)
    temp_image_dir_id = find_or_create(service, base_dir_id, "temp_image", cache)
    output_root_id = find_or_create(service, base_dir_id, "output", cache)
    video_output_root_id = find_or_create(service, output_root_id, video_folder_name, cache)

    # Index available base images
    image_items = [
        f
        for f in list_children(service, image_dir_id)
        if f["mimeType"] != FOLDER_MIME and Path(f["name"]).suffix.lower() in IMAGE_EXTS
    ]
    if not image_items:
        msg = f"No base images found in worker1/{image_folder_name}/ — skipping video generation."
        log.warning(msg)
        return {"rendered": 0, "skipped": 0, "failed": 0, "stopped_early": False, "message": msg}

    image_map = {f["name"]: f["id"] for f in image_items}
    image_names = sorted(image_map.keys())

    # Index cached temp images
    existing_temp_images = {
        f["name"].lower(): f["id"]
        for f in list_children(service, temp_image_dir_id)
        if f["mimeType"] != FOLDER_MIME
    }

    # Find novel subfolders inside HI_Merge_Audio/<channel_name>/
    tf_norm = (target_folder or "all").strip().lower()
    novel_folders = [
        f
        for f in list_children(service, channel_dir_id)
        if f["mimeType"] == FOLDER_MIME
        and (tf_norm == "all" or f["name"].lower() == tf_norm)
    ]
    novel_folders.sort(key=lambda x: x["name"].lower())

    rendered = 0
    skipped = 0
    failed = 0
    stopped_early = False

    with tempfile.TemporaryDirectory(prefix="drive_video_") as tmp_dir:
        tmp_root = Path(tmp_dir)

        for novel in novel_folders:
            if deadline_monotonic and time.monotonic() >= deadline_monotonic:
                log.info("Reached safe runtime limit before processing video folder '%s'.", novel["name"])
                stopped_early = True
                break

            novel_name = novel["name"]
            audio_files = [
                f
                for f in list_children(service, novel["id"])
                if f["mimeType"] != FOLDER_MIME and Path(f["name"]).suffix.lower() in AUDIO_EXTS
            ]
            if not audio_files:
                continue

            audio_files.sort(key=lambda f: extract_chapter_number(f["name"]), reverse=sort_desc)
            out_dir_id = find_or_create(service, video_output_root_id, novel_name, cache)
            existing_videos = {
                f["name"].lower()
                for f in list_children(service, out_dir_id)
                if f["name"].lower().endswith(".mp4")
            }

            pending_items: List[Tuple[dict, str]] = []
            for af in audio_files:
                new_stem = format_output_stem(Path(af["name"]).stem, naming_style)
                if f"{new_stem.lower()}.mp4" in existing_videos:
                    skipped += 1
                else:
                    pending_items.append((af, new_stem))

            if not pending_items:
                log.info("Video [%s/%s]: all %d video(s) already rendered.", channel_name, novel_name, len(audio_files))
                continue

            matched_img_name = find_best_image_match(novel_name, image_names)
            if not matched_img_name:
                log.warning(
                    "Video [%s/%s]: skipped — no matching cover image found in worker1/%s/.",
                    channel_name,
                    novel_name,
                    image_folder_name,
                )
                continue

            log.info(
                "Video [%s/%s]: %d pending | matched image '%s' | %dx workers",
                channel_name,
                novel_name,
                len(pending_items),
                matched_img_name,
                workers,
            )

            local_base_img = tmp_root / f"base_{novel['id']}{Path(matched_img_name).suffix}"
            try:
                _download_file(service, image_map[matched_img_name], local_base_img, retry)
                base_img_array = prepare_base_image(local_base_img, resolution, apply_blur, aspect_ratio)
            except Exception as exc:
                log.error("Failed preparing base image '%s' for '%s': %s", matched_img_name, novel_name, exc)
                failed += len(pending_items)
                continue
            finally:
                if local_base_img.exists():
                    try:
                        local_base_img.unlink()
                    except OSError:
                        pass

            # Render in chunks so we can honor the safe runtime deadline cleanly
            for i in range(0, len(pending_items), workers):
                if deadline_monotonic and time.monotonic() >= deadline_monotonic:
                    stopped_early = True
                    break
                chunk = pending_items[i : i + workers]
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                    futures = [
                        ex.submit(
                            _render_single_video,
                            service,
                            af,
                            new_stem,
                            base_img_array,
                            settings,
                            temp_image_dir_id,
                            existing_temp_images,
                            out_dir_id,
                            tmp_root,
                            retry,
                        )
                        for af, new_stem in chunk
                    ]
                    for fut in concurrent.futures.as_completed(futures):
                        try:
                            res_msg = fut.result()
                            log.info("  -> %s", res_msg)
                            rendered += 1
                        except Exception as exc:
                            log.error("  -> VIDEO FAILED: %s", exc)
                            failed += 1

    return {
        "rendered": rendered,
        "skipped": skipped,
        "failed": failed,
        "stopped_early": stopped_early,
        "message": f"Videos rendered: {rendered} | Skipped: {skipped} | Failed: {failed}",
    }
