import difflib
import html
import logging
import re
import threading
import time
import urllib.parse

import requests

from db import (
    REVIEWERS,
    get_db,
    get_review,
    mark_as_synced,
    query_feed_reviews,
    query_reviews,
    refresh_reviewer_counts,
    save_full_review_text,
    save_trailer_id,
    upsert_reviewer,
)

log = logging.getLogger("guarrdian")

_ARTICLE_RE = re.compile(r"^(the|a|an)\s+", re.IGNORECASE)
_IMDB_RE = re.compile(r"tt\d+")
_TMDB_URL_RE = re.compile(r"tmdb/(\d+)")
_TVDB_URL_RE = re.compile(r"id=(\d+)")
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_GUARDIAN_PATH_RE = re.compile(r"^https?://(?:www\.)?theguardian\.com/(.+)$", re.IGNORECASE)

_backfill_lock = threading.Lock()
_tag_cache = {}          # (service, base_url) -> (fetched_at, {label_lower: id})
_options_cache = {}      # (service, base_url) -> (fetched_at, {"profiles": [...], "root_folders": [...]})
_CACHE_TTL = 60          # seconds


# ==========================================
# 1. TITLE, SLUG & ID HELPERS
# ==========================================
def extract_guardian_imdb_id(article):
    """Pull structured IMDb id from a Guardian article's references when available."""
    for ref in article.get("references") or []:
        if ref.get("type") == "imdb":
            match = _IMDB_RE.search(ref.get("id", ""))
            if match:
                return match.group(0)
    return None


def imdb_id_from_url(url):
    """Extract ttXXXXXXX from a stored IMDb URL (returns None for /find?q= URLs)."""
    match = _IMDB_RE.search(url or "")
    return match.group(0) if match else None


def tmdb_id_from_url(url):
    """Extract numeric TMDB ID from a Letterboxd tmdb redirect URL."""
    match = _TMDB_URL_RE.search(url or "")
    return int(match.group(1)) if match else None


def tvdb_id_from_url(url):
    """Extract numeric TVDB ID from a TheTVDB series URL."""
    match = _TVDB_URL_RE.search(url or "")
    return int(match.group(1)) if match else None


def _clean_youtube_id(raw_id):
    val = (raw_id or "").strip()
    return val if _YT_ID_RE.match(val) else None


def slugify_tag(text):
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:40]


def clean_title_for_search(title):
    """Normalize a Guardian review headline into a searchable movie/show title."""
    if not title:
        return ""
    cleaned = re.sub(r"\s*[–—\-:]?\s*\breview\b.*$", "", title, flags=re.IGNORECASE)
    cleaned = re.split(r"\s+[–—\-]\s+", cleaned)[0]
    cleaned = re.sub(
        r"\b(series|season)\s+([0-9]+|one|two|three|four|five|six|seven|eight|nine|ten)\b.*$",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = cleaned.strip().strip('\'"“”‘’:–—- ').strip()
    return cleaned or title.strip()


def _normalise_title(text):
    norm = (text or "").lower().strip()
    norm = re.sub(r"&", " and ", norm)
    norm = re.sub(r"[^a-z0-9 ]", "", norm)
    norm = _ARTICLE_RE.sub("", norm)
    return re.sub(r"\s+", " ", norm).strip()


def title_similarity(a, b):
    return difflib.SequenceMatcher(None, _normalise_title(a), _normalise_title(b)).ratio()


def select_best_match(results, target_title, target_year=None, config=None):
    """Pick the *arr lookup candidate that best matches target_title (and year for movies)."""
    if not results:
        return None, 0.0

    year_tolerance = 1
    if config:
        try:
            year_tolerance = int(config.get("matching", {}).get("year_tolerance", 1))
        except (TypeError, ValueError):
            year_tolerance = 1

    best, best_score = None, -1.0
    for item in results:
        score = title_similarity(target_title, item.get("title", ""))
        for alt in item.get("alternateTitles") or []:
            alt_title = alt.get("title") if isinstance(alt, dict) else alt
            if alt_title:
                score = max(score, title_similarity(target_title, alt_title))

        cand_year = item.get("year")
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


def _html_to_paragraphs(body_html, fallback_text=""):
    """Convert Guardian body HTML into clean plain-text paragraphs."""
    if body_html:
        txt = re.sub(r"</(?:p|div|h[1-6]|blockquote|li)\s*>", "\n\n", body_html, flags=re.IGNORECASE)
        txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.IGNORECASE)
        txt = re.sub(r"<[^>]+>", "", txt)
        txt = html.unescape(txt)
        paragraphs = [re.sub(r"[ \t]+", " ", line).strip() for line in txt.splitlines()]
        joined = "\n".join(paragraphs)
        joined = re.sub(r"\n{3,}", "\n\n", joined).strip()
        if joined:
            return joined
    return (fallback_text or "").strip()


# ==========================================
# 2. RADARR & SONARR HELPERS + DEEP LINKS
# ==========================================
def _service_for_type(media_type):
    return "radarr" if media_type == "movie" else "sonarr"


def get_arr_api_base(service, config):
    cfg = config.get(service, {})
    url = (cfg.get("url") or "").strip().rstrip("/")
    api_key = (cfg.get("api_key") or "").strip()
    if not (url and api_key):
        return None, None
    return url, api_key


def get_arr_public_url(service, config):
    """Return browser-facing base URL for Radarr/Sonarr (external_url overrides internal url)."""
    cfg = config.get(service, {})
    return (cfg.get("external_url") or cfg.get("url") or "").strip().rstrip("/")


def _extract_poster_url(item, base_url):
    for img in item.get("images") or []:
        if img.get("coverType") == "poster":
            poster_url = img.get("remoteUrl") or img.get("url")
            if poster_url and poster_url.startswith("/"):
                poster_url = f"{base_url}{poster_url}"
            return poster_url
    return None


def _extract_arr_slug(item, media_type):
    slug = item.get("titleSlug")
    if slug:
        return str(slug)
    if media_type == "movie" and item.get("tmdbId"):
        return str(item["tmdbId"])
    return None


def _extract_library_state(entry, media_type):
    """Compute (library_state, library_detail) from a Radarr movie or Sonarr series dict."""
    monitored = entry.get("monitored", True)
    status = (entry.get("status") or "").lower()

    if media_type == "movie":
        if entry.get("hasFile"):
            q_name = (
                ((entry.get("movieFile") or {}).get("quality") or {})
                .get("quality", {})
                .get("name")
            )
            return "downloaded", (q_name or "On Disk")
        is_available = entry.get("isAvailable", True)
        if not is_available or status in ("announced", "incinemas", "tba"):
            return "unreleased", ("In Cinemas" if status == "incinemas" else "Unreleased")
        if monitored:
            return "missing", "Missing"
        return "unmonitored", "Unmonitored"

    stats = entry.get("statistics") or {}
    file_count = int(stats.get("episodeFileCount") or 0)
    ep_count = int(stats.get("episodeCount") or 0)
    if ep_count > 0 and file_count >= ep_count:
        return "downloaded", f"{file_count}/{ep_count} eps"
    if file_count > 0:
        return "partial", f"{file_count}/{max(ep_count, file_count)} eps"
    if status == "upcoming" or ep_count == 0:
        return "unreleased", "Upcoming"
    if monitored:
        return "missing", f"0/{ep_count} eps"
    return "unmonitored", "Unmonitored"


def format_library_badge(review):
    """Build structured UI badge metadata for a synced review's library availability."""
    if review.get("status") != "synced":
        return None
    svc = "Radarr" if review.get("type") == "movie" else "Sonarr"
    state = review.get("library_state") or ""
    detail = review.get("library_detail") or ""

    if state == "downloaded":
        label = f"Downloaded · {detail}" if detail else f"Downloaded in {svc}"
        return {"state": "downloaded", "icon": "fa-circle-check", "label": label}
    if state == "partial":
        label = f"Partial · {detail}" if detail else f"Partial in {svc}"
        return {"state": "partial", "icon": "fa-circle-half-stroke", "label": label}
    if state == "unreleased":
        label = f"Monitored · {detail}" if detail else "Monitored · Unreleased"
        return {"state": "unreleased", "icon": "fa-clock", "label": label}
    if state == "missing":
        label = f"Monitored · {detail}" if detail else "Monitored · Missing"
        return {"state": "missing", "icon": "fa-cloud-arrow-down", "label": label}
    if state == "unmonitored":
        return {"state": "unmonitored", "icon": "fa-circle-pause", "label": f"In {svc} · Unmonitored"}

    return {"state": "synced", "icon": "fa-hdd", "label": f"In {svc} Library"}


def _build_arr_search_term(review):
    media_type = review.get("type", "movie")
    if media_type == "movie":
        tmdb_id = tmdb_id_from_url(review.get("letterboxd_url"))
        if tmdb_id:
            return f"tmdb:{tmdb_id}"
    else:
        tvdb_id = tvdb_id_from_url(review.get("tvdb_url"))
        if tvdb_id:
            return f"tvdb:{tvdb_id}"

    imdb_id = imdb_id_from_url(review.get("imdb_url"))
    if imdb_id:
        return f"imdb:{imdb_id}"
    return clean_title_for_search(review.get("title", ""))


def build_arr_link(review, config):
    """Build direct Radarr/Sonarr UI link metadata for a review row."""
    media_type = review.get("type", "movie")
    service = _service_for_type(media_type)
    public_base = get_arr_public_url(service, config)
    if not public_base:
        return None

    service_label = "Radarr" if service == "radarr" else "Sonarr"
    is_synced = review.get("status") == "synced"
    slug = (review.get("arr_slug") or "").strip()
    if not slug and media_type == "movie":
        tmdb_id = tmdb_id_from_url(review.get("letterboxd_url"))
        if tmdb_id:
            slug = str(tmdb_id)

    if is_synced:
        if slug:
            route = "movie" if media_type == "movie" else "series"
            href = f"{public_base}/{route}/{urllib.parse.quote(slug)}"
        else:
            href = f"/open_arr?url={urllib.parse.quote(review.get('guardian_url', ''), safe='')}"
        title_text = f"Open in {service_label}"
    else:
        term = _build_arr_search_term(review)
        href = f"{public_base}/add/new?term={urllib.parse.quote(term)}"
        title_text = f"View / Add in {service_label}"

    return {
        "service": service,
        "name": service_label,
        "url": href,
        "title": title_text,
        "is_synced": is_synced,
    }


def build_trailer_search_url(review):
    clean = clean_title_for_search(review.get("title", ""))
    year = (review.get("date") or "")[:4]
    kind = "movie" if review.get("type") == "movie" else "tv series"
    query = f"{clean} {year} official {kind} trailer".strip()
    return f"https://www.youtube.com/results?search_query={urllib.parse.quote(query)}"


# ==========================================
# 3. MEDIA SERVER (PLEX / JELLYFIN / EMBY)
# ==========================================
def get_media_server_public_url(config):
    ms = config.get("media_server", {})
    return (ms.get("external_url") or ms.get("url") or "").strip().rstrip("/")


def _compose_media_url(public_base, ms_type, stored_suffix, fallback_title=""):
    if not public_base:
        return None
    if stored_suffix:
        if stored_suffix.startswith("http://") or stored_suffix.startswith("https://"):
            return stored_suffix
        if ms_type == "plex":
            # Support both http://host:32400, http://host:32400/web, and https://app.plex.tv/desktop
            if public_base.endswith("/web") or public_base.endswith("/desktop"):
                bang_idx = stored_suffix.find("#!")
                if bang_idx != -1:
                    return f"{public_base}/{stored_suffix[bang_idx:]}"
        return f"{public_base}{stored_suffix}"

    q = urllib.parse.quote(clean_title_for_search(fallback_title))
    if ms_type == "plex":
        if public_base.endswith("/web") or public_base.endswith("/desktop"):
            return f"{public_base}/#!/search?query={q}"
        return f"{public_base}/web/index.html#!/search?query={q}"
    if ms_type == "jellyfin":
        return f"{public_base}/web/index.html#!/search.html?query={q}"
    if ms_type == "emby":
        return f"{public_base}/web/index.html#!/search?query={q}"
    return None


def build_media_server_link(review, config):
    """Build Play button metadata for Plex / Jellyfin / Emby on synced/downloaded titles."""
    ms = config.get("media_server", {})
    ms_type = (ms.get("type") or "").strip().lower()
    public_base = get_media_server_public_url(config)
    if ms_type not in ("plex", "jellyfin", "emby") or not public_base:
        return None

    # Show on synced items (especially downloaded/partial, or any synced item)
    if review.get("status") != "synced" and not review.get("media_server_url"):
        return None

    label_map = {"plex": "Plex", "jellyfin": "Jellyfin", "emby": "Emby"}
    name = label_map[ms_type]
    stored = (review.get("media_server_url") or "").strip()
    if stored:
        href = _compose_media_url(public_base, ms_type, stored, review.get("title", ""))
    else:
        href = f"/open_media?url={urllib.parse.quote(review.get('guardian_url', ''), safe='')}"

    return {
        "type": ms_type,
        "name": name,
        "url": href,
        "title": f"Play in {name}",
    }


def test_media_server_connection(ms_type, url, api_key):
    """Test connectivity to Plex, Jellyfin, or Emby."""
    ms_type = (ms_type or "").strip().lower()
    if not ms_type:
        return False, "Select a media server type first."
    if not url:
        return False, "Media server URL is required."
    if not api_key:
        return False, "API Key / Token is required."

    base = url.strip().rstrip("/")
    token = api_key.strip()
    try:
        if ms_type == "plex":
            res = requests.get(
                f"{base}/",
                headers={"X-Plex-Token": token, "Accept": "application/json"},
                timeout=8,
            )
            if res.status_code == 200:
                mc = res.json().get("MediaContainer", {})
                return True, f"Connected to Plex '{mc.get('friendlyName', 'Server')}' v{mc.get('version', '?')}."
            if res.status_code == 401:
                return False, "X-Plex-Token was rejected (401)."
            return False, f"Plex responded HTTP {res.status_code}."

        res = requests.get(
            f"{base}/System/Info",
            headers={"X-Emby-Token": token},
            timeout=8,
        )
        if res.status_code == 200:
            info = res.json()
            return True, f"Connected to {info.get('ServerName', ms_type.capitalize())} v{info.get('Version', '?')}."
        if res.status_code in (401, 403):
            return False, "API key was rejected."
        return False, f"{ms_type.capitalize()} responded HTTP {res.status_code}."
    except requests.exceptions.ConnectionError:
        return False, "Could not connect (check URL/port)."
    except Exception as exc:
        return False, f"Error: {exc}"


def _fetch_media_server_index(config):
    """Build {('imdb', id) | ('tmdb', id) | ('tvdb', id): suffix_path} from Plex/Jellyfin/Emby."""
    ms = config.get("media_server", {})
    ms_type = (ms.get("type") or "").strip().lower()
    base = (ms.get("url") or "").strip().rstrip("/")
    token = (ms.get("api_key") or "").strip()
    if ms_type not in ("plex", "jellyfin", "emby") or not (base and token):
        return {}

    index = {}
    try:
        if ms_type in ("jellyfin", "emby"):
            res = requests.get(
                f"{base}/Items",
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Movie,Series",
                    "Fields": "ProviderIds",
                },
                headers={"X-Emby-Token": token},
                timeout=15,
            )
            if res.status_code != 200:
                return {}
            for item in res.json().get("Items") or []:
                item_id = item.get("Id")
                server_id = item.get("ServerId") or ""
                if not item_id:
                    continue
                if ms_type == "jellyfin":
                    suffix = f"/web/index.html#!/details?id={item_id}" + (f"&serverId={server_id}" if server_id else "")
                else:
                    suffix = f"/web/index.html#!/item?id={item_id}" + (f"&serverId={server_id}" if server_id else "")
                pids = item.get("ProviderIds") or {}
                # ProviderIds keys vary in case ('Imdb' vs 'imdb')
                lower_pids = {k.lower(): str(v) for k, v in pids.items() if v}
                if "imdb" in lower_pids:
                    index[("imdb", lower_pids["imdb"])] = suffix
                if "tmdb" in lower_pids and lower_pids["tmdb"].isdigit():
                    index[("tmdb", int(lower_pids["tmdb"]))] = suffix
                if "tvdb" in lower_pids and lower_pids["tvdb"].isdigit():
                    index[("tvdb", int(lower_pids["tvdb"]))] = suffix

        elif ms_type == "plex":
            headers = {"X-Plex-Token": token, "Accept": "application/json"}
            root = requests.get(f"{base}/", headers=headers, timeout=10)
            if root.status_code != 200:
                return {}
            machine_id = root.json().get("MediaContainer", {}).get("machineIdentifier")
            if not machine_id:
                return {}

            sec_res = requests.get(f"{base}/library/sections", headers=headers, timeout=10)
            if sec_res.status_code != 200:
                return {}
            for sec in sec_res.json().get("MediaContainer", {}).get("Directory") or []:
                if sec.get("type") not in ("movie", "show"):
                    continue
                sec_key = sec.get("key")
                items_res = requests.get(
                    f"{base}/library/sections/{sec_key}/all",
                    params={"includeGuids": 1},
                    headers=headers,
                    timeout=15,
                )
                if items_res.status_code != 200:
                    continue
                for meta in items_res.json().get("MediaContainer", {}).get("Metadata") or []:
                    rating_key = meta.get("ratingKey")
                    if not rating_key:
                        continue
                    meta_path = urllib.parse.quote(f"/library/metadata/{rating_key}", safe="")
                    suffix = f"/web/index.html#!/server/{machine_id}/details?key={meta_path}"
                    for g in meta.get("Guid") or []:
                        gid = g.get("id") or ""
                        if gid.startswith("imdb://"):
                            index[("imdb", gid[7:])] = suffix
                        elif gid.startswith("tmdb://") and gid[7:].isdigit():
                            index[("tmdb", int(gid[7:]))] = suffix
                        elif gid.startswith("tvdb://") and gid[7:].isdigit():
                            index[("tvdb", int(gid[7:]))] = suffix
    except requests.RequestException as exc:
        log.warning("Media server (%s) sync error: %s", ms_type, exc)
    except Exception as exc:
        log.warning("Unexpected media server (%s) error: %s", ms_type, exc)

    return index


def _match_media_server_suffix(review, ms_index):
    if not ms_index:
        return None
    imdb_id = imdb_id_from_url(review.get("imdb_url"))
    if imdb_id and ("imdb", imdb_id) in ms_index:
        return ms_index[("imdb", imdb_id)]
    if review.get("type") == "movie":
        tmdb_id = tmdb_id_from_url(review.get("letterboxd_url"))
        if tmdb_id and ("tmdb", tmdb_id) in ms_index:
            return ms_index[("tmdb", tmdb_id)]
    else:
        tvdb_id = tvdb_id_from_url(review.get("tvdb_url"))
        if tvdb_id and ("tvdb", tvdb_id) in ms_index:
            return ms_index[("tvdb", tvdb_id)]
    return None


def resolve_media_server_redirect(guardian_url, config):
    """On-demand resolver for /open_media -> redirects to exact Plex/Jellyfin/Emby item or search."""
    review = get_review(guardian_url)
    if not review:
        return None
    ms = config.get("media_server", {})
    ms_type = (ms.get("type") or "").strip().lower()
    public_base = get_media_server_public_url(config)
    if ms_type not in ("plex", "jellyfin", "emby") or not public_base:
        return None

    stored = (review.get("media_server_url") or "").strip()
    if stored:
        return _compose_media_url(public_base, ms_type, stored, review.get("title", ""))

    ms_index = _fetch_media_server_index(config)
    suffix = _match_media_server_suffix(review, ms_index)
    if suffix:
        with get_db() as conn:
            conn.execute(
                "UPDATE reviews SET media_server_url = ? WHERE guardian_url = ?",
                (suffix, guardian_url),
            )
            conn.commit()
    return _compose_media_url(public_base, ms_type, suffix, review.get("title", ""))


def enrich_reviews_for_ui(reviews, config):
    """Attach computed UI links, badges, and trailer metadata to each review row."""
    for item in reviews:
        item["arr_link"] = build_arr_link(item, config)
        item["media_link"] = build_media_server_link(item, config)
        item["library_badge"] = format_library_badge(item)
        item["trailer_search_url"] = build_trailer_search_url(item)
        text = item.get("review_text") or ""
        item["needs_full_fetch"] = (not item.get("full_review_fetched")) and text.endswith("...")
    return reviews


# ==========================================
# 4. METADATA LOOKUP, LIBRARY SYNC & *ARR ACTIONS
# ==========================================
def resolve_arr_redirect_url(guardian_url, config):
    """On-demand resolver for /open_arr when arr_slug wasn't cached yet."""
    review = get_review(guardian_url)
    if not review:
        return None

    media_type = review.get("type", "movie")
    service = _service_for_type(media_type)
    public_base = get_arr_public_url(service, config)
    if not public_base:
        return None

    route = "movie" if media_type == "movie" else "series"
    existing_slug = (review.get("arr_slug") or "").strip()
    if not existing_slug and media_type == "movie":
        tmdb_id = tmdb_id_from_url(review.get("letterboxd_url"))
        if tmdb_id:
            existing_slug = str(tmdb_id)

    if existing_slug and review.get("status") == "synced":
        return f"{public_base}/{route}/{urllib.parse.quote(existing_slug)}"

    api_base, api_key = get_arr_api_base(service, config)
    if api_base and api_key:
        endpoint = "movie" if media_type == "movie" else "series"
        imdb_id = imdb_id_from_url(review.get("imdb_url"))
        tmdb_id = tmdb_id_from_url(review.get("letterboxd_url"))
        tvdb_id = tvdb_id_from_url(review.get("tvdb_url"))
        target_norm = _normalise_title(clean_title_for_search(review.get("title", "")))

        try:
            res = requests.get(
                f"{api_base}/api/v3/{endpoint}",
                headers={"X-Api-Key": api_key},
                timeout=10,
            )
            if res.status_code == 200:
                matched = None
                for entry in res.json():
                    if imdb_id and entry.get("imdbId") == imdb_id:
                        matched = entry
                        break
                    if media_type == "movie" and tmdb_id and entry.get("tmdbId") == tmdb_id:
                        matched = entry
                        break
                    if media_type == "tv" and tvdb_id and entry.get("tvdbId") == tvdb_id:
                        matched = entry
                        break
                    if target_norm and _normalise_title(entry.get("title", "")) == target_norm:
                        matched = entry

                if matched:
                    slug = _extract_arr_slug(matched, media_type)
                    lib_state, lib_detail = _extract_library_state(matched, media_type)
                    if slug:
                        with get_db() as conn:
                            if review.get("status") != "ignored":
                                conn.execute(
                                    """
                                    UPDATE reviews
                                    SET arr_slug = ?, status = 'synced', library_state = ?, library_detail = ?
                                    WHERE guardian_url = ?
                                    """,
                                    (slug, lib_state, lib_detail, guardian_url),
                                )
                            else:
                                conn.execute(
                                    "UPDATE reviews SET arr_slug = ? WHERE guardian_url = ?",
                                    (slug, guardian_url),
                                )
                            conn.commit()
                        return f"{public_base}/{route}/{urllib.parse.quote(slug)}"
        except requests.RequestException as exc:
            log.warning("Open in %s lookup error: %s", service, exc)

    term = _build_arr_search_term(review)
    return f"{public_base}/add/new?term={urllib.parse.quote(term)}"


def _lookup_arr_item(media_type, clean_title, config, year=None, imdb_id=None):
    """Query Radarr/Sonarr /lookup endpoint using exact IMDb ID first, then fuzzy title."""
    service = _service_for_type(media_type)
    api_base, api_key = get_arr_api_base(service, config)
    if not (api_base and api_key):
        return None, 0.0, None

    endpoint = "movie" if media_type == "movie" else "series"
    headers = {"X-Api-Key": api_key}

    if imdb_id:
        res = requests.get(
            f"{api_base}/api/v3/{endpoint}/lookup",
            params={"term": f"imdb:{imdb_id}"},
            headers=headers,
            timeout=15,
        )
        if res.status_code == 200:
            items = res.json() or []
            if items and items[0].get("imdbId") == imdb_id:
                return items[0], 1.0, api_base

    res = requests.get(
        f"{api_base}/api/v3/{endpoint}/lookup",
        params={"term": clean_title},
        headers=headers,
        timeout=15,
    )
    if res.status_code != 200:
        log.warning("%s lookup failed: HTTP %s", service.capitalize(), res.status_code)
        return None, 0.0, api_base

    items = res.json() or []
    if not items:
        return None, 0.0, api_base

    match_year = year if media_type == "movie" else None
    best, score = select_best_match(items, clean_title, match_year, config)
    return best, score, api_base


def resolve_external_links(title, media_type, config, year=None, imdb_id=None):
    """Resolve direct IMDb, Letterboxd, TVDb, poster, trailer ID, and *arr slug metadata."""
    clean_title = clean_title_for_search(title)
    links = {
        "imdb": (
            f"https://www.imdb.com/title/{imdb_id}/"
            if imdb_id
            else f"https://www.imdb.com/find?q={urllib.parse.quote(clean_title)}"
        ),
        "letterboxd": None,
        "tvdb": None,
        "poster": None,
        "arr_slug": None,
        "trailer_id": None,
    }

    service = _service_for_type(media_type)
    api_base, _ = get_arr_api_base(service, config)
    if not api_base:
        return links

    try:
        matched, _score, base_url = _lookup_arr_item(
            media_type, clean_title, config, year=year, imdb_id=imdb_id
        )
        if matched:
            found_imdb = matched.get("imdbId")
            if found_imdb:
                links["imdb"] = f"https://www.imdb.com/title/{found_imdb}/"
            if media_type == "movie" and matched.get("tmdbId"):
                links["letterboxd"] = f"https://letterboxd.com/tmdb/{matched['tmdbId']}/"
            elif media_type == "tv" and matched.get("tvdbId"):
                links["tvdb"] = f"https://www.thetvdb.com/?tab=series&id={matched['tvdbId']}"

            links["poster"] = _extract_poster_url(matched, base_url)
            links["arr_slug"] = _extract_arr_slug(matched, media_type)
            links["trailer_id"] = _clean_youtube_id(matched.get("youTubeTrailerId"))
    except requests.RequestException as exc:
        log.warning("%s lookup error: %s", service.capitalize(), exc)
    except Exception as exc:
        log.warning("Unexpected %s metadata error: %s", service.capitalize(), exc)

    return links


def resolve_trailer_info(guardian_url, config):
    """Resolve YouTube trailer embed/watch/search info for a review."""
    review = get_review(guardian_url)
    if not review:
        return {"ok": False, "error": "Review not found."}

    search_url = build_trailer_search_url(review)
    yt_id = _clean_youtube_id(review.get("trailer_id"))

    if not yt_id:
        year = (review.get("date") or "")[:4] or None
        ext = resolve_external_links(
            review.get("title", ""),
            review.get("type", "movie"),
            config,
            year=year,
            imdb_id=imdb_id_from_url(review.get("imdb_url")),
        )
        yt_id = ext.get("trailer_id")
        if yt_id:
            save_trailer_id(guardian_url, yt_id)

    return {
        "ok": True,
        "title": review.get("title", ""),
        "youtube_id": yt_id,
        "embed_url": f"https://www.youtube-nocookie.com/embed/{yt_id}?autoplay=1" if yt_id else None,
        "watch_url": f"https://www.youtube.com/watch?v={yt_id}" if yt_id else None,
        "search_url": search_url,
    }


def backfill_missing_metadata(config, limit=20):
    """Gradually backfill missing posters, external links, trailers, and *arr slugs."""
    if not _backfill_lock.acquire(blocking=False):
        return 0
    try:
        return _backfill_missing_metadata(config, limit)
    finally:
        _backfill_lock.release()


def _prefer_imdb_url(new_url, old_url):
    if new_url and "/title/tt" in new_url:
        return new_url
    if old_url and "/title/tt" in old_url:
        return old_url
    return new_url or old_url


def _backfill_missing_metadata(config, limit=20):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT guardian_url, title, type, date, imdb_url
            FROM reviews
            WHERE ((letterboxd_url IS NULL AND type = 'movie')
               OR (tvdb_url IS NULL AND type = 'tv')
               OR (poster_url IS NULL)
               OR (arr_slug IS NULL))
              AND metadata_attempts < 3
            ORDER BY date DESC
            LIMIT ?
            """,
            (limit,),
        )
        to_fix = cursor.fetchall()
        if not to_fix:
            return 0

        fixed_count = 0
        for idx, (g_url, title, m_type, r_date, old_imdb_url) in enumerate(to_fix):
            try:
                year = r_date[:4] if r_date else None
                ext = resolve_external_links(
                    title, m_type, config, year=year, imdb_id=imdb_id_from_url(old_imdb_url)
                )
                has_new = bool(
                    ext["poster"]
                    or ext["arr_slug"]
                    or (m_type == "movie" and ext["letterboxd"])
                    or (m_type == "tv" and ext["tvdb"])
                )

                best_imdb = _prefer_imdb_url(ext["imdb"], old_imdb_url)
                cursor.execute(
                    """
                    UPDATE reviews
                    SET imdb_url = ?,
                        letterboxd_url = COALESCE(?, letterboxd_url),
                        tvdb_url = COALESCE(?, tvdb_url),
                        poster_url = COALESCE(?, poster_url),
                        arr_slug = COALESCE(?, arr_slug),
                        trailer_id = COALESCE(?, trailer_id),
                        metadata_attempts = metadata_attempts + 1
                    WHERE guardian_url = ?
                    """,
                    (
                        best_imdb,
                        ext["letterboxd"],
                        ext["tvdb"],
                        ext["poster"],
                        ext["arr_slug"],
                        ext["trailer_id"],
                        g_url,
                    ),
                )
                if has_new:
                    fixed_count += 1
                if (idx + 1) % 5 == 0:
                    conn.commit()
            except Exception as exc:
                log.warning("Backfill: error on '%s': %s", title, exc)

        conn.commit()

    log.info("Backfill: complete, enriched metadata for %d item(s)", fixed_count)
    return fixed_count


def sync_existing_library(config):
    """Two-way library reconciliation + rich availability + Plex/Jellyfin/Emby deep-link sync."""
    radarr_by_imdb, radarr_by_tmdb = {}, {}
    sonarr_by_imdb, sonarr_by_tvdb = {}, {}
    radarr_ok = False
    sonarr_ok = False

    radarr_base, radarr_key = get_arr_api_base("radarr", config)
    if radarr_base and radarr_key:
        try:
            res = requests.get(
                f"{radarr_base}/api/v3/movie",
                headers={"X-Api-Key": radarr_key},
                timeout=15,
            )
            if res.status_code == 200:
                radarr_ok = True
                for movie in res.json():
                    meta = {
                        "slug": _extract_arr_slug(movie, "movie"),
                        "state": _extract_library_state(movie, "movie"),
                        "trailer_id": _clean_youtube_id(movie.get("youTubeTrailerId")),
                    }
                    if movie.get("imdbId"):
                        radarr_by_imdb[movie["imdbId"]] = meta
                    if movie.get("tmdbId"):
                        radarr_by_tmdb[int(movie["tmdbId"])] = meta
            else:
                log.warning("Library sync: Radarr responded HTTP %s", res.status_code)
        except requests.RequestException as exc:
            log.warning("Library sync: Radarr connection error: %s", exc)

    sonarr_base, sonarr_key = get_arr_api_base("sonarr", config)
    if sonarr_base and sonarr_key:
        try:
            res = requests.get(
                f"{sonarr_base}/api/v3/series",
                headers={"X-Api-Key": sonarr_key},
                timeout=15,
            )
            if res.status_code == 200:
                sonarr_ok = True
                for series in res.json():
                    meta = {
                        "slug": _extract_arr_slug(series, "tv"),
                        "state": _extract_library_state(series, "tv"),
                        "trailer_id": _clean_youtube_id(series.get("youTubeTrailerId")),
                    }
                    if series.get("imdbId"):
                        sonarr_by_imdb[series["imdbId"]] = meta
                    if series.get("tvdbId"):
                        sonarr_by_tvdb[int(series["tvdbId"])] = meta
            else:
                log.warning("Library sync: Sonarr responded HTTP %s", res.status_code)
        except requests.RequestException as exc:
            log.warning("Library sync: Sonarr connection error: %s", exc)

    ms_index = _fetch_media_server_index(config)

    if not radarr_ok and not sonarr_ok and not ms_index:
        return 0

    with get_db(row_factory=True) as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM reviews")
        rows = [dict(r) for r in cursor.fetchall()]

        updates = []
        for row in rows:
            g_url = row["guardian_url"]
            m_type = row["type"]
            current_status = row["status"]
            current_slug = row.get("arr_slug")
            current_state = row.get("library_state")
            current_detail = row.get("library_detail")
            current_trailer = row.get("trailer_id")
            current_ms_url = row.get("media_server_url")

            new_status = current_status
            new_slug = current_slug
            new_state = current_state
            new_detail = current_detail
            new_trailer = current_trailer
            new_ms_url = _match_media_server_suffix(row, ms_index) or current_ms_url

            imdb_id = imdb_id_from_url(row.get("imdb_url"))

            if m_type == "movie" and radarr_ok:
                tmdb_id = tmdb_id_from_url(row.get("letterboxd_url"))
                hit = radarr_by_imdb.get(imdb_id) if imdb_id else None
                if not hit and tmdb_id:
                    hit = radarr_by_tmdb.get(tmdb_id)
                if hit:
                    new_status = "ignored" if current_status == "ignored" else "synced"
                    new_slug = hit["slug"] or current_slug
                    new_state, new_detail = hit["state"]
                    new_trailer = hit["trailer_id"] or current_trailer
                else:
                    new_status = "ignored" if current_status == "ignored" else "new"
                    new_state, new_detail = None, None

            elif m_type != "movie" and sonarr_ok:
                tvdb_id = tvdb_id_from_url(row.get("tvdb_url"))
                hit = sonarr_by_imdb.get(imdb_id) if imdb_id else None
                if not hit and tvdb_id:
                    hit = sonarr_by_tvdb.get(tvdb_id)
                if hit:
                    new_status = "ignored" if current_status == "ignored" else "synced"
                    new_slug = hit["slug"] or current_slug
                    new_state, new_detail = hit["state"]
                    new_trailer = hit["trailer_id"] or current_trailer
                else:
                    new_status = "ignored" if current_status == "ignored" else "new"
                    new_state, new_detail = None, None

            if (
                new_status != current_status
                or new_slug != current_slug
                or new_state != current_state
                or new_detail != current_detail
                or new_trailer != current_trailer
                or new_ms_url != current_ms_url
            ):
                updates.append((
                    new_status,
                    new_slug,
                    new_state,
                    new_detail,
                    new_trailer,
                    new_ms_url,
                    g_url,
                ))

        if updates:
            cursor.executemany(
                """
                UPDATE reviews
                SET status = ?,
                    arr_slug = ?,
                    library_state = ?,
                    library_detail = ?,
                    trailer_id = ?,
                    media_server_url = ?
                WHERE guardian_url = ?
                """,
                updates,
            )
            conn.commit()

    log.info("Library sync: complete, updated %d item(s)", len(updates))
    return len(updates)


def get_arr_profiles(service, config):
    """Fetch quality profiles from Radarr or Sonarr."""
    api_base, api_key = get_arr_api_base(service, config)
    if not (api_base and api_key):
        return []
    try:
        res = requests.get(
            f"{api_base}/api/v3/qualityprofile",
            headers={"X-Api-Key": api_key},
            timeout=5,
        )
        if res.status_code == 200:
            return [{"id": p["id"], "name": p["name"]} for p in res.json()]
    except requests.RequestException as exc:
        log.debug("Could not load %s quality profiles: %s", service, exc)
    return []


def get_arr_root_folders(service, config):
    """Fetch configured root folders from Radarr or Sonarr."""
    api_base, api_key = get_arr_api_base(service, config)
    if not (api_base and api_key):
        return []
    try:
        res = requests.get(
            f"{api_base}/api/v3/rootfolder",
            headers={"X-Api-Key": api_key},
            timeout=5,
        )
        if res.status_code == 200:
            return [{"id": r.get("id"), "path": r["path"]} for r in res.json() if r.get("path")]
    except requests.RequestException as exc:
        log.debug("Could not load %s root folders: %s", service, exc)
    return []


def get_arr_add_options(media_type, config):
    """Return cached profiles, root folders, and defaults for the row-level Add Options popover."""
    service = _service_for_type(media_type)
    api_base, api_key = get_arr_api_base(service, config)
    svc_cfg = config.get(service, {})
    defaults = {
        "quality_profile_id": int(svc_cfg.get("quality_profile_id", 1)),
        "root_folder_path": svc_cfg.get("root_folder_path", ""),
        "search_on_add": bool(svc_cfg.get("search_on_add", True)),
        "monitor": "all",
        "minimum_availability": "released",
    }
    if not (api_base and api_key):
        return {
            "configured": False,
            "service": service,
            "profiles": [],
            "root_folders": [],
            "defaults": defaults,
        }

    cache_key = (service, api_base)
    now = time.time()
    if cache_key in _options_cache and now - _options_cache[cache_key][0] < _CACHE_TTL:
        cached = _options_cache[cache_key][1]
        return {
            "configured": True,
            "service": service,
            "profiles": cached["profiles"],
            "root_folders": cached["root_folders"],
            "defaults": defaults,
        }

    profiles = get_arr_profiles(service, config)
    folders = get_arr_root_folders(service, config)
    _options_cache[cache_key] = (now, {"profiles": profiles, "root_folders": folders})
    return {
        "configured": True,
        "service": service,
        "profiles": profiles,
        "root_folders": folders,
        "defaults": defaults,
    }


def get_radarr_profiles(config):
    return get_arr_profiles("radarr", config)


def get_sonarr_profiles(config):
    return get_arr_profiles("sonarr", config)


def test_arr_connection(service, url, api_key):
    """Round-trip Radarr/Sonarr /api/v3/system/status. Returns (ok, message)."""
    if not (url and api_key):
        return False, "URL and API key are required."
    base_url = url.strip().rstrip("/")
    try:
        res = requests.get(
            f"{base_url}/api/v3/system/status",
            headers={"X-Api-Key": api_key.strip()},
            timeout=8,
        )
        if res.status_code == 200:
            data = res.json()
            return (
                True,
                f"Connected to {data.get('instanceName', service.capitalize())} v{data.get('version', '?')}.",
            )
        if res.status_code == 401:
            return False, "Connection OK but API key was rejected (401)."
        return False, f"Server responded HTTP {res.status_code}."
    except requests.exceptions.ConnectionError:
        return False, "Could not connect (check URL/port/host reachability)."
    except Exception as exc:
        return False, f"Error: {exc}"


def test_guardian_connection(api_key):
    """Probe the Guardian Content API with a 1-item search. Returns (ok, message)."""
    if not api_key:
        return False, "API key is required."
    try:
        res = requests.get(
            "https://content.guardianapis.com/search",
            params={"api-key": api_key.strip(), "page-size": 1},
            timeout=8,
        )
        if res.status_code == 200:
            return True, "API key is valid."
        if res.status_code in (401, 403):
            return False, "API key was rejected."
        if res.status_code == 429:
            return False, "Rate limited (429) — key works but over quota."
        return False, f"Guardian responded HTTP {res.status_code}."
    except Exception as exc:
        return False, f"Error: {exc}"


def _get_arr_tag_map(service, config, force=False):
    api_base, api_key = get_arr_api_base(service, config)
    if not (api_base and api_key):
        return {}
    key = (service, api_base)
    now = time.time()
    if not force and key in _tag_cache and now - _tag_cache[key][0] < _CACHE_TTL:
        return _tag_cache[key][1]
    tagmap = {}
    try:
        res = requests.get(
            f"{api_base}/api/v3/tag",
            headers={"X-Api-Key": api_key},
            timeout=5,
        )
        if res.status_code == 200:
            tagmap = {t["label"].lower(): t["id"] for t in res.json() if t.get("label")}
            _tag_cache[key] = (now, tagmap)
    except requests.RequestException:
        pass
    return tagmap


def get_arr_tags(service, config):
    return sorted(_get_arr_tag_map(service, config).keys())


def build_dynamic_tag_labels(service, config, review_meta=None):
    """Combine configured base tags with optional dynamic critic & star tags."""
    base_raw = config.get(service, {}).get("tags", "") or ""
    labels = [lbl.strip() for lbl in base_raw.split(",") if lbl.strip()]
    if not review_meta:
        return ", ".join(labels)

    auto_cfg = config.get("auto_sync", {})
    if auto_cfg.get("tag_with_critic"):
        reviewer_name = review_meta.get("reviewer") or ""
        critic_slug = slugify_tag(reviewer_name)
        if critic_slug:
            labels.append(f"critic-{critic_slug}")

    if auto_cfg.get("tag_with_stars"):
        try:
            stars = int(review_meta.get("rating") or 0)
            if 1 <= stars <= 5:
                labels.append(f"guardian-{stars}star")
        except (TypeError, ValueError):
            pass

    # Deduplicate case-insensitively while preserving order
    seen = set()
    unique = []
    for lbl in labels:
        low = lbl.lower()
        if low not in seen:
            seen.add(low)
            unique.append(lbl)
    return ", ".join(unique)


def resolve_arr_tag_ids(service, config, labels_str):
    labels = [lbl.strip() for lbl in (labels_str or "").split(",") if lbl.strip()]
    if not labels:
        return []
    api_base, api_key = get_arr_api_base(service, config)
    if not (api_base and api_key):
        return []
    headers = {"X-Api-Key": api_key}
    existing = dict(_get_arr_tag_map(service, config))
    ids = []
    try:
        for label in labels:
            key = label.lower()
            if key in existing:
                ids.append(existing[key])
                continue
            created = requests.post(
                f"{api_base}/api/v3/tag",
                json={"label": label},
                headers=headers,
                timeout=5,
            )
            if created.status_code in (200, 201):
                new_id = created.json().get("id")
                if new_id is not None:
                    ids.append(new_id)
                    existing[key] = new_id
                    cache_key = (service, api_base)
                    if cache_key in _tag_cache:
                        _tag_cache[cache_key][1][key] = new_id
            else:
                log.warning("Tags: %s tag '%s' create failed: HTTP %s", service, label, created.status_code)
    except requests.RequestException as exc:
        log.warning("Tags: %s tag resolution error: %s", service, exc)
    return ids


def parse_arr_error(res):
    try:
        data = res.json()
        if isinstance(data, list) and data:
            raw_msg = data[0].get("errorMessage", "Unknown error")
        elif isinstance(data, dict):
            raw_msg = data.get("message") or str(data)
        else:
            raw_msg = str(data)

        if "exist" in raw_msg.lower():
            return True, "Already in library"
        return False, f"Failed: {raw_msg}"
    except ValueError:
        return False, f"Failed: HTTP {res.status_code}"


def add_item_to_arr(media_type, title, config, year=None, imdb_id=None, overrides=None, review_meta=None):
    """Add a movie (Radarr) or series (Sonarr). Returns (ok, message, arr_slug)."""
    service = _service_for_type(media_type)
    service_name = "Radarr" if media_type == "movie" else "Sonarr"
    api_base, api_key = get_arr_api_base(service, config)
    if not (api_base and api_key):
        return False, f"{service_name} is not configured", None

    overrides = overrides or {}
    clean_title = clean_title_for_search(title)
    headers = {"X-Api-Key": api_key}
    endpoint = "movie" if media_type == "movie" else "series"

    try:
        item = None
        if imdb_id:
            res = requests.get(
                f"{api_base}/api/v3/{endpoint}/lookup",
                params={"term": f"imdb:{imdb_id}"},
                headers=headers,
                timeout=15,
            )
            if res.status_code == 200:
                found = res.json() or []
                if found and found[0].get("imdbId") == imdb_id:
                    item = found[0]
                    log.debug("%s add: exact IMDb match for '%s' [%s]", service_name, title, imdb_id)

        if item is None:
            res = requests.get(
                f"{api_base}/api/v3/{endpoint}/lookup",
                params={"term": clean_title},
                headers=headers,
                timeout=15,
            )
            if res.status_code != 200:
                return False, f"Lookup failed (HTTP {res.status_code})", None
            candidates = res.json() or []
            if not candidates:
                provider = "TMDB" if media_type == "movie" else "TVDB"
                return False, f"Not found in {provider}", None

            match_year = year if media_type == "movie" else None
            item, score = select_best_match(candidates, clean_title, match_year, config)
            min_score = config.get("matching", {}).get("min_score", 0.55)
            if score < min_score:
                return (
                    False,
                    f"No confident match (best: '{item.get('title')}' {item.get('year', '')})",
                    None,
                )

        slug = _extract_arr_slug(item, media_type)
        svc_cfg = config[service]

        profile_id = int(overrides.get("quality_profile_id") or svc_cfg["quality_profile_id"])
        root_folder = (overrides.get("root_folder_path") or svc_cfg["root_folder_path"]).strip()
        search_now = (
            bool(overrides["search_on_add"])
            if "search_on_add" in overrides and overrides["search_on_add"] is not None
            else bool(svc_cfg.get("search_on_add", True))
        )

        combined_tags = build_dynamic_tag_labels(service, config, review_meta=review_meta)
        tag_ids = resolve_arr_tag_ids(service, config, combined_tags)

        if media_type == "movie":
            min_avail = overrides.get("minimum_availability") or "released"
            if min_avail not in ("announced", "inCinemas", "released"):
                min_avail = "released"
            payload = {
                "title": item["title"],
                "tmdbId": item["tmdbId"],
                "qualityProfileId": profile_id,
                "rootFolderPath": root_folder,
                "minimumAvailability": min_avail,
                "tags": tag_ids,
                "monitored": True,
                "addOptions": {"searchForMovie": search_now},
            }
        else:
            monitor_mode = overrides.get("monitor") or "all"
            valid_monitors = {
                "all", "future", "missing", "existing",
                "firstSeason", "latestSeason", "pilot", "none",
            }
            if monitor_mode not in valid_monitors:
                monitor_mode = "all"
            payload = {
                "title": item["title"],
                "tvdbId": item["tvdbId"],
                "qualityProfileId": profile_id,
                "rootFolderPath": root_folder,
                "tags": tag_ids,
                "monitored": monitor_mode != "none",
                "seasonFolder": True,
                "languageProfileId": 1,
                "addOptions": {
                    "monitor": monitor_mode,
                    "searchForMissingEpisodes": search_now,
                },
            }

        post_res = requests.post(
            f"{api_base}/api/v3/{endpoint}",
            json=payload,
            headers=headers,
            timeout=15,
        )
        if post_res.status_code == 201:
            try:
                created_slug = _extract_arr_slug(post_res.json(), media_type)
                slug = created_slug or slug
            except ValueError:
                pass
            return True, "Added successfully", slug
        if post_res.status_code == 400:
            ok, msg = parse_arr_error(post_res)
            return ok, msg, (slug if ok else None)
        return False, f"Failed: HTTP {post_res.status_code}", None
    except Exception as exc:
        return False, f"Error: {exc}", None


def add_to_radarr(title, config, year=None, imdb_id=None):
    ok, msg, _slug = add_item_to_arr("movie", title, config, year=year, imdb_id=imdb_id)
    return ok, msg


def add_to_sonarr(title, config, year=None, imdb_id=None):
    ok, msg, _slug = add_item_to_arr("tv", title, config, year=year, imdb_id=imdb_id)
    return ok, msg


# ==========================================
# 5. FIX MATCH CANDIDATES
# ==========================================
def get_match_candidates(config, media_type, term):
    """Query Radarr/Sonarr lookup for user-selectable match candidates."""
    service = _service_for_type(media_type)
    api_base, api_key = get_arr_api_base(service, config)
    if not (api_base and api_key):
        return None, f"{service.capitalize()} is not configured."

    endpoint = "movie" if media_type == "movie" else "series"
    try:
        res = requests.get(
            f"{api_base}/api/v3/{endpoint}/lookup",
            params={"term": term},
            headers={"X-Api-Key": api_key},
            timeout=15,
        )
        if res.status_code != 200:
            return None, f"{service.capitalize()} lookup failed: HTTP {res.status_code}"

        candidates = []
        for item in res.json()[:10]:
            candidates.append({
                "title": item.get("title"),
                "year": item.get("year"),
                "imdbId": item.get("imdbId"),
                "tmdbId": item.get("tmdbId"),
                "tvdbId": item.get("tvdbId"),
                "titleSlug": _extract_arr_slug(item, media_type),
                "trailerId": _clean_youtube_id(item.get("youTubeTrailerId")),
                "poster": _extract_poster_url(item, api_base),
                "overview": (item.get("overview") or "")[:180],
            })
        return candidates, None
    except Exception as exc:
        return None, f"{service.capitalize()} lookup error: {exc}"


def apply_match_fix(guardian_url, media_type, candidate):
    """Update a cached review's type, external links, poster, trailer, and *arr slug."""
    imdb_id = candidate.get("imdbId")
    tmdb_id = candidate.get("tmdbId")
    tvdb_id = candidate.get("tvdbId")
    arr_slug = candidate.get("titleSlug") or (str(tmdb_id) if media_type == "movie" and tmdb_id else None)
    trailer_id = _clean_youtube_id(candidate.get("trailerId"))

    imdb_url = f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else None
    letterboxd = f"https://letterboxd.com/tmdb/{tmdb_id}/" if (media_type == "movie" and tmdb_id) else None
    tvdb_url = f"https://www.thetvdb.com/?tab=series&id={tvdb_id}" if (media_type == "tv" and tvdb_id) else None

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE reviews
            SET type = ?,
                imdb_url = COALESCE(?, imdb_url),
                letterboxd_url = ?,
                tvdb_url = ?,
                poster_url = ?,
                arr_slug = ?,
                trailer_id = COALESCE(?, trailer_id),
                media_server_url = NULL,
                metadata_attempts = 3
            WHERE guardian_url = ?
            """,
            (
                media_type,
                imdb_url,
                letterboxd,
                tvdb_url,
                candidate.get("poster"),
                arr_slug,
                trailer_id,
                guardian_url,
            ),
        )
        changed = cur.rowcount
        conn.commit()

    log.info(
        "Fix match: '%s' (%s, %s) applied to %s",
        candidate.get("title"),
        candidate.get("year"),
        media_type,
        guardian_url,
    )
    return changed > 0


# ==========================================
# 6. NOTIFICATIONS (via Apprise)
# ==========================================
def get_notification_urls(config):
    raw = config.get("notifications", {}).get("urls") or ""
    return [u.strip() for u in raw.splitlines() if u.strip() and not u.strip().startswith("#")]


def suggest_gotify_scheme_fix(urls):
    for u in urls:
        if not u.lower().startswith("gotify://"):
            continue
        rest = u[len("gotify://"):]
        host = rest.split("/", 1)[0]
        if not host:
            continue
        try:
            res = requests.get(f"http://{host}/version", timeout=5, allow_redirects=False)
            if res.status_code in (301, 302, 307, 308) and res.headers.get("Location", "").lower().startswith("https://"):
                return f"'{host}' redirects HTTP→HTTPS — use gotifys://{rest} (secure) instead of gotify://."
        except requests.exceptions.RequestException:
            try:
                if requests.get(f"https://{host}/version", timeout=5).status_code < 500:
                    return f"'{host}' only responds over HTTPS — use gotifys://{rest} instead of gotify://."
            except requests.exceptions.RequestException:
                pass
    return ""


def send_notification(config, title, body, notify_type="info"):
    notif = config.get("notifications", {})
    if not notif.get("enabled"):
        return False
    urls = get_notification_urls(config)
    if not urls:
        return False
    try:
        import apprise
    except ImportError:
        log.warning("Notifications: skipped, 'apprise' is not installed")
        return False
    try:
        asset = apprise.AppriseAsset(
            app_id="guARRdian",
            app_desc="guARRdian",
            app_url="https://github.com/Helico-Pter/guarrdian",
        )
        apobj = apprise.Apprise(asset=asset)
        added = sum(1 for u in urls if apobj.add(u))
        if not added:
            log.warning("Notifications: skipped, no valid Apprise URLs could be parsed")
            return False
        ntype = {
            "info": apprise.NotifyType.INFO,
            "success": apprise.NotifyType.SUCCESS,
            "warning": apprise.NotifyType.WARNING,
            "failure": apprise.NotifyType.FAILURE,
        }.get(notify_type, apprise.NotifyType.INFO)
        return bool(apobj.notify(title=title, body=body, notify_type=ntype))
    except Exception as exc:
        log.error("Notifications: send error: %s", exc)
        return False


def notify_async(config, title, body, notify_type="info"):
    if not config.get("notifications", {}).get("enabled"):
        return
    threading.Thread(
        target=send_notification,
        args=(config, title, body, notify_type),
        daemon=True,
    ).start()


def format_notify_line(icon, review, extra=""):
    rating = int(review.get("rating") or 0)
    line = f"{icon} {review.get('title', 'Unknown')}"
    if rating:
        line += f" {'★' * rating}"
    if extra:
        line += f" {extra}"
    sub = []
    if review.get("reviewer"):
        sub.append(f"by {review['reviewer']}")
    if review.get("date"):
        sub.append(str(review["date"]))
    if sub:
        line += f"\n   {' · '.join(sub)}"
    url = review.get("guardian_url", "")
    if url and not url.startswith("#"):
        line += f"\n   {url}"
    return line


def format_notify_body(lines):
    return "\n\n".join(lines)


# ==========================================
# 7. GUARDIAN API, FULL REVIEWS, AUTO-SYNC & FEEDS
# ==========================================
def parse_guardian_article(article, require_contributor=False):
    """Parse a Guardian Content API article into guARRdian's normalized review dict."""
    fields = article.get("fields", {})
    tags = article.get("tags", [])
    contributor = next((t for t in tags if t.get("type") == "contributor"), None)
    if require_contributor and not contributor:
        return None

    tag = contributor["id"] if contributor else None
    reviewer_name = (
        REVIEWERS.get(tag, {}).get("name")
        or (contributor["webTitle"] if contributor else "Guardian")
    )

    raw_rating = fields.get("starRating")
    try:
        rating_val = int(raw_rating) if raw_rating else 0
    except (TypeError, ValueError):
        rating_val = 0

    headline = fields.get("headline", "")
    match = re.search(r"^(.*?)(?:\s+review\b)", headline, re.IGNORECASE)
    title = match.group(1).strip() if match else headline.split(" – ")[0].split(" - ")[0].strip()

    media_type = "movie" if article.get("sectionId") == "film" else "tv"
    raw_date = article.get("webPublicationDate", "")
    pub_date = raw_date[:10] if raw_date else "1970-01-01"

    reviewer_image = REVIEWERS.get(tag, {}).get("img")
    if not reviewer_image and contributor:
        reviewer_image = contributor.get("bylineImageUrl") or fields.get("bylineImageUrl")
    if not reviewer_image:
        reviewer_image = (
            f"https://ui-avatars.com/api/?name={urllib.parse.quote(reviewer_name)}&background=0d6efd&color=fff"
        )

    full_text = _html_to_paragraphs(fields.get("body", ""), fields.get("bodyText", ""))
    if not full_text:
        full_text = "No review text available."

    return {
        "guardian_url": article.get("webUrl", "#"),
        "title": title,
        "type": media_type,
        "rating": rating_val,
        "reviewer": reviewer_name,
        "reviewer_tag": tag,
        "reviewer_image": reviewer_image,
        "date": pub_date,
        "review_text": full_text,
        "full_review_fetched": 1 if (fields.get("body") or fields.get("bodyText")) else 0,
        "imdb_id": extract_guardian_imdb_id(article),
    }


def fetch_full_review_text(guardian_url, config):
    """Fetch full Guardian article body on demand for legacy truncated rows and cache it."""
    review = get_review(guardian_url)
    if not review:
        return False, "Review not found."

    if review.get("full_review_fetched") and review.get("review_text"):
        return True, review["review_text"]

    api_key = (config.get("guardian", {}).get("api_key") or "").strip()
    if not api_key:
        return False, "Configure your Guardian API key first to load full review articles."

    match = _GUARDIAN_PATH_RE.match((guardian_url or "").strip())
    if not match:
        return False, "Unrecognized Guardian URL."

    path = match.group(1).split("?")[0].lstrip("/")
    try:
        res = requests.get(
            f"https://content.guardianapis.com/{path}",
            params={"api-key": api_key, "show-fields": "body,bodyText"},
            timeout=15,
        )
        if res.status_code != 200:
            return False, f"Guardian API responded HTTP {res.status_code}."
        content = res.json().get("response", {}).get("content", {})
        fields = content.get("fields", {})
        full_text = _html_to_paragraphs(fields.get("body", ""), fields.get("bodyText", ""))
        if not full_text:
            return False, "Full review body was empty."
        save_full_review_text(guardian_url, full_text)
        return True, full_text
    except Exception as exc:
        return False, f"Failed to fetch full review: {exc}"


def should_auto_sync_review(review, config):
    """Determine if a 'new' review qualifies under global or per-critic Auto-Sync rules."""
    auto_cfg = config.get("auto_sync", {})
    if not auto_cfg.get("enabled"):
        return False

    rating = int(review.get("rating") or 0)
    critic_rules = auto_cfg.get("critic_rules") or {}

    reviewer_tag = review.get("reviewer_tag")
    if not reviewer_tag and review.get("reviewer"):
        for known_tag, data in REVIEWERS.items():
            if data["name"].lower() in review["reviewer"].lower():
                reviewer_tag = known_tag
                break

    if reviewer_tag and reviewer_tag in critic_rules:
        return rating >= int(critic_rules[reviewer_tag])

    try:
        global_min = int(auto_cfg.get("min_stars", 5))
    except (TypeError, ValueError):
        global_min = 5

    if global_min <= 0:
        # 0 = "Per-critic rules only" mode
        return False
    return rating >= global_min


def process_auto_sync(config):
    """Automatically push newly cached reviews matching global or per-critic Auto-Sync rules."""
    if not config.get("auto_sync", {}).get("enabled"):
        return 0

    candidates = query_reviews(
        min_stars=1,
        status_mode="picker",
        hide_synced=True,
        per_page=200,
    )["reviews"]
    pending = [rev for rev in candidates if should_auto_sync_review(rev, config)]
    if not pending:
        return 0

    synced_count = 0
    added_titles = []
    failures = []
    for rev in pending:
        year = (rev.get("date") or "")[:4] or None
        known_imdb = imdb_id_from_url(rev.get("imdb_url"))
        ok, msg, slug = add_item_to_arr(
            rev["type"],
            rev["title"],
            config,
            year=year,
            imdb_id=known_imdb,
            review_meta=rev,
        )
        icon = "🎬" if rev["type"] == "movie" else "📺"
        if ok:
            mark_as_synced(rev["guardian_url"], arr_slug=slug, library_state="missing", library_detail="Requested")
            synced_count += 1
            added_titles.append(format_notify_line(icon, rev))
        else:
            failures.append(format_notify_line(icon, rev, extra=f"— {msg}"))

    notif = config.get("notifications", {})
    if added_titles and notif.get("on_add", True):
        send_notification(
            config,
            title=f"🛡️ Auto-synced {synced_count} title{'s' if synced_count != 1 else ''} to your library",
            body=format_notify_body(added_titles),
            notify_type="success",
        )
    if failures and notif.get("on_error", False):
        send_notification(
            config,
            title=f"🛡️ Auto-sync: {len(failures)} title{'s' if len(failures) != 1 else ''} failed",
            body=format_notify_body(failures),
            notify_type="warning",
        )
    return synced_count


def fetch_and_cache_reviews(config, selected_reviewer="all"):
    """Fetch rated film & TV reviews from The Guardian API and cache new items into SQLite."""
    api_key = (config.get("guardian", {}).get("api_key") or "").strip()
    if not api_key:
        return 0

    fetch_limit = config.get("guardian", {}).get("fetch_limit", 30)
    try:
        page_size = min(200, max(1, int(fetch_limit))) if selected_reviewer != "all" else 200
    except (TypeError, ValueError):
        page_size = 200

    params = {
        "api-key": api_key,
        "show-fields": "starRating,headline,byline,body,bodyText,bylineImageUrl",
        "show-tags": "contributor",
        "show-references": "imdb",
        "page-size": page_size,
        "section": "tv-and-radio|film",
        "star-rating": "1|2|3|4|5",
    }
    if selected_reviewer != "all":
        params["tag"] = selected_reviewer

    new_count = 0
    new_items = []

    try:
        res = requests.get("https://content.guardianapis.com/search", params=params, timeout=20)
        res.raise_for_status()
        payload = res.json()
        articles = payload.get("response", {}).get("results", [])

        with get_db() as conn:
            cursor = conn.cursor()
            for article in articles:
                parsed = parse_guardian_article(article, require_contributor=True)
                if not parsed or parsed["guardian_url"] == "#":
                    continue

                upsert_reviewer(
                    cursor,
                    parsed["reviewer_tag"],
                    parsed["reviewer"],
                    parsed["reviewer_image"],
                    parsed["date"],
                )

                imdb_link = (
                    f"https://www.imdb.com/title/{parsed['imdb_id']}/"
                    if parsed["imdb_id"]
                    else f"https://www.imdb.com/find?q={urllib.parse.quote(parsed['title'])}"
                )

                cursor.execute(
                    """
                    INSERT OR IGNORE INTO reviews
                    (guardian_url, title, type, rating, reviewer, date, imdb_url,
                     letterboxd_url, tvdb_url, poster_url, review_text, status,
                     reviewer_image, reviewer_tag, arr_slug, full_review_fetched)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, 'new', ?, ?, NULL, ?)
                    """,
                    (
                        parsed["guardian_url"],
                        parsed["title"],
                        parsed["type"],
                        parsed["rating"],
                        parsed["reviewer"],
                        parsed["date"],
                        imdb_link,
                        parsed["review_text"],
                        parsed["reviewer_image"],
                        parsed["reviewer_tag"],
                        parsed["full_review_fetched"],
                    ),
                )
                if cursor.rowcount > 0:
                    new_count += 1
                    new_items.append(parsed)

            refresh_reviewer_counts(cursor)
            conn.commit()
    except Exception as exc:
        log.error("Guardian fetch error: %s", exc)
        return 0

    if new_count > 0:
        if config.get("notifications", {}).get("on_new_reviews", False):
            shown = new_items[:8]
            lines = [format_notify_line("🎬" if i["type"] == "movie" else "📺", i) for i in shown]
            if new_count > len(shown):
                lines.append(f"…and {new_count - len(shown)} more")
            notify_async(
                config,
                title=f"🛡️ {new_count} new Guardian review{'s' if new_count != 1 else ''} found",
                body=format_notify_body(lines),
                notify_type="info",
            )
        process_auto_sync(config)
        threading.Thread(target=backfill_missing_metadata, args=(config, 20), daemon=True).start()

    sync_existing_library(config)
    return new_count


def guardian_search_reviews(config, query, limit=12):
    """Search across all rated Guardian film/TV reviews by headline phrase."""
    api_key = (config.get("guardian", {}).get("api_key") or "").strip()
    query = (query or "").strip()
    if not api_key or not query:
        return []

    def api_search(q_phrase, page_size):
        resp = requests.get(
            "https://content.guardianapis.com/search",
            params={
                "api-key": api_key,
                "q": q_phrase,
                "query-fields": "headline",
                "section": "tv-and-radio|film",
                "star-rating": "1|2|3|4|5",
                "show-fields": "starRating,headline,byline,body,bodyText,bylineImageUrl",
                "show-tags": "contributor",
                "show-references": "imdb",
                "order-by": "relevance",
                "page-size": page_size,
            },
            timeout=15,
        )
        resp.raise_for_status()
        results = resp.json().get("response", {}).get("results", [])
        return [r for r in (parse_guardian_article(a) for a in results) if r]

    try:
        merged, seen = [], set()
        for arm in (f'"{query} review"', f'"{query}"'):
            for item in api_search(arm, max(limit * 2, 20)):
                if item["guardian_url"] not in seen:
                    seen.add(item["guardian_url"])
                    merged.append(item)
        merged.sort(key=lambda r: r["date"], reverse=True)
        merged.sort(key=lambda r: title_similarity(query, r["title"]), reverse=True)
        return merged[:limit]
    except Exception as exc:
        log.error("Guardian search error: %s", exc)
        return []


def add_guardian_review(config, data, send_to_arr=False):
    """Cache an on-demand Guardian search result into SQLite and optionally push to *arr."""
    g_url = data.get("guardian_url")
    if not g_url or g_url == "#":
        return False, "Missing Guardian URL.", None

    title = data.get("title", "")
    media_type = data.get("type", "movie")
    year = (data.get("date") or "")[:4] or None
    imdb_id = data.get("imdb_id") or None

    ext = resolve_external_links(title, media_type, config, year=year, imdb_id=imdb_id)

    with get_db() as conn:
        cur = conn.cursor()
        upsert_reviewer(
            cur,
            data.get("reviewer_tag"),
            data.get("reviewer", "Guardian"),
            data.get("reviewer_image", ""),
            data.get("date", ""),
        )
        cur.execute("SELECT status, imdb_url FROM reviews WHERE guardian_url = ?", (g_url,))
        existing = cur.fetchone()
        already = existing is not None
        if not already:
            cur.execute(
                """
                INSERT INTO reviews
                (guardian_url, title, type, rating, reviewer, date, imdb_url, letterboxd_url,
                 tvdb_url, poster_url, review_text, status, reviewer_image, reviewer_tag,
                 metadata_attempts, arr_slug, trailer_id, full_review_fetched)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, 1, ?, ?, ?)
                """,
                (
                    g_url,
                    title,
                    media_type,
                    data.get("rating", 0),
                    data.get("reviewer", ""),
                    data.get("date", ""),
                    ext["imdb"],
                    ext["letterboxd"],
                    ext["tvdb"],
                    ext["poster"],
                    data.get("review_text", ""),
                    data.get("reviewer_image", ""),
                    data.get("reviewer_tag"),
                    ext["arr_slug"],
                    ext["trailer_id"],
                    1 if data.get("review_text") else 0,
                ),
            )
        else:
            best_imdb = _prefer_imdb_url(ext["imdb"], existing[1])
            cur.execute(
                """
                UPDATE reviews
                SET imdb_url = ?,
                    letterboxd_url = COALESCE(?, letterboxd_url),
                    tvdb_url = COALESCE(?, tvdb_url),
                    poster_url = COALESCE(?, poster_url),
                    arr_slug = COALESCE(?, arr_slug),
                    trailer_id = COALESCE(?, trailer_id)
                WHERE guardian_url = ?
                """,
                (
                    best_imdb,
                    ext["letterboxd"],
                    ext["tvdb"],
                    ext["poster"],
                    ext["arr_slug"],
                    ext["trailer_id"],
                    g_url,
                ),
            )
        refresh_reviewer_counts(cur)
        conn.commit()

    if not send_to_arr:
        msg = "Already in your list." if already else "Added to guARRdian."
        resulting_status = existing[0] if already else "new"
        return True, msg, resulting_status

    service_label = "Radarr" if media_type == "movie" else "Sonarr"
    known_imdb = imdb_id or imdb_id_from_url(ext["imdb"])
    ok, msg, slug = add_item_to_arr(
        media_type,
        title,
        config,
        year=year,
        imdb_id=known_imdb,
        review_meta=data,
    )
    icon = "🎬" if media_type == "movie" else "📺"
    notif = config.get("notifications", {})

    if ok:
        mark_as_synced(g_url, arr_slug=slug or ext["arr_slug"], library_state="missing", library_detail="Requested")
        if notif.get("on_add", True):
            notify_async(
                config,
                title=f"🛡️ Added 1 title to {service_label}",
                body=format_notify_line(icon, data),
                notify_type="success",
            )
        return True, f"Added to {service_label}.", "synced"

    if notif.get("on_error", False):
        notify_async(
            config,
            title=f"🛡️ Failed to add to {service_label}",
            body=format_notify_line(icon, data, extra=f"— {msg}"),
            notify_type="warning",
        )
    return False, f"{service_label}: {msg}", "new"


# ==========================================
# 8. CUSTOM IMPORT LIST JSON FEEDS
# ==========================================
def build_radarr_feed(min_stars=4, reviewer_tag="all", limit=100):
    """Build Radarr-compatible Custom List JSON array."""
    rows = query_feed_reviews("movie", min_stars=min_stars, reviewer_tag=reviewer_tag, limit=limit)
    feed = []
    seen = set()
    for row in rows:
        tmdb_id = tmdb_id_from_url(row.get("letterboxd_url"))
        imdb_id = imdb_id_from_url(row.get("imdb_url"))
        if not tmdb_id and not imdb_id:
            continue
        dedupe_key = tmdb_id or imdb_id
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        entry = {"title": clean_title_for_search(row.get("title", ""))}
        if tmdb_id:
            entry["tmdbId"] = tmdb_id
        if imdb_id:
            entry["imdbId"] = imdb_id
        feed.append(entry)
    return feed


def build_sonarr_feed(min_stars=4, reviewer_tag="all", limit=100):
    """Build Sonarr-compatible Custom List JSON array."""
    rows = query_feed_reviews("tv", min_stars=min_stars, reviewer_tag=reviewer_tag, limit=limit)
    feed = []
    seen = set()
    for row in rows:
        tvdb_id = tvdb_id_from_url(row.get("tvdb_url"))
        imdb_id = imdb_id_from_url(row.get("imdb_url"))
        if not tvdb_id:
            continue
        if tvdb_id in seen:
            continue
        seen.add(tvdb_id)
        entry = {
            "title": clean_title_for_search(row.get("title", "")),
            "tvdbId": tvdb_id,
        }
        if imdb_id:
            entry["imdbId"] = imdb_id
        feed.append(entry)
    return feed
