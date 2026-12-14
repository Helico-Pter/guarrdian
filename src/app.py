import argparse
import copy
import logging
import os
import secrets
import sys
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from flask import (  # noqa: E402
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)

from db import (  # noqa: E402
    CONFIG_FILE,
    DEFAULT_CONFIG,
    REVIEWERS,
    get_all_reviewers_flat,
    get_all_titles,
    get_db,
    get_fetch_interval_seconds,
    get_review,
    get_status_counts,
    get_ui_reviewers,
    init_db,
    load_config,
    mark_as_synced,
    query_reviews,
    reset_metadata_attempts,
    save_config,
    set_review_status,
    set_reviews_status,
)
from services import (  # noqa: E402
    add_guardian_review,
    add_item_to_arr,
    add_to_radarr,
    add_to_sonarr,
    apply_match_fix,
    backfill_missing_metadata,
    build_arr_link,
    build_media_server_link,
    build_radarr_feed,
    build_sonarr_feed,
    clean_title_for_search,
    enrich_reviews_for_ui,
    fetch_and_cache_reviews,
    fetch_full_review_text,
    format_library_badge,
    format_notify_body,
    format_notify_line,
    get_arr_add_options,
    get_arr_root_folders,
    get_arr_tags,
    get_match_candidates,
    get_notification_urls,
    get_radarr_profiles,
    get_sonarr_profiles,
    guardian_search_reviews,
    imdb_id_from_url,
    notify_async,
    process_auto_sync,
    resolve_arr_redirect_url,
    resolve_external_links,
    resolve_media_server_redirect,
    resolve_trailer_info,
    select_best_match,
    send_notification,
    suggest_gotify_scheme_fix,
    sync_existing_library,
    test_arr_connection,
    test_guardian_connection,
    test_media_server_connection,
)

# ==========================================
# 0. LOGGING & INITIALISATION
# ==========================================
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("guarrdian")
if LOG_LEVEL != "DEBUG":
    logging.getLogger("urllib3").setLevel(logging.WARNING)

LAST_FETCH_TIME = 0
_scheduler_started = False
_scheduler_lock = threading.Lock()

init_db()


def _safe_int(value, default, min_val=None, max_val=None):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    if min_val is not None:
        parsed = max(min_val, parsed)
    if max_val is not None:
        parsed = min(max_val, parsed)
    return parsed


def _compute_asset_version():
    mtimes = []
    for rel in ("style.css", "app.js"):
        full = os.path.join(BASE_DIR, "static", rel)
        if os.path.exists(full):
            mtimes.append(int(os.path.getmtime(full)))
    return str(max(mtimes)) if mtimes else "1"


ASSET_VERSION = _compute_asset_version()


# ==========================================
# 1. BACKGROUND FETCH SCHEDULER
# ==========================================
def _background_scheduler():
    global LAST_FETCH_TIME
    while True:
        try:
            interval = get_fetch_interval_seconds(load_config())
        except Exception:
            interval = 15 * 60
        time.sleep(interval)
        try:
            config = load_config()
            if not config["guardian"].get("api_key"):
                continue
            added = fetch_and_cache_reviews(config, "all")
            LAST_FETCH_TIME = time.time()
            log.info("Scheduler: background fetch complete, %d new review(s)", added)
        except Exception as exc:
            log.error("Scheduler: fetch error: %s", exc)


def start_background_scheduler():
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return
        _scheduler_started = True
    threading.Thread(target=_background_scheduler, daemon=True).start()
    minutes = get_fetch_interval_seconds(load_config()) // 60
    log.info("Scheduler: started (checking every %d min)", minutes)


# ==========================================
# 2. FLASK WEB APPLICATION
# ==========================================
app = Flask(
    __name__,
    static_folder=os.path.join(BASE_DIR, "static"),
    template_folder=os.path.join(BASE_DIR, "templates"),
)
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 31536000

AUTH_USER = os.environ.get("GUARRDIAN_USERNAME", "")
AUTH_PASS = os.environ.get("GUARRDIAN_PASSWORD", "")
AUTH_EXEMPT = {"/health"}
FEED_PATHS = {"/feed/radarr.json", "/feed/sonarr.json"}


@app.before_request
def _require_basic_auth():
    if request.path in AUTH_EXEMPT:
        return None

    # Allow token-authenticated Custom Import List polling even when Basic Auth is enabled
    if request.path in FEED_PATHS:
        cfg_token = (load_config().get("feeds", {}).get("token") or "").strip()
        req_token = (request.args.get("token") or "").strip()
        if cfg_token:
            if req_token and secrets.compare_digest(req_token, cfg_token):
                return None
            return Response("Invalid or missing feed token.", 401)
        if not (AUTH_USER and AUTH_PASS):
            return None

    if not (AUTH_USER and AUTH_PASS):
        return None

    auth = request.authorization
    user_ok = bool(auth and secrets.compare_digest(auth.username or "", AUTH_USER))
    pass_ok = bool(auth and secrets.compare_digest(auth.password or "", AUTH_PASS))
    if not (user_ok and pass_ok):
        return Response(
            "Authentication required.",
            401,
            {"WWW-Authenticate": 'Basic realm="guARRdian"'},
        )
    return None


@app.context_processor
def _inject_template_globals():
    try:
        counts = get_status_counts()
    except Exception:
        counts = {"new": 0, "synced": 0, "ignored": 0, "total": 0}
    return {
        "asset_version": ASSET_VERSION,
        "status_counts": counts,
        "page_data": {},
    }


@app.route("/health")
def health():
    try:
        counts = get_status_counts()
        db_ok = True
    except Exception:
        counts = {"new": 0, "synced": 0, "ignored": 0, "total": 0}
        db_ok = False
    last = int(LAST_FETCH_TIME) if LAST_FETCH_TIME else None
    return jsonify({
        "status": "ok" if db_ok else "degraded",
        "reviews": counts,
        "last_fetch_epoch": last,
        "last_fetch": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last)) if last else None,
        "scheduler_running": _scheduler_started,
    })


@app.route("/toggle_theme", methods=["POST"])
def toggle_theme():
    config = load_config()
    current = config["ui"].get("theme", "dark")
    if current in ("retro90s", "guardian"):
        next_theme = "light"
    else:
        next_theme = "light" if current == "dark" else "dark"
    config["ui"]["theme"] = next_theme
    save_config(config)
    return redirect(request.referrer or url_for("index"))


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(
        os.path.join(app.static_folder, "favicons"),
        "favicon.ico",
        mimetype="image/vnd.microsoft.icon",
    )


@app.route("/apple-touch-icon.png")
def apple_touch_icon():
    return send_from_directory(
        os.path.join(app.static_folder, "favicons"),
        "apple-touch-icon.png",
        mimetype="image/png",
    )


@app.route("/open_arr")
def open_arr():
    """Resolve and redirect directly to an item's page in Radarr or Sonarr."""
    guardian_url = request.args.get("url", "").strip()
    if not guardian_url:
        abort(400)
    config = load_config()
    target = resolve_arr_redirect_url(guardian_url, config)
    if not target:
        abort(404)
    return redirect(target)


@app.route("/open_media")
def open_media():
    """Resolve and redirect directly to an item's page in Plex, Jellyfin, or Emby."""
    guardian_url = request.args.get("url", "").strip()
    if not guardian_url:
        abort(400)
    config = load_config()
    target = resolve_media_server_redirect(guardian_url, config)
    if not target:
        abort(404)
    return redirect(target)


# ==========================================
# 2b. CUSTOM IMPORT LIST JSON FEEDS
# ==========================================
@app.route("/feed/radarr.json")
def feed_radarr():
    config = load_config()
    default_stars = config.get("feeds", {}).get("default_min_stars", 4)
    min_stars = _safe_int(request.args.get("min_stars"), default_stars, min_val=1, max_val=5)
    reviewer = request.args.get("reviewer", "all").strip() or "all"
    limit = _safe_int(request.args.get("limit"), 100, min_val=1, max_val=500)
    return jsonify(build_radarr_feed(min_stars=min_stars, reviewer_tag=reviewer, limit=limit))


@app.route("/feed/sonarr.json")
def feed_sonarr():
    config = load_config()
    default_stars = config.get("feeds", {}).get("default_min_stars", 4)
    min_stars = _safe_int(request.args.get("min_stars"), default_stars, min_val=1, max_val=5)
    reviewer = request.args.get("reviewer", "all").strip() or "all"
    limit = _safe_int(request.args.get("limit"), 100, min_val=1, max_val=500)
    return jsonify(build_sonarr_feed(min_stars=min_stars, reviewer_tag=reviewer, limit=limit))


# ==========================================
# 2c. REVIEW VIEWS
# ==========================================
def _render_review_list(view, status_mode, config, default_min_stars, sync_results=None, fetch_msg=""):
    min_stars = _safe_int(request.args.get("min_stars"), default_min_stars, min_val=1, max_val=5)
    selected_reviewer = request.args.get("reviewer", "all")
    selected_media_type = request.args.get("media_type", "all")
    search_query = request.args.get("q", "").strip()
    page = _safe_int(request.args.get("page"), 1, min_val=1)
    per_page = 10

    hide_synced = config["ui"].get("hide_synced", False) if status_mode == "picker" else False
    data = query_reviews(
        min_stars=min_stars,
        reviewer_tag=selected_reviewer,
        media_type=selected_media_type,
        status_mode=status_mode,
        hide_synced=hide_synced,
        page=page,
        per_page=per_page,
        search=search_query,
    )
    total_count = data["total"]
    total_pages = max(1, (total_count + per_page - 1) // per_page) if total_count else 0
    if total_pages and page > total_pages:
        page = total_pages
        data = query_reviews(
            min_stars=min_stars,
            reviewer_tag=selected_reviewer,
            media_type=selected_media_type,
            status_mode=status_mode,
            hide_synced=hide_synced,
            page=page,
            per_page=per_page,
            search=search_query,
        )

    reviews = enrich_reviews_for_ui(data["reviews"], config)
    all_titles = get_all_titles(status_mode=status_mode)

    return render_template(
        "reviews.html",
        view=view,
        config=config,
        reviews=reviews,
        ui_reviewers=get_ui_reviewers(),
        sync_results=sync_results or [],
        fetch_msg=fetch_msg,
        selected_reviewer=selected_reviewer,
        selected_media_type=selected_media_type,
        search_query=search_query,
        min_stars=min_stars,
        page=page,
        total_pages=total_pages,
        total_count=total_count,
        page_data={
            "view": view,
            "allTitles": all_titles,
            "searchQuery": search_query,
        },
    )


@app.route("/", methods=["GET", "POST"])
def index():
    global LAST_FETCH_TIME
    config = load_config()
    sync_results = []
    fetch_msg = ""

    now = time.time()
    if now - LAST_FETCH_TIME > get_fetch_interval_seconds(config):
        threading.Thread(target=fetch_and_cache_reviews, args=(config, "all"), daemon=True).start()
        LAST_FETCH_TIME = now
    else:
        threading.Thread(target=backfill_missing_metadata, args=(config, 20), daemon=True).start()

    if request.method == "POST":
        ignore_single = request.form.get("ignore_single", "").strip()
        action = request.form.get("action", "")

        if ignore_single:
            set_review_status(ignore_single, "ignored")
            fetch_msg = "✓ Review ignored."

        elif action == "force_fetch":
            added = fetch_and_cache_reviews(config, "all")
            fetch_msg = f"✓ Found {added} new review{'s' if added != 1 else ''}."
            LAST_FETCH_TIME = time.time()

        elif action == "force_sync":
            updated = sync_existing_library(config)
            fetch_msg = f"✓ Library sync complete ({updated} updated)."

        elif action == "refresh_metadata":
            count = reset_metadata_attempts()
            threading.Thread(target=backfill_missing_metadata, args=(config, 500), daemon=True).start()
            fetch_msg = f"✓ Re-fetching metadata for {count} item(s) in the background."

        elif action == "sync":
            selected_items = request.form.getlist("selected_items")
            added_titles = []
            failures = []
            for raw in selected_items:
                parts = raw.split(":::", 2)
                if len(parts) != 3:
                    continue
                guardian_url, media_type, title = parts
                review = get_review(guardian_url) or {
                    "title": title,
                    "guardian_url": guardian_url,
                    "type": media_type,
                }
                year = (review.get("date") or "")[:4] or None
                known_imdb = imdb_id_from_url(review.get("imdb_url"))

                success, msg, slug = add_item_to_arr(
                    review.get("type", media_type),
                    review.get("title", title),
                    config,
                    year=year,
                    imdb_id=known_imdb,
                    review_meta=review,
                )
                icon = "🎬" if review.get("type", media_type) == "movie" else "📺"
                if success:
                    mark_as_synced(
                        guardian_url,
                        arr_slug=slug,
                        library_state="missing",
                        library_detail="Requested",
                    )
                    added_titles.append(format_notify_line(icon, review))
                else:
                    failures.append(format_notify_line(icon, review, extra=f"— {msg}"))
                sync_results.append({"title": title, "type": media_type, "status": msg})

            notif = config.get("notifications", {})
            if added_titles and notif.get("on_add", True):
                count = len(added_titles)
                notify_async(
                    config,
                    title=f"🛡️ Added {count} title{'s' if count != 1 else ''} to your library",
                    body=format_notify_body(added_titles),
                    notify_type="success",
                )
            if failures and notif.get("on_error", False):
                count = len(failures)
                notify_async(
                    config,
                    title=f"🛡️ {count} title{'s' if count != 1 else ''} failed to add",
                    body=format_notify_body(failures),
                    notify_type="warning",
                )

        elif action == "ignore":
            urls = [item.split(":::", 2)[0] for item in request.form.getlist("selected_items")]
            ignored_n = set_reviews_status(urls, "ignored")
            fetch_msg = f"✓ Ignored {ignored_n} review{'s' if ignored_n != 1 else ''}."

    return _render_review_list(
        "home",
        "picker",
        config,
        default_min_stars=3,
        sync_results=sync_results,
        fetch_msg=fetch_msg,
    )


@app.route("/history")
def history():
    config = load_config()
    return _render_review_list("history", "synced", config, default_min_stars=1)


@app.route("/ignored", methods=["GET", "POST"])
def ignored():
    config = load_config()
    fetch_msg = ""
    if request.method == "POST":
        unignore_single = request.form.get("unignore_single", "").strip()
        action = request.form.get("action", "")
        if unignore_single:
            set_review_status(unignore_single, "new")
            fetch_msg = "✓ Review restored to Review Picker."
        elif action == "unignore":
            urls = [item.split(":::", 2)[0] for item in request.form.getlist("selected_items")]
            restored_n = set_reviews_status(urls, "new")
            fetch_msg = f"✓ Restored {restored_n} review{'s' if restored_n != 1 else ''}."
    return _render_review_list("ignored", "ignored", config, default_min_stars=1, fetch_msg=fetch_msg)


# ==========================================
# 2d. SETTINGS VIEW
# ==========================================
def _apply_settings_form(config, form):
    """Copy submitted settings form fields into config dictionary."""
    config["guardian"]["api_key"] = form.get("guardian_api_key", "").strip()
    config["guardian"]["fetch_limit"] = _safe_int(form.get("guardian_fetch_limit"), 30, min_val=1, max_val=200)
    config["guardian"]["fetch_interval_minutes"] = _safe_int(
        form.get("guardian_fetch_interval_minutes"), 15, min_val=1
    )

    config["ui"]["theme"] = form.get("ui_theme", "dark")
    config["ui"]["hide_synced"] = form.get("ui_hide_synced") == "1"

    config["auto_sync"]["enabled"] = form.get("auto_sync_enabled") == "1"
    config["auto_sync"]["min_stars"] = _safe_int(form.get("auto_sync_min_stars"), 5, min_val=0, max_val=5)
    config["auto_sync"]["tag_with_critic"] = form.get("auto_sync_tag_with_critic") == "1"
    config["auto_sync"]["tag_with_stars"] = form.get("auto_sync_tag_with_stars") == "1"

    rule_tags = form.getlist("critic_rule_tag")
    rule_stars = form.getlist("critic_rule_stars")
    critic_rules = {}
    for r_tag, r_star in zip(rule_tags, rule_stars):
        r_tag = (r_tag or "").strip()
        if r_tag:
            critic_rules[r_tag] = _safe_int(r_star, 4, min_val=1, max_val=5)
    config["auto_sync"]["critic_rules"] = critic_rules

    for svc in ("radarr", "sonarr"):
        config[svc]["url"] = form.get(f"{svc}_url", "").strip()
        config[svc]["external_url"] = form.get(f"{svc}_external_url", "").strip()
        config[svc]["api_key"] = form.get(f"{svc}_api_key", "").strip()
        config[svc]["root_folder_path"] = form.get(f"{svc}_root_folder_path", "").strip()
        config[svc]["quality_profile_id"] = _safe_int(form.get(f"{svc}_quality_profile_id"), 1, min_val=1)
        config[svc]["search_on_add"] = form.get(f"{svc}_search_on_add") == "1"
        config[svc]["tags"] = form.get(f"{svc}_tags", "").strip()

    config["media_server"]["type"] = form.get("media_server_type", "").strip().lower()
    config["media_server"]["url"] = form.get("media_server_url", "").strip()
    config["media_server"]["external_url"] = form.get("media_server_external_url", "").strip()
    config["media_server"]["api_key"] = form.get("media_server_api_key", "").strip()

    config["notifications"]["enabled"] = form.get("notifications_enabled") == "1"
    config["notifications"]["urls"] = form.get("notifications_urls", "").strip()
    config["notifications"]["on_add"] = form.get("notifications_on_add") == "1"
    config["notifications"]["on_new_reviews"] = form.get("notifications_on_new_reviews") == "1"
    config["notifications"]["on_error"] = form.get("notifications_on_error") == "1"

    config["feeds"]["token"] = form.get("feeds_token", "").strip()
    config["feeds"]["default_min_stars"] = _safe_int(form.get("feeds_default_min_stars"), 4, min_val=1, max_val=5)


@app.route("/settings", methods=["GET", "POST"])
def settings():
    config = load_config()
    save_msg = ""

    if request.method == "POST":
        # Prefer the specific button that was clicked over a generic save action,
        # in case more than one 'action' value is submitted.
        submitted = [a for a in request.form.getlist("action") if a]
        action = next((a for a in submitted if a != "save_settings"), "save_settings" if submitted else "")

        if action == "save_settings":
            _apply_settings_form(config, request.form)
            save_config(config)
            save_msg = "✓ Settings saved successfully!"

        elif action == "generate_feed_token":
            _apply_settings_form(config, request.form)
            config["feeds"]["token"] = secrets.token_urlsafe(18)
            save_config(config)
            save_msg = "✓ Generated and saved new feed token."

        elif action == "load_profiles":
            _apply_settings_form(config, request.form)
            radarr_profiles = get_radarr_profiles(config)
            sonarr_profiles = get_sonarr_profiles(config)
            if not radarr_profiles and not sonarr_profiles:
                save_msg = "⚠️ Could not load profiles. Check your URLs and API keys."
            else:
                save_msg = "✓ Profiles and root folders loaded successfully."

        elif action in ("test_radarr", "test_sonarr", "test_guardian", "test_media_server"):
            _apply_settings_form(config, request.form)
            if action == "test_guardian":
                ok, detail = test_guardian_connection(config["guardian"]["api_key"])
                name = "Guardian"
            elif action == "test_media_server":
                ms_cfg = config["media_server"]
                ok, detail = test_media_server_connection(
                    ms_cfg["type"], ms_cfg["url"], ms_cfg["api_key"]
                )
                name = (ms_cfg["type"] or "Media Server").capitalize()
            else:
                service = "radarr" if action == "test_radarr" else "sonarr"
                ok, detail = test_arr_connection(service, config[service]["url"], config[service]["api_key"])
                name = service.capitalize()
            save_msg = f"{'✓' if ok else '⚠️'} {name}: {detail}"

        elif action == "refresh_metadata":
            count = reset_metadata_attempts()
            threading.Thread(target=backfill_missing_metadata, args=(config, 500), daemon=True).start()
            save_msg = f"✓ Re-fetching posters & links for {count} item(s) in the background — check the picker shortly."

        elif action == "test_notification":
            _apply_settings_form(config, request.form)
            save_config(config)
            if not get_notification_urls(config):
                save_msg = "⚠️ Add at least one Apprise notification URL first."
            else:
                test_config = copy.deepcopy(config)
                test_config["notifications"]["enabled"] = True
                if send_notification(
                    test_config,
                    title="guARRdian test notification 🛡️",
                    body="If you can read this, your notifications are working!",
                    notify_type="success",
                ):
                    save_msg = "✓ Test notification sent successfully."
                else:
                    save_msg = "⚠️ Test failed. Check your notification URL(s) and the app logs."
                    hint = suggest_gotify_scheme_fix(get_notification_urls(config))
                    if hint:
                        save_msg += f" Hint: {hint}"

    radarr_profiles = get_radarr_profiles(config)
    sonarr_profiles = get_sonarr_profiles(config)
    radarr_folders = get_arr_root_folders("radarr", config)
    sonarr_folders = get_arr_root_folders("sonarr", config)
    radarr_tags = get_arr_tags("radarr", config)
    sonarr_tags = get_arr_tags("sonarr", config)
    all_reviewers = get_all_reviewers_flat()

    threading.Thread(target=sync_existing_library, args=(config,), daemon=True).start()

    return render_template(
        "settings.html",
        view="settings",
        config=config,
        save_msg=save_msg,
        radarr_profiles=radarr_profiles,
        sonarr_profiles=sonarr_profiles,
        radarr_folders=radarr_folders,
        sonarr_folders=sonarr_folders,
        all_reviewers=all_reviewers,
        auth_enabled=bool(AUTH_USER and AUTH_PASS),
        host_base_url=request.host_url.rstrip("/"),
        page_data={
            "view": "settings",
            "radarrTags": radarr_tags,
            "sonarrTags": sonarr_tags,
            "allReviewers": [{"tag": r["tag"], "name": r["name"]} for r in all_reviewers],
            "hostBaseUrl": request.host_url.rstrip("/"),
            "feedToken": config["feeds"].get("token", ""),
        },
    )


# ==========================================
# 3. JSON API ENDPOINTS
# ==========================================
@app.route("/api/guardian_search")
def api_guardian_search():
    config = load_config()
    q = request.args.get("q", "").strip()
    results = guardian_search_reviews(config, q) if q else []
    if results:
        urls = [r["guardian_url"] for r in results]
        placeholders = ",".join("?" * len(urls))
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(f"SELECT guardian_url, status FROM reviews WHERE guardian_url IN ({placeholders})", urls)
            known = dict(cur.fetchall())
        for r in results:
            r["existing_status"] = known.get(r["guardian_url"])
    return jsonify({"query": q, "results": results})


@app.route("/api/guardian_add", methods=["POST"])
def api_guardian_add():
    config = load_config()
    data = request.get_json(silent=True) or {}
    send_to_arr = bool(data.get("send_to_arr"))
    ok, msg, status = add_guardian_review(config, data, send_to_arr=send_to_arr)
    return jsonify({"ok": ok, "message": msg, "status": status})


@app.route("/api/arr_options")
def api_arr_options():
    """Return quality profiles, root folders, and defaults for row-level override UI."""
    media_type = request.args.get("type", "movie")
    if media_type not in ("movie", "tv"):
        return jsonify({"ok": False, "error": "Invalid media type."}), 400
    config = load_config()
    return jsonify({"ok": True, **get_arr_add_options(media_type, config)})


@app.route("/api/sync_item", methods=["POST"])
def api_sync_item():
    """AJAX one-click add of a single review to Radarr/Sonarr, with optional overrides."""
    config = load_config()
    data = request.get_json(silent=True) or {}
    guardian_url = (data.get("guardian_url") or "").strip()
    if not guardian_url:
        return jsonify({"ok": False, "error": "Missing guardian_url."}), 400

    review = get_review(guardian_url)
    if not review:
        return jsonify({"ok": False, "error": "Review not found."}), 404

    media_type = review["type"]
    year = (review.get("date") or "")[:4] or None
    known_imdb = imdb_id_from_url(review.get("imdb_url"))

    overrides = {}
    if data.get("quality_profile_id"):
        overrides["quality_profile_id"] = _safe_int(data.get("quality_profile_id"), 1, min_val=1)
    if data.get("root_folder_path"):
        overrides["root_folder_path"] = str(data.get("root_folder_path")).strip()
    if "search_on_add" in data:
        overrides["search_on_add"] = bool(data.get("search_on_add"))
    if data.get("monitor"):
        overrides["monitor"] = str(data.get("monitor")).strip()
    if data.get("minimum_availability"):
        overrides["minimum_availability"] = str(data.get("minimum_availability")).strip()

    ok, msg, slug = add_item_to_arr(
        media_type,
        review["title"],
        config,
        year=year,
        imdb_id=known_imdb,
        overrides=overrides,
        review_meta=review,
    )
    icon = "🎬" if media_type == "movie" else "📺"
    service_label = "Radarr" if media_type == "movie" else "Sonarr"
    notif = config.get("notifications", {})

    if ok:
        mark_as_synced(
            guardian_url,
            arr_slug=slug,
            library_state="missing",
            library_detail="Requested",
        )
        updated = get_review(guardian_url)
        if notif.get("on_add", True):
            notify_async(
                config,
                title=f"🛡️ Added 1 title to {service_label}",
                body=format_notify_line(icon, review),
                notify_type="success",
            )
        return jsonify({
            "ok": True,
            "message": msg,
            "arr_link": build_arr_link(updated, config),
            "media_link": build_media_server_link(updated, config),
            "library_badge": format_library_badge(updated),
        })

    if notif.get("on_error", False):
        notify_async(
            config,
            title=f"🛡️ Failed to add to {service_label}",
            body=format_notify_line(icon, review, extra=f"— {msg}"),
            notify_type="warning",
        )
    return jsonify({"ok": False, "error": msg})


@app.route("/api/full_review")
def api_full_review():
    """Fetch full multi-paragraph Guardian review text on demand."""
    guardian_url = request.args.get("url", "").strip()
    if not guardian_url:
        return jsonify({"ok": False, "error": "Missing review URL."}), 400
    config = load_config()
    ok, text_or_err = fetch_full_review_text(guardian_url, config)
    if not ok:
        return jsonify({"ok": False, "error": text_or_err})
    return jsonify({"ok": True, "text": text_or_err})


@app.route("/api/trailer")
def api_trailer():
    """Resolve YouTube trailer video ID / embed URL / search fallback."""
    guardian_url = request.args.get("url", "").strip()
    if not guardian_url:
        return jsonify({"ok": False, "error": "Missing review URL."}), 400
    config = load_config()
    return jsonify(resolve_trailer_info(guardian_url, config))


@app.route("/api/match_candidates")
def api_match_candidates():
    config = load_config()
    media_type = request.args.get("type", "movie")
    if media_type not in ("movie", "tv"):
        return jsonify({"ok": False, "error": "Invalid media type."})
    term = request.args.get("term", "").strip()
    if not term:
        term = clean_title_for_search(request.args.get("title", ""))
    if not term:
        return jsonify({"ok": False, "error": "No search term."})
    candidates, err = get_match_candidates(config, media_type, term)
    if err:
        return jsonify({"ok": False, "error": err})
    return jsonify({"ok": True, "term": term, "candidates": candidates})


@app.route("/api/fix_match", methods=["POST"])
def api_fix_match():
    data = request.get_json(silent=True) or {}
    guardian_url = data.get("guardian_url")
    media_type = data.get("type", "movie")
    candidate = data.get("candidate") or {}
    if media_type not in ("movie", "tv"):
        return jsonify({"ok": False, "error": "Invalid media type."})
    if not guardian_url or not (candidate.get("imdbId") or candidate.get("tmdbId") or candidate.get("tvdbId")):
        return jsonify({"ok": False, "error": "Missing review or candidate IDs."})
    if apply_match_fix(guardian_url, media_type, candidate):
        threading.Thread(target=sync_existing_library, args=(load_config(),), daemon=True).start()
        return jsonify({
            "ok": True,
            "message": f"Match updated to '{candidate.get('title')}' ({candidate.get('year', '?')}).",
        })
    return jsonify({"ok": False, "error": "Review not found."})


# ==========================================
# 4. CLI & DAEMON HANDLER
# ==========================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Sync Guardian reviews to Radarr/Sonarr.")
    parser.add_argument("--cli", action="store_true", help="Run automatically via CLI once.")
    parser.add_argument(
        "--daemon",
        type=int,
        metavar="HOURS",
        help="Run continuously in the background, checking Guardian API every X hours.",
    )
    parser.add_argument("--config", default=CONFIG_FILE, help="Path to configuration file.")
    parser.add_argument("--reviewer", default="all", help="Reviewer tag to pull (default: all)")
    args = parser.parse_args()

    if args.daemon:
        log.info("Starting daemon mode: fetching %s every %d hour(s)", args.reviewer, args.daemon)
        while True:
            config = load_config(args.config)
            added = fetch_and_cache_reviews(config, args.reviewer)
            log.info("Daemon check complete: %d new review(s) cached", added)
            time.sleep(max(1, args.daemon) * 3600)

    elif args.cli:
        log.info("Running CLI fetch for reviewer=%s", args.reviewer)
        config = load_config(args.config)
        added = fetch_and_cache_reviews(config, args.reviewer)
        log.info("Cached %d new review(s). Processing sync...", added)

        pending_reviews = query_reviews(
            min_stars=3,
            reviewer_tag=args.reviewer,
            status_mode="picker",
            hide_synced=True,
            per_page=100,
        )["reviews"]
        for rev in pending_reviews:
            log.info("[%s] %s (%d★): %s", rev["date"], rev["type"].upper(), rev["rating"], rev["title"])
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
            if ok:
                mark_as_synced(rev["guardian_url"], arr_slug=slug, library_state="missing", library_detail="Requested")
            log.info("  -> %s", msg)

    else:
        host = os.environ.get("HOST", "0.0.0.0")
        port = _safe_int(os.environ.get("PORT"), 9988, min_val=1, max_val=65535)
        start_background_scheduler()
        if AUTH_USER and AUTH_PASS:
            log.info("HTTP Basic Auth is ENABLED")
        log.info("Starting Web UI on http://%s:%d", host, port)
        try:
            from waitress import serve

            log.info("Serving with waitress (production WSGI server)")
            serve(app, host=host, port=port, threads=8)
        except ImportError:
            log.warning("waitress not installed; falling back to Flask development server")
            app.run(host=host, port=port)
