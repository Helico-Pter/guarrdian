# guARRdian 🛡️

![main-program](https://i.ibb.co/TB5XVHgM/firefox-k-N4-Vjp-Ohv-V.png)

Sync Guardian reviews directly to your Radarr and Sonarr libraries. guARRdian acts as a bridge between the Guardian's expert film and TV critics and your automated media collection.

## 🚀 Quick Start with Docker

The easiest way to run guARRdian is using Docker.

### 1. Create a `docker-compose.yml`
```yaml
services:
  guarrdian:
    # :dev has the newest features; switch to :latest for the stable channel
    image: ghcr.io/helico-pter/guarrdian:dev
    container_name: guarrdian
    restart: unless-stopped
    ports:
      - "9988:9988"
    volumes:
      - ./config:/app/config
    # environment:
    #   # Optional HTTP basic auth for the web UI (unset = no login required)
    #   - GUARRDIAN_USERNAME=admin
    #   - GUARRDIAN_PASSWORD=changeme
    #   # Log verbosity: DEBUG, INFO (default), WARNING, ERROR
    #   - LOG_LEVEL=INFO
```

### 2. Launch the Application
```bash
docker compose up -d
```

### 3. Configure
Navigate to `http://YOUR_IP:9988` and go to the **⚙️ Configuration** tab to set up your Guardian API key and *arr instances. Every connection has a **Test** button so you can confirm your keys work before saving.

---

## ✨ Features

### Discovery & Search
- **Expert Curation:** Filter reviews by specific Guardian critics (Lucy Mangan, Peter Bradshaw, Mark Kermode, etc.) and by star rating.
- **Guardian Archive Search:** One search box, two result sets — items **already in guARRdian** and matching reviews **from the Guardian's full archive** that you can pull in with one click (and send straight to Radarr/Sonarr).
- **Smart Search Relevance:** Queries match review *headlines* (not body text) with phrase quoting and title-similarity ranking, so searching "Heat" finds *Heat*, not every article that mentions warm weather.
- **Type-ahead:** Autocomplete on the search box and on tag inputs.
- **Scheduled Discovery:** A background scheduler scans the Guardian for new reviews on a **configurable interval** (set the minutes in the Configuration tab).

### Matching & Metadata
- **IMDb Exact Matching:** When the Guardian embeds an IMDb reference in a review, guARRdian uses it for an exact `imdb:` lookup in Radarr/Sonarr — no fuzzy guessing needed.
- **Robust Fuzzy Fallback:** Otherwise titles are matched using fuzzy title similarity **and** the review year, so remakes and same-named titles resolve to the correct entry. Low-confidence matches are skipped rather than adding the wrong film.
- **Fix Match:** Got a wrong match anyway? Hit **Fix Match** on any review to pick the correct title from a poster-backed candidate list, re-search with your own term, or flip the item between 🎬 Movie (Radarr) and 📺 TV (Sonarr) if it was mis-classified.
- **Rich Metadata & Direct *arr / Media Links:** Automatically resolves posters, YouTube trailers, and direct links for IMDb, Letterboxd, TVDb, **Radarr**, **Sonarr**, and **Plex / Jellyfin / Emby** (with optional External Browser URLs for reverse-proxy setups).
- **Full Review Reader & Trailer Lightbox:** Stores full multi-paragraph Guardian review articles (with on-demand full-article loading for older cached rows) and plays trailers in an inline YouTube modal.

### Library & Automation
- **One-Click Row Sync & Overrides:** Instant per-row `+ Radarr` / `+ Sonarr` AJAX sync without page reloads, plus an inline `▾` options picker for Quality Profile, Root Folder, Movie Minimum Availability, or TV Season Monitoring (*First Season*, *Latest Season*, *Pilot*, etc.).
- **Rich Availability Status:** Displays live **Downloaded** (with quality/episode counts like `Bluray-1080p` or `8/8 eps`), **Partial**, **Monitored · Missing**, and **Unreleased** badges from Radarr and Sonarr.
- **Tagging & Dynamic Critic/Star Tags:** Assign static Radarr/Sonarr tags (with autocomplete) plus optional automatic tags for the critic (`critic-peter-bradshaw`) and star rating (`guardian-5star`).
- **Per-Critic Auto-Sync Rules:** Set a global star threshold alongside per-critic overrides (e.g. auto-sync `4★+` from favourite critics and `5★` globally, or restrict auto-sync solely to chosen critics).
- **Custom Import List Feeds:** Native `/feed/radarr.json` and `/feed/sonarr.json` endpoints (filterable by `min_stars`, `reviewer`, and optional `token`) with a live URL builder in Configuration.
- **Ignore List:** Ignore items individually or in bulk, with an **Ignored** view to inspect or restore them at any time.

### Notifications
- **Apprise-powered Notifications:** Get notified about new reviews, successful adds, and failures via **Notifiarr, Gotify, Discord, Telegram, ntfy, Slack, Pushover and 100+ other services** — just paste Apprise URLs into the config page.
- **Test Button & Smart Hints:** Fire a test notification instantly; guARRdian even spots common mistakes like using `gotify://` against an HTTPS server and suggests the fix.

### Ops & UI
- **Optional Basic Auth:** Protect the web UI with a username/password via environment variables — great for reverse-proxy or exposed setups.
- **Health Endpoint:** `/health` returns JSON (review counts, last fetch, scheduler status) for uptime monitors — always accessible, even with auth enabled.
- **Production Server & Logging:** Served by waitress (production WSGI) with proper levelled logging, tunable via `LOG_LEVEL`.
- **Themes:** Light, Dark, Retro 90s — and **The Guardian**, a faithful recreation of the newspaper's own site with its real headline fonts, masthead blue and yellow star-rating chips.
- **Privacy First:** No external telemetry; everything is stored locally in your `config` folder.

---

## 📂 Project Structure

guARRdian has been designed with a clean, standard layout to ensure ease of deployment and maintenance.

- **`/src`**: Contains the core application logic and static assets (baked into the Docker image).
- **`/config`**: The only persistent directory you need to manage. It contains:
  - `config.yml`: Your settings and API keys (created automatically on first run).
  - `reviews.db`: The local cache of reviews and sync status.

## ⚙️ Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `GUARRDIAN_USERNAME` / `GUARRDIAN_PASSWORD` | unset | Enable HTTP basic auth for the web UI (both must be set) |
| `LOG_LEVEL` | `INFO` | Logging verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `HOST` / `PORT` | `0.0.0.0` / `9988` | Bind address and port |
| `GUARRDIAN_CONFIG_DIR` | `config` | Directory storing `config.yml` and `reviews.db` |

## 🛠️ Development & Building

If you wish to build the image locally:

```bash
docker build -t ghcr.io/helico-pter/guarrdian:dev .
```

To run locally without Docker:

```bash
cd src
pip install -r requirements.txt
python app.py
```

---
*Created with guARRdian Sync.*
