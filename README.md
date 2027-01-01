# Google Drive Hindi Audiobook Automation (GitHub Actions)

Automatically converts `.txt` novel chapters stored in Google Drive into Hindi `.mp3` audiobooks using `edge-tts` and uploads them back to Google Drive — **100% in the cloud** on GitHub Actions.

## Features
- Handles **1,000+ / 5,000+ chapters** with full Google Drive API pagination.
- Supports both flat folders and **recursive novel subfolders** (mirrors subfolder structure into the audio folder).
- Natural chapter sorting (`Chapter 1`, `Chapter 2`, `Chapter 10` — not `1, 10, 2`).
- Duplicate prevention (skips chapters that already have a valid `.mp3` or are covered by a merged range file like `Chapter 1 to 10 ...mp3`).
- Matches your Colab text cleaning (`novelxplianer` → `Novel Explainer`, strips `|`, `_`, `-`, normalizes spaces) and Hindi speed (`+12%` default, configurable).
- Word-boundary chunking (4,500 chars) + exponential backoff retries for long chapters and transient errors.
- **5.5-hour safe timer** stops cleanly before GitHub Actions' 6-hour hard timeout and resumes automatically on the next scheduled run (`cron: '0 */6 * * *'`).

---

## Step 1: Set OAuth Consent Screen to "In Production"
> **Important:** In Google Cloud Console → **APIs & Services → OAuth consent screen**, click **Publish App** to switch status from *Testing* to **In Production**. Otherwise your `refresh_token` will expire after **7 days**.

## Step 2: Generate Permanent `token.json` (One-Time on Windows PC)
Your Desktop App OAuth JSON is copied here as `credentials.json` (it is already in `.gitignore`).

```powershell
cd e:\editing\github
pip install -r requirements.txt
python generate_token.py
```

A browser window will open — sign in to the Google account that owns your Drive folders and grant access. This creates `token.json` (also in `.gitignore`).

## Step 3: Push Project to a Private GitHub Repository
Create a **new private GitHub repository**, then run:

```powershell
cd e:\editing\github
git init
git add .
git commit -m "Initial cloud Hindi audiobook converter"
git branch -M main
git remote add origin https://github.com/<YOUR_USERNAME>/<YOUR_REPO>.git
git push -u origin main
```

> `credentials.json`, `token.json`, and `control.html` are automatically excluded by `.gitignore`.

## Step 4: Add GitHub Repository Secrets
Go to your GitHub repo → **Settings → Secrets and variables → Actions → New repository secret**, and add:

| Secret Name | Value |
|---|---|
| `DRIVE_TOKEN_JSON` | Paste the **entire contents** of your local `token.json` |
| `TXT_FOLDER_ID` | Your Google Drive input `.txt` folder ID (e.g., `hindi_temp_txt`) |
| `AUDIO_FOLDER_ID` | Your Google Drive output `.mp3` folder ID (e.g., `hindi_temp_audio`) |

## Step 5: Enable GitHub Actions Workflow Permissions
Go to your repo → **Settings → Actions → General**:
1. Under **Actions permissions**, select **Allow all actions and reusable workflows**.
2. Under **Workflow permissions**, select **Read repository contents and packages permissions** (or **Read and write permissions**).
3. Click **Save**.

## Step 6: Control From `control.html` (Local Dashboard)
1. Double-click `e:\editing\github\control.html` to open it in your browser.
2. Enter your repository (`owner/repo`), branch (`main`), and a GitHub **Personal Access Token (PAT)** with **Actions (Read & Write)** permission.
3. Optionally override `TXT Folder ID`, `Audio Folder ID`, **Voice** (`hi-IN-MadhurNeural` or `hi-IN-SwaraNeural`), and **Rate** (`+12%` or `112`).
4. Use **Start Workflow**, **Check Latest Status**, or **Stop Running Job**.

Your PAT is stored only in your browser's `localStorage`, never committed or sent anywhere except `api.github.com`.
