/* Static site hash router and client-side Search / Similar views.
 * Shares theme/lang/calendar/shortcuts from ui_shell.js and card actions from corpus_cards.js.
 */
(function() {
  var DATA = window.__SITE_DATA__ || {};
  var NAV_META = DATA.navMeta || {};

  var viewer = document.getElementById('viewer');
  var corpusView = document.getElementById('corpus-view');
  var cvIcon = document.getElementById('cv-icon');
  var cvQ = document.getElementById('cv-q');
  var cvDays = document.getElementById('cv-days');
  var cvTopic = document.getElementById('cv-topic');
  var cvMethod = document.getElementById('cv-method');
  var cvStatus = document.getElementById('cv-status');
  var cvSort = document.getElementById('cv-sort');
  var cvFilters = document.getElementById('cv-filters');
  var cvReset = document.getElementById('cv-reset');
  var cvSimControls = document.getElementById('cv-sim-controls');
  var cvTitle = document.getElementById('cv-title');
  var cvDesc = document.getElementById('cv-desc');
  var cvSub = document.getElementById('cv-sub');
  var cvResults = document.getElementById('cv-results');
  var topbarSearchForm = document.getElementById('topbar-search-form');
  var searchInput = document.getElementById('global-search-input');
  var calLbl = document.getElementById('cal-trigger-label');
  var calSep = document.getElementById('cal-trigger-sep');
  var calSub = document.getElementById('cal-trigger-sub');
  var calPrev = document.getElementById('cal-prev-btn');
  var calNext = document.getElementById('cal-next-btn');
  var navLatest = document.getElementById('nav-latest-link');
  var navStandalone = document.getElementById('nav-standalone-link');

  var ICON_SEARCH = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><circle cx="11" cy="11" r="6.5"/><path d="M16 16l4.5 4.5" stroke-linecap="round"/></svg>';
  var ICON_SIMILAR = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M8.3 10.9l7.4-3.8M8.3 13.1l7.4 3.8"/></svg>';
  var CARD_ICONS = {
    star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.8l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8L12 3.5z"/></svg>',
    copy: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v1"/></svg>',
    similar: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M8.3 10.9l7.4-3.8"/><path d="M8.3 13.1l7.4 3.8"/></svg>'
  };

  var indexCache = null;
  var curMode = 'day';
  var curKey = (DATA.dates && DATA.dates[0]) || '';
  var curSimPid = '';
  var curSimDays = 0;
  var pendingTarget = '';
  var loadedReportFile = '';

  function esc(s) {
    return String(s || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function safeDecode(s) {
    try {
      return decodeURIComponent(String(s || ''));
    } catch (_e) {
      return String(s || '');
    }
  }

  function isSafeHttpUrl(url) {
    return /^https?:\/\//i.test(String(url || '').trim());
  }

  function getPostMessageOrigin() {
    if (window.location && window.location.origin && window.location.origin !== 'null') {
      return window.location.origin;
    }
    return '*';
  }

  function normalizeArxivId(raw) {
    return String(raw || '').trim().replace(/^arXiv:/i, '').replace(/v\d+$/i, '');
  }

  function getReportPrefix() {
    return String(DATA.reportPrefix || '');
  }

  function updateDocumentTitle(viewTitle) {
    var baseTitle = String(DATA.siteTitle || 'arXiv Lens');
    if (typeof document !== 'undefined') {
      document.title = viewTitle ? (viewTitle + ' \u00b7 ' + baseTitle) : baseTitle;
    }
  }

  function formatIsoDateUTC(date) {
    if (window.ArxivShell && typeof window.ArxivShell.isoDateUTC === 'function') {
      return window.ArxivShell.isoDateUTC(date);
    }
    var month = date.getUTCMonth() + 1;
    var day = date.getUTCDate();
    return (
      date.getUTCFullYear() +
      '-' +
      (month < 10 ? '0' + month : String(month)) +
      '-' +
      (day < 10 ? '0' + day : String(day))
    );
  }

  function syncNavBridge() {
    if (window.__ARXIV_NAV__) {
      window.__ARXIV_NAV__.mode = curMode;
      window.__ARXIV_NAV__.currentKey = curKey;
    }
    if (window.ArxivShell && typeof window.ArxivShell.syncCalendarNav === 'function') {
      window.ArxivShell.syncCalendarNav();
    }
  }

  function stepPeriod(delta) {
    var seq = [];
    var prefix = '';
    if (curMode === 'day') {
      seq = DATA.dates || [];
      prefix = '#day/';
    } else if (curMode === 'week' || curMode === 'month' || curMode === 'year') {
      seq = (DATA.periods && DATA.periods[curMode + 's']) || [];
      prefix = '#rollup/' + curMode + '/';
    }
    var idx = seq.indexOf(curKey);
    if (idx === -1) return;
    var nextIdx = idx + delta;
    if (nextIdx >= 0 && nextIdx < seq.length) {
      window.location.hash = prefix + seq[nextIdx];
    }
  }

  function updateSubbarUi() {
    document.querySelectorAll('.dim-tab').forEach(function(b) {
      b.classList.toggle('is-active', b.dataset.dim === curMode);
    });
    document.querySelectorAll('.topbar-pill[data-view]').forEach(function(b) {
      b.classList.toggle('is-active', b.dataset.view === curMode);
    });
    if (topbarSearchForm && topbarSearchForm.classList) {
      topbarSearchForm.classList.toggle('is-active', curMode === 'search' || curMode === 'similar');
    }

    var isPeriod = curMode === 'day' || curMode === 'week' || curMode === 'month' || curMode === 'year';
    var lbl = curKey || 'Archive';
    var sub = '';
    if (curMode === 'day') {
      lbl = curKey || 'No reports yet';
      sub = (NAV_META.days && NAV_META.days[curKey] && NAV_META.days[curKey].sub) || '';
    } else if (curMode === 'week') {
      lbl = (NAV_META.weeks && NAV_META.weeks[curKey] && NAV_META.weeks[curKey].label) || curKey || 'Week';
    } else if (curMode === 'month') {
      lbl = (NAV_META.months && NAV_META.months[curKey] && NAV_META.months[curKey].label) || curKey || 'Month';
    } else if (curMode === 'year') {
      lbl = curKey || 'Year';
    } else if (curMode === 'search') {
      lbl = 'Search Corpus';
    } else if (curMode === 'similar') {
      lbl = 'Similar Papers';
    } else if (curMode === 'starred') {
      lbl = 'Starred Papers';
    }
    if (calLbl) calLbl.textContent = lbl;
    if (calSep) calSep.hidden = !sub;
    if (calSub) {
      calSub.textContent = sub;
      calSub.hidden = !sub;
    }

    var seq = curMode === 'day' ? (DATA.dates || []) : ((DATA.periods && DATA.periods[curMode + 's']) || []);
    var idx = isPeriod ? seq.indexOf(curKey) : -1;
    if (calPrev) {
      calPrev.hidden = !isPeriod;
      calPrev.disabled = !isPeriod || idx === -1 || idx >= seq.length - 1;
    }
    if (calNext) {
      calNext.hidden = !isPeriod;
      calNext.disabled = !isPeriod || idx <= 0;
    }
    if (navLatest) {
      var latestKey = seq.length ? seq[0] : '';
      if (isPeriod && latestKey && curKey !== latestKey) {
        navLatest.hidden = false;
        navLatest.href = (curMode === 'day' ? '#day/' : '#rollup/' + curMode + '/') + latestKey;
      } else {
        navLatest.hidden = true;
      }
    }
    if (navStandalone) {
      if (curMode === 'day' && curKey) {
        navStandalone.hidden = false;
        navStandalone.href = getReportPrefix() + curKey + '.html';
      } else if ((curMode === 'week' || curMode === 'month' || curMode === 'year') && curKey) {
        navStandalone.hidden = false;
        navStandalone.href = 'rollups/' + curMode + '-' + curKey + '.html';
      } else if (curMode === 'starred') {
        navStandalone.hidden = false;
        navStandalone.href = DATA.starred || 'starred.html';
      } else {
        navStandalone.hidden = true;
      }
    }
    if (curMode === 'day' && curKey) {
      updateDocumentTitle(curKey);
      if (viewer) viewer.title = 'Daily digest ' + curKey;
    } else if ((curMode === 'week' || curMode === 'month' || curMode === 'year') && curKey) {
      updateDocumentTitle(lbl);
      if (viewer) viewer.title = lbl + ' rollup';
    } else if (curMode === 'starred') {
      updateDocumentTitle('Starred Papers');
      if (viewer) viewer.title = 'Starred Papers';
    } else if (curMode === 'search') {
      updateDocumentTitle('Search Corpus');
    } else if (curMode === 'similar') {
      updateDocumentTitle(curSimPid ? ('Similar to ' + curSimPid) : 'Similar Papers');
    } else {
      updateDocumentTitle('');
    }
  }

  function loadIndex(cb) {
    if (indexCache) return cb(indexCache);
    fetch('search_index.json')
      .then(function(r) { return r.json(); })
      .then(function(arr) {
        indexCache = arr || [];
        cb(indexCache);
      })
      .catch(function() { cb([]); });
  }

  function tokenize(s) {
    return String(s || '').toLowerCase().trim().split(/\s+/).filter(Boolean);
  }

  function itemDigestBlob(it) {
    return [it.q, it.qe, it.m, it.me, it.r, it.re, it.c, it.ce, it.sum].filter(Boolean).join(' ').toLowerCase();
  }

  var TOPIC_META = {};
  (DATA.topics || []).forEach(function(t) { TOPIC_META[t.slug] = t; });

  function scoreSearch(item, tokens) {
    if (!tokens.length) return 1;
    var pid = (item.pid || '').toLowerCase();
    var aid = (item.arxiv_id || '').toLowerCase();
    var dateStr = (item.date || '').toLowerCase();
    var tEn = (item.title || '').toLowerCase();
    var tZh = (item.title_zh || '').toLowerCase();
    var auth = (item.authors || '').toLowerCase();
    var objs = (item.objects || []).join(' ').toLowerCase();
    var topicsText = (item.topics || []).map(function(slug) {
      var spec = TOPIC_META[slug];
      return spec ? (slug + ' ' + (spec.short || '') + ' ' + (spec.label || '')) : slug;
    }).join(' ').toLowerCase();
    var body = itemDigestBlob(item);
    var hits = 0;
    var score = 0;
    tokens.forEach(function(tok) {
      var normTok = tok.replace(/^arxiv:/i, '');
      var s = 0;
      if (normTok === pid || normTok === aid) s += 100;
      if (dateStr && dateStr.indexOf(normTok) !== -1) s += 30;
      if (objs.indexOf(normTok) !== -1) s += 40;
      if (topicsText.indexOf(normTok) !== -1) s += 24;
      if (tEn.indexOf(normTok) !== -1 || tZh.indexOf(normTok) !== -1) s += 20;
      if (auth.indexOf(normTok) !== -1) s += 12;
      if (body.indexOf(normTok) !== -1) s += 6;
      if (s > 0) {
        hits += 1;
        score += s;
      }
    });
    return hits === tokens.length ? score : (hits > 0 ? score * 0.4 : 0);
  }

  function cutoffDate(days) {
    var n = parseInt(days, 10) || 0;
    if (n <= 0) return '';
    var anchor = (DATA.dates && DATA.dates[0]) ? new Date(DATA.dates[0] + 'T00:00:00Z') : new Date();
    anchor.setUTCDate(anchor.getUTCDate() - n);
    return formatIsoDateUTC(anchor);
  }

  function cardHtml(item, simPct, rankIdx, sharedTerms) {
    var dayHash = '#day/' + esc(item.date) + (item.number ? '/p' + item.number : '');
    var simHash = '#similar/' + encodeURIComponent(item.pid);
    var tHtml = (item.topics || []).map(function(s) {
      var spec = TOPIC_META[s];
      return '<a class="card-topic-pill" data-topic="' + esc(s) + '" href="#search/?topic=' + encodeURIComponent(s) + '">' + esc((spec && spec.short) || s) + '</a>';
    }).join('');
    var oHtml = (DATA.objectsEnabled !== false ? (item.objects || []) : []).map(function(o) {
      return '<a class="obj-tag" href="#search/' + encodeURIComponent(o) + '">' + esc(o) + '</a>';
    }).join('');
    var citeHtml = '';
    var citeSrc = String(item.cite_source || 'scix').trim().toLowerCase();
    var isInspire = citeSrc === 'inspire';
    var citeLabel = isInspire ? 'INSPIRE' : 'SciX';
    var citeProvider = isInspire ? 'INSPIRE-HEP' : 'NASA SciX';
    var safeCiteUrl = (DATA.citationsEnabled !== false && isSafeHttpUrl(item.scix_url)) ? item.scix_url : '';
    if (safeCiteUrl) {
      var cCount = Number(item.citation_count || 0);
      var timesWord = cCount === 1 ? 'time' : 'times';
      citeHtml = cCount > 0
        ? '<a class="scix-tag is-cited" href="' + esc(safeCiteUrl) + '" target="_blank" rel="noopener noreferrer" data-cite-source="' + esc(citeSrc) + '" title="Cited ' + cCount + ' ' + timesWord + ' (' + esc(citeSrc.toUpperCase()) + ') \u00b7 Open in ' + citeProvider + '"><span>' + citeLabel + '</span><span class="ui-sep" aria-hidden="true"></span><span>' + cCount + '</span></a>'
        : '<a class="scix-tag" href="' + esc(safeCiteUrl) + '" target="_blank" rel="noopener noreferrer" data-cite-source="' + esc(citeSrc) + '" title="Open in ' + citeProvider + '">' + citeLabel + '</a>';
    }
    var safePaperUrl = isSafeHttpUrl(item.url) ? item.url : '#';

    var payload = esc(JSON.stringify({
      url: safePaperUrl === '#' ? '' : safePaperUrl,
      arxivId: item.arxiv_id || item.pid || '',
      titleEn: item.title || '',
      titleZh: item.title_zh || '',
      authors: item.authors || '',
      question: item.q || '',
      questionEn: item.qe || '',
      method: item.m || '',
      methodEn: item.me || '',
      methodTag: item.method || '',
      result: item.r || '',
      resultEn: item.re || '',
      caveat: item.c || '',
      caveatEn: item.ce || '',
      summary: item.sum || '',
      status: item.status || 'submitted',
      statusLabel: item.status_label || '',
      reportDate: item.date || '',
      reportHref: (item.date && item.number) ? ('index.html#day/' + item.date + '/p' + item.number) : '',
      number: item.number ? String(item.number) : '',
      topics: Array.isArray(item.topics) ? item.topics : [],
      objects: Array.isArray(item.objects) ? item.objects : [],
      scixUrl: safeCiteUrl,
      citationCount: Number(item.citation_count || 0),
      citeSource: citeSrc
    }));

    var ledger = '';
    if (rankIdx) ledger += '<span class="rank-badge">#' + rankIdx + '</span>';
    if (simPct !== null && simPct !== undefined) {
      ledger += '<span class="sim-badge" title="Text similarity to seed paper">' + simPct + '% match</span>';
    }
    if (item.date && item.number) {
      ledger += '<a class="ledger-link" href="' + dayHash + '">' + esc(item.date) + ' #' + item.number + '</a><span class="ui-sep" aria-hidden="true"></span>';
    } else if (item.date) {
      ledger += '<span class="ledger-text">' + esc(item.date) + '</span><span class="ui-sep" aria-hidden="true"></span>';
    }
    ledger += '<a class="ledger-arxiv" href="' + esc(safePaperUrl) + '" target="_blank" rel="noopener noreferrer">' + esc(item.arxiv_id) + '</a>';
    if (item.status_label && item.status_label !== 'Submitted') {
      ledger += '<span class="ledger-status status-' + esc(item.status || 'submitted') + '">' + esc(item.status_label) + '</span>';
    }
    if (item.is_highlight) {
      ledger += '<span class="ledger-highlight">★ Highlight</span>';
    }

    var hasTitlePair = Boolean(item.title_zh && item.title);
    var hasDigest = Boolean(item.q || item.qe || item.m || item.me || item.r || item.re || item.c || item.ce);
    var hasEnDigest = Boolean(item.qe || item.me || item.re || item.ce);
    var useEnFallback = Boolean(hasDigest && !hasEnDigest && item.sum);
    var mBadge = item.method ? '<span class="ledger-method">[' + esc(item.method) + ']</span>' : '';
    var fields = '';
    if (hasDigest) {
      var rows = [
        [item.q, item.qe, '研究问题：', 'Research Question', ''],
        [item.m, item.me, '研究方法：', 'Method', mBadge],
        [item.r, item.re, '研究结果：', 'Results', ''],
        [item.c, item.ce, '潜在不足与延伸方向：', 'Limitations & Next Steps', '']
      ];
      rows.forEach(function(row) {
        if (row[0]) {
          fields += '<p class="corpus-field corpus-lang-zh' + ((row[1] || useEnFallback) ? ' has-en-pair' : '') + '"><strong data-en-label="' + esc(row[3]) + '">' + row[2] + '</strong>' + row[4] + esc(row[0]) + '</p>';
        }
        if (row[1]) {
          fields += '<p class="corpus-field corpus-lang-en' + (row[0] ? ' has-zh-pair' : '') + '"><strong>' + esc(row[3]) + ':</strong> ' + row[4] + esc(row[1]) + '</p>';
        }
      });
      if (useEnFallback) {
        fields += '<p class="corpus-field corpus-lang-en has-zh-pair"><strong>Abstract:</strong> ' + esc(item.sum) + '</p>';
      }
      fields = '<div class="corpus-fields">' + fields + '</div>';
    } else if (item.sum) {
      fields = '<div class="corpus-fields"><p class="corpus-field"><strong>Abstract:</strong> ' + esc(item.sum) + '</p></div>';
    }

    var sharedHtml = '';
    if (sharedTerms && sharedTerms.length) {
      var termHtml = sharedTerms.map(function(t) { return '<span>' + esc(t) + '</span>'; }).join('<span class="ui-sep" aria-hidden="true"></span>');
      sharedHtml = '<div class="rec-reason"><span class="rec-reason-kicker">Shared</span><span class="rec-reason-text">' + termHtml + '</span></div>';
    }

    var tagsBody = tHtml + oHtml + citeHtml;
    var tagsHtml = tagsBody ? ('<div class="corpus-tags">' + tagsBody + '</div>') : '';

    return '<article class="corpus-card" data-paper="' + payload + '">'
      + '<header class="corpus-card-head">'
      + '<div class="corpus-card-ledger">' + ledger + '</div>'
      + '<div class="corpus-card-actions">'
      + '<button type="button" class="corpus-action-btn corpus-star-btn" title="Mark as starred" aria-label="Mark as starred">' + CARD_ICONS.star + '</button>'
      + '<button type="button" class="corpus-action-btn corpus-copy-btn" title="Copy Markdown" aria-label="Copy Markdown">' + CARD_ICONS.copy + '</button>'
      + '<a class="corpus-action-btn" href="' + simHash + '" title="Find similar papers" aria-label="Find similar papers">' + CARD_ICONS.similar + '</a>'
      + '</div>'
      + '</header>'
      + (item.title_zh ? '<h3 class="corpus-title-zh corpus-lang-zh' + (hasTitlePair ? ' has-en-pair' : '') + '">' + esc(item.title_zh) + '</h3>' : '')
      + (item.title ? '<p class="corpus-title-en corpus-lang-en' + (hasTitlePair ? ' has-zh-pair' : '') + '">' + esc(item.title) + '</p>' : '')
      + (item.authors ? '<p class="corpus-authors">' + esc(item.authors) + '</p>' : '')
      + fields
      + sharedHtml
      + tagsHtml
      + '</article>';
  }

  function resetSearchControls() {
    if (cvQ) cvQ.value = '';
    if (cvDays) cvDays.value = '0';
    if (cvTopic) cvTopic.value = '';
    if (cvMethod) cvMethod.value = '';
    if (cvStatus) cvStatus.value = '';
    if (cvSort) cvSort.value = 'relevance';
  }

  function syncSearchHash() {
    if (curMode !== 'search' || !window.history || typeof window.history.replaceState !== 'function') return;
    var params = [];
    var q = cvQ ? cvQ.value.trim() : '';
    var d = cvDays ? cvDays.value : '0';
    var t = cvTopic ? cvTopic.value : '';
    var m = cvMethod ? cvMethod.value : '';
    var s = cvStatus ? cvStatus.value : '';
    var sort = cvSort ? cvSort.value : 'relevance';
    if (q) params.push('q=' + encodeURIComponent(q));
    if (d && d !== '0') params.push('days=' + encodeURIComponent(d));
    if (t) params.push('topic=' + encodeURIComponent(t));
    if (m) params.push('method=' + encodeURIComponent(m));
    if (s) params.push('status=' + encodeURIComponent(s));
    if (sort && sort !== 'relevance') params.push('sort=' + encodeURIComponent(sort));
    var nextHash = params.length ? ('#search/?' + params.join('&')) : '#search';
    if (window.location && window.location.hash !== nextHash) {
      try { window.history.replaceState(null, '', nextHash); } catch (_e) {}
    }
  }

  function runSearch(updateHash) {
    var t0 = Date.now();
    if (updateHash) syncSearchHash();
    if (cvFilters) cvFilters.style.display = 'flex';
    if (cvSimControls) {
      cvSimControls.hidden = true;
      cvSimControls.innerHTML = '';
    }
    if (cvIcon) cvIcon.innerHTML = ICON_SEARCH;
    loadIndex(function(items) {
      var q = cvQ ? cvQ.value.trim() : '';
      var wantDays = cvDays ? (parseInt(cvDays.value, 10) || 0) : 0;
      var wantTopic = cvTopic ? cvTopic.value : '';
      var wantMethod = cvMethod ? cvMethod.value : '';
      var wantStatus = cvStatus ? cvStatus.value : '';
      var sortBy = cvSort ? cvSort.value : 'relevance';
      var minDate = cutoffDate(wantDays);
      var tokens = tokenize(q);
      var out = [];
      items.forEach(function(it) {
        if (minDate && it.date && it.date < minDate) return;
        if (wantTopic && (it.topics || []).indexOf(wantTopic) === -1) return;
        if (wantMethod && (it.method || '').toLowerCase() !== wantMethod.toLowerCase()) return;
        if (wantStatus && (it.status || '').toLowerCase() !== wantStatus.toLowerCase()) return;
        var sc = scoreSearch(it, tokens);
        if (tokens.length && sc <= 0) return;
        out.push({ item: it, score: sc });
      });
      out.sort(function(a, b) {
        if (sortBy === 'citations') return (b.item.citation_count || 0) - (a.item.citation_count || 0) || b.score - a.score;
        if (sortBy === 'date') return (b.item.date || '').localeCompare(a.item.date || '') || b.score - a.score;
        return b.score - a.score || (b.item.date || '').localeCompare(a.item.date || '');
      });
      var elapsed = Math.max(1, Date.now() - t0);
      var matchWord = out.length === 1 ? 'match' : 'matches';
      if (cvTitle) cvTitle.textContent = 'Search Corpus';
      if (cvDesc) cvDesc.textContent = 'Cross-day bilingual archive';
      if (cvSub) cvSub.innerHTML = '<span>' + out.length + ' ' + matchWord + '</span><span class="ui-sep" aria-hidden="true"></span><span>' + elapsed + ' ms</span>';
      if (cvResults) {
        cvResults.innerHTML = out.length
          ? '<div class="corpus-list">' + out.slice(0, 80).map(function(p, idx) { return cardHtml(p.item, null, idx + 1); }).join('') + '</div>'
          : '<div class="corpus-empty"><p>No matching papers found.</p></div>';
      }
      if (typeof window.syncCorpusCards === 'function') window.syncCorpusCards();
    });
  }

  function runSimilar(rawPid, daysWindow) {
    var cleanPid = normalizeArxivId(rawPid);
    curSimPid = cleanPid || String(rawPid || '').trim();
    curSimDays = parseInt(daysWindow, 10) || 0;
    updateDocumentTitle(curSimPid ? ('Similar to ' + curSimPid) : 'Similar Papers');
    if (cvFilters) cvFilters.style.display = 'none';
    if (cvIcon) cvIcon.innerHTML = ICON_SIMILAR;
    loadIndex(function(items) {
      var seed = items.filter(function(it) {
        return it.pid === cleanPid
          || normalizeArxivId(it.pid) === cleanPid
          || normalizeArxivId(it.arxiv_id) === cleanPid;
      })[0];
      if (!seed) {
        if (cvTitle) cvTitle.textContent = 'Similar Papers';
        if (cvDesc) cvDesc.textContent = 'arXiv:' + curSimPid;
        if (cvSub) cvSub.textContent = '0 similar papers';
        if (cvSimControls) {
          cvSimControls.hidden = true;
          cvSimControls.innerHTML = '';
        }
        if (cvResults) {
          cvResults.innerHTML = '<div class="corpus-empty"><p><code>' + esc(curSimPid) + '</code> was not found in the corpus.</p><p><a href="#search">Browse corpus search &rarr;</a></p></div>';
        }
        return;
      }
      var seedWords = tokenize((seed.title || '') + ' ' + (seed.title_zh || '') + ' ' + itemDigestBlob(seed));
      var seedSet = {};
      seedWords.forEach(function(w) {
        var cleanW = w.replace(/^[^a-z0-9\u4e00-\u9fff]+|[^a-z0-9\u4e00-\u9fff]+$/g, '');
        if (cleanW.length > 2) seedSet[cleanW] = true;
      });
      var seedTopics = seed.topics || [];
      var seedObjs = seed.objects || [];
      var STOPWORDS = {
        about: 1, after: 1, also: 1, among: 1, analysis: 1, approximately: 1,
        based: 1, because: 1, been: 1, before: 1, between: 1, both: 1,
        case: 1, cases: 1, compare: 1, compared: 1, consistent: 1, could: 1,
        data: 1, did: 1, different: 1, does: 1, during: 1, each: 1,
        effect: 1, effects: 1, especially: 1, examine: 1, explore: 1,
        find: 1, finds: 1, first: 1, found: 1, from: 1, furthermore: 1,
        have: 1, hence: 1, here: 1, high: 1, however: 1, indicate: 1,
        indicates: 1, into: 1, investigate: 1, large: 1, less: 1, low: 1,
        made: 1, make: 1, many: 1, method: 1, methods: 1, might: 1,
        model: 1, models: 1, more: 1, moreover: 1, most: 1, must: 1,
        new: 1, observation: 1, observations: 1, observe: 1, observed: 1,
        only: 1, other: 1, over: 1, paper: 1, papers: 1, particularly: 1,
        possible: 1, potential: 1, present: 1, presented: 1, presents: 1,
        properties: 1, property: 1, provide: 1, provides: 1, relative: 1,
        report: 1, reported: 1, reports: 1, respectively: 1, result: 1,
        results: 1, reveal: 1, reveals: 1, should: 1, show: 1, shown: 1,
        shows: 1, significantly: 1, similar: 1, small: 1, some: 1,
        source: 1, sources: 1, studies: 1, study: 1, such: 1, suggest: 1,
        suggests: 1, system: 1, systems: 1, than: 1, that: 1, their: 1,
        them: 1, then: 1, there: 1, therefore: 1, these: 1, they: 1,
        this: 1, those: 1, three: 1, through: 1, thus: 1, time: 1,
        times: 1, two: 1, under: 1, use: 1, used: 1, using: 1, very: 1,
        well: 1, were: 1, what: 1, when: 1, where: 1, which: 1, while: 1,
        will: 1, with: 1, within: 1, without: 1, work: 1, would: 1
      };
      function signalStem(word) {
        var low = String(word || '').toLowerCase();
        if (!/^[a-z]{4,}$/.test(low)) return low;
        if (low.length > 4 && /ies$/.test(low)) return low.slice(0, -3) + 'y';
        if (low.length > 4 && /(shes|ches|xes|zes|ses)$/.test(low)) return low.slice(0, -2);
        if (/s$/.test(low) && !/(ss|us|is|os)$/.test(low)) return low.slice(0, -1);
        return low;
      }
      var minDate = cutoffDate(curSimDays);
      var scored = [];
      items.forEach(function(it) {
        if (it.pid === seed.pid) return;
        if (minDate && it.date && it.date < minDate) return;
        var sc = 0;
        var shared = [];
        var seenSignals = {};
        function pushSignal(label, isWord) {
          var key = isWord ? signalStem(label) : String(label || '').toLowerCase();
          if (!key || seenSignals[key]) return;
          seenSignals[key] = true;
          shared.push(label);
        }
        (it.topics || []).forEach(function(t) {
          if (seedTopics.indexOf(t) !== -1) {
            sc += 3;
            var shortLbl = (TOPIC_META[t] && TOPIC_META[t].short) || t;
            pushSignal(shortLbl, false);
            shortLbl.toLowerCase().split(/[\/\s]+/).forEach(function(part) {
              if (part.length >= 2) seenSignals[signalStem(part)] = true;
            });
          }
        });
        (it.objects || []).forEach(function(o) {
          if (seedObjs.indexOf(o) !== -1) {
            sc += 5;
            pushSignal(o, false);
          }
        });
        if (seed.method && it.method === seed.method) {
          sc += 1;
          pushSignal(it.method, false);
        }
        var seenW = {};
        var sharedWords = [];
        tokenize((it.title || '') + ' ' + (it.title_zh || '') + ' ' + itemDigestBlob(it)).forEach(function(w) {
          var cleanW = w.replace(/^[^a-z0-9\u4e00-\u9fff]+|[^a-z0-9\u4e00-\u9fff]+$/g, '');
          if (cleanW.length > 2 && seedSet[cleanW] && !seenW[cleanW]) {
            seenW[cleanW] = true;
            sc += 1;
            var stem = signalStem(cleanW);
            if (
              /^[a-z]{3,}$/.test(cleanW)
              && !STOPWORDS[cleanW]
              && !STOPWORDS[stem]
              && sharedWords.length < 8
            ) {
              sharedWords.push(cleanW);
            }
          }
        });
        sharedWords.forEach(function(w) {
          if (shared.length < 4) pushSignal(w, true);
        });
        if (sc > 0) scored.push({ item: it, score: sc, shared: shared.slice(0, 4) });
      });
      scored.sort(function(a, b) { return b.score - a.score; });
      var shownCount = Math.min(40, scored.length);
      var paperWord = shownCount === 1 ? 'similar paper' : 'similar papers';
      if (cvTitle) cvTitle.textContent = 'Similar Papers';
      if (cvDesc) cvDesc.textContent = 'arXiv:' + seed.pid;
      if (cvSub) cvSub.textContent = shownCount + ' ' + paperWord;
      if (cvSimControls) {
        var winTabs = [[0, 'All dates'], [30, 'Last 30d'], [90, 'Last 90d'], [180, 'Last 180d']].map(function(pair) {
          return '<button type="button" class="seg-item' + (curSimDays === pair[0] ? ' is-active' : '') + '" data-sim-days="' + pair[0] + '">' + pair[1] + '</button>';
        }).join('');
        cvSimControls.innerHTML = '<div class="recommend-controls"><div class="seg-group" aria-label="Time window">' + winTabs + '</div></div>';
        cvSimControls.hidden = false;
      }
      if (cvResults) {
        cvResults.innerHTML = scored.length
          ? '<div class="corpus-list">' + scored.slice(0, 40).map(function(x, idx) {
              var pct = Math.max(10, Math.min(98, Math.round((x.score / (x.score + 8)) * 100)));
              return cardHtml(x.item, pct, idx + 1, x.shared);
            }).join('') + '</div>'
          : '<div class="corpus-empty"><p>No similar papers found.</p></div>';
      }
      if (typeof window.syncCorpusCards === 'function') window.syncCorpusCards();
    });
  }

  function resolveValidDay(rawDay) {
    var dates = DATA.dates || [];
    var cand = safeDecode(rawDay);
    if (/^\d{4}-\d{2}-\d{2}$/.test(cand) && (!dates.length || dates.indexOf(cand) !== -1)) {
      return cand;
    }
    return dates.length ? dates[0] : '';
  }

  function resolveValidRollup(rawKind, rawKey) {
    var kind = safeDecode(rawKind);
    if (kind !== 'week' && kind !== 'month' && kind !== 'year') kind = 'month';
    var allowed = (DATA.periods && DATA.periods[kind + 's']) || [];
    var cand = safeDecode(rawKey);
    var validPat = kind === 'week'
      ? /^\d{4}-W\d{2}$/
      : (kind === 'month' ? /^\d{4}-\d{2}$/ : /^\d{4}$/);
    if (validPat.test(cand) && (!allowed.length || allowed.indexOf(cand) !== -1)) {
      return { kind: kind, key: cand };
    }
    return { kind: kind, key: allowed.length ? allowed[0] : '' };
  }

  function openSearchView(tail) {
    curMode = 'search';
    curKey = 'Search';
    syncNavBridge();
    updateSubbarUi();
    if (viewer) viewer.style.display = 'none';
    if (corpusView) corpusView.classList.add('is-visible');
    resetSearchControls();
    if (tail.indexOf('?') === 0) {
      tail.slice(1).split('&').forEach(function(pair) {
        var eqIdx = pair.indexOf('=');
        var k = safeDecode(eqIdx === -1 ? pair : pair.slice(0, eqIdx));
        var v = safeDecode(eqIdx === -1 ? '' : pair.slice(eqIdx + 1));
        if (k === 'sort' && cvSort) cvSort.value = v;
        if (k === 'topic' && cvTopic) cvTopic.value = v;
        if (k === 'method' && cvMethod) cvMethod.value = v;
        if (k === 'status' && cvStatus) cvStatus.value = v;
        if (k === 'days' && cvDays) cvDays.value = v;
        if (k === 'q' && cvQ) cvQ.value = v;
      });
    } else if (tail) {
      var decoded = safeDecode(tail);
      if (decoded.indexOf('topic:') === 0) {
        if (cvTopic) cvTopic.value = decoded.slice(6).trim();
      } else if (decoded.indexOf('method:') === 0) {
        if (cvMethod) cvMethod.value = decoded.slice(7).trim();
      } else if (cvQ) {
        cvQ.value = decoded;
      }
    }
    if (searchInput && cvQ) {
      searchInput.value = cvQ.value;
    }
    runSearch();
  }

  function route() {
    var h = String((window.location && window.location.hash) || '').replace(/^#/, '');
    if (!h || h === 'latest') {
      h = (DATA.dates || []).length ? ('day/' + DATA.dates[0]) : 'search';
    }
    pendingTarget = '';
    if (corpusView) corpusView.classList.remove('is-visible');
    if (viewer) viewer.style.display = 'block';

    if (h.indexOf('day/') === 0) {
      var parts = h.slice(4).split('/');
      var validDay = resolveValidDay(parts[0]);
      if (!validDay) {
        openSearchView('');
        return;
      }
      curMode = 'day';
      curKey = validDay;
      pendingTarget = /^p\d+$/.test(parts[1] || '') ? parts[1] : '';
      var reportFile = getReportPrefix() + curKey + '.html';
      var frag = pendingTarget ? ('#' + pendingTarget) : '';
      syncNavBridge();
      updateSubbarUi();
      if (viewer) {
        if (loadedReportFile !== reportFile) {
          loadedReportFile = reportFile;
          viewer.src = reportFile + frag;
        } else if (pendingTarget && viewer.contentWindow) {
          try {
            viewer.contentWindow.postMessage({type: 'arxiv-scroll-target', targetId: pendingTarget}, getPostMessageOrigin());
          } catch (_e) {}
        } else if (!pendingTarget) {
          viewer.src = reportFile;
        }
      }
      return;
    }

    if (h.indexOf('rollup/') === 0) {
      var rParts = h.slice(7).split('/');
      var resolved = resolveValidRollup(rParts[0] || 'month', rParts[1] || '');
      if (!resolved.key) {
        openSearchView('');
        return;
      }
      curMode = resolved.kind;
      curKey = resolved.key;
      syncNavBridge();
      updateSubbarUi();
      if (viewer) {
        loadedReportFile = 'rollups/' + curMode + '-' + curKey + '.html';
        viewer.src = loadedReportFile;
      }
      return;
    }

    if (h === 'starred') {
      curMode = 'starred';
      curKey = 'Starred';
      syncNavBridge();
      updateSubbarUi();
      if (viewer) {
        loadedReportFile = DATA.starred || 'starred.html';
        viewer.src = loadedReportFile;
      }
      return;
    }

    if (h.indexOf('similar/') === 0) {
      var simRaw = h.slice(8);
      var qIdx = simRaw.indexOf('?');
      var simPidPart = qIdx === -1 ? simRaw : simRaw.slice(0, qIdx);
      var simDays = 0;
      if (qIdx !== -1) {
        simRaw.slice(qIdx + 1).split('&').forEach(function(pair) {
          var eq = pair.indexOf('=');
          if (eq !== -1 && safeDecode(pair.slice(0, eq)) === 'days') {
            simDays = parseInt(safeDecode(pair.slice(eq + 1)), 10) || 0;
          }
        });
      }
      curMode = 'similar';
      curKey = 'Similar';
      syncNavBridge();
      updateSubbarUi();
      if (viewer) viewer.style.display = 'none';
      if (corpusView) corpusView.classList.add('is-visible');
      runSimilar(safeDecode(simPidPart), simDays);
      return;
    }

    if (h === 'search' || h.indexOf('search/') === 0) {
      openSearchView(h.indexOf('search/') === 0 ? h.slice(7) : '');
      return;
    }

    // unknown hash fallback: load latest report or corpus search instead of blank frame
    var fallbackDay = (DATA.dates || [])[0] || '';
    if (fallbackDay) {
      curMode = 'day';
      curKey = fallbackDay;
      var fallbackFile = getReportPrefix() + fallbackDay + '.html';
      syncNavBridge();
      updateSubbarUi();
      if (viewer) {
        loadedReportFile = fallbackFile;
        viewer.src = fallbackFile;
      }
    } else {
      openSearchView('');
    }
  }

  if (viewer) {
    viewer.addEventListener('load', function() {
      if (pendingTarget && viewer.contentWindow) {
        try {
          viewer.contentWindow.postMessage({type: 'arxiv-scroll-target', targetId: pendingTarget}, getPostMessageOrigin());
        } catch (_e) {}
      }
    });
  }

  if (topbarSearchForm) {
    topbarSearchForm.addEventListener('submit', function(e) {
      e.preventDefault();
      var qv = searchInput ? searchInput.value.trim() : '';
      window.location.hash = qv ? ('#search/' + encodeURIComponent(qv)) : '#search';
    });
  }

  if (cvFilters) {
    cvFilters.addEventListener('submit', function(e) {
      e.preventDefault();
      runSearch(true);
    });
  }

  if (cvReset) {
    cvReset.addEventListener('click', function(e) {
      e.preventDefault();
      resetSearchControls();
      if (searchInput) searchInput.value = '';
      window.location.hash = '#search';
      runSearch(false);
    });
  }

  document.querySelectorAll('.dim-tab').forEach(function(btn) {
    btn.addEventListener('click', function() {
      var dim = btn.dataset.dim;
      if (dim === 'day' && (DATA.dates || []).length) {
        window.location.hash = '#day/' + DATA.dates[0];
      } else if (dim && DATA.periods && (DATA.periods[dim + 's'] || []).length) {
        window.location.hash = '#rollup/' + dim + '/' + DATA.periods[dim + 's'][0];
      }
    });
  });

  document.querySelectorAll('[data-view]').forEach(function(btn) {
    btn.addEventListener('click', function() {
      if (btn.dataset.view === 'starred') window.location.hash = '#starred';
    });
  });

  if (calPrev) calPrev.addEventListener('click', function() { stepPeriod(1); });
  if (calNext) calNext.addEventListener('click', function() { stepPeriod(-1); });

  [cvQ, cvDays, cvTopic, cvMethod, cvStatus, cvSort].forEach(function(node) {
    if (!node) return;
    node.addEventListener('input', function() { runSearch(true); });
    node.addEventListener('change', function() { runSearch(true); });
  });

  if (cvSimControls) {
    cvSimControls.addEventListener('click', function(e) {
      var btn = e.target && e.target.closest ? e.target.closest('[data-sim-days]') : null;
      if (btn && curSimPid) {
        var nextDays = parseInt(btn.dataset.simDays, 10) || 0;
        var nextHash = '#similar/' + encodeURIComponent(curSimPid) + (nextDays > 0 ? ('?days=' + nextDays) : '');
        if (window.history && typeof window.history.replaceState === 'function') {
          try { window.history.replaceState(null, '', nextHash); } catch (_err) {}
        }
        runSimilar(curSimPid, nextDays);
      }
    });
  }

  window.addEventListener('hashchange', route);
  route();
})();
