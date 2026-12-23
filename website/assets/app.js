/* Bay website behavior. Every page is readable without this file. */
(function () {
  var root = document.documentElement;
  var relRoot = root.getAttribute('data-root') || './';
  var liveRegion = document.getElementById('live-status');

  function announce(msg) {
    if (!liveRegion) return;
    liveRegion.textContent = '';
    setTimeout(function () { liveRegion.textContent = msg; }, 20);
  }

  function isDark() {
    var cur = root.getAttribute('data-theme');
    return cur ? cur === 'dark' : matchMedia('(prefers-color-scheme:dark)').matches;
  }

  /* Theme toggle */
  var themeBtn = document.getElementById('theme-toggle');
  function syncThemeUI() {
    if (!themeBtn) return;
    var dark = isDark();
    themeBtn.setAttribute('aria-label', 'Use the ' + (dark ? 'light' : 'dark') + ' theme');
  }
  syncThemeUI();
  if (themeBtn) {
    themeBtn.addEventListener('click', function () {
      var next = isDark() ? 'light' : 'dark';
      root.setAttribute('data-theme', next);
      try { localStorage.setItem('bay-theme', next); } catch (e) {}
      syncThemeUI();
      window.dispatchEvent(new CustomEvent('bay-theme-change', { detail: { dark: next === 'dark' } }));
    });
  }

  /* Mobile sidebar drawer */
  var navBtn = document.getElementById('nav-btn');
  var closeNavBtn = document.getElementById('nav-close');
  var backdrop = document.getElementById('nav-backdrop');
  function setNav(open) {
    document.body.classList.toggle('nav-open', open);
    if (navBtn) navBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open && closeNavBtn) closeNavBtn.focus();
  }
  if (navBtn) navBtn.addEventListener('click', function () { setNav(!document.body.classList.contains('nav-open')); });
  if (closeNavBtn) closeNavBtn.addEventListener('click', function () { setNav(false); if (navBtn) navBtn.focus(); });
  if (backdrop) backdrop.addEventListener('click', function () { setNav(false); });
  document.querySelectorAll('.side a').forEach(function (a) {
    a.addEventListener('click', function () { setNav(false); });
  });

  /* Scroll active sidebar link into view on load */
  var side = document.getElementById('site-nav');
  var activeSide = side && side.querySelector('a[aria-current]');
  if (activeSide) side.scrollTop = Math.max(0, activeSide.offsetTop - side.clientHeight / 2);

  /* Clipboard helper */
  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); resolve(); }
      catch (err) { reject(err); }
      finally { document.body.removeChild(ta); }
    });
  }

  function flashButton(btn, doneText) {
    var orig = btn.getAttribute('data-orig') || btn.textContent;
    btn.setAttribute('data-orig', orig);
    btn.textContent = doneText;
    btn.classList.add('copied');
    announce(doneText);
    setTimeout(function () {
      btn.textContent = orig;
      btn.classList.remove('copied');
    }, 1500);
  }

  /* Code block copy buttons + hero copy buttons */
  document.querySelectorAll('[data-copy-target]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var sel = btn.getAttribute('data-copy-target');
      var el = sel ? document.getElementById(sel) : null;
      if (!el) return;
      copyText(el.textContent || '').then(function () { flashButton(btn, 'Copied'); }).catch(function () {});
    });
  });

  document.querySelectorAll('.code-block .copy-btn').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var block = btn.closest('.code-block');
      var code = block ? block.querySelector('pre code') : null;
      if (!code) return;
      copyText(code.textContent || '').then(function () { flashButton(btn, 'Copied'); }).catch(function () {});
    });
  });

  /* Copy Raw Markdown button */
  document.querySelectorAll('[data-copy-raw]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      var rawHref = btn.getAttribute('data-copy-raw');
      if (!rawHref) return;
      fetch(rawHref)
        .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.text(); })
        .then(function (md) { return copyText(md); })
        .then(function () { flashButton(btn, 'Copied'); })
        .catch(function () { flashButton(btn, 'Could not copy'); });
    });
  });

  /* Heading anchor click-to-copy URL */
  document.querySelectorAll('article .anchor').forEach(function (a) {
    a.addEventListener('click', function () {
      var url = window.location.origin + window.location.pathname + a.getAttribute('href');
      copyText(url).then(function () { announce('Section link copied'); }).catch(function () {});
    });
  });

  /* Sticky Right-Hand TOC Scroll-Spy */
  var tocLinks = Array.from(document.querySelectorAll('.toc-rail a[href^="#"]'));
  if (tocLinks.length > 0) {
    var tracked = tocLinks.map(function (a) {
      var id = decodeURIComponent(a.getAttribute('href').slice(1));
      return { link: a, el: document.getElementById(id) };
    }).filter(function (item) { return item.el !== null; });

    function updateActiveHeading() {
      if (!tracked.length) return;
      var cutoff = window.scrollY + 110;
      var current = tracked[0];
      for (var i = 0; i < tracked.length; i++) {
        if (tracked[i].el.getBoundingClientRect().top + window.scrollY <= cutoff) current = tracked[i];
        else break;
      }
      tocLinks.forEach(function (l) { l.classList.remove('active'); });
      if (current) current.link.classList.add('active');
    }

    var rafId = 0;
    window.addEventListener('scroll', function () {
      if (rafId) return;
      rafId = requestAnimationFrame(function () {
        rafId = 0;
        updateActiveHeading();
      });
    }, { passive: true });
    updateActiveHeading();
  }

  /* Full-Text Client-Side Search Modal */
  var searchModal = document.getElementById('search-modal');
  var searchInput = document.getElementById('search-input');
  var searchResults = document.getElementById('search-results');
  var searchCount = document.getElementById('search-count');
  var indexData = null;
  var indexPromise = null;
  var selectedIdx = 0;
  var lastFocused = null;

  function loadSearchIndex() {
    if (indexData) return Promise.resolve(indexData);
    if (!indexPromise) {
      indexPromise = fetch(relRoot + 'search-index.json')
        .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
        .then(function (data) { indexData = data; return data; })
        .catch(function () { indexPromise = null; return []; });
    }
    return indexPromise;
  }

  function escapeHtml(str) {
    return str.replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  function highlight(text, terms) {
    var safe = escapeHtml(text);
    terms.forEach(function (term) {
      if (term.length < 2) return;
      var esc = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      safe = safe.replace(new RegExp('(' + esc + ')', 'ig'), '<mark>$1</mark>');
    });
    return safe;
  }

  function scoreEntry(entry, terms, fullQuery) {
    var titleL = (entry.t || '').toLowerCase();
    var headL = (entry.h || '').toLowerCase();
    var bodyL = (entry.b || '').toLowerCase();
    var secL = (entry.s || '').toLowerCase();
    var score = 0;
    for (var i = 0; i < terms.length; i++) {
      var t = terms[i];
      var hit = false;
      if (titleL.indexOf(t) !== -1) { score += 14; hit = true; }
      if (headL.indexOf(t) !== -1) { score += 11; hit = true; }
      if (secL.indexOf(t) !== -1) { score += 4; hit = true; }
      if (bodyL.indexOf(t) !== -1) { score += 3; hit = true; }
      if (!hit) return 0;
    }
    if (titleL === fullQuery || headL === fullQuery) score += 20;
    else if (titleL.indexOf(fullQuery) !== -1 || headL.indexOf(fullQuery) !== -1) score += 10;
    else if (bodyL.indexOf(fullQuery) !== -1) score += 4;
    if (!entry.h) score += 1;
    if (entry.u.indexOf('glossary/') === 0 && headL.indexOf(fullQuery) === 0) score += 20;
    return score;
  }

  function renderSearch(query) {
    if (!searchResults) return;
    var q = (query || '').trim().toLowerCase();
    if (!q) {
      searchResults.innerHTML = '<div class="search-empty">Type a command, a setting or a term.</div>';
      if (searchCount) searchCount.textContent = indexData ? '' : '';
      selectedIdx = 0;
      return;
    }
    var terms = q.split(/\s+/).filter(Boolean);
    var scored = [];
    for (var i = 0; i < (indexData || []).length; i++) {
      var entry = indexData[i];
      var s = scoreEntry(entry, terms, q);
      if (s > 0) scored.push({ score: s, entry: entry });
    }
    scored.sort(function (a, b) { return b.score - a.score; });
    var top = scored.slice(0, 18);
    if (searchCount) searchCount.textContent = scored.length + ' match' + (scored.length === 1 ? '' : 'es');
    if (!top.length) {
      searchResults.innerHTML = '<div class="search-empty">Nothing found for "' + escapeHtml(query) + '". Try a shorter word.</div>';
      selectedIdx = 0;
      return;
    }
    selectedIdx = 0;
    searchResults.innerHTML = top.map(function (item, idx) {
      var e = item.entry;
      var href = relRoot + e.u;
      var cls = idx === 0 ? 'search-item selected' : 'search-item';
      return '<a class="' + cls + '" href="' + escapeHtml(href) + '" data-idx="' + idx + '">' +
        '<b>' + highlight(e.h || e.t, terms) + '</b> <span>' + (e.h ? highlight(e.t, terms) : escapeHtml(e.s)) + '</span>' +
        (e.b ? '<p>' + highlight(e.b, terms) + '</p>' : '') + '</a>';
    }).join('');
  }

  function moveSelection(delta) {
    if (!searchResults) return;
    var items = searchResults.querySelectorAll('.search-item');
    if (!items.length) return;
    items[selectedIdx] && items[selectedIdx].classList.remove('selected');
    selectedIdx = (selectedIdx + delta + items.length) % items.length;
    items[selectedIdx].classList.add('selected');
    items[selectedIdx].scrollIntoView({ block: 'nearest' });
  }

  function openSearch() {
    if (!searchModal || !searchInput) return;
    lastFocused = document.activeElement;
    setNav(false);
    searchModal.classList.add('open');
    document.body.classList.add('modal-open');
    searchInput.focus();
    searchInput.select();
    loadSearchIndex().then(function () { renderSearch(searchInput.value); });
  }

  function closeSearch() {
    if (!searchModal) return;
    searchModal.classList.remove('open');
    document.body.classList.remove('modal-open');
    if (lastFocused && lastFocused.focus) lastFocused.focus();
  }

  document.querySelectorAll('[data-open-search]').forEach(function (btn) {
    btn.addEventListener('click', openSearch);
  });
  if (searchModal) {
    searchModal.addEventListener('click', function (e) {
      if (e.target === searchModal) closeSearch();
    });
  }
  if (searchInput) {
    searchInput.addEventListener('input', function () { renderSearch(searchInput.value); });
    searchInput.addEventListener('keydown', function (e) {
      if (e.key === 'ArrowDown') { e.preventDefault(); moveSelection(1); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); moveSelection(-1); }
      else if (e.key === 'Enter') {
        var cur = searchResults ? searchResults.querySelector('.search-item.selected') : null;
        if (cur) { e.preventDefault(); closeSearch(); window.location.href = cur.getAttribute('href'); }
      }
    });
  }

  /* Mermaid Lightbox */
  var lightbox = document.getElementById('mermaid-lightbox');
  var lightboxBody = document.getElementById('mermaid-lightbox-body');
  var lightboxClose = document.getElementById('mermaid-lightbox-close');
  function closeLightbox() {
    if (!lightbox) return;
    lightbox.classList.remove('open');
    document.body.classList.remove('modal-open');
  }
  document.querySelectorAll('.mermaid-zoom').forEach(function (btn) {
    btn.addEventListener('click', function () {
      if (!lightbox || !lightboxBody) return;
      var wrap = btn.closest('.mermaid-wrap');
      var svg = wrap ? wrap.querySelector('svg') : null;
      if (!svg) return;
      var full = svg.cloneNode(true);
      full.style.width = svg.getAttribute('viewBox').split(/[\s,]+/)[2] + 'px';
      lightboxBody.innerHTML = '';
      lightboxBody.appendChild(full);
      lightbox.classList.add('open');
      document.body.classList.add('modal-open');
      if (lightboxClose) lightboxClose.focus();
    });
  });
  if (lightboxClose) lightboxClose.addEventListener('click', closeLightbox);
  if (lightbox) {
    lightbox.addEventListener('click', function (e) { if (e.target === lightbox) closeLightbox(); });
  }

  /* Landing page: one tab for each verdict */
  var tabs = Array.from(document.querySelectorAll('.plan-tabs [role="tab"]'));
  function showTab(tab, focus) {
    tabs.forEach(function (t) {
      var on = t === tab;
      t.setAttribute('aria-selected', on ? 'true' : 'false');
      t.tabIndex = on ? 0 : -1;
      document.getElementById(t.getAttribute('aria-controls')).hidden = !on;
    });
    if (focus) tab.focus();
  }
  tabs.forEach(function (tab, i) {
    tab.addEventListener('click', function () { showTab(tab, false); });
    tab.addEventListener('keydown', function (e) {
      var step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (!step) return;
      e.preventDefault();
      showTab(tabs[(i + step + tabs.length) % tabs.length], true);
    });
  });

  /* Comparison: show Bay beside one tool, or beside all of them */
  var pick = document.getElementById('pick');
  var matrix = document.getElementById('matrix');
  function focusTool(key) {
    matrix.setAttribute('data-focus', key);
    matrix.querySelectorAll('[data-tool]').forEach(function (cell) {
      cell.hidden = key !== 'all' && cell.getAttribute('data-tool') !== key;
    });
  }
  if (pick && matrix) {
    pick.hidden = false;
    if (matchMedia('(max-width: 720px)').matches) pick.querySelectorAll('input')[1].checked = true;
    focusTool(pick.querySelector('input:checked').value);
    pick.addEventListener('change', function (e) { focusTool(e.target.value); });
  }

  /* Glossary: filter as you type */
  var filter = document.getElementById('gloss-filter');
  if (filter) {
    var terms = Array.from(document.querySelectorAll('.term')).map(function (el) {
      return { el: el, name: el.querySelector('h3').textContent.toLowerCase(), text: el.textContent.toLowerCase() };
    });
    var glossCount = document.getElementById('gloss-count');
    document.querySelector('.gloss-tools').hidden = false;
    filter.addEventListener('input', function () {
      var q = filter.value.trim().toLowerCase();
      var byName = terms.some(function (t) { return t.name.indexOf(q) !== -1; });
      var shown = 0;
      terms.forEach(function (t) {
        var hit = (byName ? t.name : t.text).indexOf(q) !== -1;
        t.el.hidden = !hit;
        if (hit) shown += 1;
      });
      document.querySelectorAll('.gloss-group').forEach(function (g) {
        g.hidden = !g.querySelector('.term:not([hidden])');
      });
      document.getElementById('gloss-empty').hidden = shown > 0;
      glossCount.hidden = !q;
      glossCount.textContent = shown + (shown === 1 ? ' term' : ' terms');
    });
  }

  /* Show the definition when you point at a link to a glossary term */
  var previews = null;
  var pop = null;
  function hidePop() { if (pop) { pop.remove(); pop = null; } }
  function showPop(a) {
    var slug = decodeURIComponent(a.hash.slice(1));
    previews = previews || fetch(relRoot + 'glossary.json').then(function (r) { return r.json(); });
    previews.then(function (all) {
      hidePop();
      if (!all[slug] || !a.matches(':hover, :focus-visible')) return;
      pop = document.createElement('div');
      pop.className = 'gloss-pop';
      pop.setAttribute('role', 'tooltip');
      var name = document.createElement('b');
      name.textContent = all[slug].t;
      pop.append(name, all[slug].d);
      document.body.appendChild(pop);
      var r = a.getBoundingClientRect();
      var below = r.bottom + pop.offsetHeight + 16 < window.innerHeight;
      pop.style.left = Math.max(16, Math.min(r.left, window.innerWidth - pop.offsetWidth - 16)) + 'px';
      pop.style.top = (window.scrollY + (below ? r.bottom + 8 : r.top - pop.offsetHeight - 8)) + 'px';
    }).catch(function () { previews = null; });
  }
  document.querySelectorAll('article a[href*="#"]').forEach(function (a) {
    if (a.classList.contains('anchor') || a.origin !== location.origin || !/\/glossary\/$/.test(a.pathname)) return;
    a.addEventListener('mouseenter', function () { showPop(a); });
    a.addEventListener('focus', function () { showPop(a); });
    a.addEventListener('mouseleave', hidePop);
    a.addEventListener('blur', hidePop);
  });

  /* Keyboard shortcuts */
  document.addEventListener('keydown', function (e) {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      if (searchModal && searchModal.classList.contains('open')) closeSearch();
      else openSearch();
      return;
    }
    var tag = (document.activeElement && document.activeElement.tagName) || '';
    if (e.key === '/' && !e.metaKey && !e.ctrlKey && !e.altKey && tag !== 'INPUT' && tag !== 'TEXTAREA') {
      e.preventDefault();
      openSearch();
      return;
    }
    if (e.key === 'Escape') {
      hidePop();
      if (searchModal && searchModal.classList.contains('open')) { closeSearch(); return; }
      if (lightbox && lightbox.classList.contains('open')) { closeLightbox(); return; }
      if (document.body.classList.contains('nav-open')) {
        setNav(false);
        if (navBtn) navBtn.focus();
      }
    }
  });
})();
