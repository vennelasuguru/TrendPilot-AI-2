# TrendPilot AI 2.0

A fresh local social-content automation app with live trend discovery, AI copy + single-image generation, automatic scheduling, and Instagram publishing.

## Fixed product rules
- Discovers live topics from Google Trends India, Google News and Reddit social-marketing discussions.
- Generates at least 10 single-image posts per day.
- Exactly one image per post; no carousel/slides.
- Automatically assigns future slots in Asia/Kolkata time.
- Publishes automatically to Instagram only when credentials, permissions and public image hosting are configured.
- No per-post approval step. The dashboard's "Publish now" is an optional manual override, not a required step.
- Uses port 8502.

## Setup (Windows)
1. Run `setup.bat`.
2. Edit the included `.env` file and add your AI and Instagram credentials. This package already includes a blank `.env`; replace its values, not the project code.
3. For existing local credentials, run `powershell -ExecutionPolicy Bypass -File .\\migrate_credentials.ps1` from this folder. It copies the old `.env` without displaying its contents.
4. Start with `run.bat`; open http://127.0.0.1:8502.

## Required environment
- `AI_API_KEY`, `AI_BASE_URL`, `AI_MODEL`: text generation.
- `IMAGE_API_KEY`, `IMAGE_BASE_URL`, `IMAGE_MODEL`: image generation.
- `META_ACCESS_TOKEN`, `IG_USER_ID`: Instagram publishing.
- `PUBLIC_BASE_URL`: public HTTPS URL through which Meta can fetch generated images (required for Instagram).
- `AUTO_PUBLISH=true` and `PUBLISH_TARGETS=instagram`.

The image generation endpoint must support the OpenAI Images API request format and return `b64_json`. The text endpoint must support OpenAI-compatible chat completions with JSON response format.

## Meta permissions
Instagram publishing requires an eligible Instagram professional account, correct Meta app products/permissions, and a long-lived token with the required publishing scopes. The app cannot bypass Meta review, account eligibility, token expiry, rate limits, or platform restrictions.

## Safety and credentials
- Secrets stay in `.env`, excluded from the project archive's gitignore.
- Do not paste tokens into chat.
- If a token was previously exposed, revoke it in Meta and issue a replacement before enabling automatic publishing.
- Confirm the connected Instagram professional account before turning on `AUTO_PUBLISH`.
- Only Instagram is supported as a publishing destination in this release.

## Notes
This is a fresh implementation, not a patch to the old app. It intentionally has no manual date/time scheduler. The daily engine creates the content calendar automatically. It logs generation and publishing failures in the dashboard activity feed.
