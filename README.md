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
- `AUTO_PUBLISH=false`: default. If enabled, only posts that have been explicitly scheduled can be automatically published at their confirmed time; pending drafts are never eligible.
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
