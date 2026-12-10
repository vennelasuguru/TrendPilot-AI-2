# TrendPilot AI 2.0

TrendPilot AI discovers current topics, generates Instagram post drafts with captions, hashtags, and images, and lets you review, edit, regenerate, reject, schedule, or explicitly publish those drafts. Suggested Posts analyzes available Instagram Insights and trending topics to produce separate image-and-caption recommendations for review.

## Daily draft generation

- The FastAPI service runs a daily background job at `08:00` in `Asia/Kolkata` by default.
- Keep the service running for the scheduled job to execute. If it restarts after the configured time, startup performs a catch-up run when that day's target has not been reached.
- A database run record prevents the same daily run from starting twice across service instances and supports recovery from stale runs.
- The generator uses the configured trend feeds and existing AI/image integrations. Failed topics are logged and do not prevent remaining topics from being processed.
- New content is saved as `pending_approval` drafts with no scheduled date. The Calendar shows only posts that have actually been scheduled.
- Approve & Schedule selects available future slots using timestamped historical Instagram post performance when available; otherwise it uses the existing suitable-time windows as an estimate. The approval response exposes this distinction as `schedule_basis` (`instagram_historical_performance` or `estimated_fallback`). The current Insights integration does not provide audience active-hour data, so scheduling does not fabricate it.
- Drafts are never automatically published. `Post Now` is an explicit action. Scheduled publishing applies only to posts you explicitly scheduled; keep `AUTO_PUBLISH=false` to require manual publishing for every post.
- After the daily draft run reaches its target, TrendPilot generates up to five separate Suggested Posts per connected account by default. Change `SUGGESTED_POST_TARGET` to adjust this target. Suggested captions and recommendation details use the configured AI text provider; each topic gets a relevant Unsplash photo, displayed via Unsplash's hotlink URL with photographer attribution.
- When available, actual Instagram Insights rank successful topics and categories primarily by reach and views, with impressions and engagement used only when returned. AI creates a fresh topic angle, caption, hashtags, and image from those themes. The app caches observed metrics; if live metrics are unavailable, it uses cached metrics, historical post topics, and current trends while explicitly making no performance claim. Reach potential is a qualitative AI prediction (not a reported or guaranteed reach figure).
- Instagram does not provide historical visual-style performance labels, so the app does not claim a visual style is proven to perform well; each suggestion instead gets a fresh AI-generated visual concept paired with a relevant Unsplash photo.
- Failed or stale Suggested Posts runs show their error and can be retried from the page. A retry preserves saved suggestions, recovers stale process locks, and is guarded against duplicate runs.
- Suggested Posts remain separate from Posts until you approve, reject, or explicitly choose Post Now. Approve & Schedule and Reject use the existing post workflow; Post Now requires confirmation and uses the existing Instagram publisher. Nothing is published or scheduled without an explicit user action.

## Configuration

Copy `.env.example` to `.env` if needed and provide the relevant credentials. The example uses safe defaults.

- `DAILY_GENERATION_TIME=08:00`: daily run time in 24-hour `HH:MM` format.
- `DAILY_POST_TARGET=15`: target number of drafts per day (the app enforces a minimum of 15).
- `SUGGESTED_POST_TARGET=5`: daily target for separate suggested posts per connected account.
- `TIMEZONE=Asia/Kolkata`: timezone for the daily scheduler and post scheduling.
- `MIN_SCHEDULE_GAP_MINUTES=60`: minimum spacing between automatically scheduled posts. The scheduler enforces a 30-minute minimum even if configured lower.
- `AI_API_KEY`, `AI_BASE_URL`, `AI_MODEL`: OpenAI-compatible text generation.
- `IMAGE_API_KEY`, `IMAGE_BASE_URL`, `IMAGE_MODEL`: OpenAI-compatible image generation for regular post drafts.
- `UNSPLASH_ACCESS_KEY`: server-side Unsplash API key used for Suggested Posts. Suggested photos are hotlinked, credited to the photographer, and tracked through Unsplash's download endpoint.
- `PIXABAY_API_KEY` / `PEXELS_API_KEY`: optional existing stock image providers.
- `META_APP_ID`, `META_APP_SECRET`, `META_LOGIN_CONFIG_ID`, `META_API_VERSION`: server-only Meta Login for Business OAuth settings. The Login for Business configuration controls requested permissions. OAuth credentials and per-user access tokens are never sent to the browser.
- TrendPilot uses the Facebook Login for Business configuration flow (`www.facebook.com/{version}/dialog/oauth`) and exchanges its code at `graph.facebook.com/{version}/oauth/access_token`. This is distinct from the separate Instagram API with Instagram Login flow; do not mix the products' app IDs or endpoints.
- `INSTAGRAM_REDIRECT_URI`: exact HTTPS OAuth callback registered in Meta, for example `https://comfy-evident-chirpy.ngrok-free.dev/auth/instagram/callback`. If unset, the app retains the legacy callback derived from `PUBLIC_BASE_URL`.
- `TOKEN_ENCRYPTION_KEY`: stable Fernet key used to encrypt connected-account tokens at rest. Generate it with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` and store it as a secret. Do not rotate or lose it without first re-encrypting stored tokens.
- `IG_USER_ID`: optional legacy migration hint. Existing posts are attached only after an authorized Instagram account ID exactly matches this value. It is not used as a shared account or publishing credential.
- `PUBLIC_BASE_URL`: public HTTPS image URL for Instagram publishing and, only when `INSTAGRAM_REDIRECT_URI` is unset, the base for the OAuth callback.
- `DATABASE_URL`: optional PostgreSQL connection URL. Leave unset locally to keep using `data/trendpilot.db`.
- `TRENDPILOT_DATA_DIR`: optional persistent storage root. On Render, set it to the mounted disk path (for example, `/var/data`); images are stored in its `outputs` subdirectory.
- `MEDIA_MIGRATION_TOKEN`: temporary secret used only to upload existing local images during the migration below. Remove it from Render after migration.
- `RENDER_MEDIA_URL`: optional public app URL for the migration script; otherwise the script uses `PUBLIC_BASE_URL`.
- `AUTO_PUBLISH=false`: default. If enabled, only posts that have been explicitly scheduled can be automatically published at their confirmed time; pending drafts are never eligible.
- `SCHEDULER_ENABLED=true`: runs trend discovery, daily draft and suggested-post generation, and scheduled publishing. Temporarily set it to `false` while importing local records into a new Render database, then restore `true`.
- `PORT=8502`: local web server port.

Never commit or share `.env` credentials. Do not put API keys in the UI or logs.

## Instagram sign-in and account isolation

1. In the Meta Developer dashboard, configure the existing Login for Business setup with the Instagram permissions needed by the selected API features. Add the exact value of `INSTAGRAM_REDIRECT_URI` to the OAuth redirect allow-list.
2. Set `META_APP_ID`, `META_APP_SECRET`, `META_LOGIN_CONFIG_ID`, `INSTAGRAM_REDIRECT_URI`, and `PUBLIC_BASE_URL` in the server environment. Generate `TOKEN_ENCRYPTION_KEY` once and keep it stable across restarts and deployments.
3. Users select **Continue with Instagram** and authorize on Meta. TrendPilot validates one-time OAuth state against a browser-bound nonce, exchanges the code on the server, and stores the authorized account token encrypted in the database.
4. The app creates an independent server-side session using an opaque, hashed session ID in an HttpOnly cookie. State-changing requests also require a CSRF token. Logout revokes that session.
5. Account posts, media, schedules, analytics, and publishing are scoped to the connected Instagram identity. The scheduler uses each account's own encrypted token. Instagram receives only short-lived, signed HTTPS media URLs when it fetches an image for publishing.

When testing through ngrok, open TrendPilot using the ngrok HTTPS hostname, not `localhost`; the browser-bound OAuth nonce cookie is host-only and will not be sent from a localhost login to an ngrok callback.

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

   The command copies all supported tables and IDs, including Suggested Posts and cached Instagram metrics, leaves conflicting PostgreSQL records unchanged, and uploads available local or remote post and suggestion images to the persistent disk. It does not modify the SQLite source. It is safe to rerun. Warnings identify any legacy image file that is no longer available locally.
6. Confirm the migrated posts and images in the app, then remove `MEDIA_MIGRATION_TOKEN`, change `SCHEDULER_ENABLED` back to `true`, and redeploy. Remove the temporary database IP allow-list entry. Keep the local database and `outputs\` backup until verification is complete.

Local development needs no database or disk changes: leave `DATABASE_URL` and `TRENDPILOT_DATA_DIR` unset and continue using `run.bat`.
