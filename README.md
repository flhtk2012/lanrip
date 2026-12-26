# LANrip

Self-hosted LAN audio stream recorder and lossless show-production workstation built for Raspberry Pi 4B / 5 (`linux/arm64`) running OpenMediaVault (OMV) and Portainer.

## Key Features
- **Scheduled & On-Demand Recording:** Cron/interval scheduler (`APScheduler` + `ffmpeg` / `yt-dlp`) with station folders, bitrate control, and SQLite job history.
- **Isolated Editing Room (`/files`):** Stage raw master files into `editing_room/` so playback, slicing, tagging, and deletion never touch original archives.
- **Audio Workstation & Shazam Identification:** Inline HTML5 audio player with keyboard shortcuts (`Space`, `Left`/`Right` +/-5s, `[` Start, `]` End), playback speed control, resume memory, and built-in 15-second Shazam audio fingerprinting (no API key needed).
- **Lossless Clip Studio & Auto-Archive:** Stream-copy (`-c copy`) numbered MP3 clips with ID3v2.3 metadata, jump to any track end marker, and archive completed shows into `<SHOW_FOLDER>/<YYYY_MM_DD>/` while moving raw masters to `<ARCHIVE_FOLDER>/`.
- **SQLite Database Manager (`/db`):** Browse/prune history rows and create gzipped local backups directly to `/data/db/backups/`.

## Quick Start (Docker Compose)
1. Copy `.env.example` to `.env` and set `RECORDINGS_PATH`, `APP_FOLDER`, `PUID`/`PGID`, and folder names (`SHOW_FOLDER`, `ARCHIVE_FOLDER`).
2. Deploy `docker-compose.yml` via Docker Compose or a Portainer Stack.
3. Open `http://<host-ip>:8088` on your LAN (do not expose to WAN).
