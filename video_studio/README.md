# EAFC Studio — initial rendering MVP

Standalone, CPU-only, no paid API or subscription. Uses Python, Pillow, FFmpeg and Kokoro local British narration. Kokoro downloads its open model on first render; internet access and sufficient RAM/disk are needed. Existing server electricity and hosting still apply.

## Coolify
Create a separate Dockerfile application from this repository, branch main, base directory /video_studio, Dockerfile /Dockerfile, port 8080. Set DATABASE_URL to a dedicated read-only PostgreSQL login with SELECT on futgg_players, STUDIO_PASSWORD to a strong unique password, GAME_YEAR=27. Mount persistent writable storage at /output and optionally /home/studio/.cache (UID of studio user; ensure permissions). Enable HTTPS and restrict access to yourself. Do not expose database credentials or commit them. Limit CPU and RAM to protect scrapers; start with one render at a time. First model download can take time.

## Workflow
Open dashboard, inspect recent released cards, write original commentary using verified stats, enter headline and subtitle, then render. Aim for 170–210 words. Download MP4 after refresh. Videos under 61 seconds are rejected. No automatic posting. Use the release list for TOTY or other promos; no prediction is presented as a confirmed release.

## Scope and limitations
This first MVP reads actual release metadata (not scraper discovery timestamps) from the existing futgg_players schema. It renders branded motion graphics, local voiceover and phrase-level captions. It does not yet implement card art, price charts, automatic scripts, market mover discovery, scheduling or analytics. Review videos for quality, originality and rights before posting; monetisation is not guaranteed. No live database or Docker build has been tested by the authoring environment. Keep output storage monitored; delete old files manually. 
