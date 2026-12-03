function toggleAll(source) {
    const checkboxes = document.getElementsByName('selected_items');
    for (let i = 0; i < checkboxes.length; i++) {
        checkboxes[i].checked = source.checked;
    }
}

function readJsonScript(id, fallback) {
    const el = document.getElementById(id);
    if (!el) return fallback;
    try {
        return JSON.parse(el.textContent);
    } catch (_e) {
        return fallback;
    }
}

function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text == null ? '' : String(text);
    return div.innerHTML;
}

document.addEventListener('DOMContentLoaded', function () {
    const pageData = readJsonScript('guarrdian-page-data', {});

    // ==========================================
    // 1. STAR RATING FILTER WIDGET
    // ==========================================
    const stars = document.querySelectorAll('.star');
    const minStarsInput = document.getElementById('min_stars_input');
    const displayLabel = document.getElementById('star-label-text');
    const filterForm = document.getElementById('filter-form');

    if (stars.length && minStarsInput && displayLabel && filterForm) {
        function fillStars(rating, mode) {
            const numeric = parseInt(rating, 10) || 1;
            stars.forEach(star => {
                const val = parseInt(star.getAttribute('data-value'), 10);
                if (mode === 'hover') {
                    star.classList.toggle('hover', val <= numeric);
                } else {
                    star.classList.toggle('active', val <= numeric);
                }
            });
            if (mode === 'hover') {
                displayLabel.innerText = numeric + '+ Stars';
            }
        }

        stars.forEach(star => {
            star.addEventListener('mouseover', function () {
                fillStars(this.getAttribute('data-value'), 'hover');
            });
            star.addEventListener('mouseout', function () {
                stars.forEach(s => s.classList.remove('hover'));
                fillStars(minStarsInput.value, 'active');
                displayLabel.innerText = minStarsInput.value + '+ Stars';
            });
            star.addEventListener('click', function () {
                minStarsInput.value = this.getAttribute('data-value');
                fillStars(minStarsInput.value, 'active');
                filterForm.submit();
            });
        });

        fillStars(minStarsInput.value, 'active');
    }

    // ==========================================
    // 2. SEARCH TYPE-AHEAD + GUARDIAN ARCHIVE SEARCH
    // ==========================================
    const titles = pageData.allTitles || [];
    const searchQuery = pageData.searchQuery || '';
    const isHomeView = pageData.view === 'home';

    const psInput = document.getElementById('picker_search_input');
    const psBox = document.getElementById('picker_search_suggestions');
    if (psInput && psBox) {
        let active = -1;

        function renderSearchSuggestions() {
            const val = psInput.value.trim().toLowerCase();
            psBox.innerHTML = '';
            active = -1;
            if (!val) {
                psBox.style.display = 'none';
                return;
            }
            const matches = titles.filter(t => t.toLowerCase().includes(val)).slice(0, 8);
            matches.forEach(t => {
                const item = document.createElement('div');
                item.className = 'tag-suggestion';
                item.textContent = t;
                item.addEventListener('mousedown', function (e) {
                    e.preventDefault();
                    psInput.value = t;
                    psBox.style.display = 'none';
                    psInput.form.submit();
                });
                psBox.appendChild(item);
            });
            if (isHomeView) {
                const hint = document.createElement('div');
                hint.style.cssText = 'padding:6px 11px; font-size:11px; opacity:0.65; border-top:1px solid var(--border-color); cursor:default;';
                hint.textContent = (matches.length ? '' : 'Not in your list — ') + '↵ Enter also searches the Guardian archive';
                psBox.appendChild(hint);
            } else if (!matches.length) {
                psBox.style.display = 'none';
                return;
            }
            psBox.style.display = 'block';
        }

        psInput.addEventListener('input', renderSearchSuggestions);
        psInput.addEventListener('focus', renderSearchSuggestions);
        psInput.addEventListener('blur', function () {
            setTimeout(() => { psBox.style.display = 'none'; }, 150);
        });
        psInput.addEventListener('keydown', function (e) {
            const items = psBox.querySelectorAll('.tag-suggestion');
            if (psBox.style.display === 'none' || !items.length) return;
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                active = (active + 1) % items.length;
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                active = (active - 1 + items.length) % items.length;
            } else if (e.key === 'Enter' && active >= 0) {
                e.preventDefault();
                psInput.value = items[active].textContent;
                psInput.form.submit();
                return;
            } else if (e.key === 'Escape') {
                psBox.style.display = 'none';
                return;
            } else {
                return;
            }
            items.forEach((it, idx) => it.classList.toggle('active', idx === active));
        });
    }

    const gResults = document.getElementById('gsearch_results');
    if (gResults && searchQuery) {
        function badgeFor(status) {
            if (status === 'synced') return '✓ in guARRdian · synced to *arr';
            if (status === 'ignored') return '✓ in guARRdian (ignored)';
            return '✓ in guARRdian';
        }

        function doArchiveAdd(review, sendToArr, allBtns, clicked) {
            allBtns.forEach(b => { b.disabled = true; });
            const orig = clicked.textContent;
            clicked.textContent = '…';
            fetch('/api/guardian_add', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(Object.assign({}, review, { send_to_arr: sendToArr }))
            })
                .then(res => res.json())
                .then(res => {
                    clicked.textContent = (res.ok ? '✓ ' : '⚠ ') + res.message;
                    if (!res.ok) {
                        allBtns.forEach(b => { b.disabled = false; });
                        clicked.textContent = orig;
                    }
                })
                .catch(() => {
                    allBtns.forEach(b => { b.disabled = false; });
                    clicked.textContent = orig;
                });
        }

        function renderArchiveResults(results) {
            if (!results.length) {
                gResults.innerHTML = '<div style="opacity:0.7; padding:8px;">No Guardian reviews found for “' + escapeHtml(searchQuery) + '”.</div>';
                return;
            }
            gResults.innerHTML = '';
            results.forEach(r => {
                const row = document.createElement('div');
                row.className = 'gsearch-row';
                const icon = r.type === 'movie' ? '🎬' : '📺';
                const starsText = r.rating ? '★'.repeat(r.rating) : '';
                const arrName = r.type === 'movie' ? 'Radarr' : 'Sonarr';

                const meta = document.createElement('div');
                meta.className = 'gsearch-meta';
                meta.innerHTML =
                    '<div class="gsearch-title">' + icon + ' ' + escapeHtml(r.title) +
                    ' <span style="color:var(--star-active)">' + starsText + '</span></div>' +
                    '<div class="gsearch-sub">by ' + escapeHtml(r.reviewer) + ' · ' + escapeHtml(r.date) +
                    ' · <a href="' + escapeHtml(r.guardian_url) + '" target="_blank" rel="noopener noreferrer">Guardian ↗</a></div>';
                row.appendChild(meta);

                if (r.existing_status) {
                    const badge = document.createElement('span');
                    badge.className = 'gsearch-badge';
                    badge.textContent = badgeFor(r.existing_status);
                    row.appendChild(badge);
                } else {
                    const newBadge = document.createElement('span');
                    newBadge.className = 'gsearch-badge gsearch-badge-new';
                    newBadge.textContent = 'not in guARRdian';
                    row.appendChild(newBadge);

                    const addBtn = document.createElement('button');
                    addBtn.type = 'button';
                    addBtn.className = 'gsearch-btn';
                    addBtn.textContent = '＋ Add';

                    const arrBtn = document.createElement('button');
                    arrBtn.type = 'button';
                    arrBtn.className = 'gsearch-btn';
                    arrBtn.textContent = '＋ ' + arrName;

                    addBtn.addEventListener('click', () => doArchiveAdd(r, false, [addBtn, arrBtn], addBtn));
                    arrBtn.addEventListener('click', () => doArchiveAdd(r, true, [addBtn, arrBtn], arrBtn));
                    row.appendChild(addBtn);
                    row.appendChild(arrBtn);
                }
                gResults.appendChild(row);
            });
        }

        fetch('/api/guardian_search?q=' + encodeURIComponent(searchQuery))
            .then(r => r.json())
            .then(data => renderArchiveResults(data.results || []))
            .catch(() => {
                gResults.innerHTML = '<div style="color:#dc3545; padding:8px;">Guardian search failed.</div>';
            });
    }

    // ==========================================
    // 3. ONE-CLICK ROW ADD (AJAX) + OVERRIDE POPOVER
    // ==========================================
    const arrOptionsCache = {};
    function fetchArrOptions(mediaType) {
        if (arrOptionsCache[mediaType]) {
            return Promise.resolve(arrOptionsCache[mediaType]);
        }
        return fetch('/api/arr_options?type=' + encodeURIComponent(mediaType))
            .then(r => r.json())
            .then(data => {
                arrOptionsCache[mediaType] = data;
                return data;
            });
    }

    function applyRowSyncedUI(tr, res) {
        const cbCell = tr.querySelector('.checkbox-cell');
        if (cbCell) {
            cbCell.innerHTML = '<i class="fas fa-check-circle" style="color: var(--btn-sync); font-size: 1.2em;" title="Already Synced"></i>';
        }
        const badgeSlot = tr.querySelector('.library-badge-slot');
        if (badgeSlot && res.library_badge) {
            const b = res.library_badge;
            badgeSlot.innerHTML =
                '<div class="lib-badge lib-badge-' + escapeHtml(b.state) + '">' +
                '<i class="fas ' + escapeHtml(b.icon) + '"></i> ' + escapeHtml(b.label) + '</div>';
        }
        if (res.arr_link) {
            const arrAnchor = tr.querySelector('.icon-arr');
            if (arrAnchor) {
                arrAnchor.href = res.arr_link.url;
                arrAnchor.title = res.arr_link.title;
                arrAnchor.classList.remove('arr-unsynced');
            }
        }
        const qaWrap = tr.querySelector('.quick-add-wrap');
        if (qaWrap) {
            qaWrap.innerHTML = '<span style="font-size:11px; color:var(--btn-sync); font-weight:700;">✓ ' + escapeHtml(res.message) + '</span>';
        }
    }

    function executeQuickSync(tr, payload, triggerBtn) {
        const origLabel = triggerBtn.textContent;
        triggerBtn.disabled = true;
        triggerBtn.textContent = 'Adding…';

        fetch('/api/sync_item', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        })
            .then(r => r.json())
            .then(res => {
                if (res.ok) {
                    applyRowSyncedUI(tr, res);
                } else {
                    triggerBtn.disabled = false;
                    triggerBtn.textContent = origLabel;
                    alert(res.error || 'Failed to add item.');
                }
            })
            .catch(() => {
                triggerBtn.disabled = false;
                triggerBtn.textContent = origLabel;
                alert('Network error while adding item.');
            });
    }

    document.querySelectorAll('.quick-add-btn').forEach(btn => {
        btn.addEventListener('click', function () {
            const tr = btn.closest('tr');
            executeQuickSync(tr, { guardian_url: btn.dataset.gurl }, btn);
        });
    });

    document.querySelectorAll('.quick-add-opts-btn').forEach(btn => {
        btn.addEventListener('click', function () {
            const wrap = btn.closest('.fixmatch-wrap');
            const panel = wrap.querySelector('.quick-add-panel');
            if (!panel) return;
            if (panel.style.display === 'block') {
                panel.style.display = 'none';
                return;
            }
            panel.style.display = 'block';
            panel.innerHTML = '<div style="opacity:0.7;">Loading options…</div>';
            const mtype = btn.dataset.type;
            const gurl = btn.dataset.gurl;
            const tr = btn.closest('tr');

            fetchArrOptions(mtype)
                .then(opts => {
                    const defs = opts.defaults || {};
                    const profiles = opts.profiles || [];
                    const folders = opts.root_folders || [];

                    let profileControl = '';
                    if (profiles.length) {
                        profileControl = '<select class="qa-profile">' +
                            profiles.map(p =>
                                '<option value="' + escapeHtml(p.id) + '"' +
                                (p.id === defs.quality_profile_id ? ' selected' : '') + '>' +
                                escapeHtml(p.name) + '</option>'
                            ).join('') + '</select>';
                    } else {
                        profileControl = '<input type="text" class="qa-profile" value="' + escapeHtml(defs.quality_profile_id || 1) + '">';
                    }

                    let folderControl = '';
                    if (folders.length) {
                        folderControl = '<select class="qa-folder">' +
                            folders.map(f =>
                                '<option value="' + escapeHtml(f.path) + '"' +
                                (f.path === defs.root_folder_path ? ' selected' : '') + '>' +
                                escapeHtml(f.path) + '</option>'
                            ).join('') + '</select>';
                    } else {
                        folderControl = '<input type="text" class="qa-folder" value="' + escapeHtml(defs.root_folder_path || '') + '">';
                    }

                    let modeControl = '';
                    if (mtype === 'tv') {
                        modeControl =
                            '<div><label>Monitor Seasons</label><select class="qa-mode">' +
                            '<option value="all">All Episodes</option>' +
                            '<option value="firstSeason">First Season Only</option>' +
                            '<option value="latestSeason">Latest Season Only</option>' +
                            '<option value="future">Future Episodes</option>' +
                            '<option value="missing">Missing Episodes</option>' +
                            '<option value="pilot">Pilot Episode</option>' +
                            '<option value="none">Unmonitored</option>' +
                            '</select></div>';
                    } else {
                        modeControl =
                            '<div><label>Minimum Availability</label><select class="qa-mode">' +
                            '<option value="released">Released</option>' +
                            '<option value="inCinemas">In Cinemas</option>' +
                            '<option value="announced">Announced</option>' +
                            '</select></div>';
                    }

                    panel.innerHTML =
                        '<div class="quick-add-grid">' +
                        '<div><label>Quality Profile</label>' + profileControl + '</div>' +
                        '<div><label>Root Folder</label>' + folderControl + '</div>' +
                        modeControl +
                        '</div>' +
                        '<div style="display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">' +
                        '<label style="display:inline-flex; align-items:center; gap:6px; cursor:pointer;">' +
                        '<input type="checkbox" class="qa-search"' + (defs.search_on_add !== false ? ' checked' : '') + '> Trigger search immediately</label>' +
                        '<button type="button" class="sync-btn qa-submit" style="padding:5px 12px; font-size:12px;">✓ Add with Options</button>' +
                        '</div>';

                    const submitBtn = panel.querySelector('.qa-submit');
                    submitBtn.addEventListener('click', function () {
                        const payload = {
                            guardian_url: gurl,
                            quality_profile_id: panel.querySelector('.qa-profile').value,
                            root_folder_path: panel.querySelector('.qa-folder').value,
                            search_on_add: panel.querySelector('.qa-search').checked
                        };
                        const modeVal = panel.querySelector('.qa-mode').value;
                        if (mtype === 'tv') {
                            payload.monitor = modeVal;
                        } else {
                            payload.minimum_availability = modeVal;
                        }
                        panel.style.display = 'none';
                        executeQuickSync(tr, payload, submitBtn);
                    });
                })
                .catch(() => {
                    panel.innerHTML = '<div style="color:#dc3545;">Could not load *arr options.</div>';
                });
        });
    });

    // ==========================================
    // 4. FULL REVIEW READER & EXPAND TOGGLE
    // ==========================================
    document.querySelectorAll('.expand-review-btn').forEach(btn => {
        btn.addEventListener('click', function () {
            const body = btn.closest('.review-details').querySelector('.review-body');
            if (!body) return;
            const expanded = body.classList.toggle('expanded');
            btn.textContent = expanded ? '▴ Collapse height' : '▾ Expand full height';
        });
    });

    document.querySelectorAll('.fetch-full-review-btn').forEach(btn => {
        btn.addEventListener('click', function () {
            const details = btn.closest('.review-details');
            const body = details.querySelector('.review-body');
            const orig = btn.textContent;
            btn.disabled = true;
            btn.textContent = 'Loading full article…';
            fetch('/api/full_review?url=' + encodeURIComponent(btn.dataset.gurl))
                .then(r => r.json())
                .then(data => {
                    if (data.ok) {
                        body.textContent = data.text;
                        body.classList.add('expanded');
                        btn.remove();
                    } else {
                        btn.disabled = false;
                        btn.textContent = orig;
                        alert(data.error || 'Could not load full review.');
                    }
                })
                .catch(() => {
                    btn.disabled = false;
                    btn.textContent = orig;
                });
        });
    });

    // ==========================================
    // 5. YOUTUBE TRAILER PREVIEW MODAL
    // ==========================================
    const modal = document.getElementById('trailer-modal');
    const modalTitle = document.getElementById('trailer-modal-title');
    const modalBody = document.getElementById('trailer-modal-body');
    const modalExtLink = document.getElementById('trailer-modal-ext');
    const modalClose = document.getElementById('trailer-modal-close');

    function closeTrailerModal() {
        if (!modal) return;
        modal.classList.remove('open');
        if (modalBody) modalBody.innerHTML = '';
    }
    if (modalClose) modalClose.addEventListener('click', closeTrailerModal);
    if (modal) {
        modal.addEventListener('click', function (e) {
            if (e.target === modal) closeTrailerModal();
        });
    }
    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape') closeTrailerModal();
    });

    document.querySelectorAll('.trailer-btn').forEach(btn => {
        btn.addEventListener('click', function () {
            const gurl = btn.dataset.gurl;
            const fallbackUrl = btn.dataset.searchUrl;
            const title = btn.dataset.title || 'Trailer';
            const orig = btn.textContent;
            btn.disabled = true;
            btn.textContent = '…';

            fetch('/api/trailer?url=' + encodeURIComponent(gurl))
                .then(r => r.json())
                .then(data => {
                    btn.disabled = false;
                    btn.textContent = orig;
                    if (data.ok && data.embed_url && modal && modalBody) {
                        modalTitle.textContent = '🎬 ' + (data.title || title) + ' — Trailer';
                        modalExtLink.href = data.watch_url || data.search_url || fallbackUrl;
                        modalBody.innerHTML =
                            '<div class="modal-video-wrap">' +
                            '<iframe src="' + escapeHtml(data.embed_url) + '" allow="autoplay; encrypted-media; picture-in-picture" allowfullscreen></iframe>' +
                            '</div>';
                        modal.classList.add('open');
                    } else {
                        window.open((data && data.search_url) || fallbackUrl, '_blank', 'noopener,noreferrer');
                    }
                })
                .catch(() => {
                    btn.disabled = false;
                    btn.textContent = orig;
                    window.open(fallbackUrl, '_blank', 'noopener,noreferrer');
                });
        });
    });

    // ==========================================
    // 6. FIX MATCH INLINE CANDIDATE PICKER
    // ==========================================
    function fmRender(panel, btn, candidates, term, mtype) {
        panel.innerHTML = '';
        const typeBar = document.createElement('div');
        typeBar.style.cssText = 'display:flex; gap:6px; margin-bottom:6px; align-items:center; flex-wrap:wrap;';
        [['movie', '🎬 Movie (Radarr)'], ['tv', '📺 TV (Sonarr)']].forEach(([t, label]) => {
            const tb = document.createElement('button');
            tb.type = 'button';
            tb.className = 'gsearch-btn';
            tb.textContent = label;
            if (t === mtype) {
                tb.style.background = 'var(--btn-bg)';
                tb.style.color = '#fff';
            }
            tb.addEventListener('click', function () {
                if (t !== mtype) {
                    const inputEl = panel.querySelector('input');
                    fmLoad(panel, btn, inputEl ? inputEl.value.trim() : term, t);
                }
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

        const bar = document.createElement('div');
        bar.style.cssText = 'display:flex; gap:6px; margin-bottom:8px;';
        const inp = document.createElement('input');
        inp.type = 'text';
        inp.value = term;
        inp.placeholder = 'Search Radarr/Sonarr…';
        inp.style.cssText = 'flex:1; min-width:120px; padding:5px 9px; border-radius:5px; border:1px solid var(--border-color); background:var(--card-bg); color:inherit; font-size:12px;';

        const go = document.createElement('button');
        go.type = 'button';
        go.className = 'gsearch-btn';
        go.textContent = '🔍 Search';

        function reSearch() {
            fmLoad(panel, btn, inp.value.trim(), mtype);
        }
        go.addEventListener('click', reSearch);
        inp.addEventListener('keydown', e => {
            if (e.key === 'Enter') {
                e.preventDefault();
                reSearch();
            }
        });
        bar.appendChild(inp);
        bar.appendChild(go);
        panel.appendChild(bar);

        if (!candidates.length) {
            const none = document.createElement('div');
            none.style.cssText = 'opacity:0.7; padding:6px;';
            none.textContent = 'No candidates found — try a different search term.';
            panel.appendChild(none);
            return;
        }

        candidates.forEach(c => {
            const row = document.createElement('div');
            row.className = 'gsearch-row';
            row.innerHTML =
                (c.poster
                    ? '<img src="' + escapeHtml(c.poster) + '" style="width:34px; height:50px; object-fit:cover; border-radius:3px;" loading="lazy">'
                    : '<div style="width:34px; height:50px; background:var(--border-color); border-radius:3px;"></div>') +
                '<div class="gsearch-meta"><div class="gsearch-title">' + escapeHtml(c.title) + ' (' + escapeHtml(c.year || '?') + ')</div>' +
                '<div class="gsearch-sub">' + escapeHtml(c.overview || '') + '</div></div>';

            const use = document.createElement('button');
            use.type = 'button';
            use.className = 'gsearch-btn';
            use.textContent = '✓ Use this';
            use.addEventListener('click', function () {
                use.disabled = true;
                use.textContent = '…';
                fetch('/api/fix_match', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ guardian_url: btn.dataset.gurl, type: mtype, candidate: c })
                })
                    .then(r => r.json())
                    .then(res => {
                        if (res.ok) {
                            panel.innerHTML = '<div style="color:var(--btn-sync); font-weight:bold; padding:6px;">✓ ' + escapeHtml(res.message) + ' Reloading…</div>';
                            setTimeout(() => window.location.reload(), 800);
                        } else {
                            use.disabled = false;
                            use.textContent = '✓ Use this';
                            alert('Fix failed: ' + (res.error || 'unknown error'));
                        }
                    })
                    .catch(() => {
                        use.disabled = false;
                        use.textContent = '✓ Use this';
                    });
            });
            row.appendChild(use);
            panel.appendChild(row);
        });
    }

    function fmLoad(panel, btn, term, mtype) {
        const chosenType = mtype || btn.dataset.type;
        panel.style.display = 'block';
        panel.innerHTML = '<div style="opacity:0.7; padding:6px;">Looking up candidates…</div>';
        const params = new URLSearchParams({ type: chosenType, title: btn.dataset.title });
        if (term) params.set('term', term);
        fetch('/api/match_candidates?' + params.toString())
            .then(r => r.json())
            .then(data => {
                if (!data.ok) {
                    panel.innerHTML = '';
                    fmRender(panel, btn, [], term || btn.dataset.title, chosenType);
                    const err = document.createElement('div');
                    err.style.cssText = 'color:#dc3545; padding:6px;';
                    err.textContent = data.error;
                    panel.appendChild(err);
                    return;
                }
                fmRender(panel, btn, data.candidates || [], data.term || term || '', chosenType);
            })
            .catch(() => {
                panel.innerHTML = '<div style="color:#dc3545; padding:6px;">Lookup failed.</div>';
            });
    }

    document.querySelectorAll('.fixmatch-btn').forEach(btn => {
        btn.addEventListener('click', function () {
            const panel = btn.closest('.fixmatch-wrap').querySelector('.fixmatch-panel');
            if (panel.style.display === 'block') {
                panel.style.display = 'none';
                return;
            }
            fmLoad(panel, btn, '');
        });
    });

    // ==========================================
    // 7. SETTINGS: TAG AUTOCOMPLETE, CRITIC RULES & FEED BUILDER
    // ==========================================
    function initTagAutocomplete(inputId, boxId, tags) {
        const input = document.getElementById(inputId);
        const box = document.getElementById(boxId);
        if (!input || !box || !Array.isArray(tags)) return;
        let active = -1;

        function chosenTokens() {
            return input.value.split(',').slice(0, -1).map(s => s.trim().toLowerCase()).filter(Boolean);
        }
        function currentToken() {
            const parts = input.value.split(',');
            return parts[parts.length - 1].trim().toLowerCase();
        }
        function applyTag(tag) {
            const parts = input.value.split(',');
            parts[parts.length - 1] = ' ' + tag;
            input.value = parts.join(',').replace(/^\s+/, '') + ', ';
            box.style.display = 'none';
            active = -1;
            input.focus();
        }
        function render() {
            const token = currentToken();
            const chosen = chosenTokens();
            box.innerHTML = '';
            active = -1;
            const matches = tags.filter(t => t.toLowerCase().includes(token) && !chosen.includes(t.toLowerCase()));
            if (!token || !matches.length) {
                box.style.display = 'none';
                return;
            }
            matches.slice(0, 8).forEach(t => {
                const div = document.createElement('div');
                div.className = 'tag-suggestion';
                div.textContent = t;
                div.addEventListener('mousedown', function (e) {
                    e.preventDefault();
                    applyTag(t);
                });
                box.appendChild(div);
            });
            box.style.display = 'block';
        }

        input.addEventListener('input', render);
        input.addEventListener('focus', render);
        input.addEventListener('blur', function () {
            setTimeout(() => { box.style.display = 'none'; }, 150);
        });
        input.addEventListener('keydown', function (e) {
            const items = box.querySelectorAll('.tag-suggestion');
            if (box.style.display === 'none' || !items.length) return;
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                active = (active + 1) % items.length;
            } else if (e.key === 'ArrowUp') {
                e.preventDefault();
                active = (active - 1 + items.length) % items.length;
            } else if (e.key === 'Enter' && active >= 0) {
                e.preventDefault();
                applyTag(items[active].textContent);
                return;
            } else if (e.key === 'Escape') {
                box.style.display = 'none';
                return;
            } else {
                return;
            }
            items.forEach((it, idx) => it.classList.toggle('active', idx === active));
        });
    }

    if (pageData.radarrTags) {
        initTagAutocomplete('radarr_tags_input', 'radarr_tags_suggestions', pageData.radarrTags);
    }
    if (pageData.sonarrTags) {
        initTagAutocomplete('sonarr_tags_input', 'sonarr_tags_suggestions', pageData.sonarrTags);
    }

    // Per-Critic Auto-Sync Rules Builder
    const rulesContainer = document.getElementById('critic-rules-container');
    const addRuleBtn = document.getElementById('add-critic-rule-btn');
    if (rulesContainer && addRuleBtn) {
        const allReviewers = pageData.allReviewers || [];

        function wireRemoveButtons() {
            rulesContainer.querySelectorAll('.remove-critic-rule-btn').forEach(rm => {
                rm.onclick = function () {
                    rm.closest('.critic-rule-row').remove();
                };
            });
        }
        wireRemoveButtons();

        addRuleBtn.addEventListener('click', function () {
            const row = document.createElement('div');
            row.className = 'critic-rule-row';
            const optionsHtml = allReviewers.map(r =>
                '<option value="' + escapeHtml(r.tag) + '">' + escapeHtml(r.name) + '</option>'
            ).join('');
            row.innerHTML =
                '<select name="critic_rule_tag" style="min-width:200px;">' + optionsHtml + '</select>' +
                '<select name="critic_rule_stars" style="width:120px;">' +
                '<option value="5">5★ only</option>' +
                '<option value="4" selected>4★ and up</option>' +
                '<option value="3">3★ and up</option>' +
                '<option value="2">2★ and up</option>' +
                '<option value="1">1★ and up</option>' +
                '</select>' +
                '<button type="button" class="refresh-btn remove-critic-rule-btn" style="padding:5px 10px;">✕</button>';
            rulesContainer.appendChild(row);
            wireRemoveButtons();
        });
    }

    // Custom Import List Feed URL Live Builder & Copy Buttons
    const feedStarsSel = document.getElementById('feed_builder_stars');
    const feedRevSel = document.getElementById('feed_builder_reviewer');
    const feedTokenInp = document.getElementById('feeds_token_input');
    const radarrFeedOut = document.getElementById('radarr_feed_url');
    const sonarrFeedOut = document.getElementById('sonarr_feed_url');

    function updateFeedUrls() {
        if (!radarrFeedOut || !sonarrFeedOut) return;
        const base = pageData.hostBaseUrl || window.location.origin;
        const params = new URLSearchParams();
        if (feedStarsSel) params.set('min_stars', feedStarsSel.value);
        if (feedRevSel && feedRevSel.value !== 'all') params.set('reviewer', feedRevSel.value);
        if (feedTokenInp && feedTokenInp.value.trim()) params.set('token', feedTokenInp.value.trim());
        const qs = params.toString() ? ('?' + params.toString()) : '';
        radarrFeedOut.value = base + '/feed/radarr.json' + qs;
        sonarrFeedOut.value = base + '/feed/sonarr.json' + qs;
    }

    if (feedStarsSel) feedStarsSel.addEventListener('change', updateFeedUrls);
    if (feedRevSel) feedRevSel.addEventListener('change', updateFeedUrls);
    if (feedTokenInp) feedTokenInp.addEventListener('input', updateFeedUrls);
    updateFeedUrls();

    document.querySelectorAll('.copy-feed-btn').forEach(btn => {
        btn.addEventListener('click', function () {
            const target = document.getElementById(btn.dataset.target);
            if (!target) return;
            navigator.clipboard.writeText(target.value).then(() => {
                const orig = btn.textContent;
                btn.textContent = '✓ Copied';
                setTimeout(() => { btn.textContent = orig; }, 1400);
            }).catch(() => {
                target.select();
                document.execCommand('copy');
            });
        });
    });
});
