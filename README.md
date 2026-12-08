# TrendPilot AI 2.0

TrendPilot AI discovers current topics, generates Instagram post drafts with captions, hashtags, and images, and lets you review, edit, regenerate, reject, schedule, or explicitly publish those drafts.

## Daily draft generation

- The FastAPI service runs a daily background job at `08:00` in `Asia/Kolkata` by default.
- Keep the service running for the scheduled job to execute. If it restarts after the configured time, startup performs a catch-up run when that day's target has not been reached.
- A database run record prevents the same daily run from starting twice across service instances and supports recovery from stale runs.
- The generator uses the configured trend feeds and existing AI/image integrations. Failed topics are logged and do not prevent remaining topics from being processed.
- New content is saved as `pending_approval` drafts with no scheduled date. The Calendar shows only posts that have actually been scheduled.
- Drafts are never automatically published. `Post Now` is an explicit action. Scheduled publishing applies only to posts you explicitly scheduled; keep `AUTO_PUBLISH=false` to require manual publishing for every post.

## Configuration

Copy `.env.example` to `.env` if needed and provide the relevant credentials. The example uses safe defaults.

- `DAILY_GENERATION_TIME=08:00`: daily run time in 24-hour `HH:MM` format.
- `DAILY_POST_TARGET=15`: target number of drafts per day (the app enforces a minimum of 15).
- `TIMEZONE=Asia/Kolkata`: timezone for the daily scheduler and post scheduling.
- `AI_API_KEY`, `AI_BASE_URL`, `AI_MODEL`: OpenAI-compatible text generation.
- `IMAGE_API_KEY`, `IMAGE_BASE_URL`, `IMAGE_MODEL`: OpenAI-compatible image generation fallback.
- `UNSPLASH_ACCESS_KEY`: optional Unsplash image source.
- `PIXABAY_API_KEY` / `PEXELS_API_KEY`: optional existing stock image providers.
- `META_ACCESS_TOKEN`, `IG_USER_ID`, `META_API_VERSION`: Instagram publishing credentials.
- `PUBLIC_BASE_URL`: public HTTPS image URL for Instagram publishing.
- `DATABASE_URL`: optional PostgreSQL connection URL. Leave unset locally to keep using `data/trendpilot.db`.
- `TRENDPILOT_DATA_DIR`: optional persistent storage root. On Render, set it to the mounted disk path (for example, `/var/data`); images are stored in its `outputs` subdirectory.
- `MEDIA_MIGRATION_TOKEN`: temporary secret used only to upload existing local images during the migration below. Remove it from Render after migration.
- `RENDER_MEDIA_URL`: optional public app URL for the migration script; otherwise the script uses `PUBLIC_BASE_URL`.
- `AUTO_PUBLISH=false`: default. If enabled, only posts that have been explicitly scheduled can be automatically published at their confirmed time; pending drafts are never eligible.
- `SCHEDULER_ENABLED=true`: runs the existing trend, draft, and scheduled-publishing jobs. Temporarily set it to `false` while importing local records into a new Render database, then restore `true`.
- `PORT=8502`: local web server port.

Never commit or share `.env` credentials. Do not put API keys in the UI or logs.

## Run on Windows

1. Run `setup.bat` once to create the virtual environment and install dependencies.
2. Configure `.env`.
3. Run `run.bat` and open `http://127.0.0.1:8502`.

The background scheduler runs inside this service. A closed application tab does not stop it, but a stopped service does.

## Verify the daily draft workflow

1. In `.env`, set `DAILY_GENERATION_TIME` to a convenient upcoming time and confirm `TIMEZONE=Asia/Kolkata`.
2. Keep the service running through that time. The dashboard activity feed and daily-run status show the outcome; generated drafts appear on the Posts page.
3. Select a draft and test Edit, Regenerate, Approve, Schedule, Reject, or Post Now. Post Now asks for confirmation before contacting Instagram.
4. Confirm new drafts have no scheduled time and do not appear in the Calendar until scheduled.
5. To test restart recovery, stop and restart the service after the configured time, before the daily target has been met.

Publishing requires an eligible Instagram professional account and valid Meta permissions. Keep `AUTO_PUBLISH=false` unless you intend explicitly scheduled posts to publish automatically.

## Render persistence and migration

Render's default service filesystem is not persistent. To retain generated posts and media after restarts/redeploys, configure a PostgreSQL database and a persistent disk for the web service. Render persistent disks and production PostgreSQL plans may incur charges; confirm the selected plans and region in Render before creating them.

### Configure Render

1. In the Render Dashboard, create a PostgreSQL database in the same region as the web service. Keep its **Internal Database URL** private.
2. Open the existing TrendPilot web service. In **Settings**, use a paid instance type that supports persistent disks, then add a disk mounted at `/var/data`. Do not mount over the application source directory.
3. In the service's **Environment** settings, add:
   - `DATABASE_URL`: the PostgreSQL database's internal connection string (use Render's database connection reference if available).
   - `TRENDPILOT_DATA_DIR`: `/var/data`, exactly matching the disk mount path.
   - `PUBLIC_BASE_URL`: the service's public `https://` URL, required for Instagram to fetch media.
   - `TIMEZONE`: `Asia/Kolkata`.
   - `AUTO_PUBLISH`: `false` unless automatic publishing of explicitly scheduled posts is intended.
   - `SCHEDULER_ENABLED`: `false` until the local data migration finishes.
   - Existing AI and Instagram credentials required by the features you use.
4. Set the build command to `pip install -r requirements.txt` and the start command to `uvicorn app:app --host 0.0.0.0 --port $PORT`. Deploy and check `/api/health`; it should report `postgresql`.
5. To retain images already on this computer, back up `data\trendpilot.db` and `outputs\` first. Generate a long random one-time token and temporarily set `MEDIA_MIGRATION_TOKEN` on Render. For the migration command, use the PostgreSQL **External Database URL** locally and temporarily allow your current public IP in the database's networking/access settings. Keep using the **Internal Database URL** in the Render web service. After redeploying with the migration token, run this in PowerShell from the project directory, filling the values locally (do not commit them):

   ```powershell
   $env:DATABASE_URL = "<Render PostgreSQL External Database URL>"
   $env:PUBLIC_BASE_URL = "https://<your-render-service>.onrender.com"
   $env:MEDIA_MIGRATION_TOKEN = "<same one-time token configured on Render>"
   .venv\Scripts\python.exe scripts\migrate_sqlite_to_postgres.py --source data\trendpilot.db
   ```

   The command copies all supported tables and IDs, leaves conflicting PostgreSQL records unchanged, and uploads available local or remote post images to the persistent disk. It does not modify the SQLite source. It is safe to rerun. Warnings identify any legacy image file that is no longer available locally.
6. Confirm the migrated posts and images in the app, then remove `MEDIA_MIGRATION_TOKEN`, change `SCHEDULER_ENABLED` back to `true`, and redeploy. Remove the temporary database IP allow-list entry. Keep the local database and `outputs\` backup until verification is complete.

Local development needs no database or disk changes: leave `DATABASE_URL` and `TRENDPILOT_DATA_DIR` unset and continue using `run.bat`.
