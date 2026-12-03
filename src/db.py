import contextlib
import copy
import logging
import os
import sqlite3

import yaml

log = logging.getLogger("guarrdian")

CONFIG_DIR = os.environ.get("GUARRDIAN_CONFIG_DIR", "config")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.yml")
DB_FILE = os.path.join(CONFIG_DIR, "reviews.db")

REVIEWERS = {
    "profile/lucymangan": {"name": "Lucy Mangan", "img": "lucy.jpeg"},
    "profile/peterbradshaw": {"name": "Peter Bradshaw", "img": "peter.jpeg"},
    "profile/mark-kermode": {"name": "Mark Kermode", "img": "mark.jpeg"},
    "profile/rebeccanicholson": {"name": "Rebecca Nicholson", "img": "rebecca.jpeg"},
    "profile/stuartheritage": {"name": "Stuart Heritage", "img": "stewart.jpeg"},
    "profile/jack-seale": {"name": "Jack Seale", "img": "jack.jpeg"},
    "profile/luke-buckmaster": {"name": "Luke Buckmaster", "img": "luke.jpeg"},
    "profile/cathclarke": {"name": "Cath Clarke", "img": "cath.jpeg"},
}

PERMANENT_REVIEWER_TAGS = ["profile/lucymangan", "profile/peterbradshaw"]

DEFAULT_CONFIG = {
    "guardian": {
        "api_key": "",
        "fetch_limit": 30,
        "fetch_interval_minutes": 15,
    },
    "radarr": {
        "url": "http://localhost:7878",
        "external_url": "",
        "api_key": "",
        "quality_profile_id": 1,
        "root_folder_path": "/movies",
        "search_on_add": True,
        "tags": "",
    },
    "sonarr": {
        "url": "http://localhost:8989",
        "external_url": "",
        "api_key": "",
        "quality_profile_id": 1,
        "root_folder_path": "/tv",
        "search_on_add": True,
        "tags": "",
    },
    "media_server": {
        "type": "",          # "", "plex", "jellyfin", "emby"
        "url": "",
        "external_url": "",
        "api_key": "",
    },
    "ui": {
        "theme": "dark",
        "hide_synced": False,
    },
    "auto_sync": {
        "enabled": False,
        "min_stars": 5,      # 1-5 global threshold, or 0 for "per-critic rules only"
        "critic_rules": {},  # {reviewer_tag: min_stars_int}
        "tag_with_critic": False,
        "tag_with_stars": False,
    },
    "matching": {
        "min_score": 0.55,
        "year_tolerance": 1,
    },
    "notifications": {
        "enabled": False,
        "urls": "",
        "on_add": True,
        "on_new_reviews": False,
        "on_error": False,
    },
    "feeds": {
        "token": "",
        "default_min_stars": 4,
    },
}


def ensure_storage_dir():
    """Ensure the persistent config directory exists and migrate root-level legacy files."""
    os.makedirs(CONFIG_DIR, exist_ok=True)
    for old_file, new_path in [("config.yml", CONFIG_FILE), ("reviews.db", DB_FILE)]:
        if os.path.exists(old_file) and not os.path.exists(new_path):
            try:
                log.info("Migration: moving %s -> %s", old_file, new_path)
                os.rename(old_file, new_path)
            except OSError as exc:
                log.error("Migration: could not move %s: %s", old_file, exc)


def get_fetch_interval_seconds(config):
    """Background/page-load fetch cooldown in seconds (minimum 1 minute)."""
    try:
        minutes = int(config.get("guardian", {}).get("fetch_interval_minutes", 15))
    except (TypeError, ValueError):
        minutes = 15
    return max(1, minutes) * 60


def load_config(config_path=None):
    """Load YAML configuration merged onto a fresh copy of DEFAULT_CONFIG."""
    path = config_path or CONFIG_FILE
    if not os.path.exists(path):
        fresh = copy.deepcopy(DEFAULT_CONFIG)
        save_config(fresh, path)
        return fresh

    with open(path, "r", encoding="utf-8") as fh:
        user_config = yaml.safe_load(fh) or {}

    merged = copy.deepcopy(DEFAULT_CONFIG)
    if isinstance(user_config, dict):
        for section, default_val in merged.items():
            if section in user_config:
                if isinstance(default_val, dict) and isinstance(user_config[section], dict):
                    default_val.update(user_config[section])
                elif not isinstance(default_val, dict):
                    merged[section] = user_config[section]

    # Normalize critic_rules dictionary safely
    raw_rules = merged["auto_sync"].get("critic_rules")
    clean_rules = {}
    if isinstance(raw_rules, dict):
        for k, v in raw_rules.items():
            try:
                stars = max(1, min(5, int(v)))
                if k:
                    clean_rules[str(k)] = stars
            except (TypeError, ValueError):
                pass
    merged["auto_sync"]["critic_rules"] = clean_rules
    return merged


def save_config(config_data, config_path=None):
    path = config_path or CONFIG_FILE
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(config_data, fh, default_flow_style=False, sort_keys=False)


@contextlib.contextmanager
def get_db(row_factory=False, timeout=30):
    """Open a SQLite connection and guarantee closure on exit."""
    conn = sqlite3.connect(DB_FILE, timeout=timeout)
    if row_factory:
        conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    """Initialize schema, indexes, and lightweight local migrations."""
    ensure_storage_dir()
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS reviews (
                guardian_url TEXT PRIMARY KEY,
                title TEXT,
                type TEXT,
                rating INTEGER,
                reviewer TEXT,
                date TEXT,
                imdb_url TEXT,
                review_text TEXT,
                status TEXT DEFAULT 'new',
                reviewer_image TEXT,
                reviewer_tag TEXT,
                letterboxd_url TEXT,
                tvdb_url TEXT,
                poster_url TEXT,
                metadata_attempts INTEGER DEFAULT 0,
                arr_slug TEXT,
                library_state TEXT,
                library_detail TEXT,
                trailer_id TEXT,
                media_server_url TEXT,
                full_review_fetched INTEGER DEFAULT 0
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS reviewers (
                tag TEXT PRIMARY KEY,
                name TEXT,
                image_url TEXT,
                review_count INTEGER DEFAULT 0,
                last_review_date TEXT
            )
        """)

        cursor.execute("PRAGMA table_info(reviews)")
        existing_cols = {col[1] for col in cursor.fetchall()}
        migrations = [
            ("reviewer_image", "TEXT"),
            ("reviewer_tag", "TEXT"),
            ("letterboxd_url", "TEXT"),
            ("tvdb_url", "TEXT"),
            ("poster_url", "TEXT"),
            ("metadata_attempts", "INTEGER DEFAULT 0"),
            ("arr_slug", "TEXT"),
            ("library_state", "TEXT"),
            ("library_detail", "TEXT"),
            ("trailer_id", "TEXT"),
            ("media_server_url", "TEXT"),
            ("full_review_fetched", "INTEGER DEFAULT 0"),
        ]
        for col_name, col_type in migrations:
            if col_name not in existing_cols:
                cursor.execute(f"ALTER TABLE reviews ADD COLUMN {col_name} {col_type}")

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_reviews_status_date ON reviews(status, date DESC)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_reviews_reviewer_tag ON reviews(reviewer_tag)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_reviews_rating ON reviews(rating)")

        # Backfill missing reviewer tags on older rows using canonical critic names.
        for tag, data in REVIEWERS.items():
            cursor.execute(
                """
                UPDATE reviews
                SET reviewer_tag = ?
                WHERE reviewer_tag IS NULL AND reviewer LIKE ?
                """,
                (tag, f"%{data['name']}%"),
            )

        # Normalize bundled local reviewer avatars & display names.
        for tag, data in REVIEWERS.items():
            cursor.execute(
                """
                UPDATE reviews
                SET reviewer_image = ?, reviewer = ?
                WHERE reviewer_tag = ?
                  AND (reviewer_image IS NULL OR reviewer_image LIKE '%random%' OR reviewer_image LIKE '/static/%')
                """,
                (data["img"], data["name"], tag),
            )

        # Sync reviewers summary table from reviews + known critics.
        cursor.execute("""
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
        """)

        for tag, data in REVIEWERS.items():
            cursor.execute(
                """
                INSERT INTO reviewers (tag, name, image_url, review_count, last_review_date)
                VALUES (?, ?, ?, 0, NULL)
                ON CONFLICT(tag) DO UPDATE SET
                    name = excluded.name,
                    image_url = excluded.image_url
                """,
                (tag, data["name"], data["img"]),
            )

        refresh_reviewer_counts(cursor)
        conn.commit()


def refresh_reviewer_counts(cursor):
    cursor.execute("""
        UPDATE reviewers
        SET review_count = (
            SELECT COUNT(*) FROM reviews WHERE reviewer_tag = reviewers.tag
        )
    """)


def upsert_reviewer(cursor, tag, name, image_url, pub_date):
    if not tag:
        return
    cursor.execute(
        """
        INSERT INTO reviewers (tag, name, image_url, review_count, last_review_date)
        VALUES (?, ?, ?, 0, ?)
        ON CONFLICT(tag) DO UPDATE SET
            last_review_date = MAX(COALESCE(reviewers.last_review_date, ''), COALESCE(excluded.last_review_date, '')),
            image_url = COALESCE(NULLIF(reviewers.image_url, ''), excluded.image_url)
        """,
        (tag, name, image_url, pub_date),
    )


def query_reviews(
    min_stars=1,
    reviewer_tag="all",
    media_type="all",
    status_mode="picker",
    hide_synced=False,
    page=1,
    per_page=10,
    search="",
):
    """Query cached reviews with filtering and pagination."""
    clauses = ["rating >= ?"]
    params = [int(min_stars)]

    if status_mode == "synced":
        clauses.append("status = 'synced'")
    elif status_mode == "ignored":
        clauses.append("status = 'ignored'")
    else:
        if hide_synced:
            clauses.append("status = 'new'")
        else:
            clauses.append("status != 'ignored'")

    search = (search or "").strip()
    if search:
        clauses.append("(title LIKE ? OR reviewer LIKE ?)")
        like = f"%{search}%"
        params.extend([like, like])

    if reviewer_tag and reviewer_tag != "all":
        known_name = REVIEWERS.get(reviewer_tag, {}).get("name", "")
        if known_name:
            clauses.append("(reviewer_tag = ? OR reviewer LIKE ?)")
            params.extend([reviewer_tag, f"%{known_name}%"])
        else:
            clauses.append("reviewer_tag = ?")
            params.append(reviewer_tag)

    if media_type in ("movie", "tv"):
        clauses.append("type = ?")
        params.append(media_type)

    where_sql = " AND ".join(clauses)
    page = max(1, int(page))
    per_page = max(1, int(per_page))

    with get_db(row_factory=True) as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT COUNT(*) FROM reviews WHERE {where_sql}", params)
        total_count = cur.fetchone()[0]

        cur.execute(
            f"SELECT * FROM reviews WHERE {where_sql} ORDER BY date DESC, title ASC LIMIT ? OFFSET ?",
            [*params, per_page, (page - 1) * per_page],
        )
        rows = [dict(row) for row in cur.fetchall()]

    return {"reviews": rows, "total": total_count}


def query_feed_reviews(media_type, min_stars=4, reviewer_tag="all", limit=100):
    """Return non-ignored reviews for Radarr/Sonarr JSON Custom List feeds."""
    clauses = ["type = ?", "rating >= ?", "status != 'ignored'"]
    params = [media_type, int(min_stars)]

    if reviewer_tag and reviewer_tag != "all":
        known_name = REVIEWERS.get(reviewer_tag, {}).get("name", "")
        if known_name:
            clauses.append("(reviewer_tag = ? OR reviewer LIKE ?)")
            params.extend([reviewer_tag, f"%{known_name}%"])
        else:
            clauses.append("reviewer_tag = ?")
            params.append(reviewer_tag)

    where_sql = " AND ".join(clauses)
    limit = max(1, min(500, int(limit)))

    with get_db(row_factory=True) as conn:
        cur = conn.cursor()
        cur.execute(
            f"SELECT * FROM reviews WHERE {where_sql} ORDER BY date DESC, title ASC LIMIT ?",
            [*params, limit],
        )
        return [dict(row) for row in cur.fetchall()]


def get_status_counts():
    """Return {'new': int, 'synced': int, 'ignored': int, 'total': int}."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT status, COUNT(*) FROM reviews GROUP BY status")
        raw = dict(cur.fetchall())
    return {
        "new": raw.get("new", 0),
        "synced": raw.get("synced", 0),
        "ignored": raw.get("ignored", 0),
        "total": sum(raw.values()),
    }


def get_ui_reviewers():
    """Return featured critics (Lucy, Peter + top 5 active) and remaining critics sorted A-Z."""
    with get_db(row_factory=True) as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM reviewers")
        if cur.fetchone()[0] == 0:
            for tag, data in REVIEWERS.items():
                cur.execute(
                    "INSERT OR IGNORE INTO reviewers (tag, name, image_url) VALUES (?, ?, ?)",
                    (tag, data["name"], data["img"]),
                )
            conn.commit()

        placeholders = ",".join("?" * len(PERMANENT_REVIEWER_TAGS))
        cur.execute(f"SELECT * FROM reviewers WHERE tag IN ({placeholders})", PERMANENT_REVIEWER_TAGS)
        permanent = {row["tag"]: dict(row) for row in cur.fetchall()}
        top_list = [permanent[t] for t in PERMANENT_REVIEWER_TAGS if t in permanent]

        cur.execute(
            f"""
            SELECT * FROM reviewers
            WHERE tag NOT IN ({placeholders})
            ORDER BY review_count DESC, last_review_date DESC
            LIMIT 5
            """,
            PERMANENT_REVIEWER_TAGS,
        )
        top_list.extend(dict(row) for row in cur.fetchall())

        featured_tags = [r["tag"] for r in top_list]
        if featured_tags:
            feat_placeholders = ",".join("?" * len(featured_tags))
            cur.execute(
                f"SELECT * FROM reviewers WHERE tag NOT IN ({feat_placeholders}) ORDER BY name ASC",
                featured_tags,
            )
        else:
            cur.execute("SELECT * FROM reviewers ORDER BY name ASC")
        others = [dict(row) for row in cur.fetchall()]

    return {"top": top_list, "others": others}


def get_all_reviewers_flat():
    """Return all known reviewers sorted with featured critics first, then A-Z."""
    grouped = get_ui_reviewers()
    return grouped["top"] + grouped["others"]


def get_all_titles(status_mode="picker"):
    """Distinct visible review titles for search type-ahead."""
    where = "title != ''"
    if status_mode == "synced":
        where += " AND status = 'synced'"
    elif status_mode == "ignored":
        where += " AND status = 'ignored'"
    else:
        where += " AND status != 'ignored'"

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(f"SELECT DISTINCT title FROM reviews WHERE {where} ORDER BY title")
        return [r[0] for r in cur.fetchall()]


def mark_as_synced(guardian_url, arr_slug=None, library_state=None, library_detail=None):
    with get_db() as conn:
        conn.execute(
            """
            UPDATE reviews
            SET status = 'synced',
                arr_slug = COALESCE(?, arr_slug),
                library_state = COALESCE(?, library_state),
                library_detail = COALESCE(?, library_detail)
            WHERE guardian_url = ?
            """,
            (str(arr_slug) if arr_slug else None, library_state, library_detail, guardian_url),
        )
        conn.commit()


def set_review_status(guardian_url, status):
    if status not in ("new", "synced", "ignored"):
        raise ValueError(f"Invalid review status: {status}")
    with get_db() as conn:
        conn.execute("UPDATE reviews SET status = ? WHERE guardian_url = ?", (status, guardian_url))
        conn.commit()


def set_reviews_status(guardian_urls, status):
    if status not in ("new", "synced", "ignored") or not guardian_urls:
        return 0
    with get_db() as conn:
        cur = conn.cursor()
        cur.executemany(
            "UPDATE reviews SET status = ? WHERE guardian_url = ?",
            [(status, u) for u in guardian_urls if u],
        )
        conn.commit()
        return cur.rowcount


def save_full_review_text(guardian_url, review_text):
    with get_db() as conn:
        conn.execute(
            "UPDATE reviews SET review_text = ?, full_review_fetched = 1 WHERE guardian_url = ?",
            (review_text, guardian_url),
        )
        conn.commit()


def save_trailer_id(guardian_url, trailer_id):
    if not trailer_id:
        return
    with get_db() as conn:
        conn.execute("UPDATE reviews SET trailer_id = ? WHERE guardian_url = ?", (trailer_id, guardian_url))
        conn.commit()


def get_review(guardian_url):
    """Fetch a full cached review dict by Guardian URL, or None."""
    with get_db(row_factory=True) as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM reviews WHERE guardian_url = ?", (guardian_url,))
        row = cur.fetchone()
    return dict(row) if row else None


def reset_metadata_attempts():
    """Reset metadata retry counter for items still missing posters or external links."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("""
            UPDATE reviews
            SET metadata_attempts = 0
            WHERE poster_url IS NULL OR poster_url = ''
               OR (type = 'movie' AND (letterboxd_url IS NULL OR letterboxd_url = ''))
               OR (type = 'tv' AND (tvdb_url IS NULL OR tvdb_url = ''))
               OR arr_slug IS NULL
        """)
        count = cur.rowcount
        conn.commit()
    return count
