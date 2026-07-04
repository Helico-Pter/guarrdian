import requests
import yaml
import argparse
import copy
import logging
import re
import urllib.parse
import time
import sqlite3
import os
import threading
import difflib
from flask import Flask, render_template_string, request, redirect, url_for, send_from_directory, Response, jsonify

# ==========================================
# 0a. LOGGING
# ==========================================
# Set LOG_LEVEL=DEBUG for verbose per-title resolution logs; default is INFO.
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("guarrdian")
if LOG_LEVEL != "DEBUG":
    # Keep third-party request noise out of normal logs
    logging.getLogger("urllib3").setLevel(logging.WARNING)

# ==========================================
# 0. CONFIGURATION & CONSTANTS
# ==========================================
CONFIG_DIR = 'config'
CONFIG_FILE = os.path.join(CONFIG_DIR, 'config.yml')
DB_FILE = os.path.join(CONFIG_DIR, 'reviews.db')

# Ensure config directory exists
if not os.path.exists(CONFIG_DIR):
    os.makedirs(CONFIG_DIR)

# --- AUTO-MIGRATION: Move old files to new /config folder if found ---
for old_file, new_path in [('config.yml', CONFIG_FILE), ('reviews.db', DB_FILE)]:
    if os.path.exists(old_file) and not os.path.exists(new_path):
        try:
            log.info(f"Migration: moving {old_file} -> {new_path}")
            os.rename(old_file, new_path)
        except Exception as e:
            log.error(f"Migration: could not move {old_file}: {e}")

REVIEWERS = {
    "profile/lucymangan": {
        "name": "Lucy Mangan",
        "img": "lucy.jpeg"
    },
    "profile/peterbradshaw": {
        "name": "Peter Bradshaw",
        "img": "peter.jpeg"
    },
    "profile/mark-kermode": {
        "name": "Mark Kermode",
        "img": "mark.jpeg"
    },
    "profile/rebeccanicholson": {
        "name": "Rebecca Nicholson",
        "img": "rebecca.jpeg"
    },
    "profile/stuartheritage": {
        "name": "Stuart Heritage",
        "img": "stewart.jpeg"
    },
    "profile/jack-seale": {
        "name": "Jack Seale",
        "img": "jack.jpeg"
    },
    "profile/luke-buckmaster": {
        "name": "Luke Buckmaster",
        "img": "luke.jpeg"
    },
    "profile/cathclarke": {
        "name": "Cath Clarke",
        "img": "cath.jpeg"
    }
}


DEFAULT_CONFIG = {
    "guardian": {"api_key": "", "fetch_limit": 30, "fetch_interval_minutes": 15},
    "radarr": {"url": "http://localhost:7878", "api_key": "", "quality_profile_id": 1, "root_folder_path": "/movies", "search_on_add": True, "tags": ""},
    "sonarr": {"url": "http://localhost:8989", "api_key": "", "quality_profile_id": 1, "root_folder_path": "/tv", "search_on_add": True, "tags": ""},
    "ui": {"theme": "dark", "hide_synced": False},
    "auto_sync": {"enabled": False, "min_stars": 5},
    "matching": {"min_score": 0.55, "year_tolerance": 1},
    "notifications": {"enabled": False, "urls": "", "on_add": True, "on_new_reviews": False, "on_error": False}
}

LAST_FETCH_TIME = 0

def get_fetch_interval_seconds(config):
    """Background/page-load fetch cooldown, driven by user config (minimum 1 minute)."""
    try:
        minutes = int(config['guardian'].get('fetch_interval_minutes', 15))
    except (TypeError, ValueError):
        minutes = 15
    return max(1, minutes) * 60

def load_config(config_path=CONFIG_FILE):
    if not os.path.exists(config_path):
        save_config(DEFAULT_CONFIG, config_path)
        return DEFAULT_CONFIG
    with open(config_path, 'r') as f:
        user_config = yaml.safe_load(f) or {}
        # deepcopy so nested dicts aren't shared with (and mutated into) the
        # module-level DEFAULT_CONFIG when we .update() them below.
        merged = copy.deepcopy(DEFAULT_CONFIG)
        for section in merged:
            if section in user_config:
                if isinstance(merged[section], dict):
                    merged[section].update(user_config[section])
                else:
                    merged[section] = user_config[section]
        return merged

def save_config(config_data, config_path=CONFIG_FILE):
    with open(config_path, 'w') as f:
        yaml.safe_dump(config_data, f, default_flow_style=False)

def init_db():
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS reviews (
            guardian_url TEXT PRIMARY KEY,
            title TEXT,
            type TEXT,
            rating INTEGER,
            reviewer TEXT,
            date TEXT,
            imdb_url TEXT,
            review_text TEXT,
            status TEXT DEFAULT 'new'
        )
    ''')
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS reviewers (
            tag TEXT PRIMARY KEY,
            name TEXT,
            image_url TEXT,
            review_count INTEGER DEFAULT 0,
            last_review_date TEXT
        )
    ''')
    
    cursor.execute("PRAGMA table_info(reviews)")
    columns = [col[1] for col in cursor.fetchall()]
    if 'reviewer_image' not in columns:
        cursor.execute("ALTER TABLE reviews ADD COLUMN reviewer_image TEXT")
    if 'reviewer_tag' not in columns:
        cursor.execute("ALTER TABLE reviews ADD COLUMN reviewer_tag TEXT")
    if 'letterboxd_url' not in columns:
        cursor.execute("ALTER TABLE reviews ADD COLUMN letterboxd_url TEXT")
    if 'tvdb_url' not in columns:
        cursor.execute("ALTER TABLE reviews ADD COLUMN tvdb_url TEXT")
    if 'poster_url' not in columns:
        cursor.execute("ALTER TABLE reviews ADD COLUMN poster_url TEXT")
    if 'metadata_attempts' not in columns:
        cursor.execute("ALTER TABLE reviews ADD COLUMN metadata_attempts INTEGER DEFAULT 0")
        
    # --- NEW FIX: Backfill older entries with missing tags so filtering works ---
    for tag, name in REVIEWERS.items():
        cursor.execute('''
            UPDATE reviews 
            SET reviewer_tag = ? 
            WHERE reviewer_tag IS NULL AND reviewer LIKE ?
        ''', (tag, f"%{name}%"))
        
    # --- NEW FIX: Migrate existing reviewers to the new table ---
    cursor.execute('''
        INSERT OR REPLACE INTO reviewers (tag, name, image_url, review_count, last_review_date)
        SELECT 
            reviewer_tag, 
            MIN(reviewer), 
            MIN(reviewer_image), 
            COUNT(*), 
            MAX(date)
        FROM reviews 
        WHERE reviewer_tag IS NOT NULL
        GROUP BY reviewer_tag
    ''')
    
    # --- NEW FIX: Backfill missing reviewer images with local versions ---
    for tag, data in REVIEWERS.items():
        cursor.execute('''
            UPDATE reviews 
            SET reviewer_image = ?, reviewer = ?
            WHERE (reviewer_image IS NULL OR reviewer_image LIKE '%random%' OR reviewer_image LIKE '/static/%') AND reviewer_tag = ?
        ''', (data["img"], data["name"], tag))
        
        # Also fix the reviewers table names
        cursor.execute("UPDATE reviewers SET name = ?, image_url = ? WHERE tag = ?", (data['name'], data['img'], tag))
        
    # --- NEW FIX: Backfill missing external links (IMDb, Letterboxd, TVDb) ---
    cursor.execute("SELECT guardian_url, title, type, date, imdb_url FROM reviews WHERE (letterboxd_url IS NULL AND type = 'movie') OR (tvdb_url IS NULL AND type = 'tv')")
    to_fix = cursor.fetchall()
    if to_fix:
        config = load_config()
        for g_url, title, m_type, r_date, imdb_url in to_fix:
            ext = resolve_external_links(title, m_type, config, r_date[:4] if r_date else None,
                                         imdb_id=_imdb_id_from_url(imdb_url))
            # Only update if we found something new or to improve IMDb link
            cursor.execute('''
                UPDATE reviews 
                SET imdb_url = ?, letterboxd_url = ?, tvdb_url = ?
                WHERE guardian_url = ?
            ''', (ext['imdb'], ext['letterboxd'], ext['tvdb'], g_url))
    # --------------------------------------------------------------------------
        
    conn.commit()
    conn.close()

_backfill_lock = threading.Lock()

def backfill_missing_metadata(config, limit=20):
    """Gradually backfills missing posters and links, prioritizing newest items.

    Guarded by a non-blocking lock so that rapid page refreshes (each of which
    spawns a backfill thread) don't stack up concurrent runs all contending for
    the same SQLite file and hammering Radarr/Sonarr.
    """
    if not _backfill_lock.acquire(blocking=False):
        # A backfill is already running; skip this one.
        return 0
    try:
        return _backfill_missing_metadata(config, limit)
    finally:
        _backfill_lock.release()

def _backfill_missing_metadata(config, limit=20):
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cursor = conn.cursor()
    # Find items missing metadata that haven't been tried too many times
    cursor.execute('''
        SELECT guardian_url, title, type, date, imdb_url
        FROM reviews
        WHERE ((letterboxd_url IS NULL AND type = 'movie')
           OR (tvdb_url IS NULL AND type = 'tv')
           OR (poster_url IS NULL))
           AND metadata_attempts < 3
        ORDER BY date DESC
        LIMIT ?
    ''', (limit,))

    to_fix = cursor.fetchall()
    if not to_fix:
        conn.close()
        return 0

    log.debug(f"Backfill: starting for {len(to_fix)} item(s)")
    fixed_count = 0
    for idx, (g_url, title, m_type, r_date, imdb_url) in enumerate(to_fix):
        try:
            year = r_date[:4] if r_date else None
            ext = resolve_external_links(title, m_type, config, year,
                                         imdb_id=_imdb_id_from_url(imdb_url))
            # Check if we found anything new
            has_new = ext['poster'] or (m_type == 'movie' and ext['letterboxd']) or (m_type == 'tv' and ext['tvdb'])

            cursor.execute('''
                UPDATE reviews
                SET imdb_url = ?, letterboxd_url = ?, tvdb_url = ?, poster_url = ?, metadata_attempts = metadata_attempts + 1
                WHERE guardian_url = ?
            ''', (ext['imdb'], ext['letterboxd'], ext['tvdb'], ext['poster'], g_url))

            if has_new:
                fixed_count += 1

            # Commit every 5 items to keep transactions short
            if (idx + 1) % 5 == 0:
                conn.commit()
        except Exception as e:
            log.warning(f"Backfill: error on '{title}': {e}")
        
    conn.commit()
    conn.close()
    log.info(f"Backfill: complete, added metadata for {fixed_count} item(s)")
    return fixed_count

def reset_metadata_attempts():
    """Clear the retry counter for items still missing a poster, so the next
    backfill pass tries them again (e.g. after fixing/adding *arr settings).
    Without this, items that maxed out metadata_attempts never retry."""
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cursor = conn.cursor()
    cursor.execute("UPDATE reviews SET metadata_attempts = 0 WHERE poster_url IS NULL OR poster_url = ''")
    n = cursor.rowcount
    conn.commit()
    conn.close()
    return n

# ==========================================
# 1a. TITLE MATCHING HELPERS
# ==========================================
_ARTICLE_RE = re.compile(r'^(the|a|an)\s+', re.IGNORECASE)

def _extract_guardian_imdb_id(article):
    """Pull the structured IMDb id from a Guardian article's references, if present.

    Older Guardian reviews carry e.g. {"id": "imdb/tt14230458", "type": "imdb"};
    recent ones usually don't, so callers must treat this as opportunistic.
    """
    for ref in article.get("references", []) or []:
        if ref.get("type") == "imdb":
            m = re.search(r'tt\d+', ref.get("id", ""))
            if m:
                return m.group(0)
    return None

def _imdb_id_from_url(url):
    """Extract ttXXXXXXX from a stored IMDb title URL ('' find-links yield None)."""
    m = re.search(r'tt\d+', url or '')
    return m.group(0) if m else None

def clean_title_for_search(title):
    """Normalise a Guardian headline into a searchable movie/show title.

    Handles the many shapes Guardian headlines take, e.g.
      'Poor Things review – ...'      -> 'Poor Things'
      'The Bear series three review'  -> 'The Bear'
      'Saltburn review: ...'          -> 'Saltburn'
    """
    if not title:
        return ""
    t = title
    # Drop everything from the word "review" onwards (with optional leading dash/colon)
    t = re.sub(r'\s*[–—\-:]?\s*\breview\b.*$', '', t, flags=re.IGNORECASE)
    # Drop a trailing subtitle / critic note after a dash ("Napoleon – Ridley Scott's ...")
    t = re.split(r'\s+[–—\-]\s+', t)[0]
    # Strip TV season/series markers ("series three", "season 3", "series 3 ...")
    t = re.sub(
        r'\b(series|season)\s+([0-9]+|one|two|three|four|five|six|seven|eight|nine|ten)\b.*$',
        '', t, flags=re.IGNORECASE)
    # Tidy surrounding punctuation / quotes
    t = t.strip().strip('\'"“”‘’:–—- ').strip()
    return t or title.strip()

def _normalise_title(s):
    s = (s or "").lower().strip()
    s = re.sub(r'&', ' and ', s)
    s = re.sub(r'[^a-z0-9 ]', '', s)
    s = _ARTICLE_RE.sub('', s)
    return re.sub(r'\s+', ' ', s).strip()

def _title_similarity(a, b):
    return difflib.SequenceMatcher(None, _normalise_title(a), _normalise_title(b)).ratio()

def select_best_match(results, target_title, target_year=None, config=None):
    """Pick the *arr lookup result that best matches the title (and year for films).

    Returns (item, score). Falls back to the API's first result if scoring is
    inconclusive, so callers can still decide based on the score. Blindly taking
    results[0] was the main source of wrong matches.
    """
    if not results:
        return None, 0.0

    year_tolerance = 1
    if config:
        try:
            year_tolerance = int(config.get('matching', {}).get('year_tolerance', 1))
        except (TypeError, ValueError):
            year_tolerance = 1

    best, best_score = None, -1.0
    for item in results:
        score = _title_similarity(target_title, item.get('title', ''))
        # Consider alternate / original titles when the *arr provides them
        for alt in (item.get('alternateTitles') or []):
            alt_title = alt.get('title') if isinstance(alt, dict) else alt
            if alt_title:
                score = max(score, _title_similarity(target_title, alt_title))
        # Year proximity only helps for films (a TV lookup year is the show's
        # first-air year, which can be far from the review date for later seasons)
        cand_year = item.get('year')
        if target_year and cand_year:
            try:
                diff = abs(int(cand_year) - int(target_year))
                if diff == 0:
                    score += 0.15
                elif diff <= year_tolerance:
                    score += 0.05
                else:
                    score -= 0.08 * min(diff, 5)
            except (TypeError, ValueError):
                pass
        if score > best_score:
            best, best_score = item, score

    return best, best_score

def resolve_external_links(title, media_type, config, year=None, imdb_id=None):
    """Attempts to find direct IDs for IMDb, Letterboxd, and TVDb using Radarr/Sonarr.

    When a known IMDb id is supplied (from a Guardian reference or a stored
    title URL) the *arr lookup uses 'imdb:ttXXX' for an exact match instead
    of fuzzy title matching."""
    clean_title = clean_title_for_search(title)

    log.debug(f"Metadata: resolving {media_type} '{clean_title}'"
              + (f" [imdb:{imdb_id}]" if imdb_id else "") + f" (original: '{title}')")

    links = {
        "imdb": (f"https://www.imdb.com/title/{imdb_id}/" if imdb_id
                 else f"https://www.imdb.com/find?q={urllib.parse.quote(clean_title)}"),
        "letterboxd": None,
        "tvdb": None,
        "poster": None
    }
    lookup_term = f"imdb:{imdb_id}" if imdb_id else clean_title

    if media_type == 'movie' and config['radarr']['api_key'] and config['radarr']['url']:
        headers = {"X-Api-Key": config['radarr']['api_key']}
        base_url = config['radarr']['url'].rstrip('/')
        try:
            res = requests.get(f"{base_url}/api/v3/movie/lookup?term={urllib.parse.quote(lookup_term)}", headers=headers, timeout=15)
            if (res.status_code != 200 or not res.json()) and imdb_id:
                # Exact-id lookup found nothing; fall back to title matching.
                res = requests.get(f"{base_url}/api/v3/movie/lookup?term={urllib.parse.quote(clean_title)}", headers=headers, timeout=15)
            if res.status_code == 200:
                movies = res.json()
                if movies:
                    if imdb_id and (movies[0].get('imdbId') == imdb_id):
                        movie = movies[0]          # exact id match, no scoring needed
                    else:
                        movie, _score = select_best_match(movies, clean_title, year, config)
                    found_imdb = movie.get('imdbId')
                    tmdb_id = movie.get('tmdbId')
                    if found_imdb:
                        links["imdb"] = f"https://www.imdb.com/title/{found_imdb}/"
                    if tmdb_id:
                        links["letterboxd"] = f"https://letterboxd.com/tmdb/{tmdb_id}/"
                    
                    # Extract poster URL
                    images = movie.get('images', [])
                    for img in images:
                        if img.get('coverType') == 'poster':
                            poster_url = img.get('remoteUrl') or img.get('url')
                            if poster_url and poster_url.startswith('/'):
                                poster_url = f"{base_url}{poster_url}"
                            links["poster"] = poster_url
                            break
                    log.debug(f"Metadata: movie match found (poster: {'yes' if links['poster'] else 'no'})")
            else:
                log.warning(f"Radarr lookup failed: HTTP {res.status_code}")
        except Exception as e: 
            log.warning(f"Radarr lookup error: {e}")
            
    elif media_type == 'tv' and config['sonarr']['api_key'] and config['sonarr']['url']:
        headers = {"X-Api-Key": config['sonarr']['api_key']}
        base_url = config['sonarr']['url'].rstrip('/')
        try:
            res = requests.get(f"{base_url}/api/v3/series/lookup?term={urllib.parse.quote(lookup_term)}", headers=headers, timeout=15)
            if (res.status_code != 200 or not res.json()) and imdb_id:
                # Exact-id lookup found nothing; fall back to title matching.
                res = requests.get(f"{base_url}/api/v3/series/lookup?term={urllib.parse.quote(clean_title)}", headers=headers, timeout=15)
            if res.status_code == 200:
                series = res.json()
                if series:
                    if imdb_id and (series[0].get('imdbId') == imdb_id):
                        s = series[0]              # exact id match, no scoring needed
                    else:
                        s, _score = select_best_match(series, clean_title, None, config)
                    found_imdb = s.get('imdbId')
                    tvdb_id = s.get('tvdbId')
                    if found_imdb:
                        links["imdb"] = f"https://www.imdb.com/title/{found_imdb}/"
                    if tvdb_id:
                        links["tvdb"] = f"https://www.thetvdb.com/?tab=series&id={tvdb_id}"
                    
                    # Extract poster URL
                    images = s.get('images', [])
                    for img in images:
                        if img.get('coverType') == 'poster':
                            poster_url = img.get('remoteUrl') or img.get('url')
                            if poster_url and poster_url.startswith('/'):
                                poster_url = f"{base_url}{poster_url}"
                            links["poster"] = poster_url
                            break
                    log.debug(f"Metadata: TV match found (poster: {'yes' if links['poster'] else 'no'})")
            else:
                log.warning(f"Sonarr lookup failed: HTTP {res.status_code}")
        except Exception as e: 
            log.warning(f"Sonarr lookup error: {e}")
            
    return links

def process_auto_sync(config):
    """Automatically syncs 'new' reviews that meet the auto-sync criteria."""
    if not config.get('auto_sync', {}).get('enabled'):
        return 0
        
    min_stars = config['auto_sync'].get('min_stars', 5)
    # Fetch all 'new' reviews that meet the star rating
    data = get_cached_reviews(min_stars, 'all', 'all', hide_synced=True, per_page=100)
    pending = data.get("reviews", [])
    
    synced_count = 0
    added_titles = []
    failures = []
    for r in pending:
        year = (r.get('date') or '')[:4] or None
        known_imdb = _imdb_id_from_url(r.get('imdb_url'))
        if r['type'] == 'movie':
            success, msg = add_to_radarr(r['title'], config, year, imdb_id=known_imdb)
        else:
            success, msg = add_to_sonarr(r['title'], config, year, imdb_id=known_imdb)

        icon = '🎬' if r['type'] == 'movie' else '📺'
        if success:
            mark_as_synced(r['guardian_url'])
            synced_count += 1
            added_titles.append(_notify_line(icon, r))
        else:
            failures.append(_notify_line(icon, r, extra=f"— {msg}"))

    notif = config.get('notifications', {})
    if added_titles and notif.get('on_add', True):
        send_notification(
            config,
            title=f"🛡️ Auto-synced {synced_count} title{'s' if synced_count != 1 else ''} to your library",
            body=_notify_body(added_titles),
            notify_type='success')
    if failures and notif.get('on_error', False):
        send_notification(
            config,
            title=f"🛡️ Auto-sync: {len(failures)} title{'s' if len(failures) != 1 else ''} failed",
            body=_notify_body(failures),
            notify_type='warning')
    return synced_count

def fetch_and_cache_reviews(config, selected_reviewer='all'):
    api_key = config['guardian']['api_key']
    fetch_limit = config['guardian'].get('fetch_limit', 30)
    url = "https://content.guardianapis.com/search"
    
    if not api_key:
        return 0 
        
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cursor = conn.cursor()
    new_count = 0
    new_items = []   # collected for the 'new reviews' notification

    # We fetch globally from the film and tv-and-radio sections
    # This automatically discovers all contributors
    params = {
        "api-key": api_key,
        "show-fields": "starRating,headline,byline,bodyText,bylineImageUrl",
        "show-tags": "contributor",
        "show-references": "imdb",  # exact IMDb id when the Guardian provides one
        "page-size": 200, # Large fetch to discover all active contributors
        "section": "tv-and-radio|film",
        "star-rating": "1|2|3|4|5" # Ensure we only get rated reviews
    }
    
    # If a specific reviewer is requested, filter by their tag
    if selected_reviewer != 'all':
        params["tag"] = selected_reviewer

    try:
        response = requests.get(url, params=params, timeout=20).json()
        if "response" not in response or "results" not in response["response"]:
            return 0
            
        for article in response["response"]["results"]:
            fields = article.get("fields", {})
            tags = article.get("tags", [])
            
            # Find the contributor tag
            contributor = next((t for t in tags if t['type'] == 'contributor'), None)
            if not contributor: continue
            
            tag = contributor['id']
            # Prioritize our name, then API name
            reviewer_name = REVIEWERS.get(tag, {}).get("name") or contributor['webTitle']
            
            # Rating and title logic
            raw_rating = fields.get("starRating")
            rating_val = int(raw_rating) if raw_rating else 0
            
            headline = fields.get("headline", "")
            match = re.search(r"^(.*?)(?:\s+review\b)", headline, re.IGNORECASE)
            title = match.group(1).strip() if match else headline.split(' – ')[0].split(' - ')[0].strip()
            
            media_type = "movie" if article.get("sectionId") == "film" else "tv"
            raw_date = article.get("webPublicationDate", "")
            pub_date = raw_date[:10] if raw_date else "1970-01-01"
            
            # Reviewer image logic: check REVIEWERS for local, then API
            reviewer_image = REVIEWERS.get(tag, {}).get("img")
            if not reviewer_image:
                reviewer_image = contributor.get("bylineImageUrl") or fields.get("bylineImageUrl")
            if not reviewer_image:
                reviewer_image = f"https://ui-avatars.com/api/?name={urllib.parse.quote(reviewer_name)}&background=0d6efd&color=fff"
            
            # 1. Upsert Reviewer (Basic data, counts updated at end)
            cursor.execute('''
                INSERT INTO reviewers (tag, name, image_url, review_count, last_review_date)
                VALUES (?, ?, ?, 0, ?)
                ON CONFLICT(tag) DO UPDATE SET
                last_review_date = MAX(last_review_date, EXCLUDED.last_review_date),
                image_url = COALESCE(NULLIF(image_url, ''), EXCLUDED.image_url)
            ''', (tag, reviewer_name, reviewer_image, pub_date))
            
            # 2. Insert Review (Basic data only, metadata filled by background thread)
            # Prefer the Guardian's structured IMDb reference when available.
            ref_imdb = _extract_guardian_imdb_id(article)
            if ref_imdb:
                imdb_link = f"https://www.imdb.com/title/{ref_imdb}/"
            else:
                imdb_link = f"https://www.imdb.com/find?q={urllib.parse.quote(title)}"
            
            guardian_url = article.get("webUrl", "#")
            review_text = fields.get("bodyText", "No review text available.")[:1500] + "..."
            
            cursor.execute("SELECT guardian_url FROM reviews WHERE guardian_url=?", (guardian_url,))
            if not cursor.fetchone():
                cursor.execute('''
                    INSERT INTO reviews 
                    (guardian_url, title, type, rating, reviewer, date, imdb_url, letterboxd_url, tvdb_url, poster_url, review_text, status, reviewer_image, reviewer_tag)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, 'new', ?, ?)
                ''', (guardian_url, title, media_type, rating_val, reviewer_name, pub_date, imdb_link, review_text, reviewer_image, tag))
                new_count += 1
                new_items.append({"title": title, "type": media_type, "rating": rating_val,
                                  "reviewer": reviewer_name, "date": pub_date, "guardian_url": guardian_url})
                
        # 3. Update all review counts to be accurate based on database
        cursor.execute('''
            UPDATE reviewers SET review_count = (
                SELECT COUNT(*) FROM reviews WHERE reviewer_tag = reviewers.tag
            )
        ''')
                
    except Exception as e:
        log.error(f"Guardian fetch error: {e}")
        
    conn.commit()
    conn.close()
    
    if new_count > 0:
        if config.get('notifications', {}).get('on_new_reviews', False):
            shown = new_items[:8]
            lines = [_notify_line('🎬' if i['type'] == 'movie' else '📺', i) for i in shown]
            if new_count > len(shown):
                lines.append(f"…and {new_count - len(shown)} more")
            notify_async(
                config,
                title=f"🛡️ {new_count} new Guardian review{'s' if new_count != 1 else ''} found",
                body=_notify_body(lines),
                notify_type='info')
        process_auto_sync(config)
        # Immediately trigger metadata backfill for the new items
        threading.Thread(target=backfill_missing_metadata, args=(config, 20)).start()

    # Refresh library status
    sync_existing_library(config)

    return new_count

def get_cached_reviews(min_stars, reviewer_tag='all', media_type='all', hide_synced=False, page=1, per_page=10, search=''):
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # Ignored reviews never appear on the picker.
    query = "SELECT * FROM reviews WHERE rating >= ? AND status != 'ignored'"
    params = [min_stars]

    if hide_synced:
        query += " AND status = 'new'"

    search = (search or '').strip()
    if search:
        query += " AND title LIKE ?"
        params.append(f"%{search}%")

    if reviewer_tag and reviewer_tag != 'all':
        # Prioritize tag matching. Fallback to name only if we have a hardcoded name.
        name = REVIEWERS.get(reviewer_tag, {}).get("name", "")
        if name:
            query += " AND (reviewer_tag = ? OR reviewer LIKE ?)"
            params.extend([reviewer_tag, f"%{name}%"])
        else:
            query += " AND reviewer_tag = ?"
            params.append(reviewer_tag)
        
    if media_type and media_type != 'all':
        query += " AND type = ?"
        params.append(media_type)
        
    # Count total for pagination
    count_query = f"SELECT COUNT(*) FROM ({query})"
    cursor.execute(count_query, params)
    total_count = cursor.fetchone()[0]
    
    # Add pagination
    query += " ORDER BY date DESC LIMIT ? OFFSET ?"
    params.extend([per_page, (page - 1) * per_page])
    
    cursor.execute(query, params)
    results = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return {"reviews": results, "total": total_count}

def get_ui_reviewers():
    """Returns Featured reviewers (Lucy, Peter + Top 5) and alphabetical list of others."""
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    # Pre-populate reviewers table if empty using our hardcoded list
    cursor.execute("SELECT COUNT(*) FROM reviewers")
    if cursor.fetchone()[0] == 0:
        for tag, data in REVIEWERS.items():
            cursor.execute("INSERT OR IGNORE INTO reviewers (tag, name, image_url) VALUES (?, ?, ?)", 
                         (tag, data['name'], data['img']))
        conn.commit()

    permanent_tags = ['profile/lucymangan', 'profile/peterbradshaw']
    
    # 1. Get the permanent members
    cursor.execute(f"SELECT * FROM reviewers WHERE tag IN ({','.join(['?']*len(permanent_tags))})", permanent_tags)
    permanent = {row['tag']: dict(row) for row in cursor.fetchall()}
    
    # Order them correctly: Lucy first, then Peter
    top_list = []
    for tag in permanent_tags:
        if tag in permanent:
            top_list.append(permanent[tag])
    
    # 2. Get the next top 5 (excluding permanent members)
    cursor.execute(f"SELECT * FROM reviewers WHERE tag NOT IN ({','.join(['?']*len(permanent_tags))}) ORDER BY review_count DESC, last_review_date DESC LIMIT 5", permanent_tags)
    top_list.extend([dict(row) for row in cursor.fetchall()])
    
    # 3. Get all others alphabetically
    all_featured_tags = [r['tag'] for r in top_list]
    cursor.execute(f"SELECT * FROM reviewers WHERE tag NOT IN ({','.join(['?']*len(all_featured_tags))}) ORDER BY name ASC", all_featured_tags)
    others = [dict(row) for row in cursor.fetchall()]
    
    conn.close()
    return {"top": top_list, "others": others}

def get_all_titles():
    """Distinct visible review titles, for the picker search type-ahead."""
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT title FROM reviews WHERE status != 'ignored' AND title != '' ORDER BY title")
    titles = [r[0] for r in cursor.fetchall()]
    conn.close()
    return titles

def mark_as_synced(guardian_url):
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cursor = conn.cursor()
    cursor.execute("UPDATE reviews SET status = 'synced' WHERE guardian_url = ?", (guardian_url,))
    conn.commit()
    conn.close()

def set_review_status(guardian_url, status):
    """Set an explicit status ('new' | 'synced' | 'ignored') for a review."""
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cursor = conn.cursor()
    cursor.execute("UPDATE reviews SET status = ? WHERE guardian_url = ?", (status, guardian_url))
    conn.commit()
    conn.close()

def get_review_year(guardian_url):
    """Return the 4-digit review-publication year for a review, or None."""
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cursor = conn.cursor()
    cursor.execute("SELECT date FROM reviews WHERE guardian_url = ?", (guardian_url,))
    row = cursor.fetchone()
    conn.close()
    if row and row[0]:
        return row[0][:4]
    return None

def get_history(reviewer_tag='all', media_type='all', page=1, per_page=10):
    """Retrieves all reviews that have been successfully synced, with optional filtering."""
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    query = "SELECT * FROM reviews WHERE status = 'synced'"
    params = []
    
    if reviewer_tag and reviewer_tag != 'all':
        # Prioritize tag matching. Fallback to name only if we have a hardcoded name.
        name = REVIEWERS.get(reviewer_tag, {}).get("name", "")
        if name:
            query += " AND (reviewer_tag = ? OR reviewer LIKE ?)"
            params.extend([reviewer_tag, f"%{name}%"])
        else:
            query += " AND reviewer_tag = ?"
            params.append(reviewer_tag)
        
    if media_type and media_type != 'all':
        query += " AND type = ?"
        params.append(media_type)
        
    # Count total for pagination
    count_query = f"SELECT COUNT(*) FROM ({query})"
    cursor.execute(count_query, params)
    total_count = cursor.fetchone()[0]
    
    # Add pagination
    query += " ORDER BY date DESC LIMIT ? OFFSET ?"
    params.extend([per_page, (page - 1) * per_page])
    
    cursor.execute(query, params)
    results = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return {"reviews": results, "total": total_count}

def sync_existing_library(config):
    """Refined two-way sync: marks owned items as 'synced' and missing items as 'new'."""
    radarr_imdb, radarr_tmdb = set(), set()
    sonarr_imdb, sonarr_tvdb = set(), set()
    
    # 1. Fetch Radarr Library
    if config['radarr']['api_key'] and config['radarr']['url']:
        headers = {"X-Api-Key": config['radarr']['api_key']}
        base_url = config['radarr']['url'].rstrip('/')
        try:
            res = requests.get(f"{base_url}/api/v3/movie", headers=headers, timeout=15)
            if res.status_code == 200:
                for movie in res.json():
                    if movie.get('imdbId'): radarr_imdb.add(movie['imdbId'])
                    if movie.get('tmdbId'): radarr_tmdb.add(movie['tmdbId'])
            else: log.warning(f"Library sync: Radarr responded HTTP {res.status_code}")
        except Exception as e: log.warning(f"Library sync: Radarr connection error: {e}")

    # 2. Fetch Sonarr Library
    if config['sonarr']['api_key'] and config['sonarr']['url']:
        headers = {"X-Api-Key": config['sonarr']['api_key']}
        base_url = config['sonarr']['url'].rstrip('/')
        try:
            res = requests.get(f"{base_url}/api/v3/series", headers=headers, timeout=15)
            if res.status_code == 200:
                for s in res.json():
                    if s.get('imdbId'): sonarr_imdb.add(s['imdbId'])
                    if s.get('tvdbId'): sonarr_tvdb.add(s['tvdbId'])
            else: log.warning(f"Library sync: Sonarr responded HTTP {res.status_code}")
        except Exception as e: log.warning(f"Library sync: Sonarr connection error: {e}")

    # 3. Process Database
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cursor = conn.cursor()
    cursor.execute("SELECT guardian_url, type, imdb_url, letterboxd_url, tvdb_url, status FROM reviews")
    rows = cursor.fetchall()
    
    updates = []
    for g_url, m_type, imdb_url, lb_url, tvdb_url, current_status in rows:
        # Never resurrect a review the user has explicitly ignored.
        if current_status == 'ignored':
            continue
        in_library = False

        # Extract IDs
        imdb_match = re.search(r'tt\d+', imdb_url) if imdb_url else None
        imdb_id = imdb_match.group(0) if imdb_match else None
        
        if m_type == 'movie':
            tmdb_match = re.search(r'tmdb/(\d+)', lb_url) if lb_url else None
            tmdb_id = int(tmdb_match.group(1)) if tmdb_match else None
            if (imdb_id and imdb_id in radarr_imdb) or (tmdb_id and tmdb_id in radarr_tmdb):
                in_library = True
        else:
            tvdb_match = re.search(r'id=(\d+)', tvdb_url) if tvdb_url else None
            tvdb_id = int(tvdb_match.group(1)) if tvdb_match else None
            if (imdb_id and imdb_id in sonarr_imdb) or (tvdb_id and tvdb_id in sonarr_tvdb):
                in_library = True
        
        new_status = 'synced' if in_library else 'new'
        if new_status != current_status:
            updates.append((new_status, g_url))
            
    if updates:
        cursor.executemany("UPDATE reviews SET status = ? WHERE guardian_url = ?", updates)
        conn.commit()
    conn.close()
    log.info(f"Library sync: complete, updated {len(updates)} item(s)")

def get_radarr_profiles(config):
    """Fetches quality profiles from Radarr."""
    if not (config['radarr']['api_key'] and config['radarr']['url']): return []
    headers = {"X-Api-Key": config['radarr']['api_key']}
    base_url = config['radarr']['url'].rstrip('/')
    try:
        res = requests.get(f"{base_url}/api/v3/qualityprofile", headers=headers, timeout=5)
        if res.status_code == 200:
            return [{"id": p['id'], "name": p['name']} for p in res.json()]
    except: pass
    return []

def get_sonarr_profiles(config):
    """Fetches quality profiles from Sonarr."""
    if not (config['sonarr']['api_key'] and config['sonarr']['url']): return []
    headers = {"X-Api-Key": config['sonarr']['api_key']}
    base_url = config['sonarr']['url'].rstrip('/')
    try:
        res = requests.get(f"{base_url}/api/v3/qualityprofile", headers=headers, timeout=5)
        if res.status_code == 200:
            return [{"id": p['id'], "name": p['name']} for p in res.json()]
    except: pass
    return []

def test_arr_connection(service, url, api_key):
    """Round-trip Radarr/Sonarr's system/status. Returns (ok, human message)."""
    if not (url and api_key):
        return False, "URL and API key are required."
    base_url = url.rstrip('/')
    try:
        res = requests.get(f"{base_url}/api/v3/system/status",
                           headers={"X-Api-Key": api_key}, timeout=8)
        if res.status_code == 200:
            data = res.json()
            return True, f"Connected to {data.get('instanceName', service)} v{data.get('version', '?')}."
        if res.status_code == 401:
            return False, "Connection OK but API key was rejected (401)."
        return False, f"Server responded HTTP {res.status_code}."
    except requests.exceptions.ConnectionError:
        return False, "Could not connect (check URL/port/host reachability)."
    except Exception as e:
        return False, f"Error: {e}"

def test_guardian_connection(api_key):
    """Probe the Guardian Content API with a 1-item search. Returns (ok, message)."""
    if not api_key:
        return False, "API key is required."
    try:
        res = requests.get("https://content.guardianapis.com/search",
                           params={"api-key": api_key, "page-size": 1}, timeout=8)
        if res.status_code == 200:
            return True, "API key is valid."
        if res.status_code in (401, 403):
            return False, "API key was rejected."
        if res.status_code == 429:
            return False, "Rate limited (429) — key works but over quota."
        return False, f"Guardian responded HTTP {res.status_code}."
    except Exception as e:
        return False, f"Error: {e}"

_tag_cache = {}          # (service, base_url) -> (fetched_at, {label_lower: id})
_TAG_CACHE_TTL = 60      # seconds; short enough to pick up tags added elsewhere

def _get_arr_tag_map(service, config, force=False):
    """Return {label_lower: id} of existing tags, cached briefly so a bulk sync
    doesn't re-fetch the tag list once per item."""
    cfg = config.get(service, {})
    if not (cfg.get('api_key') and cfg.get('url')):
        return {}
    base_url = cfg['url'].rstrip('/')
    key = (service, base_url)
    now = time.time()
    if not force and key in _tag_cache and now - _tag_cache[key][0] < _TAG_CACHE_TTL:
        return _tag_cache[key][1]
    headers = {"X-Api-Key": cfg['api_key']}
    tagmap = {}
    try:
        res = requests.get(f"{base_url}/api/v3/tag", headers=headers, timeout=5)
        if res.status_code == 200:
            tagmap = {t['label'].lower(): t['id'] for t in res.json() if t.get('label')}
            _tag_cache[key] = (now, tagmap)
    except Exception:
        pass
    return tagmap

def get_arr_tags(service, config):
    """Existing tag labels from Radarr/Sonarr, sorted (for autocomplete in the UI)."""
    return sorted(_get_arr_tag_map(service, config).keys())

def resolve_arr_tag_ids(service, config, labels_str):
    """Turn a comma-separated tag-label string into Radarr/Sonarr tag IDs,
    creating any tags that don't yet exist. Returns a list of int IDs."""
    labels = [l.strip() for l in (labels_str or '').split(',') if l.strip()]
    if not labels:
        return []
    cfg = config.get(service, {})
    if not (cfg.get('api_key') and cfg.get('url')):
        return []
    headers = {"X-Api-Key": cfg['api_key']}
    base_url = cfg['url'].rstrip('/')
    existing = dict(_get_arr_tag_map(service, config))  # copy so we can extend locally
    ids = []
    try:
        for label in labels:
            key = label.lower()
            if key in existing:
                ids.append(existing[key])
                continue
            # Tag doesn't exist yet: create it (and update the shared cache).
            created = requests.post(f"{base_url}/api/v3/tag", json={"label": label}, headers=headers, timeout=5)
            if created.status_code in (200, 201):
                new_id = created.json().get('id')
                if new_id is not None:
                    ids.append(new_id)
                    existing[key] = new_id
                    cache_key = (service, base_url)
                    if cache_key in _tag_cache:
                        _tag_cache[cache_key][1][key] = new_id
            else:
                log.warning(f"Tags: {service} tag '{label}' create failed: HTTP {created.status_code}")
    except Exception as e:
        log.warning(f"Tags: {service} tag resolution error: {e}")
    return ids

# ==========================================
# 1c. NOTIFICATIONS (via Apprise)
# ==========================================
def get_notification_urls(config):
    """Parse the configured Apprise URLs (one per line, '#' lines ignored)."""
    raw = config.get('notifications', {}).get('urls') or ''
    return [u.strip() for u in raw.splitlines() if u.strip() and not u.strip().startswith('#')]

def suggest_gotify_scheme_fix(urls):
    """Detect the classic gotify:// (plain HTTP) vs gotifys:// (HTTPS) mistake.

    For each gotify:// URL, probes the host: if plain HTTP redirects to HTTPS, or
    only HTTPS answers, returns a hint recommending gotifys://. '' if nothing to
    suggest. Used to make a failed test notification actionable.
    """
    for u in urls:
        if not u.lower().startswith('gotify://'):
            continue
        rest = u[len('gotify://'):]
        host = rest.split('/', 1)[0]
        if not host:
            continue
        try:
            r = requests.get(f"http://{host}/version", timeout=5, allow_redirects=False)
            if r.status_code in (301, 302, 307, 308) and \
               r.headers.get('Location', '').lower().startswith('https://'):
                return f"'{host}' redirects HTTP→HTTPS — use gotifys://{rest} (secure) instead of gotify://."
        except requests.exceptions.RequestException:
            # Plain HTTP failed outright; see if HTTPS answers instead.
            try:
                if requests.get(f"https://{host}/version", timeout=5).status_code < 500:
                    return f"'{host}' only responds over HTTPS — use gotifys://{rest} instead of gotify://."
            except requests.exceptions.RequestException:
                pass
    return ''

def send_notification(config, title, body, notify_type='info'):
    """Dispatch a notification to every configured Apprise URL.

    Apprise natively speaks Notifiarr, Gotify, Discord, Telegram, ntfy,
    Pushover, Slack, Matrix, Home Assistant and 100+ other services via their
    URL schemes (e.g. gotify://host/token, notifiarr://apikey@channel).
    Returns True if at least one endpoint accepted the message.
    """
    notif = config.get('notifications', {})
    if not notif.get('enabled'):
        return False
    urls = get_notification_urls(config)
    if not urls:
        return False
    try:
        import apprise
    except ImportError:
        log.warning("Notifications: skipped, 'apprise' is not installed (pip install apprise)")
        return False
    try:
        # Brand the sender so clients show 'guARRdian' rather than 'Apprise'.
        asset = apprise.AppriseAsset(
            app_id="guARRdian", app_desc="guARRdian",
            app_url="https://github.com/Helico-Pter/guarrdian")
        apobj = apprise.Apprise(asset=asset)
        added = sum(1 for u in urls if apobj.add(u))
        if not added:
            log.warning("Notifications: skipped, no valid Apprise URLs could be parsed")
            return False
        ntype = {
            'info': apprise.NotifyType.INFO,
            'success': apprise.NotifyType.SUCCESS,
            'warning': apprise.NotifyType.WARNING,
            'failure': apprise.NotifyType.FAILURE,
        }.get(notify_type, apprise.NotifyType.INFO)
        return bool(apobj.notify(title=title, body=body, notify_type=ntype))
    except Exception as e:
        log.error(f"Notifications: send error: {e}")
        return False

def notify_async(config, title, body, notify_type='info'):
    """Fire-and-forget notification so web requests aren't blocked on delivery."""
    if not config.get('notifications', {}).get('enabled'):
        return
    threading.Thread(target=send_notification, args=(config, title, body, notify_type), daemon=True).start()

def _notify_line(icon, review, extra=''):
    """One notification entry:

        🎬 Poor Things ★★★★★
           by Peter Bradshaw · 2023-09-01
           https://www.theguardian.com/...

    `extra` (e.g. a failure reason) is appended to the first line.
    """
    rating = int(review.get('rating') or 0)
    line = f"{icon} {review.get('title', 'Unknown')}"
    if rating:
        line += f" {'★' * rating}"
    if extra:
        line += f" {extra}"
    sub = []
    if review.get('reviewer'):
        sub.append(f"by {review['reviewer']}")
    if review.get('date'):
        sub.append(str(review['date']))
    if sub:
        line += f"\n   {' · '.join(sub)}"
    url = review.get('guardian_url', '')
    if url and not url.startswith('#'):
        line += f"\n   {url}"
    return line

def _notify_body(lines):
    """Join notification entries with a blank line so clients render them readably."""
    return "\n\n".join(lines)

def get_review_meta(guardian_url):
    """Title/rating/reviewer/date for a cached review (for notification text)."""
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT title, rating, reviewer, date, guardian_url, imdb_url FROM reviews WHERE guardian_url = ?", (guardian_url,))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None

def parse_arr_error(res):
    try:
        data = res.json()
        if isinstance(data, list) and len(data) > 0:
            err = data[0].get('errorMessage', '').lower()
        else:
            err = str(data).lower()
            
        if "exist" in err:
            return True, "Already in library"
        return False, f"Failed: {data[0].get('errorMessage', 'Unknown error') if isinstance(data, list) else err}"
    except:
        return False, f"Failed: HTTP {res.status_code}"

def add_to_radarr(title, config, year=None, imdb_id=None):
    headers = {"X-Api-Key": config['radarr']['api_key']}
    base_url = config['radarr']['url'].rstrip('/')
    # Clean title before lookup
    clean_title = clean_title_for_search(title)

    try:
        movie = None
        if imdb_id:
            # Exact lookup by IMDb id — no fuzzy matching or score gate needed.
            res = requests.get(f"{base_url}/api/v3/movie/lookup?term=imdb:{imdb_id}", headers=headers, timeout=15).json()
            if res and res[0].get('imdbId') == imdb_id:
                movie = res[0]
                log.debug(f"Radarr add: exact IMDb match for '{title}' [{imdb_id}]")
        if movie is None:
            lookup_url = f"{base_url}/api/v3/movie/lookup?term={urllib.parse.quote(clean_title)}"
            lookup_res = requests.get(lookup_url, headers=headers, timeout=15).json()
            if not lookup_res: return False, "Not found in TMDB"
            movie, score = select_best_match(lookup_res, clean_title, year, config)
            min_score = config.get('matching', {}).get('min_score', 0.55)
            if score < min_score:
                return False, f"No confident match (best: '{movie.get('title')}' {movie.get('year', '')})"
        payload = {
            "title": movie['title'], "tmdbId": movie['tmdbId'],
            "qualityProfileId": int(config['radarr']['quality_profile_id']),
            "rootFolderPath": config['radarr']['root_folder_path'],
            "tags": resolve_arr_tag_ids('radarr', config, config['radarr'].get('tags', '')),
            "monitored": True, "addOptions": {"searchForMovie": config['radarr'].get('search_on_add', True)}
        }
        res = requests.post(f"{base_url}/api/v3/movie", json=payload, headers=headers, timeout=15)
        if res.status_code == 201: return True, "Added successfully"
        elif res.status_code == 400: return parse_arr_error(res)
        return False, f"Failed: HTTP {res.status_code}"
    except Exception as e: return False, f"Error: {str(e)}"

def add_to_sonarr(title, config, year=None, imdb_id=None):
    headers = {"X-Api-Key": config['sonarr']['api_key']}
    base_url = config['sonarr']['url'].rstrip('/')
    # Clean title before lookup
    clean_title = clean_title_for_search(title)

    try:
        series = None
        if imdb_id:
            # Exact lookup by IMDb id — no fuzzy matching or score gate needed.
            res = requests.get(f"{base_url}/api/v3/series/lookup?term=imdb:{imdb_id}", headers=headers, timeout=15).json()
            if res and res[0].get('imdbId') == imdb_id:
                series = res[0]
                log.debug(f"Sonarr add: exact IMDb match for '{title}' [{imdb_id}]")
        if series is None:
            lookup_url = f"{base_url}/api/v3/series/lookup?term={urllib.parse.quote(clean_title)}"
            lookup_res = requests.get(lookup_url, headers=headers, timeout=15).json()
            if not lookup_res: return False, "Not found in TVDB"
            # Year is intentionally not used for TV: the lookup year is the show's
            # first-air year, which rarely matches the review date for later seasons.
            series, score = select_best_match(lookup_res, clean_title, None, config)
            min_score = config.get('matching', {}).get('min_score', 0.55)
            if score < min_score:
                return False, f"No confident match (best: '{series.get('title')}' {series.get('year', '')})"
        payload = {
            "title": series['title'], "tvdbId": series['tvdbId'],
            "qualityProfileId": int(config['sonarr']['quality_profile_id']),
            "rootFolderPath": config['sonarr']['root_folder_path'],
            "tags": resolve_arr_tag_ids('sonarr', config, config['sonarr'].get('tags', '')),
            "monitored": True, "languageProfileId": 1,
            "addOptions": {"searchForMissingEpisodes": config['sonarr'].get('search_on_add', True)}
        }
        res = requests.post(f"{base_url}/api/v3/series", json=payload, headers=headers, timeout=15)
        if res.status_code == 201: return True, "Added successfully"
        elif res.status_code == 400: return parse_arr_error(res)
        return False, f"Failed: HTTP {res.status_code}"
    except Exception as e: return False, f"Error: {str(e)}"

# ==========================================
# 1d. GUARDIAN-WIDE SEARCH  (search any review + add on demand)
# ==========================================
def _parse_guardian_article(article):
    """Turn a Guardian API article into guARRdian's review dict shape."""
    fields = article.get("fields", {})
    tags = article.get("tags", [])
    contributor = next((t for t in tags if t['type'] == 'contributor'), None)
    tag = contributor['id'] if contributor else None
    reviewer_name = (REVIEWERS.get(tag, {}).get("name")
                     or (contributor['webTitle'] if contributor else "Guardian"))
    raw_rating = fields.get("starRating")
    rating_val = int(raw_rating) if raw_rating else 0
    headline = fields.get("headline", "")
    match = re.search(r"^(.*?)(?:\s+review\b)", headline, re.IGNORECASE)
    title = match.group(1).strip() if match else headline.split(' – ')[0].split(' - ')[0].strip()
    media_type = "movie" if article.get("sectionId") == "film" else "tv"
    raw_date = article.get("webPublicationDate", "")
    pub_date = raw_date[:10] if raw_date else "1970-01-01"
    reviewer_image = REVIEWERS.get(tag, {}).get("img")
    if not reviewer_image and contributor:
        reviewer_image = contributor.get("bylineImageUrl") or fields.get("bylineImageUrl")
    if not reviewer_image:
        reviewer_image = f"https://ui-avatars.com/api/?name={urllib.parse.quote(reviewer_name)}&background=0d6efd&color=fff"
    return {
        "guardian_url": article.get("webUrl", "#"),
        "title": title,
        "type": media_type,
        "rating": rating_val,
        "reviewer": reviewer_name,
        "reviewer_tag": tag,
        "reviewer_image": reviewer_image,
        "date": pub_date,
        "review_text": (fields.get("bodyText", "") or "")[:1500],
        "imdb_id": _extract_guardian_imdb_id(article),  # exact id when the Guardian provides one
    }

def guardian_search_reviews(config, query, limit=12):
    """Free-text search across ALL Guardian film/TV reviews (not just cached ones)."""
    api_key = config['guardian']['api_key']
    query = query.strip()
    if not api_key or not query:
        return []

    def api_search(q_phrase, page_size):
        resp = requests.get("https://content.guardianapis.com/search", params={
            "api-key": api_key,
            "q": q_phrase,
            "query-fields": "headline",           # match the headline, not article body
            "section": "tv-and-radio|film",
            "star-rating": "1|2|3|4|5",           # reviews only
            "show-fields": "starRating,headline,byline,bodyText,bylineImageUrl",
            "show-tags": "contributor",
            "show-references": "imdb",            # exact IMDb id when available
            "order-by": "relevance",
            "page-size": page_size,
        }, timeout=15).json()
        return [_parse_guardian_article(a) for a in resp.get("response", {}).get("results", [])]

    try:
        # Guardian's default q= searches full article text, which buries the
        # actual review under every article that merely mentions the title.
        # Two headline-phrase passes instead:
        #   1. '"<query> review"' — Guardian review headlines are '<Title> review – ...',
        #      so this nails short/common titles like 'It' or 'Heat'.
        #   2. '"<query>"'        — catches sequels/variants ('Dune: Part Two review').
        merged, seen = [], set()
        for arm in (f'"{query} review"', f'"{query}"'):
            for r in api_search(arm, max(limit * 2, 20)):
                if r["guardian_url"] not in seen:
                    seen.add(r["guardian_url"])
                    merged.append(r)
        # Re-rank: closeness of the parsed TITLE (not headline) to the query,
        # newest first among ties (stable two-pass sort).
        merged.sort(key=lambda r: r["date"], reverse=True)
        merged.sort(key=lambda r: _title_similarity(query, r["title"]), reverse=True)
        return merged[:limit]
    except Exception as e:
        log.error(f"Guardian search error: {e}")
        return []

def add_guardian_review(config, data, send_to_arr=False):
    """Cache a Guardian review into guARRdian and, optionally, push it to *arr.

    `data` is a review dict (from guardian_search_reviews). Returns
    (ok, message, status) where status is the row's resulting status.
    """
    g_url = data.get("guardian_url")
    if not g_url or g_url == "#":
        return False, "Missing Guardian URL.", None
    title = data.get("title", "")
    media_type = data.get("type", "movie")
    year = (data.get("date") or "")[:4] or None
    imdb_id = data.get("imdb_id") or None

    # 1. Resolve external links + poster from *arr (best effort).
    ext = resolve_external_links(title, media_type, config, year, imdb_id=imdb_id)

    # 2. Upsert the review row (don't clobber an existing one's status).
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cur = conn.cursor()
    cur.execute("SELECT status FROM reviews WHERE guardian_url = ?", (g_url,))
    existing = cur.fetchone()
    already = existing is not None
    if not already:
        cur.execute('''
            INSERT INTO reviews
            (guardian_url, title, type, rating, reviewer, date, imdb_url, letterboxd_url,
             tvdb_url, poster_url, review_text, status, reviewer_image, reviewer_tag, metadata_attempts)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,'new',?,?,1)
        ''', (g_url, title, media_type, data.get("rating", 0), data.get("reviewer", ""),
              data.get("date", ""), ext['imdb'], ext['letterboxd'], ext['tvdb'], ext['poster'],
              data.get("review_text", ""), data.get("reviewer_image", ""), data.get("reviewer_tag")))
    else:
        # Refresh metadata if we just resolved something useful.
        cur.execute('''UPDATE reviews SET imdb_url=?, letterboxd_url=?, tvdb_url=?, poster_url=?
                       WHERE guardian_url=?''',
                    (ext['imdb'], ext['letterboxd'], ext['tvdb'], ext['poster'], g_url))
    conn.commit()
    conn.close()

    if not send_to_arr:
        msg = "Already in your list." if already else "Added to guARRdian."
        return True, msg, ('synced' if (already and existing[0] == 'synced') else 'new')

    # 3. Push to Radarr/Sonarr (exact IMDb id when we have one).
    if media_type == 'movie':
        ok, msg = add_to_radarr(title, config, year, imdb_id=imdb_id)
        service = "Radarr"
    else:
        ok, msg = add_to_sonarr(title, config, year, imdb_id=imdb_id)
        service = "Sonarr"
    if ok:
        mark_as_synced(g_url)
        return True, f"Added to {service}.", 'synced'
    return False, f"{service}: {msg}", 'new'

# ==========================================
# 1e. FIX MATCH  (manually correct a wrong movie/show match)
# ==========================================
def get_match_candidates(config, media_type, term):
    """Ask Radarr/Sonarr for lookup candidates so the user can pick the right one.

    Returns a list of {title, year, imdbId, tmdbId/tvdbId, poster, overview}."""
    service = 'radarr' if media_type == 'movie' else 'sonarr'
    cfg = config.get(service, {})
    if not (cfg.get('api_key') and cfg.get('url')):
        return None, f"{service.capitalize()} is not configured."
    base_url = cfg['url'].rstrip('/')
    endpoint = 'movie' if media_type == 'movie' else 'series'
    try:
        res = requests.get(f"{base_url}/api/v3/{endpoint}/lookup?term={urllib.parse.quote(term)}",
                           headers={"X-Api-Key": cfg['api_key']}, timeout=15)
        if res.status_code != 200:
            return None, f"{service.capitalize()} lookup failed: HTTP {res.status_code}"
        candidates = []
        for item in res.json()[:10]:
            poster = next((img.get('remoteUrl') or img.get('url')
                           for img in item.get('images', []) if img.get('coverType') == 'poster'), None)
            if poster and poster.startswith('/'):
                poster = f"{base_url}{poster}"
            candidates.append({
                "title": item.get('title'),
                "year": item.get('year'),
                "imdbId": item.get('imdbId'),
                "tmdbId": item.get('tmdbId'),
                "tvdbId": item.get('tvdbId'),
                "poster": poster,
                "overview": (item.get('overview') or '')[:180],
            })
        return candidates, None
    except Exception as e:
        return None, f"{service.capitalize()} lookup error: {e}"

def apply_match_fix(guardian_url, media_type, candidate):
    """Point a cached review at the user-chosen *arr entity (links + poster).

    `media_type` is the type the user picked the candidate under — writing it
    back also corrects reviews the Guardian section mis-classified (e.g. a
    film reviewed in tv-and-radio), so future syncs target the right *arr."""
    imdb_id = candidate.get('imdbId')
    tmdb_id = candidate.get('tmdbId')
    tvdb_id = candidate.get('tvdbId')
    imdb_url = f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else None
    letterboxd = f"https://letterboxd.com/tmdb/{tmdb_id}/" if (media_type == 'movie' and tmdb_id) else None
    tvdb_url = f"https://www.thetvdb.com/?tab=series&id={tvdb_id}" if (media_type == 'tv' and tvdb_id) else None
    conn = sqlite3.connect(DB_FILE, timeout=30)
    cur = conn.cursor()
    cur.execute('''UPDATE reviews
                   SET type = ?, imdb_url = COALESCE(?, imdb_url), letterboxd_url = ?, tvdb_url = ?,
                       poster_url = ?, metadata_attempts = 3
                   WHERE guardian_url = ?''',
                (media_type, imdb_url, letterboxd, tvdb_url, candidate.get('poster'), guardian_url))
    changed = cur.rowcount
    conn.commit()
    conn.close()
    log.info(f"Fix match: '{candidate.get('title')}' ({candidate.get('year')}, {media_type}) applied to {guardian_url}")
    return changed > 0

init_db()

# ==========================================
# 1b. BACKGROUND FETCH SCHEDULER
# ==========================================
_scheduler_started = False
_scheduler_lock = threading.Lock()

def _background_scheduler():
    """Periodically fetches new Guardian reviews, honouring the user-set interval.

    The interval is re-read from config each cycle, so changing it in the
    Configuration tab takes effect on the next tick without a restart.
    """
    global LAST_FETCH_TIME
    while True:
        try:
            interval = get_fetch_interval_seconds(load_config())
        except Exception:
            interval = 15 * 60
        time.sleep(interval)
        try:
            config = load_config()
            if not config['guardian'].get('api_key'):
                continue  # Nothing to do until the user adds an API key
            added = fetch_and_cache_reviews(config, 'all')
            LAST_FETCH_TIME = time.time()
            log.info(f"Scheduler: background fetch complete, {added} new review(s)")
        except Exception as e:
            log.error(f"Scheduler: fetch error: {e}")

def start_background_scheduler():
    """Start the periodic fetch thread exactly once (web-server mode only)."""
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return
        _scheduler_started = True
    threading.Thread(target=_background_scheduler, daemon=True).start()
    minutes = get_fetch_interval_seconds(load_config()) // 60
    log.info(f"Scheduler: started (checking every {minutes} min)")

# ==========================================
# 2. WEB UI (FLASK)
# ==========================================

# Use absolute path for static files to ensure reliability across environments
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, static_folder=os.path.join(BASE_DIR, 'static'))
# Optimise static file delivery: Cache local images for 1 year in the browser
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 31536000

# --- Optional HTTP Basic Auth (enabled only when both env vars are set) ---
AUTH_USER = os.environ.get('GUARRDIAN_USERNAME', '')
AUTH_PASS = os.environ.get('GUARRDIAN_PASSWORD', '')
# Paths reachable without auth (health check for monitoring tools).
AUTH_EXEMPT = {'/health'}

@app.before_request
def _require_basic_auth():
    if not (AUTH_USER and AUTH_PASS):
        return  # Auth disabled unless the operator sets both env vars.
    if request.path in AUTH_EXEMPT:
        return
    auth = request.authorization
    if not auth or auth.username != AUTH_USER or auth.password != AUTH_PASS:
        return Response(
            "Authentication required.", 401,
            {'WWW-Authenticate': 'Basic realm="guARRdian"'})

@app.route('/health')
def health():
    """Lightweight JSON status for uptime monitors (auth-exempt)."""
    counts = {}
    try:
        conn = sqlite3.connect(DB_FILE, timeout=5)
        cur = conn.cursor()
        cur.execute("SELECT status, COUNT(*) FROM reviews GROUP BY status")
        counts = {row[0]: row[1] for row in cur.fetchall()}
        conn.close()
        db_ok = True
    except Exception:
        db_ok = False
    last = int(LAST_FETCH_TIME) if LAST_FETCH_TIME else None
    return jsonify({
        "status": "ok" if db_ok else "degraded",
        "reviews": {
            "new": counts.get('new', 0),
            "synced": counts.get('synced', 0),
            "ignored": counts.get('ignored', 0),
            "total": sum(counts.values()),
        },
        "last_fetch_epoch": last,
        "last_fetch": time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(last)) if last else None,
        "scheduler_running": _scheduler_started,
    })

HTML_TEMPLATE = """
<!DOCTYPE html>
<html data-theme="{{ config.ui.theme }}">
<head>
    <title>guARRdian Sync</title>
    <!-- Favicon Assets -->
    <link rel="apple-touch-icon" sizes="180x180" href="{{ url_for('apple_touch_icon') }}">
    <link rel="icon" type="image/png" sizes="32x32" href="{{ url_for('static', filename='favicons/favicon-32x32.png') }}">
    <link rel="icon" type="image/png" sizes="16x16" href="{{ url_for('static', filename='favicons/favicon-16x16.png') }}">
    <link rel="manifest" href="{{ url_for('static', filename='favicons/site.webmanifest') }}">
    <link rel="icon" type="image/x-icon" href="{{ url_for('favicon') }}">
    
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
    <style>
        :root[data-theme="dark"] {
            --bg-color: #121212; --card-bg: #1e1e1e; --text-color: #e0e0e0;
            --border-color: #333; --th-bg: #2c2c2c; --btn-bg: #0d6efd;
            --btn-hover: #0b5ed7; --btn-sync: #198754; --btn-sync-hover: #157347;
            --link-color: #58a6ff; --star-active: #ffc107; --star-inactive: #555;
            --brand-accent: #00e054;
        }
        :root[data-theme="light"] {
            --bg-color: #f4f4f9; --card-bg: #ffffff; --text-color: #333333;
            --border-color: #dddddd; --th-bg: #f8f9fa; --btn-bg: #0d6efd;
            --btn-hover: #0b5ed7; --btn-sync: #28a745; --btn-sync-hover: #218838;
            --link-color: #0056b3; --star-active: #ffc107; --star-inactive: #ccc;
            --brand-accent: #198754;
        }
        :root[data-theme="retro90s"] {
            --bg-color: #008080; --card-bg: #c0c0c0; --text-color: #000000;
            --border-color: #808080; --th-bg: #c0c0c0; --btn-bg: #c0c0c0;
            --btn-hover: #dfdfdf; --btn-sync: #c0c0c0; --btn-sync-hover: #dfdfdf;
            --link-color: #0000ee; --star-active: #ff0000; --star-inactive: #808080;
            --brand-accent: #ff0000;
        }
        body { font-family: 'Segoe UI', Tahoma, sans-serif; max-width: 1200px; margin: 0 auto; padding: 20px; background: var(--bg-color); color: var(--text-color); transition: 0.3s; display: flex; flex-direction: column; min-height: 100vh; }
        
        [data-theme="retro90s"] body { font-family: "Times New Roman", Times, serif; }
        [data-theme="retro90s"] .card, [data-theme="retro90s"] .nav-bar, [data-theme="retro90s"] .settings-section, [data-theme="retro90s"] .controls-header { border: 3px outset #fff !important; box-shadow: 2px 2px 0 #000 !important; border-radius: 0 !important; }
        [data-theme="retro90s"] button, [data-theme="retro90s"] .nav-link, [data-theme="retro90s"] .filter-btn, [data-theme="retro90s"] .other-reviewers-select { border: 2px outset #fff !important; color: #000 !important; border-radius: 0 !important; background: #c0c0c0 !important; text-transform: uppercase; font-weight: bold; }
        [data-theme="retro90s"] .nav-link.active, [data-theme="retro90s"] .filter-btn.active { border: 2px inset #fff !important; background: #808080 !important; color: #fff !important; }
        [data-theme="retro90s"] th { border: 2px outset #fff !important; background: #c0c0c0 !important; color: #000 !important; text-align: center; }
        [data-theme="retro90s"] td { border: 1px inset #fff !important; background: #fff !important; color: #000 !important; }
        [data-theme="retro90s"] .reviewer-img { border-radius: 0 !important; border: 2px inset #fff !important; }
        [data-theme="retro90s"] .icon-guardian { border-radius: 0 !important; }

        /* ============ THE GUARDIAN THEME ============
           Colours + type from theguardian.com (2018 redesign): masthead blue
           #052962, brand yellow #ffe500, news red #c70000, text #121212.
           Real Guardian webfonts loaded from the Guardian's public CDN with
           Georgia as fallback (fonts are © Commercial Type / Guardian). */
        @font-face { font-family: 'GH Guardian Headline'; font-weight: 500; font-style: normal; font-display: swap;
            src: url('https://assets.guim.co.uk/static/frontend/fonts/guardian-headline/noalts-not-hinted/GHGuardianHeadline-Medium.woff2') format('woff2'); }
        @font-face { font-family: 'GH Guardian Headline'; font-weight: 700; font-style: normal; font-display: swap;
            src: url('https://assets.guim.co.uk/static/frontend/fonts/guardian-headline/noalts-not-hinted/GHGuardianHeadline-Bold.woff2') format('woff2'); }
        @font-face { font-family: 'GH Guardian Headline'; font-weight: 700; font-style: italic; font-display: swap;
            src: url('https://assets.guim.co.uk/static/frontend/fonts/guardian-headline/noalts-not-hinted/GHGuardianHeadline-BoldItalic.woff2') format('woff2'); }
        @font-face { font-family: 'GuardianTextEgyptian'; font-weight: 400; font-style: normal; font-display: swap;
            src: url('https://assets.guim.co.uk/static/frontend/fonts/guardian-textegyptian/noalts-not-hinted/GuardianTextEgyptian-Regular.woff2') format('woff2'); }
        @font-face { font-family: 'GuardianTextEgyptian'; font-weight: 700; font-style: normal; font-display: swap;
            src: url('https://assets.guim.co.uk/static/frontend/fonts/guardian-textegyptian/noalts-not-hinted/GuardianTextEgyptian-Bold.woff2') format('woff2'); }

        :root[data-theme="guardian"] {
            --bg-color: #f6f6f6; --card-bg: #ffffff; --text-color: #121212;
            --border-color: #dcdcdc; --th-bg: #f6f6f6; --btn-bg: #052962;
            --btn-hover: #041f4a; --btn-sync: #c70000; --btn-sync-hover: #ab0000;
            --link-color: #c70000; --star-active: #121212; --star-inactive: #dcdcdc;
            --brand-accent: #ffe500;
        }
        [data-theme="guardian"] body { font-family: 'GuardianTextEgyptian', Georgia, serif; }
        [data-theme="guardian"] h2, [data-theme="guardian"] h3,
        [data-theme="guardian"] td strong, [data-theme="guardian"] .gsearch-title,
        [data-theme="guardian"] summary { font-family: 'GH Guardian Headline', Georgia, serif; font-weight: 700; }
        /* Masthead: the controls header becomes the iconic blue banner */
        [data-theme="guardian"] .controls-header { background: #052962 !important; border: none !important; color: #fff; }
        [data-theme="guardian"] .controls-header .filter-group span, [data-theme="guardian"] .controls-header .star-widget-container span { color: #fff; }
        [data-theme="guardian"] .brand-logo { font-family: 'GH Guardian Headline', Georgia, serif; font-style: italic; font-weight: 700; color: #fff !important; }
        [data-theme="guardian"] .brand-logo span { color: #ffe500 !important; }
        /* Nav in Guardian blue with the yellow active underline */
        [data-theme="guardian"] .nav-bar { background: #052962 !important; border: none !important; }
        [data-theme="guardian"] .nav-link { color: #fff !important; background: transparent !important; font-family: 'GH Guardian Headline', Georgia, serif; font-weight: 700; border-radius: 0 !important; }
        [data-theme="guardian"] .nav-link.active { color: #ffe500 !important; border-bottom: 4px solid #ffe500; }
        /* Guardian CTA: yellow pill buttons */
        [data-theme="guardian"] .sync-btn { background: #ffe500 !important; color: #121212 !important; border-radius: 100px !important; font-weight: 700; border: none; }
        [data-theme="guardian"] .sync-btn:hover { background: #ffd900 !important; }
        [data-theme="guardian"] .refresh-btn, [data-theme="guardian"] .gsearch-btn, [data-theme="guardian"] .filter-btn, [data-theme="guardian"] .page-link { border-radius: 100px !important; }
        [data-theme="guardian"] .filter-btn.active { background: #ffe500 !important; color: #121212 !important; border-color: #ffe500 !important; }
        /* Review star ratings: black stars on the yellow chip, as on the site */
        [data-theme="guardian"] .rating-cell { background: #ffe500; color: #121212 !important; text-align: center; }
        /* Sharp editorial corners on content */
        [data-theme="guardian"] .card, [data-theme="guardian"] .settings-section, [data-theme="guardian"] .poster-img { border-radius: 0 !important; }
        [data-theme="guardian"] .review-body { font-family: 'GuardianTextEgyptian', Georgia, serif; }
        
        /* Branding */
        .brand-logo { font-size: 28px; font-weight: 800; letter-spacing: -1px; }
        .brand-logo span { color: var(--brand-accent); }

        .nav-bar { display: flex; align-items: center; gap: 15px; margin-bottom: 20px; padding: 10px 15px; background: var(--card-bg); border-radius: 8px; border: 1px solid var(--border-color); }
        .nav-link { color: var(--text-color); text-decoration: none; font-weight: bold; padding: 8px 15px; border-radius: 5px; }
        .nav-link:hover { background: var(--border-color); }
        .nav-link.active { background: var(--btn-bg); color: white; }
        
        .theme-btn { background: transparent; border: none; color: var(--text-color); font-size: 18px; cursor: pointer; padding: 8px; border-radius: 50%; width: 40px; height: 40px; display: flex; align-items: center; justify-content: center; transition: 0.2s; margin-left: auto; }
        .theme-btn:hover { background: var(--border-color); transform: rotate(15deg); }
        .theme-btn i { transition: 0.3s; }
        
        .card { background: var(--card-bg); padding: 25px; border-radius: 8px; box-shadow: 0 4px 6px rgba(0,0,0,0.2); margin-bottom: 20px; border: 1px solid var(--border-color); }
        button, select, input[type="text"], input[type="number"] { background: var(--card-bg); color: var(--text-color); border: 1px solid var(--border-color); padding: 10px; border-radius: 5px; }
        button { background: var(--btn-bg); color: white; border: none; font-weight: bold; cursor: pointer; padding: 10px 20px; }
        button:hover { background: var(--btn-hover); }
        button.sync-btn { background: var(--btn-sync); margin-top: 15px; }
        button.sync-btn:hover { background: var(--btn-sync-hover); }
        
        table { width: 100%; border-collapse: collapse; margin-top: 20px; font-size: 14px; }
        th, td { border: 1px solid var(--border-color); padding: 12px; text-align: left; vertical-align: top;}
        th { background-color: var(--th-bg); }
        a { color: var(--link-color); text-decoration: none; }
        
        .poster-img { width: 60px; height: 90px; object-fit: cover; border-radius: 4px; box-shadow: 0 2px 4px rgba(0,0,0,0.5); background: #333; display: flex; align-items: center; justify-content: center; font-size: 10px; color: #666; }
        
        .link-icons { display: flex; gap: 16px; font-size: 1.6em; align-items: center; margin-top: 5px; }
        .link-icons a { transition: 0.2s; display: inline-flex; align-items: center; justify-content: center; }
        .link-icons a:hover { transform: scale(1.2); filter: brightness(1.2); }
        
        .icon-guardian { color: #052962; font-family: serif; font-weight: 900; font-size: 0.9em; background: white; width: 28px; height: 28px; border-radius: 50%; display: flex; align-items: center; justify-content: center; border: 1px solid #052962; }
        .icon-imdb { color: #f5c518; }
        .icon-letterboxd { color: #00e054; }
        .icon-tvdb { color: #3eb4e4; }
        
        [data-theme="dark"] .icon-guardian { background: #052962; color: white; border-color: #fff; }
        
        .checkbox-cell { text-align: center; width: 40px; }
        input[type="checkbox"] { transform: scale(1.3); cursor: pointer; accent-color: var(--btn-sync); }
        
        details.review-details { margin-top: 8px; font-size: 13px; color: inherit; opacity: 0.8;}
        details.review-details summary { cursor: pointer; font-weight: bold; color: var(--link-color); outline: none; margin-bottom: 5px; }
        .review-body { 
            background: var(--th-bg); 
            padding: 15px; 
            border-left: 3px solid var(--border-color); 
            border-radius: 4px; 
            line-height: 1.6; 
            margin-top: 5px; 
            white-space: pre-wrap; 
            font-family: 'Georgia', serif; 
            font-size: 15px; 
        }
        
        .controls-header { display: flex; justify-content: space-between; align-items: center; background: var(--th-bg); padding: 15px; border-radius: 5px; border: 1px solid var(--border-color); margin-bottom: 15px; flex-wrap: wrap; gap: 15px;}
        .star-widget-container { display: flex; align-items: center; gap: 10px; }
        .stars-container { font-size: 28px; cursor: pointer; display: inline-flex; }
        .star { color: var(--star-inactive); transition: color 0.2s; user-select: none; }
        .star.active, .star.hover { color: var(--star-active); text-shadow: 0 0 5px rgba(255,193,7,0.5); }
        
        .filter-group { display: flex; align-items: center; gap: 10px; }
        .filter-btn { background: var(--card-bg); color: var(--text-color); border: 1px solid var(--border-color); padding: 5px 12px; border-radius: 20px; text-decoration: none; font-size: 13px; font-weight: bold; }
        .filter-btn.active { background: var(--btn-bg); color: white; border-color: var(--btn-bg); }
        
        .reviewer-list { display: flex; gap: 20px; overflow-x: auto; padding: 15px 10px; margin-bottom: 10px; scrollbar-width: thin; align-items: flex-start; justify-content: space-between; }
        .reviewer-item { display: flex; flex-direction: column; align-items: center; text-decoration: none; color: var(--text-color); opacity: 0.5; transition: 0.2s; cursor: pointer; min-width: 90px; padding-bottom: 10px; }
        .reviewer-item:hover, .reviewer-item.active { opacity: 1; transform: scale(1.05); }
        .reviewer-img { width: 80px; height: 80px; border-radius: 50%; object-fit: cover; border: 3px solid transparent; margin-bottom: 12px; box-shadow: 0 4px 6px rgba(0,0,0,0.3); background: #2c2c2c; }
        .reviewer-item.active .reviewer-img { border-color: var(--btn-sync); }
        
        /* Local 'All' Icon */
        .all-icon { background: var(--btn-bg); color: white; display: flex; align-items: center; justify-content: center; font-size: 28px; font-weight: bold; }
        .reviewer-item span { font-size: 13px; font-weight: bold; text-align: center; line-height: 1.2; }
        
        .top-contributors-label { font-size: 14px; font-weight: bold; color: var(--text-color); opacity: 0.8; margin-bottom: 10px; display: flex; align-items: center; gap: 8px; }
        .top-contributors-label i { color: var(--star-active); }
        
        .other-reviewers-container { align-self: flex-start; margin-left: auto; margin-top: 10px; min-width: 220px; flex-shrink: 0; }
        .other-reviewers-select { width: 100%; padding: 12px 20px; border-radius: 30px; background: var(--th-bg); border: 2px solid var(--border-color); color: var(--text-color); font-weight: bold; cursor: pointer; font-size: 14px; box-shadow: 0 4px 8px rgba(0,0,0,0.2); appearance: none; background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' fill='currentColor' viewBox='0 0 16 16'%3E%3Cpath d='M7.247 11.14 2.451 5.658C1.885 5.013 2.345 4 3.204 4h9.592a1 1 0 0 1 .753 1.659l-4.796 5.48a1 1 0 0 1-1.506 0z'/%3E%3C/svg%3E"); background-repeat: no-repeat; background-position: calc(100% - 15px) center; }
        .other-reviewers-select:hover { border-color: var(--btn-bg); transform: translateY(-2px); transition: 0.2s; }
        
        .settings-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; }
        .settings-section { background: var(--th-bg); padding: 20px; border-radius: 5px; border: 1px solid var(--border-color); }
        .form-group { margin-bottom: 15px; display: flex; flex-direction: column; }
        .form-group label { font-weight: bold; margin-bottom: 5px; font-size: 14px; }
        .form-group input[type="text"], .form-group input[type="number"], .form-group select { width: 100%; box-sizing: border-box; }
        .form-row { display: flex; align-items: center; gap: 10px; margin-bottom: 15px; }
        
        .refresh-btn { background: transparent; color: var(--text-color); border: 1px solid var(--border-color); padding: 5px 10px; border-radius: 4px; cursor: pointer; font-size: 14px; display: inline-flex; align-items: center; gap: 5px;}
        .refresh-btn:hover { background: var(--border-color); }
        
        .pagination { display: flex; justify-content: center; align-items: center; gap: 10px; margin-top: 30px; }
        .page-link { background: var(--card-bg); color: var(--text-color); border: 1px solid var(--border-color); padding: 8px 15px; border-radius: 5px; text-decoration: none; font-weight: bold; }
        .page-link:hover { background: var(--border-color); }
        .page-link.active { background: var(--btn-bg); color: white; border-color: var(--btn-bg); }
        .page-info { font-size: 14px; opacity: 0.8; }

        /* Mobile View Fixes */
        @media (max-width: 768px) {
            body { padding: 10px; }
            .nav-bar { flex-wrap: wrap; }
            .settings-grid { grid-template-columns: 1fr; }
            .settings-section { grid-column: span 1 !important; }
            .reviewer-list { gap: 15px; }
            .reviewer-item { min-width: 80px; }
            .reviewer-img { width: 70px; height: 70px; }
            .other-reviewers-container { min-width: 100%; margin-left: 0; margin-top: 10px; }
            .controls-header { flex-direction: column; align-items: flex-start; }
        }
        .tag-autocomplete { position: relative; }
        .tag-suggestions { display: none; position: absolute; top: 100%; left: 0; right: 0; z-index: 60; margin-top: 2px; background: var(--card-bg); border: 1px solid var(--border-color); border-radius: 5px; max-height: 190px; overflow-y: auto; box-shadow: 0 6px 16px rgba(0,0,0,0.35); }
        .tag-suggestion { padding: 7px 11px; cursor: pointer; font-size: 13px; }
        .tag-suggestion:hover, .tag-suggestion.active { background: var(--btn-bg); color: #fff; }
        .gsearch-row { display: flex; align-items: center; gap: 12px; padding: 8px 6px; border-bottom: 1px solid var(--border-color); }
        .gsearch-row:last-child { border-bottom: none; }
        .gsearch-meta { flex: 1; min-width: 0; }
        .gsearch-title { font-weight: bold; }
        .gsearch-sub { opacity: 0.7; font-size: 12px; }
        .gsearch-btn { padding: 5px 10px; font-size: 12px; border-radius: 5px; border: 1px solid var(--border-color); background: var(--card-bg); color: inherit; cursor: pointer; white-space: nowrap; }
        .gsearch-btn:hover { background: var(--btn-bg); color: #fff; }
        .gsearch-btn:disabled { opacity: 0.55; cursor: default; }
        .gsearch-badge { font-size: 11px; padding: 2px 7px; border-radius: 10px; background: var(--border-color); white-space: nowrap; }
        .gsearch-badge-new { background: var(--btn-sync); color: #fff; }
    </style>
    {% if view == 'home' or view == 'history' %}
    <script>
        function toggleAll(source) {
            let checkboxes = document.getElementsByName('selected_items');
            for(let i=0, n=checkboxes.length; i<n; i++) { checkboxes[i].checked = source.checked; }
        }
        document.addEventListener("DOMContentLoaded", function() {
            const stars = document.querySelectorAll('.star');
            const minStarsInput = document.getElementById('min_stars_input');
            const displayLabel = document.getElementById('star-label-text');
            const filterForm = document.getElementById('filter-form');

            function fillStars(rating, type) {
                stars.forEach(star => {
                    let starVal = parseInt(star.getAttribute('data-value'));
                    if (type === 'hover') {
                        if (starVal <= rating) star.classList.add('hover'); else star.classList.remove('hover');
                    } else {
                        if (starVal <= rating) star.classList.add('active'); else star.classList.remove('active');
                    }
                });
                if(type === 'hover') displayLabel.innerText = rating + "+ Stars";
            }

            stars.forEach(star => {
                star.addEventListener('mouseover', function() { fillStars(this.getAttribute('data-value'), 'hover'); });
                star.addEventListener('mouseout', function() {
                    stars.forEach(s => s.classList.remove('hover'));
                    fillStars(minStarsInput.value, 'active');
                    displayLabel.innerText = minStarsInput.value + "+ Stars";
                });
                star.addEventListener('click', function() {
                    minStarsInput.value = this.getAttribute('data-value');
                    fillStars(minStarsInput.value, 'active');
                    filterForm.submit();
                });
            });
            fillStars(minStarsInput.value, 'active');
        });

        // --- Local picker search type-ahead + Guardian archive search ---
        document.addEventListener("DOMContentLoaded", function() {
            const titles = {{ all_titles|tojson }};
            const psInput = document.getElementById('picker_search_input');
            const psBox = document.getElementById('picker_search_suggestions');
            if (psInput && psBox) {
                let active = -1;
                function render() {
                    const v = psInput.value.trim().toLowerCase();
                    psBox.innerHTML = ''; active = -1;
                    if (!v) { psBox.style.display = 'none'; return; }
                    const matches = titles.filter(t => t.toLowerCase().indexOf(v) !== -1).slice(0, 8);
                    matches.forEach(t => {
                        const d = document.createElement('div');
                        d.className = 'tag-suggestion'; d.textContent = t;
                        d.addEventListener('mousedown', function(e) { e.preventDefault(); psInput.value = t; psBox.style.display = 'none'; psInput.form.submit(); });
                        psBox.appendChild(d);
                    });
                    // Always show a hint that submitting also searches the Guardian archive
                    const hint = document.createElement('div');
                    hint.style.cssText = 'padding:6px 11px; font-size:11px; opacity:0.6; border-top:1px solid var(--border-color); cursor:default;';
                    hint.textContent = (matches.length ? '' : 'Not in your list — ') + '↵ Enter also searches the Guardian archive';
                    psBox.appendChild(hint);
                    psBox.style.display = 'block';
                }
                psInput.addEventListener('input', render);
                psInput.addEventListener('focus', render);
                psInput.addEventListener('blur', function() { setTimeout(() => { psBox.style.display = 'none'; }, 150); });
                psInput.addEventListener('keydown', function(e) {
                    const items = psBox.querySelectorAll('.tag-suggestion');
                    if (psBox.style.display === 'none' || !items.length) return;
                    if (e.key === 'ArrowDown') { e.preventDefault(); active = (active + 1) % items.length; }
                    else if (e.key === 'ArrowUp') { e.preventDefault(); active = (active - 1 + items.length) % items.length; }
                    else if (e.key === 'Enter' && active >= 0) { e.preventDefault(); psInput.value = items[active].textContent; psInput.form.submit(); return; }
                    else if (e.key === 'Escape') { psBox.style.display = 'none'; return; }
                    else { return; }
                    items.forEach((it, i) => it.classList.toggle('active', i === active));
                });
            }

            // Guardian archive results: auto-populated whenever a search is active.
            const gResults = document.getElementById('gsearch_results');
            const searchQuery = {{ search_query|tojson }};
            if (gResults && searchQuery) {
                function esc(s) { const d = document.createElement('div'); d.textContent = (s == null ? '' : s); return d.innerHTML; }
                function badgeFor(status) {
                    if (status === 'synced') return '✓ in guARRdian · synced to *arr';
                    if (status === 'ignored') return '✓ in guARRdian (ignored)';
                    return '✓ in guARRdian';
                }
                function renderResults(results) {
                    if (!results.length) { gResults.innerHTML = '<div style="opacity:0.7; padding:8px;">No Guardian reviews found for “' + esc(searchQuery) + '”.</div>'; return; }
                    gResults.innerHTML = '';
                    results.forEach(r => {
                        const row = document.createElement('div');
                        row.className = 'gsearch-row';
                        const icon = r.type === 'movie' ? '🎬' : '📺';
                        const stars = r.rating ? '★'.repeat(r.rating) : '';
                        const arrName = r.type === 'movie' ? 'Radarr' : 'Sonarr';
                        const meta = document.createElement('div');
                        meta.className = 'gsearch-meta';
                        meta.innerHTML = '<div class="gsearch-title">' + icon + ' ' + esc(r.title) + ' <span style="color:var(--star-active)">' + stars + '</span></div>' +
                            '<div class="gsearch-sub">by ' + esc(r.reviewer) + ' · ' + esc(r.date) + ' · <a href="' + esc(r.guardian_url) + '" target="_blank" rel="noopener">Guardian ↗</a></div>';
                        row.appendChild(meta);
                        if (r.existing_status) {
                            // Already known to guARRdian — label it instead of offering Add.
                            const b = document.createElement('span'); b.className = 'gsearch-badge';
                            b.textContent = badgeFor(r.existing_status); row.appendChild(b);
                        } else {
                            // Not in guARRdian yet — offer both add paths.
                            const nb = document.createElement('span'); nb.className = 'gsearch-badge gsearch-badge-new';
                            nb.textContent = 'not in guARRdian'; row.appendChild(nb);
                            const addBtn = document.createElement('button');
                            addBtn.className = 'gsearch-btn'; addBtn.textContent = '＋ Add';
                            const arrBtn = document.createElement('button');
                            arrBtn.className = 'gsearch-btn'; arrBtn.textContent = '＋ ' + arrName;
                            addBtn.addEventListener('click', () => doAdd(r, false, [addBtn, arrBtn], addBtn));
                            arrBtn.addEventListener('click', () => doAdd(r, true, [addBtn, arrBtn], arrBtn));
                            row.appendChild(addBtn); row.appendChild(arrBtn);
                        }
                        gResults.appendChild(row);
                    });
                }
                function doAdd(r, sendToArr, allBtns, clicked) {
                    allBtns.forEach(b => b.disabled = true);
                    const orig = clicked.textContent; clicked.textContent = '…';
                    fetch('/api/guardian_add', {
                        method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(Object.assign({}, r, { send_to_arr: sendToArr }))
                    }).then(res => res.json()).then(res => {
                        clicked.textContent = (res.ok ? '✓ ' : '⚠ ') + res.message;
                        if (!res.ok) { allBtns.forEach(b => b.disabled = false); clicked.textContent = orig; }
                    }).catch(() => { allBtns.forEach(b => b.disabled = false); clicked.textContent = orig; });
                }
                fetch('/api/guardian_search?q=' + encodeURIComponent(searchQuery))
                    .then(r => r.json())
                    .then(data => renderResults(data.results || []))
                    .catch(() => { gResults.innerHTML = '<div style="color:#dc3545; padding:8px;">Guardian search failed.</div>'; });
            }

            // --- Fix Match: pick the correct movie/show for a review ---
            function fmEsc(s) { const d = document.createElement('div'); d.textContent = (s == null ? '' : s); return d.innerHTML; }
            function fmRender(panel, btn, candidates, term, mtype) {
                panel.innerHTML = '';
                // Type toggle: reviews mis-filed by the Guardian section (e.g. a film
                // reviewed under tv-and-radio) can be re-searched as the other type.
                const typeBar = document.createElement('div');
                typeBar.style.cssText = 'display:flex; gap:6px; margin-bottom:6px; align-items:center;';
                [['movie', '🎬 Movie (Radarr)'], ['tv', '📺 TV (Sonarr)']].forEach(([t, label]) => {
                    const tb = document.createElement('button');
                    tb.type = 'button'; tb.className = 'gsearch-btn'; tb.textContent = label;
                    if (t === mtype) { tb.style.background = 'var(--btn-bg)'; tb.style.color = '#fff'; }
                    tb.addEventListener('click', function() {
                        if (t !== mtype) fmLoad(panel, btn, panel.querySelector('input') ? panel.querySelector('input').value.trim() : term, t);
                    });
                    typeBar.appendChild(tb);
                });
                if (mtype !== btn.dataset.type) {
                    const note = document.createElement('span');
                    note.style.cssText = 'font-size:11px; opacity:0.7;';
                    note.textContent = 'Picking a match will re-type this review as ' + (mtype === 'movie' ? 'a movie' : 'TV') + '.';
                    typeBar.appendChild(note);
                }
                panel.appendChild(typeBar);

                // Custom search row, so the user can retry with a better term
                const bar = document.createElement('div');
                bar.style.cssText = 'display:flex; gap:6px; margin-bottom:8px;';
                const inp = document.createElement('input');
                inp.type = 'text'; inp.value = term; inp.placeholder = 'Search Radarr/Sonarr…';
                inp.style.cssText = 'flex:1; min-width:120px; padding:5px 9px; border-radius:5px; border:1px solid var(--border-color); background:var(--card-bg); color:inherit; font-size:12px;';
                const go = document.createElement('button');
                go.type = 'button'; go.className = 'gsearch-btn'; go.textContent = '🔍 Search';
                function reSearch() { fmLoad(panel, btn, inp.value.trim(), mtype); }
                go.addEventListener('click', reSearch);
                inp.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); reSearch(); } });
                bar.appendChild(inp); bar.appendChild(go);
                panel.appendChild(bar);

                if (!candidates.length) {
                    const none = document.createElement('div');
                    none.style.cssText = 'opacity:0.7; padding:6px;'; none.textContent = 'No candidates found — try a different search term.';
                    panel.appendChild(none); return;
                }
                candidates.forEach(c => {
                    const row = document.createElement('div');
                    row.className = 'gsearch-row';
                    row.innerHTML =
                        (c.poster ? '<img src="' + fmEsc(c.poster) + '" style="width:34px; height:50px; object-fit:cover; border-radius:3px;" loading="lazy">'
                                  : '<div style="width:34px; height:50px; background:var(--border-color); border-radius:3px;"></div>') +
                        '<div class="gsearch-meta"><div class="gsearch-title">' + fmEsc(c.title) + ' (' + fmEsc(c.year || '?') + ')</div>' +
                        '<div class="gsearch-sub">' + fmEsc(c.overview || '') + '</div></div>';
                    const use = document.createElement('button');
                    use.type = 'button'; use.className = 'gsearch-btn'; use.textContent = '✓ Use this';
                    use.addEventListener('click', function() {
                        use.disabled = true; use.textContent = '…';
                        fetch('/api/fix_match', {
                            method: 'POST', headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ guardian_url: btn.dataset.gurl, type: mtype, candidate: c })
                        }).then(r => r.json()).then(res => {
                            if (res.ok) {
                                panel.innerHTML = '<div style="color:var(--btn-sync); font-weight:bold; padding:6px;">✓ ' + fmEsc(res.message) + ' Reloading…</div>';
                                setTimeout(() => window.location.reload(), 900);
                            } else {
                                use.disabled = false; use.textContent = '✓ Use this';
                                alert('Fix failed: ' + (res.error || 'unknown error'));
                            }
                        }).catch(() => { use.disabled = false; use.textContent = '✓ Use this'; });
                    });
                    row.appendChild(use);
                    panel.appendChild(row);
                });
            }
            function fmLoad(panel, btn, term, mtype) {
                mtype = mtype || btn.dataset.type;
                panel.style.display = 'block';
                panel.innerHTML = '<div style="opacity:0.7; padding:6px;">Looking up candidates…</div>';
                const params = new URLSearchParams({ type: mtype, title: btn.dataset.title });
                if (term) params.set('term', term);
                fetch('/api/match_candidates?' + params.toString())
                    .then(r => r.json())
                    .then(data => {
                        if (!data.ok) { panel.innerHTML = ''; fmRender(panel, btn, [], term || btn.dataset.title, mtype); const err = document.createElement('div'); err.style.cssText = 'color:#dc3545; padding:6px;'; err.textContent = data.error; panel.appendChild(err); return; }
                        fmRender(panel, btn, data.candidates || [], data.term || term || '', mtype);
                    })
                    .catch(() => { panel.innerHTML = '<div style="color:#dc3545; padding:6px;">Lookup failed.</div>'; });
            }
            document.querySelectorAll('.fixmatch-btn').forEach(btn => {
                btn.addEventListener('click', function() {
                    const panel = btn.closest('.fixmatch-wrap').querySelector('.fixmatch-panel');
                    if (panel.style.display === 'block') { panel.style.display = 'none'; return; }
                    fmLoad(panel, btn, '');
                });
            });
        });
    </script>
    {% endif %}
</head>
<body>
    {% set base_route = 'index' if view == 'home' else 'history' %}
    
    <nav class="nav-bar">
        <a href="{{ url_for('index') }}" class="nav-link {% if view == 'home' %}active{% endif %}">📰 Review Picker</a>
        <a href="{{ url_for('history') }}" class="nav-link {% if view == 'history' %}active{% endif %}">📜 Sync History</a>
        <a href="{{ url_for('settings') }}" class="nav-link {% if view == 'settings' %}active{% endif %}">⚙️ Configuration</a>
        <form method="POST" action="{{ url_for('toggle_theme') }}" style="margin:0; margin-left: auto; display: flex;">
            <button type="submit" class="theme-btn" title="Toggle Light/Dark Mode">
                {% if config.ui.theme == 'dark' %}<i class="fas fa-sun"></i>{% else %}<i class="fas fa-moon"></i>{% endif %}
            </button>
        </form>
    </nav>

    {% if view == 'home' or view == 'history' %}
        <header class="theme-toggle-container">
            <div style="flex-grow: 1;">
                <div class="top-contributors-label"><i class="fas fa-award"></i> TOP CONTRIBUTORS</div>
                <div class="reviewer-list" style="margin-bottom: 0;">
                    <a href="{{ url_for(base_route, reviewer='all', min_stars=min_stars, media_type=selected_media_type) }}" class="reviewer-item {% if selected_reviewer == 'all' %}active{% endif %}">
                        <div class="reviewer-img all-icon">ALL</div>
                        <span>All</span>
                    </a>
                    {% for rev in ui_reviewers.top %}
                    <a href="{{ url_for(base_route, reviewer=rev.tag, min_stars=min_stars, media_type=selected_media_type) }}" class="reviewer-item {% if selected_reviewer == rev.tag %}active{% endif %}" title="{{ rev.name }} ({{ rev.review_count }} reviews)">
                        {% set _ri = rev.image_url or 'favicons/favicon-32x32.png' %}
                        {% set img_path = _ri if _ri.startswith('http') else url_for('static', filename=_ri) %}
                        <img src="{{ img_path }}" class="reviewer-img" alt="" width="90" height="90" loading="eager">
                        <span>{{ rev.name }}</span>
                    </a>
                    {% endfor %}
                    
                    <div class="other-reviewers-container">
                        <select class="other-reviewers-select" onchange="if(this.value) window.location.href=this.value">
                            <option value="{{ url_for(base_route, reviewer='all', min_stars=min_stars, media_type=selected_media_type) }}">-- All Reviewers --</option>
                            {% for rev in ui_reviewers.others %}
                            <option value="{{ url_for(base_route, reviewer=rev.tag, min_stars=min_stars, media_type=selected_media_type) }}" {% if selected_reviewer == rev.tag %}selected{% endif %}>
                                {{ rev.name }}
                            </option>
                            {% endfor %}
                        </select>
                    </div>
                </div>
            </div>
        </header>

        <main class="card">
            <div class="controls-header">
                <div style="display: flex; align-items: center; gap: 15px;">
                    <div class="brand-logo">gu<span>ARR</span>dian</div>
                    {% if view == 'home' %}
                    <form method="POST" style="margin:0; display: flex; gap: 10px;">
                        <input type="hidden" name="action" value="force_fetch">
                        <button type="submit" class="refresh-btn" title="Force Refresh API now">↻ Force Refresh</button>
                    </form>
                    {% if fetch_msg %}<span style="color:var(--btn-sync); font-weight:bold; font-size: 14px;">{{ fetch_msg }}</span>{% endif %}
                    {% else %}
                    <span style="opacity:0.7; font-size: 14px;">Total Synced: {{ reviews|length }}</span>
                    {% endif %}
                </div>

                <div class="filter-group">
                    <span>Filter:</span>
                    <a href="{{ url_for(base_route, reviewer=selected_reviewer, min_stars=min_stars, media_type='all') }}" class="filter-btn {% if selected_media_type == 'all' %}active{% endif %}">All</a>
                    <a href="{{ url_for(base_route, reviewer=selected_reviewer, min_stars=min_stars, media_type='movie') }}" class="filter-btn {% if selected_media_type == 'movie' %}active{% endif %}">Movies</a>
                    <a href="{{ url_for(base_route, reviewer=selected_reviewer, min_stars=min_stars, media_type='tv') }}" class="filter-btn {% if selected_media_type == 'tv' %}active{% endif %}">TV Shows</a>
                </div>
                
                <form method="GET" id="filter-form" style="margin:0; display:flex; align-items:center; gap:12px; flex-wrap:wrap;">
                    <input type="hidden" name="reviewer" value="{{ selected_reviewer }}">
                    <input type="hidden" name="media_type" value="{{ selected_media_type }}">
                    {% if view == 'home' %}
                    <div style="display:flex; align-items:center; gap:6px;">
                        <div class="tag-autocomplete">
                            <input type="search" id="picker_search_input" name="q" value="{{ search_query }}" placeholder="🔍 Search title…" autocomplete="off" style="padding:6px 10px; border-radius:5px; border:1px solid var(--border-color); background:var(--th-bg); color:inherit; min-width:180px;">
                            <div class="tag-suggestions" id="picker_search_suggestions"></div>
                        </div>
                        {% if search_query %}<a href="{{ url_for('index', reviewer=selected_reviewer, min_stars=min_stars, media_type=selected_media_type) }}" class="filter-btn" title="Clear search">✕</a>{% endif %}
                    </div>
                    {% endif %}
                    <div class="star-widget-container">
                        <span>{% if view == 'home' %}Min Rating:{% else %}Filter Rating:{% endif %}</span>
                        <div class="stars-container">
                            <span class="star" data-value="1">★</span><span class="star" data-value="2">★</span>
                            <span class="star" data-value="3">★</span><span class="star" data-value="4">★</span>
                            <span class="star" data-value="5">★</span>
                        </div>
                        <span id="star-label-text" style="font-weight:bold; width: 70px;">{{ min_stars }}+ Stars</span>
                        <input type="hidden" name="min_stars" id="min_stars_input" value="{{ min_stars }}">
                    </div>
                </form>
            </div>

            {% if view == 'home' %}
                {% if search_query %}
                <div style="margin-bottom: 20px; background: var(--th-bg); border: 1px solid var(--border-color); border-radius: 5px; padding: 12px 15px;">
                    <h3 style="margin:0;">🌐 From the Guardian archive</h3>
                    <div style="opacity:0.7; font-size:12px; margin:4px 0 8px;">All reviews matching “{{ search_query }}” on theguardian.com — anything not yet in guARRdian can be added from here.</div>
                    <div id="gsearch_results"><div style="opacity:0.7; padding:8px;">Searching the Guardian…</div></div>
                </div>
                {% endif %}

                {% if sync_results %}
                <div style="background: var(--th-bg); border: 1px solid var(--border-color); padding: 15px; border-radius: 5px; margin-bottom: 20px;">
                    <h3 style="margin-top:0;">Sync Progress Results:</h3>
                    <table style="margin-top:0;">
                        <tr><th>Title</th><th>Type</th><th>Status</th></tr>
                        {% for item in sync_results %}
                        <tr>
                            <td>{{ item.title }}</td><td>{{ item.type | upper }}</td>
                            <td style="font-weight: bold; color: {% if 'Added' in item.status or 'Already' in item.status %}var(--btn-sync){% else %}#dc3545{% endif %}">
                                {{ item.status }}
                            </td>
                        </tr>
                        {% endfor %}
                    </table>
                </div>
                {% endif %}

                <form method="POST">
                    {% if search_query %}
                    <h3 style="margin:6px 0 10px;">📋 Already in guARRdian <span style="opacity:0.6; font-weight:normal; font-size:13px;">({{ total_count }} match{{ 'es' if total_count != 1 else '' }} for “{{ search_query }}”)</span></h3>
                    {% endif %}
                    {% if reviews %}
                    <button type="submit" name="action" value="sync" class="sync-btn" style="margin-bottom: 15px;">Send Selected to *arr</button>
                    {% endif %}
                    <table id="reviews-table">
                        <tr>
                            <th class="checkbox-cell"><input type="checkbox" onClick="toggleAll(this)" title="Select All" /></th>
                            <th style="width: 70px;">Poster</th>
                            <th style="width: 100px;">Date</th>
                            <th>Details</th>
                            <th>Reviewer</th>
                            <th style="width: 80px;">Rating</th>
                            <th style="width: 100px;">Links</th>
                        </tr>
                        {% for item in reviews %}
                        <tr>
                            <td class="checkbox-cell">
                                {% if item.status == 'new' %}
                                    <input type="checkbox" name="selected_items" value="{{ item.guardian_url }}:::{{ item.type }}:::{{ item.title }}">
                                {% else %}
                                    <i class="fas fa-check-circle" style="color: var(--btn-sync); font-size: 1.2em;" title="Already Synced"></i>
                                {% endif %}
                            </td>
                            <td>
                                {% if item.poster_url %}
                                    <img src="{{ item.poster_url }}" class="poster-img" loading="lazy">
                                {% else %}
                                    <div class="poster-img">No Poster</div>
                                {% endif %}
                            </td>
                            <td>{{ item.date }}</td>
                            <td>
                                <strong>{{ item.title }}</strong> ({{ item.type | upper }})
                                {% if item.status == 'synced' %}
                                    <div style="margin-top: 5px; font-size: 11px; color: var(--btn-sync); font-weight: bold;">
                                        <i class="fas fa-hdd"></i> IN LIBRARY
                                    </div>
                                {% endif %}
                                <details class="review-details">
                                    <summary>Read Review Extract</summary>
                                    <div class="review-body">{{ item.review_text }}</div>
                                </details>
                                <div class="fixmatch-wrap" style="margin-top:6px;">
                                    <button type="button" class="gsearch-btn fixmatch-btn"
                                            style="font-size:11px; padding:3px 8px;"
                                            title="Wrong film/show matched? Pick the right one."
                                            data-gurl="{{ item.guardian_url }}"
                                            data-type="{{ item.type }}"
                                            data-title="{{ item.title }}">🔧 Fix Match</button>
                                    <div class="fixmatch-panel" style="display:none; margin-top:8px;"></div>
                                </div>
                            </td>
                            <td>
                                <div style="display: flex; align-items: center; gap: 10px;">
                                    {% set rimg = item.reviewer_image or 'favicons/favicon-32x32.png' %}
                                    <img src="{% if rimg.startswith('http') %}{{ rimg }}{% else %}{{ url_for('static', filename=rimg) }}{% endif %}" style="width: 30px; height: 30px; border-radius: 50%; object-fit: cover; background: #2c2c2c;" width="30" height="30">
                                    {{ item.reviewer }}
                                </div>
                            </td>
                            <td class="rating-cell" style="color:var(--star-active); font-weight:bold; font-size: 16px;">
                                {% if item.rating > 0 %}{{ '★' * item.rating }}{% else %}Unrated{% endif %}
                            </td>
                            <td>
                                <div class="link-icons">
                                    <a href="{{ item.guardian_url }}" target="_blank" title="Guardian" class="icon-guardian">G</a>
                                    <a href="{{ item.imdb_url }}" target="_blank" title="IMDb" class="icon-imdb"><i class="fab fa-imdb"></i></a>
                                    {% if item.letterboxd_url %}<a href="{{ item.letterboxd_url }}" target="_blank" title="Letterboxd" class="icon-letterboxd"><i class="fab fa-square-letterboxd"></i></a>{% endif %}
                                    {% if item.tvdb_url %}<a href="{{ item.tvdb_url }}" target="_blank" title="TVDb" class="icon-tvdb"><i class="fas fa-tv"></i></a>{% endif %}
                                </div>
                            </td>
                        </tr>
                        {% else %}
                        <tr><td colspan="7" style="text-align:center; padding: 20px;">{% if search_query %}Nothing in your guARRdian list matches “{{ search_query }}” — check the Guardian archive results above to add it.{% else %}No reviews found matching your filter. Try adjusting your stars or reviewer selection!{% endif %}</td></tr>
                        {% endfor %}
                    </table>
                </form>
            {% else %}
                <table>
                    <tr>
                        <th style="width: 70px;">Poster</th>
                        <th style="width: 100px;">Sync Date</th>
                        <th>Details</th>
                        <th>Reviewer</th>
                        <th style="width: 80px;">Rating</th>
                        <th style="width: 100px;">Links</th>
                    </tr>
                    {% for item in reviews %}
                    <tr>
                        <td>
                            {% if item.poster_url %}
                                <img src="{{ item.poster_url }}" class="poster-img" loading="lazy">
                            {% else %}
                                <div class="poster-img">No Poster</div>
                            {% endif %}
                        </td>
                        <td>{{ item.date }}</td>
                        <td>
                            <strong>{{ item.title }}</strong> ({{ item.type | upper }})
                            <div style="margin-top: 5px; font-size: 12px; opacity: 0.8;">
                                <i class="fas fa-check-circle" style="color: var(--btn-sync); font-size: 1.1em;"></i> Successfully added to {{ 'Radarr' if item.type == 'movie' else 'Sonarr' }}
                            </div>
                        </td>
                        <td>
                            <div style="display: flex; align-items: center; gap: 10px;">
                                <img src="{% if item.reviewer_image.startswith('http') %}{{ item.reviewer_image }}{% else %}{{ url_for('static', filename=item.reviewer_image) }}{% endif %}" style="width: 30px; height: 30px; border-radius: 50%; object-fit: cover; background: #2c2c2c;" width="30" height="30">
                                {{ item.reviewer }}
                            </div>
                        </td>
                        <td class="rating-cell" style="color:var(--star-active); font-weight:bold; font-size: 16px;">
                            {% if item.rating > 0 %}{{ '★' * item.rating }}{% else %}Unrated{% endif %}
                        </td>
                        <td>
                            <div class="link-icons">
                                <a href="{{ item.guardian_url }}" target="_blank" title="Guardian" class="icon-guardian">G</a>
                                <a href="{{ item.imdb_url }}" target="_blank" title="IMDb" class="icon-imdb"><i class="fab fa-imdb"></i></a>
                                {% if item.letterboxd_url %}<a href="{{ item.letterboxd_url }}" target="_blank" title="Letterboxd" class="icon-letterboxd"><i class="fab fa-square-letterboxd"></i></a>{% endif %}
                                {% if item.tvdb_url %}<a href="{{ item.tvdb_url }}" target="_blank" title="TVDb" class="icon-tvdb"><i class="fas fa-tv"></i></a>{% endif %}
                            </div>
                        </td>
                    </tr>
                    {% else %}
                    <tr><td colspan="6" style="text-align:center; padding: 40px; opacity: 0.6;">Your sync history is empty. Go to the Review Picker to start adding content!</td></tr>
                    {% endfor %}
                </table>
            {% endif %}
        </main>
    {% elif view == 'settings' %}
        <main class="card">
            <h2>⚙️ System Configuration</h2>
            <p>Update your connection details below. These settings are saved to <code>config/config.yml</code>.</p>
            {% if save_msg %}
                <div style="background: var(--btn-sync); color: white; padding: 10px; border-radius: 5px; margin-bottom: 15px;">{{ save_msg }}</div>
            {% endif %}
            
            <form method="POST">
                <input type="hidden" name="action" value="save_settings">
                <div class="settings-grid">
                    <div class="settings-section">
                        <h3 style="margin-top:0;">📰 The Guardian API</h3>
                        <div class="form-group"><label>API Key</label><input type="text" name="guardian_api_key" value="{{ config.guardian.api_key }}"></div>
                        <div class="form-group"><button type="submit" name="action" value="test_guardian" class="refresh-btn" style="padding: 4px 10px; font-size: 11px;">🔌 Test Connection</button></div>
                        <div class="form-group"><label>Max Reviews to Fetch (per Critic)</label><input type="number" name="guardian_fetch_limit" value="{{ config.guardian.get('fetch_limit', 30) }}"></div>
                        <div class="form-group">
                            <label>Background Check Interval (minutes)</label>
                            <input type="number" name="guardian_fetch_interval_minutes" min="1" value="{{ config.guardian.get('fetch_interval_minutes', 15) }}">
                            <small style="opacity:0.7; font-size: 10px;">How often guARRdian scans the Guardian for new reviews in the background.</small>
                        </div>
                    </div>
                    <div class="settings-section">
                        <h3 style="margin-top:0;">🎨 Appearance</h3>
                        <div class="form-group">
                            <label>Theme</label>
                            <select name="ui_theme">
                                <option value="dark" {% if config.ui.theme == 'dark' %}selected{% endif %}>Dark Mode</option>
                                <option value="light" {% if config.ui.theme == 'light' %}selected{% endif %}>Light Mode</option>
                                <option value="retro90s" {% if config.ui.theme == 'retro90s' %}selected{% endif %}>Retro 90s</option>
                                <option value="guardian" {% if config.ui.theme == 'guardian' %}selected{% endif %}>The Guardian</option>
                            </select>
                        </div>
                        <div class="form-row">
                            <input type="checkbox" name="ui_hide_synced" value="1" {% if config.ui.hide_synced %}checked{% endif %}>
                            <label style="margin:0;">Hide Already Synced Items</label>
                        </div>
                    </div>
                    <div class="settings-section">
                        <h3 style="margin-top:0;">🎬 Radarr (Movies)</h3>
                        <div class="form-group"><label>URL (e.g., http://192.168.1.10:7878)</label><input type="text" name="radarr_url" value="{{ config.radarr.url }}"></div>
                        <div class="form-group"><label>API Key</label><input type="text" name="radarr_api_key" value="{{ config.radarr.api_key }}"></div>
                        <div class="form-group"><button type="submit" name="action" value="test_radarr" class="refresh-btn" style="padding: 4px 10px; font-size: 11px;">🔌 Test Connection</button></div>
                        <div class="form-group"><label>Root Folder Path</label><input type="text" name="radarr_root_folder_path" value="{{ config.radarr.root_folder_path }}" placeholder="As radarr sees it"></div>
                        <div class="form-group">
                            <div style="display:flex; justify-content: space-between; align-items: center; margin-bottom: 5px;">
                                <label style="margin-bottom:0;">Quality Profile</label>
                                <button type="submit" name="action" value="load_profiles" class="refresh-btn" style="padding: 2px 8px; font-size: 11px;">🔄 Load</button>
                            </div>
                            {% if radarr_profiles %}
                            <select name="radarr_quality_profile_id">
                                {% for p in radarr_profiles %}
                                <option value="{{ p.id }}" {% if config.radarr.quality_profile_id == p.id %}selected{% endif %}>{{ p.name }}</option>
                                {% endfor %}
                            </select>
                            {% else %}
                            <input type="number" name="radarr_quality_profile_id" value="{{ config.radarr.quality_profile_id }}">
                            <small style="opacity:0.7; font-size: 10px;">Enter ID manually or click 'Load'.</small>
                            {% endif %}
                        </div>
                        <div class="form-group">
                            <label>Tags</label>
                            <div class="tag-autocomplete">
                                <input type="text" id="radarr_tags_input" name="radarr_tags" value="{{ config.radarr.get('tags', '') }}" placeholder="e.g. guardian, must-watch" autocomplete="off">
                                <div class="tag-suggestions" id="radarr_tags_suggestions"></div>
                            </div>
                            <small style="opacity:0.7; font-size: 10px;">Comma-separated. Applied to every movie guARRdian adds; new tags are created automatically.</small>
                        </div>
                        <div class="form-row"><input type="checkbox" name="radarr_search_on_add" value="1" {% if config.radarr.get('search_on_add', True) %}checked{% endif %}><label style="margin:0;">Trigger Search on Add</label></div>
                    </div>

                    <div class="settings-section">
                        <h3 style="margin-top:0;">📺 Sonarr (TV Shows)</h3>
                        <div class="form-group"><label>URL (e.g., http://192.168.1.10:8989)</label><input type="text" name="sonarr_url" value="{{ config.sonarr.url }}"></div>
                        <div class="form-group"><label>API Key</label><input type="text" name="sonarr_api_key" value="{{ config.sonarr.api_key }}"></div>
                        <div class="form-group"><button type="submit" name="action" value="test_sonarr" class="refresh-btn" style="padding: 4px 10px; font-size: 11px;">🔌 Test Connection</button></div>
                        <div class="form-group"><label>Root Folder Path</label><input type="text" name="sonarr_root_folder_path" value="{{ config.sonarr.root_folder_path }}" placeholder="As sonarr sees it"></div>
                        <div class="form-group">
                            <div style="display:flex; justify-content: space-between; align-items: center; margin-bottom: 5px;">
                                <label style="margin-bottom:0;">Quality Profile</label>
                                <button type="submit" name="action" value="load_profiles" class="refresh-btn" style="padding: 2px 8px; font-size: 11px;">🔄 Load</button>
                            </div>
                            {% if sonarr_profiles %}
                            <select name="sonarr_quality_profile_id">
                                {% for p in sonarr_profiles %}
                                <option value="{{ p.id }}" {% if config.sonarr.quality_profile_id == p.id %}selected{% endif %}>{{ p.name }}</option>
                                {% endfor %}
                            </select>
                            {% else %}
                            <input type="number" name="sonarr_quality_profile_id" value="{{ config.sonarr.quality_profile_id }}">
                            <small style="opacity:0.7; font-size: 10px;">Enter ID manually or click 'Load'.</small>
                            {% endif %}
                        </div>
                        <div class="form-group">
                            <label>Tags</label>
                            <div class="tag-autocomplete">
                                <input type="text" id="sonarr_tags_input" name="sonarr_tags" value="{{ config.sonarr.get('tags', '') }}" placeholder="e.g. guardian, must-watch" autocomplete="off">
                                <div class="tag-suggestions" id="sonarr_tags_suggestions"></div>
                            </div>
                            <small style="opacity:0.7; font-size: 10px;">Comma-separated. Applied to every series guARRdian adds; new tags are created automatically.</small>
                        </div>
                        <div class="form-row"><input type="checkbox" name="sonarr_search_on_add" value="1" {% if config.sonarr.get('search_on_add', True) %}checked{% endif %}><label style="margin:0;">Trigger Search on Add</label></div>
                    </div>

                    <div class="settings-section" style="grid-column: span 2;">
                        <h3 style="margin-top:0;">🤖 Automation (Auto-Sync)</h3>
                        <div style="display: flex; gap: 30px; align-items: flex-end;">
                            <div class="form-row" style="margin-bottom: 0;">
                                <input type="checkbox" name="auto_sync_enabled" value="1" {% if config.auto_sync.enabled %}checked{% endif %}>
                                <label style="margin:0;">Enable Auto-Sync</label>
                            </div>
                            <div class="form-group" style="margin-bottom: 0; flex-grow: 0; width: 120px;">
                                <label style="white-space: nowrap;">Min Stars</label>
                                <input type="number" name="auto_sync_min_stars" value="{{ config.auto_sync.get('min_stars', 5) }}" min="1" max="5" style="text-align: center; font-weight: bold; font-size: 1.1em;">
                            </div>
                        </div>
                        <small style="opacity:0.7; font-size: 11px; margin-top: 10px; display: block;">When enabled, new reviews with {{ config.auto_sync.get('min_stars', 5) }} or more stars will be added to *arr immediately upon discovery.</small>
                    </div>

                    <div class="settings-section" style="grid-column: span 2;">
                        <h3 style="margin-top:0;">🔔 Notifications</h3>
                        <div class="form-row" style="margin-bottom: 12px;">
                            <input type="checkbox" name="notifications_enabled" value="1" {% if config.notifications.get('enabled') %}checked{% endif %}>
                            <label style="margin:0;">Enable Notifications</label>
                        </div>
                        <div class="form-group">
                            <label>Notification URLs <span style="opacity:0.7; font-weight:normal;">(one per line)</span></label>
                            <textarea name="notifications_urls" rows="4" style="width:100%; font-family: monospace; font-size: 12px;" placeholder="gotify://gotify.example.com/AzToKeN&#10;notifiarr://apikey@channel_id&#10;discord://webhook_id/webhook_token&#10;ntfy://ntfy.sh/my_topic&#10;tgram://bottoken/ChatID">{{ config.notifications.get('urls', '') }}</textarea>
                            <small style="opacity:0.7; font-size: 11px; display:block; margin-top:5px;">
                                Powered by <strong>Apprise</strong> — supports Notifiarr, Gotify, Discord, Telegram, ntfy, Pushover, Slack, Matrix and 100+ more.
                                See the <a href="https://github.com/caronc/apprise/wiki" target="_blank" rel="noopener" style="color: var(--btn-sync);">URL format list</a>. Lines starting with <code>#</code> are ignored.
                            </small>
                        </div>
                        <div style="display: flex; gap: 30px; flex-wrap: wrap; align-items: center; margin-top: 8px;">
                            <div class="form-row" style="margin-bottom:0;">
                                <input type="checkbox" name="notifications_on_add" value="1" {% if config.notifications.get('on_add', True) %}checked{% endif %}>
                                <label style="margin:0;">Notify when titles are added to *arr</label>
                            </div>
                            <div class="form-row" style="margin-bottom:0;">
                                <input type="checkbox" name="notifications_on_new_reviews" value="1" {% if config.notifications.get('on_new_reviews') %}checked{% endif %}>
                                <label style="margin:0;">Notify when new reviews are discovered</label>
                            </div>
                            <div class="form-row" style="margin-bottom:0;">
                                <input type="checkbox" name="notifications_on_error" value="1" {% if config.notifications.get('on_error') %}checked{% endif %}>
                                <label style="margin:0;">Notify on failed adds / no-match</label>
                            </div>
                            <button type="submit" name="action" value="test_notification" class="refresh-btn" style="padding: 6px 14px; font-size: 12px;">📨 Send Test</button>
                        </div>
                    </div>

                    <div class="settings-section" style="grid-column: span 2;">
                        <h3 style="margin-top:0;">🔧 Maintenance</h3>
                        <div style="display:flex; gap:15px; align-items:center; flex-wrap:wrap;">
                            <button type="submit" name="action" value="refresh_metadata" class="refresh-btn" style="padding: 6px 14px; font-size: 12px;">🖼️ Refresh Posters &amp; Metadata</button>
                            <small style="opacity:0.7; font-size: 11px;">Re-fetches missing posters and IMDb/Letterboxd/TVDb links from Radarr/Sonarr for every review that doesn't have them yet.</small>
                        </div>
                    </div>
                </div>
                <button type="submit" name="action" value="save_settings" class="sync-btn" style="width: 100%; font-size: 16px; margin-top: 25px;">Save Settings</button>
            </form>
        </main>
    {% endif %}

    {% if total_pages and total_pages > 1 %}
    <footer class="pagination" style="margin: auto auto 80px auto; padding: 20px; border-top: 2px solid var(--border-color); text-align: center; width: 100%; max-width: 1000px; display: block !important;">
        {% if page > 1 %}
        <a href="{{ url_for(base_route, page=page-1, reviewer=selected_reviewer, min_stars=min_stars, media_type=selected_media_type, q=search_query) }}" class="page-link">&laquo; Prev</a>
        {% endif %}

        <span class="page-info" style="margin: 0 15px;">Page {{ page }} of {{ total_pages }} ({{ total_count }} total)</span>

        {% if page < total_pages %}
        <a href="{{ url_for(base_route, page=page+1, reviewer=selected_reviewer, min_stars=min_stars, media_type=selected_media_type, q=search_query) }}" class="page-link">Next &raquo;</a>
        {% endif %}
    </footer>
    {% endif %}

    {% if view == 'settings' %}
    <script>
        function initTagAutocomplete(inputId, boxId, tags) {
            const input = document.getElementById(inputId);
            const box = document.getElementById(boxId);
            if (!input || !box) return;
            let active = -1;

            function chosenTokens() {
                return input.value.split(',').slice(0, -1).map(s => s.trim().toLowerCase()).filter(Boolean);
            }
            function currentToken() {
                const parts = input.value.split(',');
                return parts[parts.length - 1].trim().toLowerCase();
            }
            function apply(tag) {
                const parts = input.value.split(',');
                parts[parts.length - 1] = ' ' + tag;
                input.value = parts.join(',').replace(/^\\s+/, '') + ', ';
                box.style.display = 'none';
                active = -1;
                input.focus();
            }
            function render() {
                const token = currentToken();
                const chosen = chosenTokens();
                box.innerHTML = '';
                active = -1;
                const matches = tags.filter(t =>
                    t.toLowerCase().indexOf(token) !== -1 && chosen.indexOf(t.toLowerCase()) === -1);
                if (!token || !matches.length) { box.style.display = 'none'; return; }
                matches.slice(0, 8).forEach(t => {
                    const div = document.createElement('div');
                    div.className = 'tag-suggestion';
                    div.textContent = t;
                    div.addEventListener('mousedown', function(e) { e.preventDefault(); apply(t); });
                    box.appendChild(div);
                });
                box.style.display = 'block';
            }
            input.addEventListener('input', render);
            input.addEventListener('focus', render);
            input.addEventListener('blur', function() { setTimeout(() => { box.style.display = 'none'; }, 150); });
            input.addEventListener('keydown', function(e) {
                const items = box.querySelectorAll('.tag-suggestion');
                if (box.style.display === 'none' || !items.length) return;
                if (e.key === 'ArrowDown') { e.preventDefault(); active = (active + 1) % items.length; }
                else if (e.key === 'ArrowUp') { e.preventDefault(); active = (active - 1 + items.length) % items.length; }
                else if (e.key === 'Enter' && active >= 0) { e.preventDefault(); apply(items[active].textContent); return; }
                else if (e.key === 'Escape') { box.style.display = 'none'; return; }
                else { return; }
                items.forEach((it, i) => it.classList.toggle('active', i === active));
            });
        }
        initTagAutocomplete('radarr_tags_input', 'radarr_tags_suggestions', {{ radarr_tags|tojson }});
        initTagAutocomplete('sonarr_tags_input', 'sonarr_tags_suggestions', {{ sonarr_tags|tojson }});
    </script>
    {% endif %}
</body>
</html>
"""

@app.route("/toggle_theme", methods=["POST"])
def toggle_theme():
    config = load_config()
    themes = ["dark", "light"]
    current = config['ui'].get('theme', 'dark')
    # Specialty themes (retro90s, guardian) toggle back to light; otherwise cycle dark/light.
    if current in ("retro90s", "guardian"):
        next_theme = "light"
    else:
        next_theme = themes[(themes.index(current) + 1) % len(themes)] if current in themes else "dark"
    config['ui']['theme'] = next_theme
    save_config(config)
    return redirect(request.referrer or url_for('index'))

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.static_folder, 'favicons'),
                               'favicon.ico', mimetype='image/vnd.microsoft.icon')

@app.route('/apple-touch-icon.png')
def apple_touch_icon():
    return send_from_directory(os.path.join(app.static_folder, 'favicons'),
                               'apple-touch-icon.png', mimetype='image/png')

@app.route("/", methods=["GET", "POST"])
def index():
    global LAST_FETCH_TIME
    config = load_config()
    sync_results = []
    fetch_msg = ""
    
    current_time = time.time()

    # Auto fetch check (cooldown prevents hitting rate limits on page refresh)
    if current_time - LAST_FETCH_TIME > get_fetch_interval_seconds(config):
        threading.Thread(target=fetch_and_cache_reviews, args=(config, 'all')).start()
        # Also sync existing library when we do a full fetch
        threading.Thread(target=sync_existing_library, args=(config,)).start()
        LAST_FETCH_TIME = current_time
    else:
        # If we aren't fetching new reviews, use this "quiet time" to backfill 20 missing posters
        threading.Thread(target=backfill_missing_metadata, args=(config, 20)).start()

    # Default to 3 stars if not specified
    min_stars = int(request.args.get("min_stars", 3))
    selected_reviewer = request.args.get("reviewer", "all")
    selected_media_type = request.args.get("media_type", "all")
    search_query = request.args.get("q", "").strip()
    page = int(request.args.get("page", 1))
    per_page = 10

    if request.method == "POST":
        action = request.form.get("action")
        
        # New Force Fetch Logic
        if action == "force_fetch":
            added = fetch_and_cache_reviews(config, 'all')
            fetch_msg = f"✓ Found {added} new reviews."
            LAST_FETCH_TIME = time.time() # Reset background timer
            
        elif action == "force_sync":
            sync_existing_library(config)
            fetch_msg = "✓ Library sync complete."

        elif action == "refresh_metadata":
            n = reset_metadata_attempts()
            threading.Thread(target=backfill_missing_metadata, args=(config, 500), daemon=True).start()
            fetch_msg = f"✓ Re-fetching posters for {n} item(s) in the background — reload in a minute."

        elif action == "sync":
            selected_items = request.form.getlist("selected_items")
            added_titles = []
            failures = []
            for item in selected_items:
                guardian_url, media_type, title = item.split(":::", 2)
                year = get_review_year(guardian_url)
                # Pull rating/reviewer/date (and any exact IMDb id) from the DB.
                review = get_review_meta(guardian_url) or {"title": title, "guardian_url": guardian_url}
                known_imdb = _imdb_id_from_url(review.get('imdb_url'))
                if media_type == 'movie':
                    success, msg = add_to_radarr(title, config, year, imdb_id=known_imdb)
                else:
                    success, msg = add_to_sonarr(title, config, year, imdb_id=known_imdb)

                icon = '🎬' if media_type == 'movie' else '📺'
                if success:
                    mark_as_synced(guardian_url)
                    added_titles.append(_notify_line(icon, review))
                else:
                    failures.append(_notify_line(icon, review, extra=f"— {msg}"))
                sync_results.append({"title": title, "type": media_type, "status": msg})

            notif = config.get('notifications', {})
            if added_titles and notif.get('on_add', True):
                n = len(added_titles)
                notify_async(
                    config,
                    title=f"🛡️ Added {n} title{'s' if n != 1 else ''} to your library",
                    body=_notify_body(added_titles),
                    notify_type='success')
            if failures and notif.get('on_error', False):
                n = len(failures)
                notify_async(
                    config,
                    title=f"🛡️ {n} title{'s' if n != 1 else ''} failed to add",
                    body=_notify_body(failures),
                    notify_type='warning')

        elif action == "ignore":
            for item in request.form.getlist("selected_items"):
                guardian_url = item.split(":::", 2)[0]
                set_review_status(guardian_url, 'ignored')
            fetch_msg = "✓ Selected review(s) ignored."

    hide_synced = config['ui'].get('hide_synced', False)
    data = get_cached_reviews(min_stars, selected_reviewer, selected_media_type, hide_synced=hide_synced, page=page, per_page=per_page, search=search_query)
    reviews = data["reviews"]
    total_count = data["total"]
    total_pages = (total_count + per_page - 1) // per_page

    ui_reviewers = get_ui_reviewers()

    return render_template_string(HTML_TEMPLATE,
                                  view='home',
                                  config=config,
                                  reviews=reviews,
                                  ui_reviewers=ui_reviewers,
                                  sync_results=sync_results,
                                  fetch_msg=fetch_msg,
                                  selected_reviewer=selected_reviewer,
                                  selected_media_type=selected_media_type,
                                  search_query=search_query,
                                  all_titles=get_all_titles(),
                                  min_stars=min_stars,
                                  page=page,
                                  total_pages=total_pages,
                                  total_count=total_count)

@app.route("/history")
def history():
    config = load_config()
    selected_reviewer = request.args.get("reviewer", "all")
    selected_media_type = request.args.get("media_type", "all")
    min_stars = int(request.args.get("min_stars", 1)) # History usually shows all, but we'll allow filtering
    page = int(request.args.get("page", 1))
    per_page = 10
    
    data = get_history(selected_reviewer, selected_media_type, page=page, per_page=per_page)
    reviews = data["reviews"]
    total_count = data["total"]
    total_pages = (total_count + per_page - 1) // per_page
    
    ui_reviewers = get_ui_reviewers()
    
    return render_template_string(HTML_TEMPLATE,
                                  view='history',
                                  config=config,
                                  reviews=reviews,
                                  ui_reviewers=ui_reviewers,
                                  selected_reviewer=selected_reviewer,
                                  selected_media_type=selected_media_type,
                                  search_query='',
                                  all_titles=[],
                                  min_stars=min_stars,
                                  page=page,
                                  total_pages=total_pages,
                                  total_count=total_count)

@app.route("/settings", methods=["GET", "POST"])
def settings():
    config = load_config()
    save_msg = ""
    
    # We fetch profiles to show in dropdowns if available
    radarr_profiles = get_radarr_profiles(config)
    sonarr_profiles = get_sonarr_profiles(config)
    
    if request.method == "POST":
        action = request.form.get("action")
        
        if action == "save_settings":
            config['guardian']['api_key'] = request.form.get('guardian_api_key', '')
            config['guardian']['fetch_limit'] = int(request.form.get('guardian_fetch_limit', 30))
            config['guardian']['fetch_interval_minutes'] = max(1, int(request.form.get('guardian_fetch_interval_minutes', 15) or 15))
            config['ui']['theme'] = request.form.get('ui_theme', 'dark')
            config['ui']['hide_synced'] = request.form.get('ui_hide_synced') == "1"
            config['auto_sync']['enabled'] = request.form.get('auto_sync_enabled') == "1"
            config['auto_sync']['min_stars'] = int(request.form.get('auto_sync_min_stars', 5))
            config['radarr']['url'] = request.form.get('radarr_url', '')
            config['radarr']['api_key'] = request.form.get('radarr_api_key', '')
            config['radarr']['root_folder_path'] = request.form.get('radarr_root_folder_path', '')
            config['radarr']['quality_profile_id'] = int(request.form.get('radarr_quality_profile_id', 1))
            config['radarr']['search_on_add'] = request.form.get('radarr_search_on_add') == "1"
            config['radarr']['tags'] = request.form.get('radarr_tags', '').strip()
            config['sonarr']['url'] = request.form.get('sonarr_url', '')
            config['sonarr']['api_key'] = request.form.get('sonarr_api_key', '')
            config['sonarr']['root_folder_path'] = request.form.get('sonarr_root_folder_path', '')
            config['sonarr']['quality_profile_id'] = int(request.form.get('sonarr_quality_profile_id', 1))
            config['sonarr']['search_on_add'] = request.form.get('sonarr_search_on_add') == "1"
            config['sonarr']['tags'] = request.form.get('sonarr_tags', '').strip()
            config['notifications']['enabled'] = request.form.get('notifications_enabled') == "1"
            config['notifications']['urls'] = request.form.get('notifications_urls', '').strip()
            config['notifications']['on_add'] = request.form.get('notifications_on_add') == "1"
            config['notifications']['on_new_reviews'] = request.form.get('notifications_on_new_reviews') == "1"
            config['notifications']['on_error'] = request.form.get('notifications_on_error') == "1"

            save_config(config)
            save_msg = "Settings saved successfully!"
            # Refresh profiles after saving (in case credentials changed)
            radarr_profiles = get_radarr_profiles(config)
            sonarr_profiles = get_sonarr_profiles(config)

        elif action == "load_profiles":
            radarr_profiles = get_radarr_profiles(config)
            sonarr_profiles = get_sonarr_profiles(config)
            if not radarr_profiles and not sonarr_profiles:
                save_msg = "⚠️ Could not load profiles. Check your URLs and API keys."
            else:
                save_msg = "✓ Profiles loaded successfully."

        elif action in ("test_radarr", "test_sonarr", "test_guardian"):
            # Test using the values currently in the form (not necessarily saved yet).
            if action == "test_guardian":
                ok, detail = test_guardian_connection(request.form.get('guardian_api_key', ''))
                name = "Guardian"
            else:
                service = 'radarr' if action == "test_radarr" else 'sonarr'
                ok, detail = test_arr_connection(
                    service,
                    request.form.get(f'{service}_url', ''),
                    request.form.get(f'{service}_api_key', ''))
                name = service.capitalize()
            save_msg = f"{'✓' if ok else '⚠️'} {name}: {detail}"

        elif action == "refresh_metadata":
            n = reset_metadata_attempts()
            threading.Thread(target=backfill_missing_metadata, args=(config, 500), daemon=True).start()
            save_msg = f"✓ Re-fetching posters for {n} item(s) in the background — check the picker in a minute."

        elif action == "test_notification":
            # Persist the user's current form values so a test doesn't lose them.
            config['notifications']['enabled'] = request.form.get('notifications_enabled') == "1"
            config['notifications']['urls'] = request.form.get('notifications_urls', '').strip()
            config['notifications']['on_add'] = request.form.get('notifications_on_add') == "1"
            config['notifications']['on_new_reviews'] = request.form.get('notifications_on_new_reviews') == "1"
            save_config(config)
            if not get_notification_urls(config):
                save_msg = "⚠️ Add at least one Apprise notification URL first."
            else:
                # Force-enable for the test only, so it works before you flip the toggle.
                test_config = copy.deepcopy(config)
                test_config['notifications']['enabled'] = True
                if send_notification(test_config,
                                     title="guARRdian test notification 🛡️",
                                     body="If you can read this, your notifications are working!",
                                     notify_type='success'):
                    save_msg = "✓ Test notification sent successfully."
                else:
                    save_msg = "⚠️ Test failed. Check your notification URL(s) and the app logs."
                    hint = suggest_gotify_scheme_fix(get_notification_urls(config))
                    if hint:
                        save_msg += f" Hint: {hint}"

    # Fetch existing tags so the config page can offer them as autocomplete
    radarr_tags = get_arr_tags('radarr', config)
    sonarr_tags = get_arr_tags('sonarr', config)

    # Trigger full library sync in background on load
    threading.Thread(target=sync_existing_library, args=(config,)).start()

    return render_template_string(HTML_TEMPLATE,
                                  view='settings',
                                  config=config,
                                  save_msg=save_msg,
                                  radarr_profiles=radarr_profiles,
                                  sonarr_profiles=sonarr_profiles,
                                  radarr_tags=radarr_tags,
                                  sonarr_tags=sonarr_tags)

@app.route("/api/guardian_search")
def api_guardian_search():
    """Live free-text search across all Guardian film/TV reviews (JSON)."""
    config = load_config()
    q = request.args.get("q", "").strip()
    results = guardian_search_reviews(config, q) if q else []
    # Flag which results are already in the local DB (and their status).
    if results:
        conn = sqlite3.connect(DB_FILE, timeout=30)
        cur = conn.cursor()
        cur.execute("SELECT guardian_url, status FROM reviews")
        known = dict(cur.fetchall())
        conn.close()
        for r in results:
            r["existing_status"] = known.get(r["guardian_url"])
    return jsonify({"query": q, "results": results})

@app.route("/api/guardian_add", methods=["POST"])
def api_guardian_add():
    """Add a Guardian search result to guARRdian (and optionally to *arr)."""
    config = load_config()
    data = request.get_json(silent=True) or {}
    send_to_arr = bool(data.get("send_to_arr"))
    ok, msg, status = add_guardian_review(config, data, send_to_arr=send_to_arr)
    return jsonify({"ok": ok, "message": msg, "status": status})

@app.route("/api/match_candidates")
def api_match_candidates():
    """Lookup candidates from Radarr/Sonarr for the Fix Match picker."""
    config = load_config()
    media_type = request.args.get("type", "movie")
    term = request.args.get("term", "").strip()
    if not term:
        # Default to the review's cleaned title.
        title = request.args.get("title", "")
        term = clean_title_for_search(title)
    if not term:
        return jsonify({"ok": False, "error": "No search term."})
    candidates, err = get_match_candidates(config, media_type, term)
    if err:
        return jsonify({"ok": False, "error": err})
    return jsonify({"ok": True, "term": term, "candidates": candidates})

@app.route("/api/fix_match", methods=["POST"])
def api_fix_match():
    """Apply a user-chosen match to a cached review."""
    data = request.get_json(silent=True) or {}
    guardian_url = data.get("guardian_url")
    media_type = data.get("type", "movie")
    candidate = data.get("candidate") or {}
    if media_type not in ('movie', 'tv'):
        return jsonify({"ok": False, "error": "Invalid media type."})
    if not guardian_url or not (candidate.get('imdbId') or candidate.get('tmdbId') or candidate.get('tvdbId')):
        return jsonify({"ok": False, "error": "Missing review or candidate ids."})
    if apply_match_fix(guardian_url, media_type, candidate):
        return jsonify({"ok": True, "message": f"Match updated to '{candidate.get('title')}' ({candidate.get('year', '?')})."})
    return jsonify({"ok": False, "error": "Review not found."})

# ==========================================
# 3. CLI & DAEMON HANDLER
# ==========================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sync Guardian reviews to Radarr/Sonarr.")
    parser.add_argument('--cli', action='store_true', help="Run automatically via CLI once.")
    parser.add_argument('--daemon', type=int, metavar='HOURS', help="Run continuously in the background, checking Guardian API every X hours.")
    parser.add_argument('--config', default=CONFIG_FILE, help="Path to configuration file.")
    parser.add_argument('--reviewer', default='all', help="Reviewer tag to pull (default: all)")
    args = parser.parse_args()

    if args.daemon:
        print(f"Starting Daemon mode. Fetching {args.reviewer} to SQLite database every {args.daemon} hours...")
        while True:
            print(f"\n--- Running scheduled check at {time.strftime('%Y-%m-%d %H:%M:%S')} ---")
            config = load_config(args.config)
            added = fetch_and_cache_reviews(config, args.reviewer)
            print(f"Check complete. {added} new reviews cached to database.")
            time.sleep(args.daemon * 3600)
            
    elif args.cli:
        print(f"Running automated CLI fetch for {args.reviewer}...")
        config = load_config(args.config)
        added = fetch_and_cache_reviews(config, args.reviewer)
        print(f"Cached {added} new reviews. Processing sync...")
        
        # CLI defaults to 3+ stars
        data = get_cached_reviews(3, args.reviewer)
        pending_reviews = data["reviews"]
        
        for r in pending_reviews:
            print(f"[{r['date']}] Found {r['type'].upper()} ({r['rating']} Stars): {r['title']}")
            year = (r.get('date') or '')[:4] or None
            known_imdb = _imdb_id_from_url(r.get('imdb_url'))
            if r['type'] == 'movie': success, msg = add_to_radarr(r['title'], config, year, imdb_id=known_imdb)
            else: success, msg = add_to_sonarr(r['title'], config, year, imdb_id=known_imdb)
                
            if success: mark_as_synced(r['guardian_url'])
            print(f"  -> {msg}")
            
    else:
        host = os.environ.get("HOST", "0.0.0.0")
        port = int(os.environ.get("PORT", 9988))
        start_background_scheduler()
        if AUTH_USER and AUTH_PASS:
            log.info("HTTP Basic Auth is ENABLED")
        log.info(f"Starting Web UI on http://{host}:{port}")
        try:
            from waitress import serve
            log.info("Serving with waitress (production WSGI server)")
            serve(app, host=host, port=port, threads=8)
        except ImportError:
            log.warning("waitress not installed; falling back to Flask's development server")
            app.run(host=host, port=port)
