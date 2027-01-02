# Automated Hindi Audiobook & Video Agent (v2.0)

100% cloud pipeline running on GitHub Actions that automatically:
1. Converts pending `.txt` novel chapters in Google Drive → Hindi `.mp3` using `edge-tts`.
2. **Detects completed novels** (all `.txt` chapters have valid `.mp3` files, 0 pending).
3. **Auto-merges dual outputs**:
   - **1–5 chapters** → `worker1/HI_Merge_Audio/Telegram/<Novel>/Chapter 1 to 5 <Novel>.mp3`
   - **1–10 chapters** → `worker1/HI_Merge_Audio/YouTube1/<Novel>/Chapter 1 to 10 <Novel>.mp3`
4. **Auto-generates YouTube1 MP4 videos** using the exact headless port of your Colab **AI Video Batch Processor** (`video_maker.py`):
   - Reads `worker1/settings.json` if present (otherwise uses the exact same `DEFAULT_SETTINGS`).
   - Auto-matches cover images from `worker1/hindi_Image/` (`Image/` for English).
   - Supports all **21 icon styles**, all **26 OpenCV fonts**, hollow Gaussian blur background, 16:9 / Original Ratio / Exact Original Size, shadow, boldness, scale, and X/Y position.
   - Caches title overlay JPGs in `worker1/temp_image/`.
   - Renders with FFmpeg (`-loop 1 -framerate 0.1 -c:v libx264 -preset ultrafast -tune stillimage -crf 18 -pix_fmt yuv420p -movflags +faststart -shortest`).
   - Uploads final `.mp4` videos to `worker1/output/hindi_video/<Novel>/`.

## What's New in v2.0
- **[video_maker.py](video_maker.py)** — Exact headless OpenCV + FFmpeg port of the Colab `AI Video Batch Processor`.
- **Auto-Agent (`AUTO_AGENT=true` by default in `run.yml`)** — After `generate` finishes, any fully completed novel is automatically merged (1–5 Telegram + 1–10 YouTube1) and rendered into MP4 videos.
- **New workflow tasks**:
  - `auto_pipeline`: Run the full completed-novel agent (1–5 Telegram → 1–10 YouTube1 → MP4 videos) anytime without regenerating TTS.
  - `make_video`: Render MP4 videos for any channel folder (`YouTube1`, `YouTube2`, `Telegram`).
- **Updated `requirements.txt`** — Added `opencv-python-headless` and `numpy`.
- **Updated `run.yml` & `tools.yml`** — Automatically installs `ffmpeg` on GitHub Actions runners.

## Folder Structure (Google Drive)
```text
worker1/
├── settings.json                 (optional — exported from Colab UI)
├── hindi_Image/                  (cover images auto-matched by novel name)
├── hindi_temp_txt/<Novel>/       (input .txt chapters)
├── hindi_temp_audio/<Novel>/     (generated single-chapter .mp3)
├── HI_Merge_Audio/
│   ├── Telegram/<Novel>/         (auto-merged 1-5 chapter .mp3)
│   └── YouTube1/<Novel>/         (auto-merged 1-10 chapter .mp3)
├── temp_image/                   (cached title overlay .jpg)
└── output/
    └── hindi_video/<Novel>/      (final rendered .mp4 videos)
```

## Setup (Same GitHub Secrets as v1.0)
- `DRIVE_TOKEN_JSON` — contents of your local `token.json`
- `TXT_FOLDER_ID` — `hindi_temp_txt` folder ID
- `AUDIO_FOLDER_ID` — `hindi_temp_audio` folder ID

> Note: `credentials.json` and `token.json` are gitignored and NOT stored in this folder.
