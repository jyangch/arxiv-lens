/* Shared UI shell helpers: manual/system theme sync, keyboard shortcuts, and calendar popover. */
(function() {
  var THEME_KEY = 'arxiv-report:theme';
  var LANG_KEY = 'arxiv-report:lang';

  function getPostMessageOrigin() {
    if (window.location && window.location.origin && window.location.origin !== 'null') {
      return window.location.origin;
    }
    return '*';
  }

  function isTrustedMessageOrigin(event) {
    if (!event) return false;
    if (!window.location) return true;
    var own = window.location.origin;
    if (!own || own === 'null') {
      return !event.origin || event.origin === 'null';
    }
    return event.origin === own;
  }

  function currentLang() {
    try {
      var saved = localStorage.getItem(LANG_KEY);
      if (saved === 'zh' || saved === 'en') return saved;
    } catch (_e) {}
    if (document.documentElement && document.documentElement.dataset && document.documentElement.dataset.lang) {
      return document.documentElement.dataset.lang === 'en' ? 'en' : 'zh';
    }
    if (window.__ARXIV_DEFAULT_LANG__ === 'en' || window.__ARXIV_DEFAULT_LANG__ === 'zh') {
      return window.__ARXIV_DEFAULT_LANG__;
    }
    return 'zh';
  }

  function broadcastLang(lang) {
    var targetOrigin = getPostMessageOrigin();
    document.querySelectorAll('iframe').forEach(function(frame) {
      try {
        if (frame.contentWindow) {
          frame.contentWindow.postMessage({type: 'arxiv-lang-change', lang: lang}, targetOrigin);
        }
      } catch (_e) {}
    });
  }

  function applyLang(lang, persist) {
    var norm = lang === 'en' ? 'en' : 'zh';
    if (document.documentElement && document.documentElement.dataset) {
      document.documentElement.dataset.lang = norm;
      document.documentElement.lang = norm === 'en' ? 'en' : 'zh-CN';
    }
    if (persist) {
      try { localStorage.setItem(LANG_KEY, norm); } catch (_e) {}
    }
    var btn = document.getElementById('lang-toggle');
    if (btn) {
      btn.classList.toggle('is-en', norm === 'en');
      btn.setAttribute('aria-pressed', norm === 'en' ? 'true' : 'false');
      btn.title = norm === 'en' ? 'Switch content language to Chinese (中文)' : 'Switch content language to English (EN)';
    }
    broadcastLang(norm);
  }

  function initLangToggle() {
    applyLang(currentLang(), false);
    var btn = document.getElementById('lang-toggle');
    if (btn) {
      btn.addEventListener('click', function() {
        var next = currentLang() === 'en' ? 'zh' : 'en';
        applyLang(next, true);
      });
    }
    window.addEventListener('storage', function(e) {
      if (e.key === LANG_KEY && (e.newValue === 'zh' || e.newValue === 'en')) {
        applyLang(e.newValue, false);
      }
    });
  }

  function systemTheme() {
    return window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches
      ? 'dark'
      : 'light';
  }

  function storedTheme() {
    try {
      var saved = localStorage.getItem(THEME_KEY);
      if (saved === 'light' || saved === 'dark') return saved;
    } catch (_e) {}
    return '';
  }

  function currentTheme() {
    var saved = storedTheme();
    if (saved) return saved;
    if (document.documentElement && document.documentElement.dataset && document.documentElement.dataset.theme) {
      return document.documentElement.dataset.theme;
    }
    return systemTheme();
  }

  function syncColorSchemeMeta(mode) {
    if (!document.querySelector) return;
    var meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) {
      meta.setAttribute('content', mode === 'light' || mode === 'dark' ? mode : 'light dark');
    }
  }

  function broadcastTheme(theme) {
    var targetOrigin = getPostMessageOrigin();
    document.querySelectorAll('iframe').forEach(function(frame) {
      try {
        if (frame.contentWindow) {
          frame.contentWindow.postMessage({type: 'arxiv-theme-change', theme: theme}, targetOrigin);
        }
      } catch (_e) {}
    });
  }

  function syncReportIframeHash() {
    var loc = (typeof window !== 'undefined' && window.location) ? window.location : null;
    var raw = String((loc && loc.hash) || '').replace(/^#/, '');
    if (!/^p\d+$/.test(raw)) return;
    var targetOrigin = getPostMessageOrigin();
    document.querySelectorAll('iframe').forEach(function(frame) {
      try {
        if (frame.contentWindow) {
          frame.contentWindow.postMessage({type: 'arxiv-scroll-target', targetId: raw}, targetOrigin);
        }
      } catch (_e) {}
    });
  }

  function bindIframeLoadSync() {
    document.querySelectorAll('iframe').forEach(function(frame) {
      if (frame.dataset && frame.dataset.hashSyncBound === '1') return;
      if (frame.dataset) frame.dataset.hashSyncBound = '1';
      frame.addEventListener('load', function() {
        broadcastTheme(currentTheme());
        broadcastLang(currentLang());
        syncReportIframeHash();
      });
    });
  }

  function applyTheme(theme, persist) {
    var norm = theme === 'dark' ? 'dark' : 'light';
    if (document.documentElement) {
      document.documentElement.dataset.theme = norm;
    }
    if (persist) {
      try {
        if (norm === systemTheme()) {
          if (typeof localStorage.removeItem === 'function') localStorage.removeItem(THEME_KEY);
          else localStorage.setItem(THEME_KEY, norm);
        } else {
          localStorage.setItem(THEME_KEY, norm);
        }
      } catch (_e) {}
    }
    syncColorSchemeMeta(storedTheme() || 'light dark');
    var btn = document.getElementById('theme-toggle');
    if (btn) {
      btn.classList.toggle('is-dark', norm === 'dark');
      btn.setAttribute('aria-pressed', norm === 'dark' ? 'true' : 'false');
      btn.title = norm === 'dark' ? 'Switch to Light Theme' : 'Switch to Dark Theme';
    }
    broadcastTheme(norm);
  }

  function initThemeToggle() {
    applyTheme(currentTheme(), false);
    var btn = document.getElementById('theme-toggle');
    if (btn) {
      btn.addEventListener('click', function() {
        var next = currentTheme() === 'dark' ? 'light' : 'dark';
        applyTheme(next, true);
      });
    }
    bindIframeLoadSync();
    if (window.matchMedia) {
      var mql = window.matchMedia('(prefers-color-scheme: dark)');
      if (mql && typeof mql.addEventListener === 'function') {
        mql.addEventListener('change', function(ev) {
          if (!storedTheme()) {
            applyTheme(ev.matches ? 'dark' : 'light', false);
          }
        });
      }
    }
    window.addEventListener('storage', function(e) {
      if (e.key === THEME_KEY) {
        if (e.newValue === 'light' || e.newValue === 'dark') {
          applyTheme(e.newValue, false);
        } else {
          applyTheme(systemTheme(), false);
        }
      }
    });
  }

  /* --- Shared non-blocking UI overlays: toast stack, note popover, native confirm dialog --- */

  function supportsPopover(node) {
    return Boolean(node && typeof node.showPopover === 'function' && typeof node.hidePopover === 'function');
  }

  var toastStack = null;
  var liveRegion = null;

  function ensureToastStack() {
    if (!document.body) return null;
    if (!toastStack) {
      toastStack = document.createElement('div');
      toastStack.className = 'ui-toast-stack';
      toastStack.setAttribute('role', 'region');
      toastStack.setAttribute('aria-label', 'Notifications');
      if (supportsPopover(toastStack)) {
        toastStack.setAttribute('popover', 'manual');
      }
      document.body.appendChild(toastStack);
    }
    if (!liveRegion) {
      liveRegion = document.createElement('div');
      liveRegion.className = 'ui-sr-live';
      liveRegion.setAttribute('aria-live', 'polite');
      liveRegion.setAttribute('aria-atomic', 'true');
      document.body.appendChild(liveRegion);
    }
    return toastStack;
  }

  function announceMessage(msg, isError) {
    if (typeof document.ariaNotify === 'function') {
      try {
        document.ariaNotify(msg, { priority: isError ? 'high' : 'normal' });
        return;
      } catch (_e) {}
    }
    if (liveRegion) {
      liveRegion.setAttribute('aria-live', isError ? 'assertive' : 'polite');
      liveRegion.textContent = '';
      setTimeout(function() { if (liveRegion) liveRegion.textContent = msg; }, 20);
    }
  }

  function showToast(message, opts) {
    var stack = ensureToastStack();
    if (!stack) return;
    opts = opts || {};
    var kind = opts.kind || 'info';
    var persistent = Boolean(opts.persistent || kind === 'error');
    var duration = typeof opts.duration === 'number' ? opts.duration : 2400;

    if (supportsPopover(stack)) {
      try { stack.showPopover(); } catch (_e) {}
    }

    var item = document.createElement('div');
    item.className = 'ui-toast' + (kind === 'success' ? ' is-success' : (kind === 'error' ? ' is-error' : ''));
    var txt = document.createElement('span');
    txt.textContent = String(message || '');
    var closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'ui-toast-close';
    closeBtn.setAttribute('aria-label', 'Dismiss notification');
    closeBtn.textContent = '\u00d7';

    var timer = null;
    var paused = false;
    function dismiss() {
      if (timer) clearTimeout(timer);
      item.classList.add('is-leaving');
      setTimeout(function() {
        if (item.parentNode) item.parentNode.removeChild(item);
        if (stack && !stack.children.length && supportsPopover(stack)) {
          try { stack.hidePopover(); } catch (_e) {}
        }
      }, 150);
    }
    function arm() {
      if (persistent || paused) return;
      if (timer) clearTimeout(timer);
      timer = setTimeout(dismiss, duration);
    }

    closeBtn.addEventListener('click', dismiss);
    item.addEventListener('mouseenter', function() { paused = true; if (timer) clearTimeout(timer); });
    item.addEventListener('mouseleave', function() { paused = false; arm(); });
    item.addEventListener('focusin', function() { paused = true; if (timer) clearTimeout(timer); });
    item.addEventListener('focusout', function() { paused = false; arm(); });

    item.appendChild(txt);
    item.appendChild(closeBtn);
    stack.appendChild(item);
    announceMessage(String(message || ''), kind === 'error');
    arm();
  }

  var activeNotePop = null;
  var activeNoteAnchor = null;

  function closeNotePopover(restoreFocus) {
    if (!activeNotePop) return;
    var pop = activeNotePop;
    var anchor = activeNoteAnchor;
    activeNotePop = null;
    activeNoteAnchor = null;
    if (supportsPopover(pop)) {
      try { pop.hidePopover(); } catch (_e) {}
    }
    pop.classList.remove('is-open');
    setTimeout(function() {
      if (pop.parentNode) pop.parentNode.removeChild(pop);
    }, 160);
    if (restoreFocus && anchor && typeof anchor.focus === 'function') {
      try { anchor.focus(); } catch (_e) {}
    }
  }

  function positionNotePopover(pop, anchorEl) {
    if (!anchorEl || typeof anchorEl.getBoundingClientRect !== 'function') return;
    var rect = anchorEl.getBoundingClientRect();
    var vw = window.innerWidth || 1024;
    var vh = window.innerHeight || 768;
    var popW = Math.min(320, vw - 24);
    var popH = 132;
    var gap = 8;

    var openAbove = (vh - rect.bottom < popH + 16) && (rect.top > popH + 16);
    var top = openAbove ? Math.max(12, rect.top - popH - gap) : Math.min(vh - popH - 12, rect.bottom + gap);
    var alignRight = rect.right >= popW + 12;
    var left = alignRight
      ? Math.min(vw - popW - 12, Math.max(12, rect.right - popW))
      : Math.max(12, Math.min(vw - popW - 12, rect.left));

    pop.style.top = Math.round(top) + 'px';
    pop.style.left = Math.round(left) + 'px';
    if (pop.style.setProperty) {
      pop.style.setProperty('--pop-origin', (openAbove ? 'bottom ' : 'top ') + (alignRight ? 'right' : 'left'));
    }
  }

  function openNotePopover(anchorEl, opts) {
    opts = opts || {};
    if (!document.body) {
      if (typeof opts.onSubmit === 'function') opts.onSubmit('');
      return;
    }
    if (activeNotePop && activeNoteAnchor === anchorEl) {
      closeNotePopover(true);
      return;
    }
    closeNotePopover(false);

    var pop = document.createElement('div');
    pop.className = 'ui-note-popover';
    pop.setAttribute('role', 'dialog');
    pop.setAttribute('aria-label', opts.title || 'Add personal note');
    var useNative = supportsPopover(pop);
    if (useNative) pop.setAttribute('popover', 'auto');

    var head = document.createElement('div');
    head.className = 'ui-note-head';
    var titleEl = document.createElement('p');
    titleEl.className = 'ui-note-title';
    titleEl.textContent = opts.title || 'Save to Obsidian';
    var closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'ui-note-close';
    closeBtn.setAttribute('aria-label', 'Cancel');
    closeBtn.textContent = '\u00d7';
    head.appendChild(titleEl);
    head.appendChild(closeBtn);

    var form = document.createElement('form');
    var input = document.createElement('input');
    input.type = 'text';
    input.className = 'ui-note-input';
    input.placeholder = opts.placeholder || 'Optional note (Enter to save)...';
    input.setAttribute('aria-label', 'Optional personal note');

    var actions = document.createElement('div');
    actions.className = 'ui-note-actions';
    if (opts.secondaryLabel && typeof opts.onSecondary === 'function') {
      var secBtn = document.createElement('button');
      secBtn.type = 'button';
      secBtn.className = 'ui-note-btn';
      secBtn.textContent = opts.secondaryLabel;
      secBtn.addEventListener('click', function() {
        var val = input.value;
        closeNotePopover(true);
        opts.onSecondary(val);
      });
      actions.appendChild(secBtn);
    }
    var subBtn = document.createElement('button');
    subBtn.type = 'submit';
    subBtn.className = 'ui-note-btn ui-note-btn-primary';
    subBtn.textContent = opts.submitLabel || 'Save';
    actions.appendChild(subBtn);

    form.appendChild(input);
    form.appendChild(actions);
    pop.appendChild(head);
    pop.appendChild(form);
    document.body.appendChild(pop);

    positionNotePopover(pop, anchorEl);
    activeNotePop = pop;
    activeNoteAnchor = anchorEl;

    if (useNative) {
      try { pop.showPopover(); } catch (_e) { pop.classList.add('is-open'); }
      pop.addEventListener('toggle', function(ev) {
        if (ev && ev.newState === 'closed' && activeNotePop === pop) {
          activeNotePop = null;
          var a = activeNoteAnchor;
          activeNoteAnchor = null;
          setTimeout(function() { if (pop.parentNode) pop.parentNode.removeChild(pop); }, 160);
          if (a && typeof a.focus === 'function') {
            try { a.focus(); } catch (_e) {}
          }
        }
      });
    } else {
      pop.classList.add('is-open');
    }

    closeBtn.addEventListener('click', function() { closeNotePopover(true); });
    form.addEventListener('submit', function(e) {
      e.preventDefault();
      var val = input.value;
      closeNotePopover(true);
      if (typeof opts.onSubmit === 'function') opts.onSubmit(val);
    });
    pop.addEventListener('click', function(e) { e.stopPropagation(); });

    setTimeout(function() {
      try { input.focus(); } catch (_e) {}
    }, 20);
  }

  function confirmDialog(opts) {
    opts = opts || {};
    var dlg = document.getElementById('confirm-dialog');
    if (!dlg || typeof dlg.showModal !== 'function') {
      if (typeof opts.onConfirm === 'function') opts.onConfirm();
      return;
    }
    var titleEl = document.getElementById('confirm-dialog-title');
    var bodyEl = document.getElementById('confirm-dialog-body');
    var okBtn = document.getElementById('confirm-dialog-ok');
    var cancelBtn = document.getElementById('confirm-dialog-cancel');
    if (titleEl) titleEl.textContent = opts.title || 'Confirm action';
    if (bodyEl) bodyEl.textContent = opts.body || '';
    if (okBtn) okBtn.textContent = opts.confirmLabel || 'Confirm';
    if (cancelBtn) cancelBtn.textContent = opts.cancelLabel || 'Cancel';

    function onClose() {
      dlg.removeEventListener('close', onClose);
      var choice = dlg.returnValue;
      dlg.returnValue = '';
      if (choice === 'confirm' && typeof opts.onConfirm === 'function') {
        opts.onConfirm();
      }
    }
    dlg.addEventListener('close', onClose);
    dlg.showModal();
  }

  function bindDialogLightDismissFallback() {
    var dlg = document.getElementById('confirm-dialog');
    if (!dlg || dlg.dataset.closedByBound === '1') return;
    if (typeof HTMLDialogElement !== 'undefined' && 'closedBy' in HTMLDialogElement.prototype) return;
    dlg.dataset.closedByBound = '1';
    var pressedOutside = false;
    function isOutside(e) {
      if (typeof dlg.getBoundingClientRect !== 'function') return false;
      var r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    }
    dlg.addEventListener('pointerdown', function(e) { pressedOutside = isOutside(e); });
    dlg.addEventListener('pointerup', function(e) {
      if (pressedOutside && isOutside(e) && typeof dlg.close === 'function') dlg.close('');
    });
  }

  window.ArxivUI = {
    toast: showToast,
    openNotePopover: openNotePopover,
    closeNotePopover: closeNotePopover,
    confirmDialog: confirmDialog
  };

  function initKeyboardShortcuts() {
    function isSlashShortcut(e) {
      if (!e || e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return false;
      return e.key === '/' || e.code === 'Slash';
    }

    function focusGlobalSearch() {
      var searchEl = document.getElementById('global-search-input');
      if (!searchEl) return false;
      if (typeof window.focus === 'function') window.focus();
      searchEl.focus();
      if (typeof searchEl.select === 'function') searchEl.select();
      return true;
    }

    document.addEventListener('keydown', function(e) {
      if (e.key === 'Escape') {
        if (activeNotePop) {
          closeNotePopover(true);
          return;
        }
        var pop = document.getElementById('cal-popover');
        var trig = document.getElementById('cal-trigger-btn');
        if (pop && !pop.hidden) {
          pop.hidden = true;
          if (trig) {
            trig.setAttribute('aria-expanded', 'false');
            if (typeof trig.focus === 'function') trig.focus();
          }
        }
        return;
      }
      if (isSlashShortcut(e)) {
        var active = document.activeElement;
        var tag = active ? active.tagName : '';
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (active && active.isContentEditable)) {
          return;
        }
        if (document.getElementById('global-search-input')) {
          e.preventDefault();
          focusGlobalSearch();
        } else if (window.self !== window.top && window.parent && typeof window.parent.postMessage === 'function') {
          e.preventDefault();
          try {
            window.parent.postMessage({type: 'arxiv-focus-search'}, getPostMessageOrigin());
          } catch (_err) {}
        }
      }
    });

    if (typeof window.addEventListener === 'function') {
      window.addEventListener('message', function(e) {
        if (!isTrustedMessageOrigin(e)) return;
        var msg = e && e.data;
        if (!msg || typeof msg !== 'object') return;
        if (msg.type === 'arxiv-focus-search') {
          focusGlobalSearch();
        } else if (msg.type === 'arxiv-theme-change' && (msg.theme === 'light' || msg.theme === 'dark')) {
          applyTheme(msg.theme, false);
        } else if (msg.type === 'arxiv-lang-change' && (msg.lang === 'zh' || msg.lang === 'en')) {
          applyLang(msg.lang, false);
        }
      });
    }
  }

  function pad2(n) {
    return n < 10 ? '0' + n : String(n);
  }

  function isoDateUTC(d) {
    return d.getUTCFullYear() + '-' + pad2(d.getUTCMonth() + 1) + '-' + pad2(d.getUTCDate());
  }

  function isoWeekUTC(d) {
    var tmp = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate()));
    var dayNum = tmp.getUTCDay() || 7;
    tmp.setUTCDate(tmp.getUTCDate() + 4 - dayNum);
    var yearStart = new Date(Date.UTC(tmp.getUTCFullYear(), 0, 1));
    var weekNo = Math.ceil(((tmp - yearStart) / 86400000 + 1) / 7);
    return tmp.getUTCFullYear() + '-W' + pad2(weekNo);
  }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  var syncCalendarNavFn = function() {};

  function initNavCalendar() {
    var trig = document.getElementById('cal-trigger-btn');
    var pop = document.getElementById('cal-popover');
    var wrap = document.getElementById('cal-wrap');
    if (!window.__ARXIV_NAV__ || !trig || !pop || !wrap) return;

    var MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    var WDAYS = ['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su'];
    var calTab = 'day';
    var viewYear = 2026;
    var viewMonth = 0;

    function getNavData() {
      return window.__ARXIV_NAV__ || {};
    }

    function closePopover() {
      pop.hidden = true;
      trig.setAttribute('aria-expanded', 'false');
    }

    function navigateTo(kind, key) {
      if (window.__ARXIV_STATIC_SITE__) {
        closePopover();
        if (kind === 'day') {
          window.location.hash = '#day/' + encodeURIComponent(key);
        } else {
          window.location.hash = '#rollup/' + encodeURIComponent(kind) + '/' + encodeURIComponent(key);
        }
        return;
      }
      if (kind === 'day') {
        window.location.href = '/r/' + encodeURIComponent(key);
      } else {
        window.location.href = '/summary/' + encodeURIComponent(kind) + '/' + encodeURIComponent(key);
      }
    }

    function syncInitialYM() {
      var data = getNavData();
      var dayOrder = data.dayOrder || [];
      var daysMap = data.days || {};
      var latestDay = data.latestDay || (dayOrder[0] || '');
      var anchor = '';
      if (data.mode === 'day' && /^\d{4}-\d{2}-\d{2}$/.test(data.currentKey || '')) {
        anchor = data.currentKey;
      } else if (data.mode === 'week' && data.currentKey) {
        for (var i = 0; i < dayOrder.length; i += 1) {
          var d = dayOrder[i];
          if (daysMap[d] && daysMap[d].week === data.currentKey) {
            anchor = d;
            break;
          }
        }
      } else if (data.mode === 'month' && /^\d{4}-\d{2}$/.test(data.currentKey || '')) {
        anchor = data.currentKey + '-01';
      } else if (data.mode === 'year' && /^\d{4}$/.test(data.currentKey || '')) {
        anchor = data.currentKey + '-01-01';
      }
      if (!anchor) anchor = latestDay || new Date().toISOString().slice(0, 10);
      viewYear = parseInt(anchor.slice(0, 4), 10) || 2026;
      viewMonth = (parseInt(anchor.slice(5, 7), 10) || 1) - 1;
    }

    function syncNavState() {
      var data = getNavData();
      calTab = (data.mode === 'week' || data.mode === 'month' || data.mode === 'year') ? data.mode : 'day';
      syncInitialYM();
    }

    syncCalendarNavFn = syncNavState;
    syncNavState();

    function ymIndex(dayStr, fallback) {
      if (!dayStr) return fallback;
      return parseInt(dayStr.slice(0, 4), 10) * 12 + parseInt(dayStr.slice(5, 7), 10) - 1;
    }

    function renderPopover() {
      var data = getNavData();
      var dayOrder = data.dayOrder || [];
      var weekOrder = data.weekOrder || [];
      var monthOrder = data.monthOrder || [];
      var yearOrder = data.yearOrder || [];
      var daysMap = data.days || {};
      var weeksMap = data.weeks || {};
      var monthsMap = data.months || {};
      var yearsMap = data.years || {};
      var latestDay = data.latestDay || (dayOrder[0] || '');
      var minDay = dayOrder.length ? dayOrder[dayOrder.length - 1] : latestDay;
      var maxDay = latestDay;

      var allYears = [];
      var allYMs = [];
      dayOrder.forEach(function(d) {
        var y = parseInt(String(d).slice(0, 4), 10);
        if (y) allYears.push(y);
        allYMs.push(ymIndex(d, 0));
      });
      monthOrder.forEach(function(mk) {
        var y = parseInt(String(mk).slice(0, 4), 10);
        var m = parseInt(String(mk).slice(5, 7), 10);
        if (y) allYears.push(y);
        if (y && m) allYMs.push(y * 12 + m - 1);
      });
      weekOrder.forEach(function(wk) {
        var y = parseInt(String(wk).slice(0, 4), 10);
        if (y) allYears.push(y);
      });
      yearOrder.forEach(function(yk) {
        var y = parseInt(String(yk), 10);
        if (y) allYears.push(y);
      });
      var minBoundY = allYears.length ? Math.min.apply(null, allYears) : viewYear;
      var maxBoundY = allYears.length ? Math.max.apply(null, allYears) : viewYear;
      var minBoundYM = allYMs.length ? Math.min.apply(null, allYMs) : (viewYear * 12 + viewMonth);
      var maxBoundYM = allYMs.length ? Math.max.apply(null, allYMs) : (viewYear * 12 + viewMonth);

      pop.innerHTML = '';

      function makeStepBtn(dir, label) {
        var b = el('button', 'cal-step');
        b.type = 'button';
        b.setAttribute('aria-label', label);
        b.innerHTML =
          '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="' +
          (dir < 0 ? '15 18 9 12 15 6' : '9 6 15 12 9 18') +
          '"/></svg>';
        return b;
      }

      var tabRow = el('div', 'cal-tabs');
      [
        ['day', 'Day'],
        ['week', 'Week'],
        ['month', 'Month'],
        ['year', 'Year']
      ].forEach(function(pair) {
        var b = el('button', 'cal-tab' + (calTab === pair[0] ? ' is-active' : ''), pair[1]);
        b.type = 'button';
        b.addEventListener('click', function(e) {
          e.stopPropagation();
          calTab = pair[0];
          renderPopover();
        });
        tabRow.appendChild(b);
      });
      pop.appendChild(tabRow);

      if (calTab === 'year') {
        var yGrid = el('div', 'cal-years-grid');
        if (!yearOrder.length) {
          yGrid.appendChild(el('p', 'cal-empty', 'No archived years yet.'));
        } else {
          yearOrder.forEach(function(yk) {
            var info = yearsMap[yk] || {};
            var btn = el('button', 'cal-period-cell' + (data.mode === 'year' && data.currentKey === yk ? ' is-sel' : ''));
            btn.type = 'button';
            btn.appendChild(el('span', 'cal-p-lbl', yk));
            var yCnt = info.count || 0;
            btn.appendChild(el('span', 'cal-p-cnt', yCnt + (yCnt === 1 ? ' paper' : ' papers')));
            btn.addEventListener('click', function() {
              navigateTo('year', yk);
            });
            yGrid.appendChild(btn);
          });
        }
        pop.appendChild(yGrid);
        return;
      }

      if (calTab === 'month') {
        var mHead = el('div', 'cal-head');
        var prevY = makeStepBtn(-1, 'Previous year');
        var nextY = makeStepBtn(1, 'Next year');
        var minY = minBoundY;
        var maxY = maxBoundY;
        prevY.disabled = viewYear <= minY;
        nextY.disabled = viewYear >= maxY;
        prevY.addEventListener('click', function(e) {
          e.stopPropagation();
          viewYear -= 1;
          renderPopover();
        });
        nextY.addEventListener('click', function(e) {
          e.stopPropagation();
          viewYear += 1;
          renderPopover();
        });
        mHead.appendChild(prevY);
        mHead.appendChild(el('span', 'cal-head-title', String(viewYear)));
        mHead.appendChild(nextY);
        pop.appendChild(mHead);

        var mGrid = el('div', 'cal-months-grid');
        for (var mIdx = 0; mIdx < 12; mIdx += 1) {
          var mk = viewYear + '-' + pad2(mIdx + 1);
          var minfo = monthsMap[mk];
          if (minfo) {
            var mb = el('button', 'cal-period-cell' + (data.mode === 'month' && data.currentKey === mk ? ' is-sel' : ''));
            mb.type = 'button';
            mb.appendChild(el('span', 'cal-p-lbl', MONTHS[mIdx]));
            mb.appendChild(el('span', 'cal-p-cnt', String(minfo.count || 0)));
            (function(targetKey) {
              mb.addEventListener('click', function() {
                navigateTo('month', targetKey);
              });
            })(mk);
            mGrid.appendChild(mb);
          } else {
            var ms = el('span', 'cal-period-cell is-disabled');
            ms.appendChild(el('span', 'cal-p-lbl', MONTHS[mIdx]));
            ms.appendChild(el('span', 'cal-p-cnt', '·'));
            mGrid.appendChild(ms);
          }
        }
        pop.appendChild(mGrid);
        return;
      }

      // Day or Week 8-column calendar matrix
      if (calTab === 'day') {
        var jumpForm = el('form', 'cal-jump-row');
        var jumpInput = el('input', 'cal-jump-input');
        jumpInput.type = 'date';
        jumpInput.value = (data.mode === 'day' && data.currentKey) ? data.currentKey : (maxDay || '');
        if (minDay) jumpInput.min = minDay;
        if (maxDay) jumpInput.max = maxDay;
        jumpInput.setAttribute('aria-label', 'Jump to archived digest date');
        var jumpBtn = el('button', 'cal-jump-btn', 'Go');
        jumpBtn.type = 'submit';
        var jumpMsg = el('span', 'cal-jump-msg');
        jumpForm.appendChild(jumpInput);
        jumpForm.appendChild(jumpBtn);
        jumpForm.addEventListener('submit', function(e) {
          e.preventDefault();
          var targetDay = String(jumpInput.value || '').trim();
          if (!targetDay) return;
          if (!daysMap[targetDay]) {
            jumpMsg.textContent = 'No archived digest on ' + targetDay;
            jumpMsg.hidden = false;
            return;
          }
          navigateTo('day', targetDay);
        });
        pop.appendChild(jumpForm);
        jumpMsg.hidden = true;
        pop.appendChild(jumpMsg);
      }
      var head = el('div', 'cal-head');
      var prevM = makeStepBtn(-1, 'Previous month');
      var nextM = makeStepBtn(1, 'Next month');
      var curYM = viewYear * 12 + viewMonth;
      prevM.disabled = curYM <= minBoundYM;
      nextM.disabled = curYM >= maxBoundYM;
      prevM.addEventListener('click', function(e) {
        e.stopPropagation();
        if (viewMonth === 0) {
          viewMonth = 11;
          viewYear -= 1;
        } else {
          viewMonth -= 1;
        }
        renderPopover();
      });
      nextM.addEventListener('click', function(e) {
        e.stopPropagation();
        if (viewMonth === 11) {
          viewMonth = 0;
          viewYear += 1;
        } else {
          viewMonth += 1;
        }
        renderPopover();
      });
      head.appendChild(prevM);
      head.appendChild(el('span', 'cal-head-title', MONTHS[viewMonth] + ' ' + viewYear));
      head.appendChild(nextM);
      pop.appendChild(head);

      var grid = el('div', 'cal-grid');
      grid.appendChild(el('span', 'cal-wd', 'Wk'));
      WDAYS.forEach(function(w) {
        grid.appendChild(el('span', 'cal-wd', w));
      });

      var first = new Date(Date.UTC(viewYear, viewMonth, 1));
      var last = new Date(Date.UTC(viewYear, viewMonth + 1, 0));
      var offset = (first.getUTCDay() + 6) % 7;
      var cursor = new Date(first);
      cursor.setUTCDate(first.getUTCDate() - offset);

      for (var row = 0; row < 6; row += 1) {
        var monday = new Date(cursor);
        monday.setUTCDate(cursor.getUTCDate() + row * 7);
        if (monday > last) break;

        var wkKey = isoWeekUTC(monday);
        var wkInfo = weeksMap[wkKey];
        var wkSel = data.mode === 'week' && data.currentKey === wkKey;
        if (wkInfo) {
          var wkBtn = el('button', 'cal-wk has-data' + (wkSel ? ' is-sel' : ''), wkKey.split('-')[1]);
          wkBtn.type = 'button';
          var wkCnt = wkInfo.count || 0;
          wkBtn.title = wkKey + ' \u00b7 ' + wkCnt + (wkCnt === 1 ? ' paper' : ' papers');
          (function(targetWeek) {
            wkBtn.addEventListener('click', function() {
              navigateTo('week', targetWeek);
            });
          })(wkKey);
          grid.appendChild(wkBtn);
        } else {
          grid.appendChild(el('span', 'cal-wk is-empty', wkKey.split('-')[1]));
        }

        for (var col = 0; col < 7; col += 1) {
          var cellDate = new Date(monday);
          cellDate.setUTCDate(monday.getUTCDate() + col);
          var dStr = isoDateUTC(cellDate);
          var dInfo = daysMap[dStr];
          var isOut = cellDate.getUTCMonth() !== viewMonth;
          var inSelWeek = data.mode === 'week' && data.currentKey === wkKey;
          var isSelDay = data.mode === 'day' && data.currentKey === dStr;

          if (dInfo) {
            var dBtn = el(
              'button',
              'cal-day has-report' + (isOut ? ' is-out' : '') + (isSelDay ? ' is-sel' : '') + (inSelWeek ? ' is-week-hi' : ''),
              String(cellDate.getUTCDate())
            );
            dBtn.type = 'button';
            var dCnt = dInfo.count || 0;
            dBtn.title = dStr + ' \u00b7 ' + dCnt + (dCnt === 1 ? ' paper' : ' papers');
            (function(targetDay, targetWk) {
              dBtn.addEventListener('click', function() {
                if (calTab === 'week' && weeksMap[targetWk]) {
                  navigateTo('week', targetWk);
                } else {
                  navigateTo('day', targetDay);
                }
              });
            })(dStr, wkKey);
            grid.appendChild(dBtn);
          } else {
            grid.appendChild(
              el(
                'span',
                'cal-day is-empty' + (isOut ? ' is-out' : '') + (inSelWeek ? ' is-week-hi' : ''),
                String(cellDate.getUTCDate())
              )
            );
          }
        }
      }
      pop.appendChild(grid);
    }

    function alignCalendarPopover() {
      if (!trig || typeof trig.getBoundingClientRect !== 'function' || !pop.style) return;
      var rect = trig.getBoundingClientRect();
      var vw = window.innerWidth || 1024;
      var estW = 310;
      if (rect.left + estW > vw - 12 && rect.right > estW) {
        pop.style.left = 'auto';
        pop.style.right = '0';
        if (pop.style.setProperty) pop.style.setProperty('--pop-origin', 'top right');
      } else {
        pop.style.left = '0';
        pop.style.right = 'auto';
        if (pop.style.setProperty) pop.style.setProperty('--pop-origin', 'top left');
      }
    }

    trig.addEventListener('click', function(e) {
      e.stopPropagation();
      var willOpen = pop.hidden;
      if (willOpen) {
        syncNavState();
        renderPopover();
        alignCalendarPopover();
        pop.hidden = false;
        trig.setAttribute('aria-expanded', 'true');
      } else {
        closePopover();
      }
    });

    pop.addEventListener('click', function(e) {
      e.stopPropagation();
    });

    document.addEventListener('click', function(e) {
      if (!pop.hidden && !wrap.contains(e.target)) {
        closePopover();
      }
    });

    if (typeof window.addEventListener === 'function') {
      window.addEventListener('hashchange', function() {
        if (!pop.hidden) closePopover();
      });
    }
  }

  function initGenerateGuard() {
    var details = document.getElementById('gen-details');
    var form = document.getElementById('generate-form');
    var dateInput = document.getElementById('date-input');
    var forceInput = document.getElementById('generate-force-input');
    var hint = document.getElementById('gen-date-hint');
    if (!form || !dateInput || form.dataset.guardBound === '1') return;
    form.dataset.guardBound = '1';

    var nav = window.__ARXIV_NAV__ || {};
    var daysMap = nav.days || {};

    function updateHint() {
      if (forceInput) forceInput.value = '';
      if (!hint) return;
      var val = String(dateInput.value || '').trim();
      var info = daysMap[val];
      if (!val || !info) {
        hint.hidden = true;
        hint.innerHTML = '';
        return;
      }
      hint.innerHTML = '';
      var hCnt = info.count || 0;
      var msg = el('span', '', 'Digest already exists (' + hCnt + (hCnt === 1 ? ' paper' : ' papers') + ') \u00b7 ');
      var link = el('a', '', 'Open existing \u2192');
      link.href = '/r/' + encodeURIComponent(val);
      hint.appendChild(msg);
      hint.appendChild(link);
      hint.hidden = false;
    }

    dateInput.addEventListener('input', updateHint);
    dateInput.addEventListener('change', updateHint);
    updateHint();

    form.addEventListener('submit', function(e) {
      var val = String(dateInput.value || '').trim();
      if (val && daysMap[val] && forceInput && forceInput.value !== '1') {
        e.preventDefault();
        e.stopImmediatePropagation();
        confirmDialog({
          title: 'Overwrite existing digest?',
          body: 'A daily digest for ' + val + ' already exists. Regenerating will replace the archived report.',
          confirmLabel: 'Regenerate & Overwrite',
          cancelLabel: 'Cancel',
          onConfirm: function() {
            forceInput.value = '1';
            if (details) details.open = false;
            if (typeof htmx !== 'undefined' && typeof htmx.trigger === 'function') {
              htmx.trigger(form, 'submit');
            } else if (typeof form.requestSubmit === 'function') {
              form.requestSubmit();
            } else {
              form.submit();
            }
          }
        });
        return;
      }
      if (details) details.open = false;
    }, true);
  }

  function initRollupTabs() {
    if (!document.querySelectorAll) return;
    var bars = document.querySelectorAll('[data-rollup-tabs]');
    if (!bars || !bars.length) return;

    function normalizeTabHash(raw) {
      var key = String(raw || '').replace(/^#/, '').toLowerCase();
      if (key === 'top-cited') return 'cited';
      if (key === 'overview' || key === 'highlights' || key === 'cited') return key;
      return '';
    }

    bars.forEach(function(bar) {
      if (bar.dataset && bar.dataset.tabsBound === '1') return;
      if (bar.dataset) bar.dataset.tabsBound = '1';

      var root = bar.closest ? bar.closest('.rollup-page') : document;
      var scope = root || document;
      var tabs = Array.prototype.slice.call(bar.querySelectorAll('[data-rollup-tab]'));
      var panels = Array.prototype.slice.call(scope.querySelectorAll('[data-rollup-panel]'));
      var citedLink = bar.querySelector ? bar.querySelector('.rollup-cited-link') : null;
      if (!tabs.length || !panels.length) return;

      function activate(key, updateHash, focusTab) {
        var resolved = key;
        var hasTarget = tabs.some(function(t) { return t.dataset && t.dataset.rollupTab === resolved; });
        if (!hasTarget) resolved = tabs[0].dataset ? tabs[0].dataset.rollupTab : 'overview';

        tabs.forEach(function(t) {
          var on = t.dataset && t.dataset.rollupTab === resolved;
          t.classList.toggle('is-active', on);
          t.setAttribute('aria-selected', on ? 'true' : 'false');
          t.setAttribute('tabindex', on ? '0' : '-1');
          if (on && focusTab && typeof t.focus === 'function') t.focus();
        });
        panels.forEach(function(p) {
          p.hidden = !(p.dataset && p.dataset.rollupPanel === resolved);
        });
        if (citedLink) citedLink.hidden = resolved !== 'cited';

        if (updateHash && window.history && typeof window.history.replaceState === 'function' && window.location) {
          var base = (window.location.pathname || '') + (window.location.search || '');
          var nextUrl = resolved === 'overview' ? base : base + '#' + resolved;
          try { window.history.replaceState(null, '', nextUrl); } catch (_e) {}
        }
      }

      tabs.forEach(function(tab, idx) {
        tab.addEventListener('click', function() {
          activate(tab.dataset ? tab.dataset.rollupTab : 'overview', true, false);
        });
        tab.addEventListener('keydown', function(e) {
          if (!e) return;
          var nextIdx = -1;
          if (e.key === 'ArrowRight') nextIdx = (idx + 1) % tabs.length;
          else if (e.key === 'ArrowLeft') nextIdx = (idx - 1 + tabs.length) % tabs.length;
          else if (e.key === 'Home') nextIdx = 0;
          else if (e.key === 'End') nextIdx = tabs.length - 1;
          if (nextIdx !== -1) {
            e.preventDefault();
            var nextKey = tabs[nextIdx].dataset ? tabs[nextIdx].dataset.rollupTab : 'overview';
            activate(nextKey, true, true);
          }
        });
      });

      function syncFromHash() {
        var h = window.location ? normalizeTabHash(window.location.hash) : '';
        activate(h || 'overview', false, false);
      }

      syncFromHash();
      window.addEventListener('hashchange', syncFromHash);
    });
  }

  function boot() {
    initLangToggle();
    initThemeToggle();
    syncReportIframeHash();
    initKeyboardShortcuts();
    initNavCalendar();
    initGenerateGuard();
    initRollupTabs();
    bindDialogLightDismissFallback();
    window.addEventListener('hashchange', syncReportIframeHash);
    document.addEventListener('click', function(e) {
      if (activeNotePop && !supportsPopover(activeNotePop)) {
        if (!activeNotePop.contains(e.target) && (!activeNoteAnchor || !activeNoteAnchor.contains(e.target))) {
          closeNotePopover(false);
        }
      }
      var details = document.getElementById('gen-details');
      if (details && details.open && !details.contains(e.target)) {
        details.open = false;
      }
    });
    document.addEventListener('keydown', function(e) {
      if (e.key === 'Escape') {
        var details = document.getElementById('gen-details');
        if (details && details.open) details.open = false;
      }
    });
    if (document.body) {
      document.body.addEventListener('htmx:afterSwap', function() {
        initGenerateGuard();
        initRollupTabs();
        bindIframeLoadSync();
        syncReportIframeHash();
      });
    }
  }

  window.ArxivShell = {
    applyTheme: applyTheme,
    applyLang: applyLang,
    broadcastTheme: broadcastTheme,
    broadcastLang: broadcastLang,
    isoDateUTC: isoDateUTC,
    syncCalendarNav: function() { syncCalendarNavFn(); }
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
