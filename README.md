# TrendPilot AI 2.0

## Automated Reel Suggestions

Reel Suggestions automatically select trending topics from Google Trends and
RSS feeds and create up to three single-topic vertical Reels per
connected account each day. Each Reel uses four original images from the
existing Cloudflare FLUX Schnell provider,
then FFmpeg adds animated zoom and pan, transitions, animated topic text,
English offline speech, synchronized subtitles, and an original low-volume music
bed. Reel duration follows the complete narration, with scene timing, transitions,
subtitles, and audio synchronized to its natural pace. The final H.264 MP4 is 1080 × 1920. The daily limit is three Reels, using four scene images each, while the individual image generation limit remains 15 per day. All text and music are created locally. No paid video or
voice API is called.

Install a full FFmpeg build that includes `ffmpeg.exe` and `ffprobe.exe`, then
add its `bin` folder to `PATH` or set `FFMPEG_PATH` in `.env`. Narration uses
offline Windows SAPI speech with FFmpeg's Flite voice as a local fallback.
Generated Reels are saved under `outputs/reels/` and remain ready for review
until a person approves them. A Reel is marked ready only after FFprobe verifies its dimensions and
duration and FFmpeg decodes the complete video and audio. Only approved and
scheduled Reels enter the existing Instagram publisher.
The scheduler checks the Reel's active approval again immediately before
publishing.

The default target is three Reels per connected account each day. Generation runs
in a separate background job, serially, to keep memory use suitable for an 8 GB
Windows laptop. Interrupted jobs release their image reservations and retry up
to four times with increasing delays. Set `REEL_AUTO_GENERATION=false` to pause the daily job;
`REEL_DAILY_TARGET=0` also disables it.
FFmpeg renders locally from FLUX generated images; video model downloads and
paid video services are not used. Reels never publish until the account owner
approves the completed Reel.

### Windows setup for Reels

1. Install FFmpeg with both FFmpeg and FFprobe executables and add its `bin`
   directory to the Windows `PATH`.
2. Restart TrendPilot after changing `PATH`, or set `FFMPEG_PATH` to the full
   path of `ffmpeg.exe` in `.env` (with `ffprobe.exe` beside it).
3. Keep `REEL_AUTO_GENERATION=true` and `REEL_DAILY_TARGET=3` to create up to three
   Reel drafts per account each day. The fourth Reel is blocked until the next daily reset. Open **Suggested Reels** to preview them,
   edit captions or hashtags, then approve and schedule or reject each Reel.

TrendPilot AI discovers current topics, generates Instagram post drafts with captions, hashtags, and images, and lets you review, edit, regenerate, reject, schedule, or explicitly publish those drafts. Suggested Posts analyzes available Instagram Insights and trending topics to produce separate image-and-caption recommendations for review.

## Daily draft generation

- The FastAPI service runs a daily background job at `08:00` in `Asia/Kolkata` by default.
- Keep the service running for the scheduled job to execute. If it restarts after the configured time, startup performs a catch-up run when that day's target has not been reached.
- A database run record prevents the same daily run from starting twice across service instances and supports recovery from stale runs.
- The generator uses the configured trend feeds and existing AI/image integrations. Failed topics are logged and do not prevent remaining topics from being processed.
- New content is saved as `pending_approval` drafts with no scheduled date. The Calendar shows only posts that have actually been scheduled.
- Approve & Schedule selects available future slots using timestamped historical Instagram post performance when available; otherwise it uses the existing suitable-time windows as an estimate. The approval response exposes this distinction as `schedule_basis` (`instagram_historical_performance` or `estimated_fallback`). The current Insights integration does not provide audience active-hour data, so scheduling does not fabricate it.
- New drafts are generated automatically and wait for account-owner approval. Approval assigns the next available configured publishing slot; with `AUTO_PUBLISH=true`, the background publisher publishes the approved post when due. Rejected posts are never eligible for publishing.
- Suggested Posts are generated automatically after the daily post run. Their images use Cloudflare FLUX too, and share the same per-account limit of 15 successful image generations per configured local calendar day.
- When available, actual Instagram Insights rank successful topics and categories primarily by reach and views, with impressions and engagement used only when returned. AI creates a fresh topic angle, caption, hashtags, and image from those themes. The app caches observed metrics; if live metrics are unavailable, it uses cached metrics, historical post topics, and current trends while explicitly making no performance claim. Reach potential is a qualitative AI prediction (not a reported or guaranteed reach figure).
- Instagram does not provide historical visual-style performance labels, so the app does not claim a visual style is proven to perform well; each suggestion gets a fresh AI-generated visual concept and FLUX image.
- Failed or stale Suggested Posts runs preserve saved suggestions and recover automatically when the background worker next runs.
- Suggested Posts remain separate from Posts until you approve or reject. Approval uses the existing schedule and publishing workflow; rejected items cannot be published.

## Configuration

Copy `.env.example` to `.env` if needed and provide the relevant credentials. The example uses safe defaults.

### Optional durable media storage (Cloudflare R2)

Without R2, media uses the local output directory (which is ephemeral on Render
Free instances). To keep generated post images and Reel files across restarts,
create a private R2 bucket and bucket-scoped S3 credentials with object read and
write access. Set `CLOUDFLARE_R2_BUCKET`, `CLOUDFLARE_R2_ACCESS_KEY_ID`, and
`CLOUDFLARE_R2_SECRET_ACCESS_KEY` on the backend. The existing
`CLOUDFLARE_ACCOUNT_ID` is used to construct the R2 endpoint. Keep
`CLOUDFLARE_API_TOKEN` separate; it remains the Workers AI token and is never
used as an R2 credential. With R2 configured, uploads are mirrored and media
is downloaded on demand after a restart. Leave all three R2 variables blank to
disable the integration.

- `DAILY_GENERATION_TIME=08:00`: daily run time in 24-hour `HH:MM` format.
- `DAILY_POST_TARGET=10`: target number of automatically generated post drafts. The app reserves quota for the configured Suggested Posts target so their combined image generation remains within 15 per day.
- `SUGGESTED_POST_TARGET=5`: daily target for separate suggested posts per connected account.
- `TIMEZONE=Asia/Kolkata`: timezone for the daily scheduler and post scheduling.
- `MIN_SCHEDULE_GAP_MINUTES=60`: minimum spacing between automatically scheduled posts. The scheduler enforces a 30-minute minimum even if configured lower.
- `AI_API_KEY`, `AI_BASE_URL`, `AI_MODEL`: OpenAI-compatible text generation.
- `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN`: server-side credentials for Cloudflare Workers AI FLUX Schnell image generation. The app does not fall back to stock images or paid image providers.
- `META_APP_ID`, `META_APP_SECRET`, `META_LOGIN_CONFIG_ID`, `META_API_VERSION`: server-only Meta Login for Business OAuth settings. The Login for Business configuration controls requested permissions. OAuth credentials and per-user access tokens are never sent to the browser.
- TrendPilot uses the Facebook Login for Business configuration flow (`www.facebook.com/{version}/dialog/oauth`) and exchanges its code at `graph.facebook.com/{version}/oauth/access_token`. This is distinct from the separate Instagram API with Instagram Login flow; do not mix the products' app IDs or endpoints.
- `INSTAGRAM_REDIRECT_URI`: exact HTTPS callback registered in Meta. Production must use `https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback`. Vercel proxies that callback to Render, keeping the browser-bound OAuth nonce on one host.
- `TOKEN_ENCRYPTION_KEY`: stable Fernet key used to encrypt connected-account tokens at rest. Generate it with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` and store it as a secret. Do not rotate or lose it without first re-encrypting stored tokens.
- `IG_USER_ID`: optional legacy migration hint. Existing posts are attached only after an authorized Instagram account ID exactly matches this value. It is not used as a shared account or publishing credential.
- `PUBLIC_BASE_URL`: public HTTPS Render service URL used for signed Instagram media URLs. Keep it separate from `INSTAGRAM_REDIRECT_URI`, which must use the Vercel app host.
- `DATABASE_URL`: optional PostgreSQL connection URL. Leave unset locally to keep using `data/trendpilot.db`.
- `TRENDPILOT_DATA_DIR`: optional persistent storage root. On Render, set it to the mounted disk path (for example, `/var/data`); images are stored in its `outputs` subdirectory.
- `MEDIA_MIGRATION_TOKEN`: temporary secret used only to upload existing local images during the migration below. Remove it from Render after migration.
- `RENDER_MEDIA_URL`: optional public app URL for the migration script; otherwise the script uses `PUBLIC_BASE_URL`.
- `AUTO_PUBLISH=false`: default. Every post remains subject to explicit account-owner approval. Set to `true` only if approved posts should publish automatically when due; pending approval and rejected posts are never eligible.
- `SCHEDULER_ENABLED=true`: runs trend discovery, daily draft and suggested-post generation, and scheduled publishing. Temporarily set it to `false` while importing local records into a new Render database, then restore `true`.
- `PORT=8502`: local development default. Render supplies `PORT` at runtime.

## Render Free with Neon PostgreSQL

The root `render.yaml` describes the existing FastAPI app as a Render Free web
service. It uses the repository's backend requirements, binds Uvicorn to
`0.0.0.0:$PORT`, configures `/api/health`, requires a PostgreSQL `DATABASE_URL`,
and pins `AUTO_PUBLISH=false`. The existing driver is `psycopg` 3, so Neon works
through its standard `postgresql://` connection string. Neon URLs without an
`sslmode` query parameter are upgraded to `sslmode=require` by the app.

To deploy:

1. Create a Neon project and database, then copy its pooled or direct connection
   string. Keep it private; it includes a database password.
2. In Render, create a Blueprint from this repository and provide `DATABASE_URL`
   when prompted. Render also accepts it in the service Environment settings.
3. Add the optional AI and Cloudflare credentials in Render Environment if you
   want text, image, trend, or Reel generation. Keep Instagram credentials and
   `INSTAGRAM_REDIRECT_URI` unset until you separately configure Meta OAuth.
4. Deploy and confirm `/api/health` reports `postgresql`. Startup performs
   idempotent `CREATE TABLE IF NOT EXISTS`, additive `ADD COLUMN IF NOT EXISTS`,
   and index initialization; it does not import the local SQLite database.
5. To bring local records to Neon, use the migration script only after backing
   up the SQLite file and media. The script is not a complete migration for
   Instagram accounts, sessions, insights caches, Reel records, or Reel files;
   those need a separate migration plan before depending on existing local
   connected-account or Reel state.

Render Free is suitable for a low-cost deployment preview, not dependable
always-on scheduling: free web services sleep after inactivity, can restart,
and have ephemeral filesystems. Neon preserves database data, but generated
images and Reel files remain on Render's temporary filesystem and can disappear
after a restart or deploy. The in-process scheduler only runs while the web
service is awake. Use persistent media storage and an always-on service if
continuous scheduling or durable generated media is required.

`AUTO_PUBLISH=false` pauses automatic publishing. A post still needs explicit
human approval before it can be scheduled; do not set this variable to `true`
unless automatic publishing of already-approved posts is intentionally enabled.

Never commit or share `.env` credentials. Do not put API keys in the UI or logs.

## Instagram sign-in and account isolation

1. In the Meta Developer dashboard, configure the existing Login for Business setup with the Instagram permissions needed by the selected API features. Add `https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback` to the valid OAuth redirect URI allow-list.
2. In Render, set `META_APP_ID`, `META_APP_SECRET`, `META_LOGIN_CONFIG_ID`, `INSTAGRAM_REDIRECT_URI=https://trendpilot-ai-2-frontend.vercel.app/auth/instagram/callback`, and `PUBLIC_BASE_URL` to the Render service's public HTTPS URL. Generate `TOKEN_ENCRYPTION_KEY` once and keep it stable across restarts and deployments.
3. Users select **Continue with Instagram** and authorize on Meta. TrendPilot validates one-time OAuth state against a browser-bound nonce, exchanges the code on the server, and stores the authorized account token encrypted in the database.
4. The app creates an independent server-side session using an opaque, hashed session ID in an HttpOnly cookie. State-changing requests also require a CSRF token. Logout revokes that session.
5. Account posts, media, schedules, analytics, and publishing are scoped to the connected Instagram identity. The scheduler uses each account's own encrypted token. Instagram receives only short-lived, signed HTTPS media URLs when it fetches an image for publishing.

The OAuth start and callback must use the same browser-visible host. Production sign-in starts at Vercel and returns to the Vercel callback URL; Vercel forwards the callback request to Render. The host-only nonce cookie and one-time OAuth state checks remain enabled.

Each Meta authorization must resolve to exactly one connected professional Instagram account. If the Login for Business configuration returns no account or multiple accounts, TrendPilot fails the sign-in rather than selecting one silently.

Database startup adds the account/session tables and nullable post/activity ownership fields without deleting existing rows. Existing posts remain unassigned until a successful OAuth identity matches the configured `IG_USER_ID`; unassigned rows are hidden from users and excluded from publishing. Back up the database before deployment, and keep the encryption key backed up separately from the database.

## Instagram Insights data

The dashboard reads account details from `GET /{ig-user-id}?fields=followers_count,media_count`, account metrics from `GET /{ig-user-id}/insights`, published media from `GET /{ig-user-id}/media`, and media metrics from `GET /{ig-media-id}/insights`. The connected account was verified on the existing `META_API_VERSION=v26.0` configuration (also the application default). Account insights use `period=day`, `metric_type=total_value`, and the selected date range. Meta limits each account-insights request to 30 days: 90-day additive totals use three bounded requests, while unique-account metrics (reach and accounts engaged) are unavailable for that full range rather than being incorrectly summed. Account insights are cached per account and range for 15 minutes; the shared media-and-post-insights snapshot is cached per account for the same period. The Insights page's Refresh button bypasses both caches.

Supported values are shown only when Meta returns them: views, reach, accounts engaged, likes, comments, shares, saves, total interactions, follower count, profile views, and website clicks (the latter two depend on the configured Graph API version). Follower growth uses `follows_and_unfollows` only when Meta returns a usable follows/unfollows breakdown; Meta does not return this metric for accounts with fewer than 100 followers. Account-level impressions are deprecated and are shown as unavailable rather than replaced with views.

Engagement rate is calculated for the selected range as `total_interactions / reach * 100`; it is unavailable if either metric is missing or reach is zero. The performance chart groups each post's actual lifetime views, likes, and comments by its Instagram publish date. It does not represent daily account totals and does not fill missing media metrics with zero. Recent posts and their captions/images come from the connected account's Instagram media edge, not TrendPilot's local publishing table.

For Facebook Login for Business, these reads require `instagram_basic`, `instagram_manage_insights`, and `pages_read_engagement`; `ads_read` or `ads_management` may additionally be required for certain Business Manager Page roles. The existing Meta Login for Business configuration controls the granted permissions; TrendPilot does not add permissions to OAuth requests in application code. Unsupported or unauthorized metrics remain unavailable with the API reason shown in Instagram Insights.

## Run on Windows

1. Run `setup.bat` once to create the virtual environment and install dependencies.
2. Configure `.env`.
3. Run `run.bat` and open `http://127.0.0.1:8502`.

The background scheduler runs inside this service. A closed application tab does not stop it, but a stopped service does.

## Automatic post workflow

1. Configure `TIMEZONE`, `DAILY_GENERATION_TIME`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN`, and the existing AI text provider in `.env`.
2. Keep the backend running. It discovers RSS and Google Trends topics at `TREND_DISCOVERY_INTERVAL_MINUTES` and generates daily drafts at `DAILY_GENERATION_TIME`; the dashboard reports the local-day image usage and provider status.
3. Review the complete drafts on Posts and choose Approve or Reject. Approval schedules automatically. Publishing requires a connected Instagram account and a public HTTPS `PUBLIC_BASE_URL` so Meta can fetch the image.
4. The scheduler resumes approved unscheduled posts after restart and publishes due approved posts only while the backend is running. A stopped laptop or backend cannot run background jobs.

Cloudflare quota exhaustion stops new image generation and is shown in status. Fifteen is a hard application limit, not a guarantee that Cloudflare's free neuron allowance will cover that many requests. The optional manual ZIP import feature remains available for existing workflows; the quota display reports application generated-image usage, not Cloudflare neuron consumption.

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
4. Set the build command to `pip install -r backend/requirements.txt` and the start command to `uvicorn app:app --app-dir backend --host 0.0.0.0 --port $PORT`. Deploy and check `/api/health`; it should report `postgresql`.
5. To retain images already on this computer, back up `data\trendpilot.db` and `outputs\` first. Generate a long random one-time token and temporarily set `MEDIA_MIGRATION_TOKEN` on Render. For the migration command, use the PostgreSQL **External Database URL** locally and temporarily allow your current public IP in the database's networking/access settings. Keep using the **Internal Database URL** in the Render web service. After redeploying with the migration token, run this in PowerShell from the project directory, filling the values locally (do not commit them):

   ```powershell
   $env:DATABASE_URL = "<Render PostgreSQL External Database URL>"
   $env:PUBLIC_BASE_URL = "https://<your-render-service>.onrender.com"
   $env:MEDIA_MIGRATION_TOKEN = "<same one-time token configured on Render>"
   .venv\Scripts\python.exe backend\scripts\migrate_sqlite_to_postgres.py --source data\trendpilot.db
   ```

   The command copies all supported tables and IDs, including Suggested Posts and cached Instagram metrics, leaves conflicting PostgreSQL records unchanged, and uploads available local or remote post and suggestion images to the persistent disk. It does not modify the SQLite source. It is safe to rerun. Warnings identify any legacy image file that is no longer available locally.
6. Confirm the migrated posts and images in the app, then remove `MEDIA_MIGRATION_TOKEN`, change `SCHEDULER_ENABLED` back to `true`, and redeploy. Remove the temporary database IP allow-list entry. Keep the local database and `outputs\` backup until verification is complete.

Local development needs no database or disk changes: leave `DATABASE_URL` and `TRENDPILOT_DATA_DIR` unset and continue using `run.bat`.
