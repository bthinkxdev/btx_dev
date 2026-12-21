/*
 * Sending a video or a document. Light on the CRM on purpose:
 *  - photos are sent the usual way (the form posts them, the CRM makes a thumbnail)
 *  - anything else is asked about first (is this person allowed, is it the right type and size), then goes straight from the browser to
 *    the storage bucket with a one-time form, so a 300 MB video never passes through the CRM server
 *  - once it has arrived the CRM checks it and adds it to the task
 * With no bucket (a development machine) the first answer says "server", and the form is simply posted as normal.
 * The bucket needs a one-time CORS rule: python manage.py crm_studio_cors --origin https://your-crm-address
 */
function bigUploader(cfg) {
  var IMAGE = /\.(jpe?g|png|webp|heic|heif)$/i;
  return {
    busy: false, pct: 0, error: '', name: '', xhr: null, position: 1, total: 1, cancelled: false,
    token() { return document.body.dataset.csrf || ''; },
    fail(msg) { this.busy = false; this.pct = 0; this.error = msg; },
    cancel() { this.cancelled = true; if (this.xhr) { this.xhr.abort(); } this.fail(this.total > 1 ? 'Cancelled. The images already sent stay on the task.' : 'Cancelled. Nothing was added.'); },
    // One photo of a batch, through the CRM like a single photo. Resolves to {ok, error}.
    sendPhoto(file, fields) {
      var self = this;
      return new Promise(function (resolve) {
        var fd = new FormData();
        Object.keys(fields).forEach(function (k) { fd.append(k, fields[k]); });
        fd.append('file', file);
        var x = new XMLHttpRequest();
        self.xhr = x;
        x.open('POST', cfg.action);
        x.setRequestHeader('X-CSRFToken', self.token());
        x.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
        x.upload.onprogress = function (e) { if (e.lengthComputable) { self.pct = Math.round(e.loaded * 100 / e.total); } };
        x.onload = function () {
          var r = {}; try { r = JSON.parse(x.responseText); } catch (e) {}
          if (x.status === 200 && r.ok) { resolve({ ok: true }); }
          else { resolve({ ok: false, error: r.error || (x.status === 403 ? 'You cannot add files to this task.' : 'This image did not upload.') }); }
        };
        x.onerror = function () { resolve({ ok: false, error: 'The connection dropped.' }); };
        x.onabort = function () { resolve({ ok: false, error: 'Cancelled.' }); };
        x.send(fd);
      });
    },
    async sendPhotos(form, list) {
      var odd = list.filter(function (f) { return !IMAGE.test(f.name); });
      if (odd.length) { this.error = odd[0].name + ' is not an image. A video or document has to be added on its own.'; return; }
      var kindEl = form.querySelector('[name=kind]'), kind = kindEl ? kindEl.value : 'edit';
      var note = (form.querySelector('[name=note]') || {}).value || '';
      var review = form.querySelector('[name=send_for_review]');
      var sendForReview = !!(review && review.checked && kind === 'edit');
      var shareEl = form.querySelector('[name=share]'), share = !!(shareEl && shareEl.checked && kind === 'reference');
      this.busy = true; this.cancelled = false; this.total = list.length; this.pct = 0;
      for (var i = 0; i < list.length; i++) {
        this.position = i + 1; this.name = list[i].name; this.pct = 0;
        var fields = { kind: kind, position: i + 1, total: list.length };
        if (share) { fields.share = '1'; }
        if (i === 0 && note) { fields.note = note; }                                           // said once, not on every photo
        if (i === list.length - 1 && sendForReview) { fields.send_for_review = '1'; }          // only after the last one is in
        var res = await this.sendPhoto(list[i], fields);
        if (this.cancelled) { return; }
        if (!res.ok) {
          this.fail((i ? i + ' of ' + list.length + ' images were added. ' : '') + list[i].name + ': ' + res.error + (i ? ' Choose the rest and try again.' : ''));
          return;
        }
      }
      window.location.href = cfg.next;
    },
    async submit(ev) {
      var form = ev.target, input = form.querySelector('input[type=file]');
      var list = input && input.files ? Array.prototype.slice.call(input.files) : [];
      var file = list[0];
      this.error = ''; this.total = 1; this.position = 1;
      if (!file) { this.error = 'Choose a file first.'; return; }
      if (list.length > 1) { await this.sendPhotos(form, list); return; }
      if (IMAGE.test(file.name)) { form.submit(); return; }          // a photo: the normal way
      this.busy = true; this.pct = 0; this.name = file.name;
      var kindEl = form.querySelector('[name=kind]');
      var kind = kindEl ? kindEl.value : 'edit';
      var note = (form.querySelector('[name=note]') || {}).value || '';
      var review = form.querySelector('[name=send_for_review]');
      var begin;
      try {
        var fd = new FormData();
        fd.append('name', file.name); fd.append('size', file.size); fd.append('kind', kind);
        var r = await fetch(cfg.begin, { method: 'POST', body: fd, headers: { 'X-CSRFToken': this.token(), 'X-Requested-With': 'XMLHttpRequest' }, credentials: 'same-origin' });
        begin = await r.json();
        if (!r.ok) { this.fail(begin.error || 'That file cannot be added.'); return; }
      } catch (e) { this.fail('We could not reach the server. Check your connection and try again.'); return; }
      if (begin.mode === 'server') { this.busy = false; form.submit(); return; }
      var post = new FormData();
      Object.keys(begin.fields).forEach(function (k) { post.append(k, begin.fields[k]); });
      post.append('file', file);                                      // the file has to be the last field
      var self = this, xhr = new XMLHttpRequest();
      this.xhr = xhr;
      xhr.open('POST', begin.url);
      xhr.upload.onprogress = function (e) { if (e.lengthComputable) { self.pct = Math.round(e.loaded * 100 / e.total); } };
      var retried = false;
      xhr.onerror = function () {
        if (!retried && self.busy) { retried = true; self.pct = 0; setTimeout(function () { if (self.busy) { xhr.open('POST', begin.url); xhr.send(post); } }, 3000); return; }
        self.fail('The upload was interrupted. Check your connection and try again. If it keeps failing, ask for the storage setting to be checked.');
      };
      xhr.onload = async function () {
        if (xhr.status < 200 || xhr.status > 299) { self.fail('The storage service refused the file. Try again, or send a smaller file.'); return; }
        self.pct = 100;
        try {
          var fin = new FormData();
          fin.append('token', begin.token); fin.append('note', note);
          if (review && review.checked && kind === 'edit') { fin.append('send_for_review', '1'); }
          var shareBox = form.querySelector('[name=share]');
          if (shareBox && shareBox.checked && kind === 'reference') { fin.append('share', '1'); }
          var r2 = await fetch(cfg.finish, { method: 'POST', body: fin, headers: { 'X-CSRFToken': self.token(), 'X-Requested-With': 'XMLHttpRequest' }, credentials: 'same-origin' });
          var out = await r2.json();
          if (!r2.ok) { self.fail(out.error || 'The file arrived but could not be added.'); return; }
          window.location.href = out.next;
        } catch (e) { self.fail('The file arrived but we could not finish. Reload the page to check.'); }
      };
      xhr.send(post);
    }
  };
}
