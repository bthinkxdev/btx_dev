/*
 * BThinkX Business OS: app behaviour on top of ordinary pages.
 * Back and forward, collapsing top bar title, navigation progress, slide direction for page transitions,
 * pull to refresh on phones, and folding of stacked notices. No page depends on this file: without it
 * every link and form still works.
 */
(function () {
  'use strict';

  var root = document.documentElement;
  var scroller = document.getElementById('scroll-root');
  var phone = window.matchMedia('(max-width: 1279px)');
  var reduced = window.matchMedia('(prefers-reduced-motion: reduce)');

  // iOS only applies :active styles when a touch listener exists.
  document.addEventListener('touchstart', function () {}, { passive: true });

  /* ---------------------------------------------------------------- back and forward */
  // Back goes to the previous page of this app; with none (opened from a notification or a new window) it goes up to the
  // page this one belongs to (data-back). Forward is greyed out when there is nothing ahead.
  var nav = window.navigation;
  function canGoBack() {
    if (nav && 'canGoBack' in nav) return nav.canGoBack;
    try { return history.length > 1 && !!document.referrer && new URL(document.referrer).origin === location.origin; } catch (err) { return false; }
  }
  function syncForward() {
    document.querySelectorAll('[data-history="forward"]').forEach(function (b) {
      b.disabled = !(nav && 'canGoForward' in nav) ? false : !nav.canGoForward;
    });
  }
  document.addEventListener('click', function (e) {
    var fwd = e.target.closest('[data-history="forward"]');
    if (fwd) { e.preventDefault(); history.forward(); return; }
    var btn = e.target.closest('[data-back]');
    if (!btn) return;
    e.preventDefault();
    if (canGoBack()) history.back();
    else location.href = btn.getAttribute('data-back') || '/crm/';
  });
  syncForward();
  window.addEventListener('pageshow', syncForward);

  /* ---------------------------------------------------------------- top bar: title appears once the big title scrolls away */
  var header = document.querySelector('header.topbar');
  if (header && scroller) {
    var big = document.querySelector('#main .page-title, #main h1');
    if (!big) header.classList.add('show-title');
    var ticking = false;
    var onScroll = function () {
      if (ticking) return;
      ticking = true;
      requestAnimationFrame(function () {
        header.classList.toggle('is-scrolled', scroller.scrollTop > 36);
        ticking = false;
      });
    };
    scroller.addEventListener('scroll', onScroll, { passive: true });
    onScroll();
  }

  /* ---------------------------------------------------------------- navigation progress */
  function startProgress() { root.classList.add('is-navigating'); }
  function stopProgress() { root.classList.remove('is-navigating'); }
  document.addEventListener('click', function (e) {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var a = e.target.closest('a[href]');
    if (!a || a.target || a.hasAttribute('download') || a.getAttribute('href').charAt(0) === '#') return;
    var url;
    try { url = new URL(a.href, location.href); } catch (err) { return; }
    if (url.origin !== location.origin || (url.pathname === location.pathname && url.search === location.search && url.hash)) return;
    if (/^(tel|mailto|sms|whatsapp):/.test(a.getAttribute('href'))) return;
    startProgress();
  });
  document.addEventListener('submit', function (e) { if (!e.defaultPrevented && !e.target.hasAttribute('data-filter-form')) setTimeout(startProgress, 0); });
  window.addEventListener('pageshow', stopProgress);
  window.addEventListener('pagehide', stopProgress);

  /* ---------------------------------------------------------------- page transitions: slide back when going back */
  function markBack(e) {
    if (!e.viewTransition) return;
    try {
      var kind = e.activation ? e.activation.navigationType : (window.navigation && navigation.activation && navigation.activation.navigationType);
      if (kind === 'traverse') e.viewTransition.types.add('back');
      ['ready', 'finished', 'updateCallbackDone'].forEach(function (k) { if (e.viewTransition[k]) e.viewTransition[k].catch(function () {}); });
      if (kind === 'reload') e.viewTransition.skipTransition();
    } catch (err) { /* older browsers: plain fade */ }
  }
  window.addEventListener('pageswap', markBack);
  window.addEventListener('pagereveal', markBack);

  /* ---------------------------------------------------------------- pull to refresh (phones and tablets) */
  var ptr = document.getElementById('ptr');
  if (ptr && scroller && ('ontouchstart' in window)) {
    var startY = null, pulled = 0, active = false, THRESHOLD = 72;
    var modalOpen = function () {
      return Array.prototype.some.call(document.querySelectorAll('.crm-modal-panel, #app-menu'), function (el) { return el.getClientRects().length > 0; });
    };
    var blocked = function (el) {
      return !!(el.closest('input, textarea, select, [contenteditable], [data-no-ptr], .kanban-col, .chip-row, [data-modal], #app-menu, .crm-modal-panel'));
    };
    scroller.addEventListener('touchstart', function (e) {
      if (!phone.matches || scroller.scrollTop > 0 || e.touches.length !== 1 || blocked(e.target) || modalOpen()) { startY = null; return; }
      startY = e.touches[0].clientY; pulled = 0; active = false;
    }, { passive: true });
    scroller.addEventListener('touchmove', function (e) {
      if (startY === null) return;
      var dy = e.touches[0].clientY - startY;
      if (dy <= 0 || scroller.scrollTop > 0) { if (active) reset(); startY = dy <= 0 ? null : startY; return; }
      active = true;
      pulled = Math.min(120, dy * 0.5);
      ptr.style.transform = 'translate(-50%, ' + (pulled - 48) + 'px)';
      ptr.style.opacity = String(Math.min(1, pulled / THRESHOLD));
      ptr.classList.toggle('is-ready', pulled >= THRESHOLD);
    }, { passive: true });
    var reset = function () {
      active = false; ptr.classList.remove('is-ready');
      ptr.style.transition = 'transform .2s ease, opacity .2s ease';
      ptr.style.transform = ''; ptr.style.opacity = '';
      setTimeout(function () { ptr.style.transition = ''; }, 220);
    };
    scroller.addEventListener('touchend', function () {
      if (startY === null) return;
      startY = null;
      if (active && pulled >= THRESHOLD) {
        ptr.classList.add('is-loading');
        ptr.style.transform = 'translate(-50%, 16px)';
        startProgress();
        location.reload();
      } else if (active) reset();
    });
  }

  /* ---------------------------------------------------------------- notices: on phones show one, fold the rest */
  function foldBanners() {
    var box = document.querySelector('[data-banners]');
    if (!box || box.dataset.folded) return;
    var alerts = Array.prototype.filter.call(box.children, function (el) { return el.classList.contains('alert'); });
    if (alerts.length < 3 || !window.matchMedia('(max-width: 767px)').matches) return;
    box.dataset.folded = '1';
    var hidden = alerts.slice(1);
    hidden.forEach(function (el) { el.hidden = true; });
    var more = document.createElement('button');
    more.type = 'button';
    more.className = 'banner-more';
    more.textContent = 'Show ' + hidden.length + ' more notice' + (hidden.length === 1 ? '' : 's');
    more.addEventListener('click', function () { hidden.forEach(function (el) { el.hidden = false; }); more.remove(); });
    alerts[0].after(more);
  }

  function boot() { foldBanners(); }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();
  if (reduced.matches) root.classList.add('reduce-motion');
})();
