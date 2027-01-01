/* Shared corpus card actions: Star, Save to Obsidian, Copy Markdown, and state sync. */
(function() {
  var UNMARKED_PREFIX = 'arxiv-report-obsidian-unmarked:';
  var ICONS = {
    star: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.8l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8L12 3.5z"/></svg>',
    starFilled: '<svg class="is-filled" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5l2.6 5.3 5.8.8-4.2 4.1 1 5.8L12 16.8l-5.2 2.7 1-5.8-4.2-4.1 5.8-.8L12 3.5z"/></svg>',
    bookmark: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5h10a1 1 0 0 1 1 1v15l-6-3.3-6 3.3v-15a1 1 0 0 1 1-1z"/></svg>',
    bookmarkFilled: '<svg class="is-filled" viewBox="0 0 24 24" aria-hidden="true"><path d="M7 4.5h10a1 1 0 0 1 1 1v15l-6-3.3-6 3.3v-15a1 1 0 0 1 1-1z"/></svg>',
    copy: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="8" y="8" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v1"/></svg>',
    check: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 13l4 4L19 7"/></svg>'
  };

  function cardData(card) {
    try {
      return JSON.parse(card.dataset.paper || '{}');
    } catch (_e) {
      return {};
    }
  }

  function cardBase(data) {
    return 'arxiv-report:' + (data.reportDate || 'corpus') + ':' + (data.arxivId || 'paper');
  }

  function snapshotFromData(data) {
    return {
      url: data.url || '',
      arxivId: data.arxivId || '',
      titleEn: data.titleEn || '',
      titleZh: data.titleZh || '',
      authors: data.authors || '',
      question: data.question || '',
      questionEn: data.questionEn || '',
      method: data.method || '',
      methodEn: data.methodEn || '',
      methodTag: data.methodTag || '',
      result: data.result || '',
      resultEn: data.resultEn || '',
      caveat: data.caveat || '',
      caveatEn: data.caveatEn || '',
      summary: data.summary || '',
      status: data.status || 'submitted',
      statusLabel: data.statusLabel || '',
      statusVisible: Boolean(data.statusLabel && data.statusLabel !== 'Submitted' && data.statusLabel !== '已投稿'),
      reportDate: data.reportDate || '',
      reportHref: data.reportHref || '',
      number: data.number ? String(data.number) : '',
      topics: Array.isArray(data.topics) ? data.topics : [],
      objects: Array.isArray(data.objects) ? data.objects : [],
      scixUrl: data.scixUrl || '',
      citationCount: Number(data.citationCount || 0),
      citeSource: data.citeSource || 'scix'
    };
  }

  function pruneSnapshotIfUnused(base) {
    try {
      var hasAny = localStorage.getItem(base + ':starred') === '1'
        || localStorage.getItem(base + ':obsidian') === '1'
        || localStorage.getItem(base + ':crafted') === '1';
      if (!hasAny) {
        localStorage.removeItem(base + ':paper');
      }
    } catch (_e) {}
  }

  function isObsidianSaved(base, arxivId) {
    try {
      if (localStorage.getItem(base + ':obsidian') === '1' || localStorage.getItem(base + ':crafted') === '1') {
        return true;
      }
      if (!arxivId || localStorage.getItem(UNMARKED_PREFIX + arxivId) === '1') return false;
    } catch (_e) {
      return false;
    }
    var ids = Array.isArray(window.__OBSIDIAN_SAVED_IDS__) ? window.__OBSIDIAN_SAVED_IDS__ : [];
    var bare = arxivId.replace(/v\d+$/i, '');
    return ids.indexOf(arxivId) !== -1 || ids.some(function(x) { return x.replace(/v\d+$/i, '') === bare; });
  }

  function extractMethodParts(method, methodTag) {
    var rawMethod = String(method || '').trim();
    var rawTag = String(methodTag || '').trim().replace(/^\[|\]$/g, '').trim();
    var m = rawMethod.match(/^\s*\[([A-Za-z][A-Za-z0-9_-]*)\]\s*/);
    if (m) {
      var extracted = m[1];
      var rest = rawMethod.slice(m[0].length).trim();
      var dup = rest.match(/^\s*\[([A-Za-z][A-Za-z0-9_-]*)\]\s*/);
      if (dup && dup[1].toLowerCase() === extracted.toLowerCase()) {
        rest = rest.slice(dup[0].length).trim();
      }
      var finalTag = rawTag || extracted;
      return { tag: finalTag, body: rest ? '[' + finalTag + '] ' + rest : '[' + finalTag + ']' };
    }
    if (rawTag && rawMethod) return { tag: rawTag, body: '[' + rawTag + '] ' + rawMethod };
    return { tag: rawTag, body: rawMethod };
  }

  function isEnglishLang() {
    try {
      if (document && document.documentElement && document.documentElement.dataset && document.documentElement.dataset.lang) {
        return document.documentElement.dataset.lang === 'en';
      }
    } catch (_e) {}
    return false;
  }

  function formatMarkdown(data, note) {
    var isEn = isEnglishLang();
    var qText = isEn ? (data.questionEn || data.question || '') : (data.question || data.questionEn || '');
    var mRaw = isEn ? (data.methodEn || data.method || '') : (data.method || data.methodEn || '');
    var rText = isEn ? (data.resultEn || data.result || '') : (data.result || data.resultEn || '');
    var cText = isEn ? (data.caveatEn || data.caveat || '') : (data.caveat || data.caveatEn || '');
    var summaryText = String(data.summary || '').trim();
    var methodParts = extractMethodParts(mRaw, data.methodTag);
    var lines = [
      data.titleEn || data.titleZh || 'Unknown',
      '',
      '[arXiv:' + (data.arxivId || 'Unknown') + '](' + (data.url || '') + ')',
      '',
      (isEn ? '**Authors:** ' : '**作者：** ') + (data.authors || 'Unknown'),
      ''
    ];
    var analysis = [];
    if (qText) analysis.push((isEn ? '**Research Question:** ' : '**研究问题：** ') + qText);
    if (methodParts.body) analysis.push((isEn ? '**Method:** ' : '**研究方法：** ') + methodParts.body);
    if (rText) analysis.push((isEn ? '**Results:** ' : '**研究结果：** ') + rText);
    if (cText) analysis.push((isEn ? '**Limitations & Next Steps:** ' : '**潜在不足与延伸方向：** ') + cText);
    if (!analysis.length && summaryText) {
      analysis.push((isEn ? '**Abstract:** ' : '**摘要：** ') + summaryText);
    }
    if (analysis.length) lines.push(analysis.join('\n'));
    if (note && note.trim()) {
      lines.push('', '---', '', (isEn ? '**Personal Note:** ' : '**个人备注：** ') + note.trim());
    }
    return lines.join('\n') + '\n';
  }

  function copyTextWithBtn(mdText, targetBtn, resyncAfter) {
    var oldHtml = targetBtn.innerHTML;
    var done = function() {
      targetBtn.innerHTML = ICONS.check;
      if (window.ArxivUI) window.ArxivUI.toast('Copied Markdown', { kind: 'success' });
      setTimeout(function() {
        targetBtn.innerHTML = oldHtml;
        if (resyncAfter) window.syncCorpusCards();
      }, 1500);
    };
    var fallbackCopy = function() {
      var ta = document.createElement('textarea');
      ta.value = mdText;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      ta.remove();
      done();
    };
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(mdText).then(done).catch(fallbackCopy);
    } else {
      fallbackCopy();
    }
  }

  window.syncCorpusCards = function() {
    document.querySelectorAll('.corpus-card').forEach(function(card) {
      var data = cardData(card);
      var base = cardBase(data);
      var starred = false;
      try { starred = localStorage.getItem(base + ':starred') === '1'; } catch (_e) {}
      var obs = isObsidianSaved(base, data.arxivId || '');
      card.classList.toggle('is-starred', starred);
      card.classList.toggle('is-obsidian', obs);
      var starBtn = card.querySelector('.corpus-star-btn');
      if (starBtn) {
        starBtn.classList.toggle('is-active', starred);
        starBtn.innerHTML = starred ? ICONS.starFilled : ICONS.star;
        starBtn.title = starred ? 'Remove star' : 'Mark as starred';
        if (starBtn.setAttribute) starBtn.setAttribute('aria-label', starBtn.title);
      }
      var obsBtn = card.querySelector('.corpus-obsidian-btn');
      if (obsBtn) {
        if (window.__ARXIV_CAN_WRITE__ === false) {
          obsBtn.style.display = 'none';
        } else {
          obsBtn.classList.toggle('is-active', obs);
          obsBtn.innerHTML = obs ? ICONS.bookmarkFilled : ICONS.bookmark;
          obsBtn.title = obs ? 'Remove Obsidian mark' : 'Save to Obsidian';
          if (obsBtn.setAttribute) obsBtn.setAttribute('aria-label', obsBtn.title);
        }
      }
    });
  };

  window.collectBrowserStarredPids = function() {
    var seen = {};
    var pids = [];
    try {
      for (var i = 0; i < localStorage.length; i += 1) {
        var key = localStorage.key(i);
        if (!key || key.indexOf('arxiv-report:') !== 0 || !key.endsWith(':starred')) continue;
        if (localStorage.getItem(key) !== '1') continue;
        var parts = key.split(':');
        var rawId = parts.length >= 3 ? parts[2] : '';
        var m = rawId.match(/(\d{4}\.\d{4,5}|[a-z-]+\/\d{7})/i);
        if (m && !seen[m[1]]) {
          seen[m[1]] = true;
          pids.push(m[1]);
        }
      }
    } catch (_e) {}
    return pids;
  };

  window.ArxivCards = {
    formatMarkdown: formatMarkdown,
    syncCorpusCards: window.syncCorpusCards,
    collectBrowserStarredPids: window.collectBrowserStarredPids
  };

  document.addEventListener('click', function(e) {
    var starBtn = e.target && e.target.closest ? e.target.closest('.corpus-star-btn') : null;
    if (starBtn) {
      var card = starBtn.closest('.corpus-card');
      if (!card) return;
      var data = cardData(card);
      var base = cardBase(data);
      try {
        var next = localStorage.getItem(base + ':starred') === '1' ? '' : '1';
        if (next) {
          localStorage.setItem(base + ':paper', JSON.stringify(snapshotFromData(data)));
          localStorage.setItem(base + ':starred', '1');
        } else {
          localStorage.removeItem(base + ':starred');
          pruneSnapshotIfUnused(base);
        }
      } catch (_e) {}
      window.syncCorpusCards();
      return;
    }

    var obsBtn = e.target && e.target.closest ? e.target.closest('.corpus-obsidian-btn') : null;
    if (obsBtn) {
      if (window.__ARXIV_CAN_WRITE__ === false) return;
      var oCard = obsBtn.closest('.corpus-card');
      if (!oCard) return;
      var oData = cardData(oCard);
      var oBase = cardBase(oData);
      var oid = oData.arxivId || '';
      if (isObsidianSaved(oBase, oid)) {
        try {
          localStorage.removeItem(oBase + ':obsidian');
          localStorage.removeItem(oBase + ':crafted');
          if (oid) localStorage.setItem(UNMARKED_PREFIX + oid, '1');
          pruneSnapshotIfUnused(oBase);
        } catch (_e) {}
        window.syncCorpusCards();
        if (window.ArxivUI) window.ArxivUI.toast('Removed Obsidian mark', { kind: 'info' });
        return;
      }
      var saveObsidianNote = function(note) {
        fetch('/api/obsidian/save', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            arxiv_id: oid,
            url: oData.url || '',
            title_en: oData.titleEn || '',
            title_zh: oData.titleZh || '',
            authors: oData.authors || '',
            question: oData.question || '',
            method: oData.method || '',
            method_tag: oData.methodTag || '',
            result: oData.result || '',
            caveat: oData.caveat || '',
            paper_status: oData.status || 'submitted',
            report_date: oData.reportDate || '',
            note: note || ''
          })
        }).then(function(r) {
          if (!r.ok) throw new Error('HTTP ' + r.status);
          return r.json();
        }).then(function() {
          try {
            if (oid) {
              localStorage.removeItem(UNMARKED_PREFIX + oid);
              if (Array.isArray(window.__OBSIDIAN_SAVED_IDS__) && window.__OBSIDIAN_SAVED_IDS__.indexOf(oid) === -1) {
                window.__OBSIDIAN_SAVED_IDS__.push(oid);
              }
            }
            localStorage.setItem(oBase + ':paper', JSON.stringify(snapshotFromData(oData)));
            localStorage.setItem(oBase + ':obsidian', '1');
          } catch (_e) {}
          window.syncCorpusCards();
          obsBtn.innerHTML = ICONS.check;
          if (window.ArxivUI) window.ArxivUI.toast('Saved to Obsidian', { kind: 'success' });
          setTimeout(function() { window.syncCorpusCards(); }, 1500);
        }).catch(function(err) {
          if (window.ArxivUI) window.ArxivUI.toast('Failed to save to Obsidian: ' + err.message, { kind: 'error' });
        });
      };
      if (window.ArxivUI && typeof window.ArxivUI.openNotePopover === 'function') {
        window.ArxivUI.openNotePopover(obsBtn, {
          title: 'Save to Obsidian',
          submitLabel: 'Save',
          secondaryLabel: 'Copy w/ note',
          onSubmit: saveObsidianNote,
          onSecondary: function(note) { copyTextWithBtn(formatMarkdown(oData, note), obsBtn, true); }
        });
      } else {
        saveObsidianNote('');
      }
      return;
    }

    var copyBtn = e.target && e.target.closest ? e.target.closest('.corpus-copy-btn') : null;
    if (copyBtn) {
      var cCard = copyBtn.closest('.corpus-card');
      if (!cCard) return;
      var cData = cardData(cCard);
      copyTextWithBtn(formatMarkdown(cData, ''), copyBtn, false);
    }
  });

  document.addEventListener('paper-state-change', window.syncCorpusCards);

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', window.syncCorpusCards);
  } else {
    window.syncCorpusCards();
  }
})();
