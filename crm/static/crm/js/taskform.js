/*
 * Creating a task. One form (studio/_task_form.html) shown in one popup, from anywhere in the app.
 * Any ordinary link to the New task address opens the popup, so a new "New task" button needs no code of its own.
 * Without this script, or if the popup cannot load, the same link opens the same form as a page.
 */
function taskForm(start) {
  return {
    client: start.client, kind: start.kind, files: [], voice: null, error: '', busy: '', made: '',
    pick(e) { for (const f of e.target.files) this.files.push(f); e.target.value = ''; },
    size(f) { return f.size < 1048576 ? Math.max(1, Math.round(f.size / 1024)) + ' KB' : (f.size / 1048576).toFixed(1) + ' MB'; },
    setVoice(v) {
      this.voice = v;
      var type = (v.blob.type || '').toLowerCase(), ext = type.indexOf('mp4') >= 0 ? 'm4a' : (type.indexOf('ogg') >= 0 ? 'ogg' : 'webm');
      var dt = new DataTransfer(); dt.items.add(new File([v.blob], 'voice.' + ext, { type: v.blob.type }));
      this.$refs.voice.files = dt.files; this.$refs.vsec.value = v.seconds;
    },
    clearVoice() { this.voice = null; this.$refs.voice.value = ''; this.$refs.vsec.value = ''; },
    async send(e) {
      e.preventDefault();
      if (this.busy || this.made) return;
      var form = e.target, data = new FormData(form), head = { 'X-Requested-With': 'XMLHttpRequest' };
      var popup = window.taskPopup && window.taskPopup.holds(form) ? window.taskPopup : null;
      var after = popup ? popup.after() : 'go';
      data.delete('reference_photos');
      if (after === 'stay') data.set('stay', '1');
      if (after === 'mine') data.set('from', 'mine');
      this.error = ''; this.busy = 'Creating…';
      var out = null;
      try {
        var r = await fetch(form.action, { method: 'POST', body: data, headers: head, credentials: 'same-origin' });
        out = await r.json();
      } catch (x) {
        this.busy = ''; this.error = 'That did not go through. Check your connection, then look at My tasks before trying again.'; return;
      }
      if (!out.ok) { this.busy = ''; this.error = out.error; return; }
      var failed = [];
      for (var i = 0; i < this.files.length; i++) {
        this.busy = 'Adding file ' + (i + 1) + ' of ' + this.files.length + '…';
        var one = new FormData();
        one.append('csrfmiddlewaretoken', data.get('csrfmiddlewaretoken'));
        one.append('file', this.files[i], this.files[i].name);
        try {
          var up = await fetch(out.files_url, { method: 'POST', body: one, headers: head, credentials: 'same-origin' });
          var said = up.status === 413 ? { error: 'it is too large' } : await up.json();
          if (!said.ok) failed.push(this.files[i].name + ' (' + said.error + ')');
        } catch (x) { failed.push(this.files[i].name); }
      }
      this.files = [];
      if (failed.length) {
        this.busy = ''; this.made = out.task_url;
        this.error = out.number + ' was created, but these files did not upload: ' + failed.join(', ') + '. You can add them on the task.';
        return;
      }
      if (after === 'stay') { popup.finished(out.message); return; }
      if (after === 'reload') { window.location.reload(); return; }
      window.location.assign(out.url);
    }
  };
}

(function () {
  'use strict';
  var box = document.getElementById('task-popup');
  if (!box) return;
  var body = box.querySelector('[data-task-popup-body]'), address = box.dataset.url, loaded = null, asking = 0, before = null;

  function close() {
    if (box.hidden) return;
    box.hidden = true;
    document.documentElement.style.overflow = '';
    window.dispatchEvent(new CustomEvent('task-popup-closed'));
    if (body.querySelector('a[href]:not([style*="display: none"])') && body.querySelector('button[disabled].btn-primary')) { body.innerHTML = ''; loaded = null; }
    if (before && before.focus) before.focus();
  }

  function show() {
    before = document.activeElement;
    box.hidden = false;
    document.documentElement.style.overflow = 'hidden';
    var title = body.querySelector('#tf-title');
    if (title) title.focus();
  }

  function open(url) {
    // the same button again brings back what was half written; a different one (another client) starts fresh
    if (loaded === url.search && body.querySelector('[data-task-form]')) { show(); return; }
    var mine = ++asking, ask = new URL(url);
    ask.searchParams.set('popup', '1');
    body.innerHTML = '<p class="tp-wait">Opening…</p>';
    loaded = null;
    show();
    fetch(ask, { credentials: 'same-origin', headers: { 'X-Requested-With': 'fetch' } })
      .then(function (r) {
        if (!r.ok || r.redirected) throw new Error('not the form');
        return r.text();
      })
      .then(function (html) {
        if (mine !== asking) return;
        body.innerHTML = html;
        loaded = url.search;
        setTimeout(function () { var t = body.querySelector('#tf-title'); if (t && !box.hidden) t.focus(); }, 60);
      })
      .catch(function () { if (mine === asking) window.location.assign(url.href); });
  }

  window.taskPopup = {
    holds: function (el) { return box.contains(el); },
    after: function () {
      var here = window.location.pathname;
      if (here === box.dataset.mine) return 'mine';
      if (here === box.dataset.list || here === box.dataset.home) return 'reload';
      return 'stay';
    },
    finished: function (message) {
      body.innerHTML = ''; loaded = null;
      close();
      window.crmToast(message || 'Task created.', 'success');
    }
  };

  document.addEventListener('click', function (e) {
    if (e.target.closest('[data-task-popup-close]')) { close(); return; }
    var a = e.target.closest('a[href]');
    if (!a || e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || a.target === '_blank') return;
    var url = new URL(a.href, window.location.href);
    if (url.origin !== window.location.origin || url.pathname !== address) return;
    if (document.querySelector('main [data-task-form]')) return;      // already on the form's own page
    e.preventDefault();
    var sheet = document.querySelector('#app-menu .am-close');
    if (sheet && sheet.offsetParent !== null) sheet.click();
    open(url);
  });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') close(); });
})();
