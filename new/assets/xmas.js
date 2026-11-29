/* BThinkX Christmas mode.
 *
 * The site decides whether the Christmas theme runs (Django admin > Site settings, with start and end dates). Each
 * visitor then decides whether to see it: the Bee asks once, in an iOS-style alert, "Turn on Christmas mode?". The
 * answer is kept in localStorage (btx_xmas_mode = on | off) and can be changed with the switch near the bottom-left.
 *
 *   Christmas mode on   festive colours, a tree with a mini Santa at the bottom (both in bthinkx.css and
 *                       includes/xmas_scene.html) and, when the admin allows it, a light snowfall at the top.
 *   Christmas mode off  the normal site. Only the Bee keeps its Santa cap and star (bee.js).
 *
 * Snow: a few flakes on one canvas. They fall from the top and melt away before the lower part of the screen, so the
 * page stays easy to read. Nothing is drawn while the mode is off, the tab is hidden, or the visitor prefers
 * reduced motion.
 */
(function () {
  'use strict';

  var KEY = 'btx_xmas_mode';
  var root = document.documentElement;
  var host = document.getElementById('xmas-fx');          // present only when the admin allows snow
  var reduceMotion = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);

  /* ====================================================================== visitor mode */
  var mode = '';
  try { mode = localStorage.getItem(KEY) || ''; } catch (e) { /* private mode: asked again next visit */ }
  var switchBtn = null;

  function isOn() { return mode === 'on'; }

  function setMode(value) {
    mode = value;
    try { localStorage.setItem(KEY, value); } catch (e) { /* ignore */ }
    root.classList.toggle('btx-xmas-on', isOn());
    paintSwitch();
    document.dispatchEvent(new CustomEvent('btx:xmas-mode', { detail: { on: isOn() } }));
  }

  function paintSwitch() {
    if (!switchBtn) return;
    switchBtn.setAttribute('aria-pressed', isOn() ? 'true' : 'false');
    switchBtn.textContent = isOn() ? 'Christmas: on' : 'Christmas: off';
    switchBtn.title = isOn() ? 'Turn Christmas mode off' : 'Turn Christmas mode on';
  }

  function buildSwitch() {
    switchBtn = document.createElement('button');
    switchBtn.type = 'button';
    switchBtn.className = 'xmas-switch';
    switchBtn.addEventListener('click', function () { setMode(isOn() ? 'off' : 'on'); });
    document.body.appendChild(switchBtn);
    paintSwitch();
  }

  function toast(title, sub) {
    var el = document.createElement('div');
    el.className = 'xmas-toast';
    el.setAttribute('role', 'status');
    el.innerHTML = '<strong></strong><small></small>';
    el.firstChild.textContent = title;
    el.lastChild.textContent = sub;
    document.body.appendChild(el);
    requestAnimationFrame(function () { el.classList.add('is-in'); });
    setTimeout(function () {
      el.classList.remove('is-in');
      setTimeout(function () { el.remove(); }, 450);
    }, 4600);
  }

  /* ---------- the Bee asks (iOS-style alert) ---------- */
  var asking = false;

  function openAsk() {
    if (asking) return;
    asking = true;
    var opener = document.activeElement;
    var face = window.btxBeeFace ? window.btxBeeFace() : '';
    var extras = host && !reduceMotion ? 'festive colours, a Christmas tree, a little Santa and soft snow'
                                       : 'festive colours, a Christmas tree and a little Santa';
    var wrap = document.createElement('div');
    wrap.className = 'xmas-ask';
    wrap.innerHTML =
      '<div class="xmas-ask__box" role="alertdialog" aria-modal="true" aria-labelledby="xAskT" aria-describedby="xAskD">' +
        '<div class="xmas-ask__body">' +
          (face ? '<div class="xmas-ask__bee" aria-hidden="true">' + face + '</div>' : '') +
          '<h2 id="xAskT">Turn on Christmas mode?</h2>' +
          '<p id="xAskD">Merry Christmas! I am Bee. Want to see BThinkX dressed up for Christmas, with ' + extras + '?</p>' +
        '</div>' +
        '<div class="xmas-ask__actions">' +
          '<button type="button" data-act="no">Not now</button>' +
          '<button type="button" data-act="yes" class="is-primary">Turn On</button>' +
        '</div>' +
      '</div>';
    document.body.appendChild(wrap);
    var yes = wrap.querySelector('[data-act="yes"]');
    var no = wrap.querySelector('[data-act="no"]');
    requestAnimationFrame(function () { wrap.classList.add('is-in'); yes.focus(); });

    function close(answer) {
      document.removeEventListener('keydown', onKey, true);
      wrap.classList.remove('is-in');
      setTimeout(function () { wrap.remove(); }, 260);
      asking = false;
      if (opener && opener.focus) { try { opener.focus(); } catch (e) { /* ignore */ } }
      setMode(answer);
      if (answer === 'on') toast('Christmas mode is on', 'Merry Christmas from BThinkX.');
    }
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); close('off'); }
      else if (e.key === 'Tab') {                       // keep focus inside the alert
        e.preventDefault();
        (document.activeElement === yes ? no : yes).focus();
      }
    }
    document.addEventListener('keydown', onKey, true);
    yes.addEventListener('click', function () { close('on'); });
    no.addEventListener('click', function () { close('off'); });
  }

  // The Bee asks once it has landed on the chat icon (bee.js sets the flag / fires the event);
  // without a Bee on the page it asks a little after the page has loaded.
  function scheduleAsk() {
    if (mode) return;
    var done = false;
    function go(delay) {
      if (done) return;
      done = true;
      setTimeout(function () { if (!mode) openAsk(); }, delay);
    }
    if (window.__btxBeeSeated) { go(1200); return; }
    document.addEventListener('btx:bee-seated', function () { go(1400); }, { once: true });
    setTimeout(function () { go(0); }, document.querySelector('.btx-chat-launcher') ? 16000 : 2500);
  }

  /* ====================================================================== snow at the top */
  function initSnow(host) {
    var FADE_FROM = 0.30, GONE_AT = 0.62;        // share of the screen height where flakes start to melt, and are gone
    var canvas = document.createElement('canvas');
    var ctx = canvas.getContext('2d');
    if (!ctx) return;
    canvas.className = 'xmas-canvas';
    canvas.setAttribute('aria-hidden', 'true');
    host.appendChild(canvas);

    var W = 0, H = 0, flakes = [], running = false, last = 0;

    function rand(a, b) { return a + Math.random() * (b - a); }

    function flake(anywhere) {
      var r = rand(1.1, 3.2);                    // bigger flakes are nearer, so they fall a little faster
      return { x: rand(0, W), y: anywhere ? rand(0, H * GONE_AT) : rand(-30, -5), r: r, vy: 0.2 + r * 0.16,
               phase: rand(0, 6.28), speed: rand(0.01, 0.028) };
    }

    function resize() {
      var dpr = Math.min(window.devicePixelRatio || 1, 2);
      W = window.innerWidth;
      H = window.innerHeight;
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      var count = Math.max(10, Math.min(30, Math.round(W / 50)));
      flakes = [];
      for (var i = 0; i < count; i++) flakes.push(flake(true));
    }

    // a small six-armed ice crystal; the smallest flakes are just dots
    function draw(f) {
      ctx.beginPath();
      if (f.r < 2) {
        ctx.arc(f.x, f.y, f.r, 0, 6.2832);
        ctx.fill();
        return;
      }
      var len = f.r * 1.9;
      for (var k = 0; k < 3; k++) {
        var a = f.phase * 0.5 + k * 1.0472, dx = Math.cos(a) * len, dy = Math.sin(a) * len;
        ctx.moveTo(f.x - dx, f.y - dy);
        ctx.lineTo(f.x + dx, f.y + dy);
      }
      ctx.stroke();
    }

    function frame(now) {
      if (!isOn() || document.hidden) { running = false; ctx.clearRect(0, 0, W, H); return; }
      var dt = Math.min((now - last) / 16.67, 3);
      last = now;
      ctx.clearRect(0, 0, W, H);
      var colour = root.getAttribute('data-theme') === 'light' ? '#6f9fcf' : '#f2f8ff';
      ctx.fillStyle = colour;
      ctx.strokeStyle = colour;
      ctx.lineWidth = 1.1;
      ctx.lineCap = 'round';
      var from = H * FADE_FROM, gone = H * GONE_AT;
      for (var i = 0; i < flakes.length; i++) {
        var f = flakes[i];
        f.y += f.vy * dt; f.x += Math.sin(f.phase) * 0.3 * dt; f.phase += f.speed * dt;
        if (f.y >= gone) flakes[i] = f = flake(false);
        ctx.globalAlpha = 0.8 * (f.y <= from ? 1 : 1 - (f.y - from) / (gone - from));
        draw(f);
      }
      ctx.globalAlpha = 1;
      requestAnimationFrame(frame);
    }

    function start() {
      if (running || !isOn() || document.hidden) return;
      running = true;
      last = performance.now();
      requestAnimationFrame(frame);
    }

    var timer = 0;
    window.addEventListener('resize', function () { clearTimeout(timer); timer = setTimeout(resize, 150); });
    document.addEventListener('visibilitychange', start);
    document.addEventListener('btx:xmas-mode', start);       // turning it off: the next frame wipes the canvas and stops

    resize();
    start();
  }

  /* ====================================================================== start */
  root.classList.toggle('btx-xmas-on', isOn());
  buildSwitch();
  if (host && !reduceMotion) initSnow(host);
  scheduleAsk();
})();
