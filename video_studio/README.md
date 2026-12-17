# EAFC Studio — video production

Standalone CPU-only video studio. No paid API or subscription. Uses Python, Pillow, FFmpeg and Kokoro local British narration. Kokoro downloads its open model on first use; network access and sufficient RAM/disk are needed. Existing server electricity and hosting still apply.

## Coolify

Deploy the existing **separate** Dockerfile application from branch `main`, base directory `/video_studio`, Dockerfile `/Dockerfile`, port **8080**. Do not redeploy the main web application for Studio changes.

Required environment:
- `DATABASE_URL`: dedicated read-only PostgreSQL login with SELECT on `futgg_players`, `futgg_bin_history`, `futgg_sales_history` and (for PC) `futbot_pc_bin_history`.
- `STUDIO_PASSWORD`: strong unique password.
- `GAME_YEAR=27` (or current season).
- Optional `MARKET_PLATFORM=ps5` (Console; legacy `console` also defaults to Console), or `pc`.
- Optional `CARD_ART_BASE_URL`: the public HTTPS R2 origin. Defaults to the existing TradeHQ public bucket.

Mount persistent writable storage at `/output` and optionally `/home/studio/.cache` (ensure ownership by the studio UID). Enable HTTPS and restrict access to yourself. Keep the existing single Gunicorn worker and one render at a time; limit CPU and RAM to protect collectors. CPU-only PyTorch is already installed by the Dockerfile.

## Workflow

1. Search for a player or promo. Select Console or PC and Short or Long.
2. Choose **Preview video**. Studio resolves the full card image from its mirrored R2 key, hash or stored URL; it also tries the original full-card image URL from the database. An unavailable card image blocks card video creation rather than replacing it with a fake rating panel. The preview confirms the resolved artwork URL.
3. Review the storyboard and edit each scene's narration. Missing release dates are labelled unverified, not claimed as new releases. Market charts use daily medians of captured listing or sale samples over the preceding 14 days (UTC); they do not represent all trades or guaranteed live prices.
4. Render the short format (typically 15–45 seconds, depending on narration) or long format (61+ seconds). Long narration must actually reach 61 seconds; if it does not, expand the original commentary and retry. Short narration must not exceed 45 seconds.
5. Refresh the queue. Watch or download the finished 1080×1920, 24 fps H.264/AAC MP4 from saved videos. Files and metadata remain under /output; remove old outputs and artwork-cache entries manually when needed.

The storyboards use actual card art, animated card entrances, stat bars, market chart reveals, camera movement, branding and compact phrase captions. Captions are estimated within each naturally narrated scene, not word-level ASR. There is no auto-posting. Review the video, data, narration, originality and image usage rights before publishing; monetisation is not guaranteed.

## Tests

From the repository root:

```sh
python -m unittest discover -s video_studio -v
```

Tests cover R2 key recovery, image byte decoding (including PNG content in a .webp object), market isolation, script/caption planning, missing art rejection and actual FFmpeg mux/export with injected synthetic audio. The redesign was also tested against the provided live R2 URL and a 66-second local render with sampled fixture data and synthetic audio. Production PostgreSQL, Kokoro voice/model download, and the full Coolify container build still need a deployment smoke test.
