/*
 * The BEE chat page: saved conversations on the left, the open one on the right, with BEE's voice (bee-voice.js) on top.
 *
 * A reply is worked out on the server a step at a time. After sending, the page calls "step" until the reply is done,
 * showing what BEE is doing; it can be stopped, and it carries on after a reload.
 */

function beeEscape(text) {
  return String(text).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// Bold, italics, code and links to pages of this system. Works on text that is already escaped.
function beeInline(text) {
  var codes = [];
  return text
    .replace(/`([^`]+)`/g, function (_, code) { codes.push(code); return '\u0001' + (codes.length - 1) + '\u0001'; })
    .replace(/\[([^\]]+)\]\((\/crm\/[^\s)]*)\)/g, '<a href="$2">$1</a>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[\s(])_([^_]+)_(?=[\s).,!?]|$)/g, '$1<em>$2</em>')
    .replace(/\u0001(\d+)\u0001/g, function (_, i) { return '<code>' + codes[i] + '</code>'; });
}

// The small part of Markdown that answers use. Everything is escaped first: nothing in a reply can become markup.
function beeMarkdown(text) {
  var out = [], list = null, code = null;
  function close() { if (list) { out.push('</' + list + '>'); list = null; } }
  beeEscape(text || '').split(/\r?\n/).forEach(function (line) {
    var m;
    if (/^\s*```/.test(line)) {
      if (code === null) { close(); code = []; } else { out.push('<pre><code>' + code.join('\n') + '</code></pre>'); code = null; }
      return;
    }
    if (code !== null) { code.push(line); return; }
    var kind = null;
    if ((m = line.match(/^\s*[-*•]\s+(.*)$/))) kind = 'ul';
    else if ((m = line.match(/^\s*\d{1,3}[.)]\s+(.*)$/))) kind = 'ol';
    if (kind) {
      if (list !== kind) { close(); out.push('<' + kind + '>'); list = kind; }
      out.push('<li>' + beeInline(m[1]) + '</li>');
      return;
    }
    close();
    if ((m = line.match(/^#{1,4}\s+(.*)$/))) out.push('<p class="bee-h">' + beeInline(m[1]) + '</p>');
    else if (line.trim()) out.push('<p>' + beeInline(line) + '</p>');
  });
  if (code !== null) out.push('<pre><code>' + code.join('\n') + '</code></pre>');
  close();
  return out.join('');
}

// "Today", "Yesterday"... for the list of chats.
function beeGroups(chats, now) {
  var start = new Date(now); start.setHours(0, 0, 0, 0);
  var day = 24 * 3600 * 1000, groups = [], byName = {};
  chats.forEach(function (chat) {
    var age = start - new Date(chat.updated);
    var name = chat.pinned ? 'Pinned' : age <= 0 ? 'Today' : age <= day ? 'Yesterday' : age <= 7 * day ? 'Previous 7 days' : 'Older';
    if (!byName[name]) { byName[name] = { name: name, items: [] }; groups.push(byName[name]); }
    byName[name].items.push(chat);
  });
  return groups;
}

function BeeError(message, session) { this.message = message; this.session = !!session; }

function beeChat() {
  var config = JSON.parse(document.getElementById('bee-config').textContent);
  var voice = beeVoice();
  var following = {};          // reply id -> the loop that is working it out
  var unsent = null;           // a message that failed to send keeps its stamp, so sending it again cannot store it twice
  var counter = 0, opening = 0;

  function sleep(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); }
  function stamp() {
    return window.crypto && crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 12);
  }
  function at(template, id) { return template.replace('/0/', '/' + id + '/'); }

  async function api(path, options) {
    options = options || {};
    var post = !!(options.body || options.form);
    var init = { method: post ? 'POST' : 'GET', credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json' } };
    if (post) init.headers['X-CSRFToken'] = document.body.dataset.csrf;
    if (options.body) { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(options.body); }
    if (options.form) init.body = options.form;
    var response;
    try { response = await fetch(path, init); } catch (e) { throw new BeeError('No connection. Check your internet and try again.'); }
    if (response.redirected || (response.headers.get('Content-Type') || '').indexOf('json') < 0) {
      if (response.status >= 500 || response.status === 413) throw new BeeError(response.status === 413 ? 'That file is too large for the server.' : 'The server had a problem. Please try again.');
      throw new BeeError('Your sign-in expired. Refresh the page and sign in again.', true);
    }
    var data = await response.json();
    if (!response.ok || !data.ok) throw new BeeError(data.error || 'Something went wrong. Please try again.', response.status === 423);
    return data;
  }

  var chat = Object.assign({}, voice, {
    owner: config.owner, greeting: config.greeting, starters: config.starters, canChange: config.can_change,
    chats: [], moreChats: false, listed: false, search: '', chatId: null, title: '', msgs: [], older: false, loading: false,
    draft: '', files: [], uploading: 0, sending: false, error: '', menu: null, renaming: null, newName: '', drawer: false,
    atBottom: true, showVoice: false, showWelcome: true, said: 0, done: {}, notes: {}, busyId: null,

    // ------------------------------------------------------------ opening
    start() {
      this.beeInit(this.greeting);
      this.fit();
      window.addEventListener('resize', () => this.fit());
      window.addEventListener('popstate', () => this.fromAddress(false));
      this.loadChats(true).then(() => this.fromAddress(true));
    },
    // The chat in the address, otherwise the one last talked in, so a conversation carries on.
    fromAddress(first) {
      var params = new URLSearchParams(location.search), id = params.get('chat');
      if (params.get('ask') === 'plan') {                       // "Plan next month" on the overview
        this.newChat(false); this.address('new', true); this.ask('Plan for next month'); return;
      }
      if (id === 'new') { this.newChat(false); return; }
      if (id && /^\d+$/.test(id)) { this.openChat(Number(id), false); return; }
      var latest = this.chats.slice().sort((a, b) => b.updated.localeCompare(a.updated))[0];
      if (first && latest) { this.openChat(latest.id, false); this.address(latest.id, true); }
      else this.newChat(false);
    },
    address(id, replace) {
      var url = location.pathname + '?tab=ai&chat=' + id;
      if (location.pathname + location.search === url) return;
      history[replace ? 'replaceState' : 'pushState']({}, '', url);
    },
    async loadChats(reset) {
      var q = this.search.trim(), offset = reset ? 0 : this.chats.length;
      try {
        var data = await api(config.urls.chats + '?offset=' + offset + (q ? '&q=' + encodeURIComponent(q) : ''));
        if (q !== this.search.trim()) return;                    // a newer search is on its way
        this.chats = reset ? data.chats : this.chats.concat(data.chats.filter(c => !this.chats.some(o => o.id === c.id)));
        this.moreChats = data.more;
        this.listed = true;
      } catch (e) { this.error = e.message; }
    },
    async openChat(id, push) {
      this.drawer = false; this.menu = null;
      if (id === this.chatId && this.msgs.length) return;
      this.stopVoice();
      var mine = ++opening;
      this.chatId = id; this.msgs = []; this.older = false; this.loading = true; this.error = ''; this.sending = false;
      if (push !== false) this.address(id);
      try {
        var data = await api(at(config.urls.chat, id));
        if (mine !== opening) return;
        this.title = data.chat.title;
        this.msgs = data.messages.map(m => this.keyed(m));
        this.older = data.older;
        this.loading = false;
        this.scroll(true);
        this.msgs.filter(m => m.state === 'working').forEach(m => this.follow(m.id, id));   // carry on an unfinished reply
      } catch (e) {
        if (mine !== opening) return;
        this.loading = false;
        this.newChat(false);
        this.error = e.session ? e.message : 'That chat could not be opened.';
      }
    },
    newChat(push) {
      this.stopVoice();
      opening++;
      this.chatId = null; this.title = ''; this.msgs = []; this.older = false; this.loading = false; this.error = '';
      this.drawer = false; this.menu = null; this.sending = false; this.showWelcome = true; this.atBottom = true;
      if (push !== false) { this.address('new'); this.$nextTick(() => this.$refs.input && this.$refs.input.focus()); }
    },
    async loadOlder() {
      if (!this.older || !this.msgs.length) return;
      var id = this.chatId, log = this.$refs.log, height = log.scrollHeight;
      try {
        var data = await api(at(config.urls.chat, id) + '?before=' + this.msgs[0].id);
        if (id !== this.chatId) return;
        this.msgs = data.messages.map(m => this.keyed(m)).concat(this.msgs);
        this.older = data.older;
        this.$nextTick(() => { log.scrollTop = log.scrollHeight - height; });
      } catch (e) { this.error = e.message; }
    },
    keyed(message) { message.key = 'm' + message.id; message.stalled = false; return message; },
    find(id) { return this.msgs.find(m => m.id === id); },
    // Put a message from the server into the open chat (updating it if it is already there).
    merge(message, chatId) {
      if (chatId !== this.chatId) return;
      var existing = this.find(message.id);
      if (existing) Object.assign(existing, message, { key: existing.key, stalled: false });
      else this.msgs.push(this.keyed(message));
    },
    remember(chatRow) {
      var rest = this.chats.filter(c => c.id !== chatRow.id);
      this.chats = [chatRow].concat(rest).sort((a, b) => (b.pinned - a.pinned) || b.updated.localeCompare(a.updated));
    },

    // ------------------------------------------------------------ saying something
    submit() { this.ask(this.draft, 'text'); },
    // Resolves when the reply is complete, so a spoken question can be answered aloud.
    async ask(text, via) {
      text = String(text || '').trim();
      var files = this.files.slice();
      if ((!text && !files.length) || this.busy) return;
      if (this.uploading) { this.error = 'Still uploading the file. One moment.'; return; }
      this.quiet();
      this.error = ''; this.showWelcome = false; this.said++;
      var chatId = this.chatId, mine = opening;
      var body = { chat: chatId, text: text, via: via || 'text', files: files.map(f => f.id) };
      body.nonce = unsent && unsent.text === text && unsent.chat === chatId ? unsent.nonce : stamp();
      var local = { key: 'new' + (++counter), id: 0, role: 'user', text: text || 'Here are the files.', files: files, changes: [], state: 'done', created: new Date().toISOString() };
      this.msgs.push(local);
      this.draft = ''; this.files = []; this.sending = true; this.grow(); this.scroll(true);
      var data;
      try {
        data = await api(config.urls.send, { body: body });
      } catch (e) {
        unsent = { text: text, chat: chatId, nonce: body.nonce };
        if (mine === opening) {
          this.sending = false;
          this.msgs = this.msgs.filter(m => m.key !== local.key);
          this.draft = text; this.files = files; this.error = e.message; this.grow();
        }
        return;
      }
      unsent = null;
      this.remember(data.chat);
      if (mine === opening) {
        this.sending = false;
        if (this.chatId !== data.chat.id) { this.chatId = data.chat.id; this.address(data.chat.id, false); }
        this.title = data.chat.title;
        var index = this.msgs.findIndex(m => m.key === local.key);
        if (index >= 0) this.msgs.splice(index, 1, Object.assign(this.keyed(data.user), { key: local.key }));
        if (data.reply) this.merge(data.reply, data.chat.id);
        this.settleChanges(data.reply);
        this.scroll(true);
      }
      if (data.reply) await this.follow(data.reply.id, data.chat.id);
    },
    // Call "step" until the reply is finished. One loop per reply, however often it is asked for.
    follow(id, chatId) {
      if (following[id]) return following[id];
      following[id] = (async () => {
        var failures = 0;
        while (true) {
          var shown = chatId === this.chatId ? this.find(id) : null;
          if (shown && shown.state !== 'working') break;
          var data;
          try { data = await api(at(config.urls.step, id), { body: {} }); failures = 0; }
          catch (e) {
            if (e.session || ++failures > 4) { if (shown) { shown.stalled = true; this.error = e.message; } break; }
            await sleep(1500 * failures);
            continue;
          }
          this.merge(data.message, chatId);
          if (chatId === this.chatId) this.scroll();
          if (data.message.state !== 'working') { if (chatId === this.chatId) this.settleChanges(data.message); break; }
          if (data.wait) await sleep(Math.min(data.wait, 30) * 1000);
        }
        delete following[id];
      })();
      return following[id];
    },
    resume(m) { m.stalled = false; this.error = ''; return this.follow(m.id, this.chatId); },
    // A newer proposed change replaces the earlier ones.
    settleChanges(message) {
      if (!message || !message.changes || !message.changes.some(c => c.state === 'pending')) return;
      this.msgs.forEach(m => { if (m.id !== message.id) (m.changes || []).forEach(c => { if (c.state === 'pending') c.state = 'replaced'; }); });
    },
    async stopReply() {
      this.stopVoice();
      var working = this.msgs.filter(m => m.state === 'working'), chatId = this.chatId;
      for (const m of working) {
        m.state = 'stopped'; m.text = 'Stopped. Nothing was changed.';
        try { this.merge((await api(at(config.urls.stop, m.id), { body: {} })).message, chatId); } catch (e) { this.error = e.message; }
      }
    },
    canRetry(m) {
      return m.role !== 'user' && (m.state === 'failed' || m.state === 'stopped') && !this.busy && this.msgs.length && this.msgs[this.msgs.length - 1].id === m.id;
    },
    async retry(m) {
      if (this.busy) return;
      var chatId = this.chatId;
      this.error = ''; this.sending = true;
      try {
        var data = await api(at(config.urls.retry, m.id), { body: {} });
        this.sending = false;
        if (chatId !== this.chatId) return;
        this.msgs = this.msgs.filter(o => o.id !== m.id);
        this.merge(data.message, chatId);
        await this.follow(data.message.id, chatId);
      } catch (e) { this.sending = false; this.error = e.message; }
    },

    // ------------------------------------------------------------ changes and suggestions
    changeTitle(c) {
      return {
        pending: c.danger ? 'Check this first: it removes, closes or changes access' : 'Waiting for your go-ahead',
        running: 'Saving…', done: 'Saved', failed: 'Not saved', cancelled: 'Cancelled', replaced: 'Replaced by a newer change',
        expired: 'Expired. Ask again if you still need it', unknown: 'Check the record: this may not have finished',
      }[c.state] || c.state;
    },
    async decideChange(c, verb) {
      if (this.busyId !== null) return;
      this.stopVoice();
      this.busyId = c.id; this.error = ''; this.said++;
      var chatId = this.chatId;
      try {
        var data = await api(config.urls.change.replace('/0/', '/' + c.id + '/').replace('/verb/', '/' + verb + '/'), { body: {} });
        Object.assign(c, data.change);
        this.merge(data.message, chatId);
        this.scroll(true);
        this.loadChats(true);
      } catch (e) { this.error = e.message + ' Check the record before trying again.'; }
      this.busyId = null;
    },
    async decideSuggestion(id, verb) {
      if (this.busyId !== null) return;
      this.busyId = id;
      try {
        var data = await api(config.urls.suggestion.replace('/0/', '/' + id + '/').replace('/verb/', '/' + verb + '/'), { body: {} });
        this.notes[id] = { text: verb === 'approve' ? (data.result || 'Done.') : 'Dismissed.', error: false };
        setTimeout(() => { this.done[id] = true; }, 1600);
      } catch (e) { this.notes[id] = { text: e.message, error: true }; }
      this.busyId = null;
    },

    // ------------------------------------------------------------ the list of chats
    startRename(c) { this.menu = null; this.newName = c.title; this.renaming = c.id; },
    async saveName(c) {
      var title = this.newName.trim();
      this.renaming = null;
      if (!title || title === c.title) return;
      try {
        var data = await api(config.urls.edit.replace('/0/', '/' + c.id + '/').replace('/verb/', '/rename/'), { body: { title: title } });
        Object.assign(c, data.chat);
        if (c.id === this.chatId) this.title = c.title;
      } catch (e) { this.error = e.message; }
    },
    async pin(c) {
      this.menu = null;
      try {
        var data = await api(config.urls.edit.replace('/0/', '/' + c.id + '/').replace('/verb/', '/pin/'), { body: { pinned: !c.pinned } });
        this.remember(data.chat);
      } catch (e) { this.error = e.message; }
    },
    async remove(c) {
      this.menu = null;
      var ok = window.crmConfirm
        ? await window.crmConfirm({ title: 'Delete this chat?', body: '"' + c.title + '" will be removed for good. Changes already made stay.', ok: 'Delete chat', cancel: 'Keep it', danger: true })
        : window.confirm('Delete this chat?');
      if (!ok) return;
      try {
        await api(config.urls.edit.replace('/0/', '/' + c.id + '/').replace('/verb/', '/delete/'), { body: {} });
        this.chats = this.chats.filter(o => o.id !== c.id);
        if (c.id === this.chatId) this.newChat();
      } catch (e) { this.error = e.message; }
    },

    // ------------------------------------------------------------ files
    async attach(list) {
      for (const file of Array.from(list || [])) {
        if (file.size > config.max_file_mb * 1048576) { this.error = file.name + ' is larger than ' + config.max_file_mb + ' MB.'; continue; }
        if (this.files.length + this.uploading >= config.max_files) { this.error = 'Up to ' + config.max_files + ' files at a time.'; break; }
        var form = new FormData();
        form.append('file', file);
        this.uploading++; this.error = '';
        try { this.files.push((await api(config.urls.upload, { form: form })).file); }
        catch (e) { this.error = e.message; }
        this.uploading--;
      }
      this.$nextTick(() => this.fit());
    },
    drop(event) { if (event.dataTransfer && event.dataTransfer.files.length) this.attach(event.dataTransfer.files); },
    paste(event) {
      var files = event.clipboardData && event.clipboardData.files;
      if (files && files.length) { event.preventDefault(); this.attach(files); }
    },
    removeFile(f) { this.files = this.files.filter(o => o.id !== f.id); },
    fileUrl(id) { return at(config.urls.file, id); },

    // ------------------------------------------------------------ the page
    fmt(text) { return beeMarkdown(text); },
    when(m) {
      if (!m.created) return '';
      var d = new Date(m.created), today = new Date().toDateString() === d.toDateString();
      return d.toLocaleString('en-IN', today ? { hour: 'numeric', minute: '2-digit' } : { day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit' });
    },
    copy(m) {
      var done = () => window.crmToast && window.crmToast('Copied', 'success');
      if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(m.text).then(done, () => {}); return; }
      var area = document.createElement('textarea');
      area.value = m.text; area.style.position = 'fixed'; area.style.opacity = '0';
      document.body.appendChild(area); area.select();
      try { document.execCommand('copy'); done(); } catch (e) { /* nothing to do */ }
      area.remove();
    },
    onKey(event) {
      // Enter sends on a computer; on a phone it makes a new line and the button sends.
      if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
      if (window.matchMedia && !window.matchMedia('(pointer: fine)').matches) return;
      event.preventDefault();
      this.submit();
    },
    grow() {
      this.$nextTick(() => {
        var box = this.$refs.input;
        if (!box) return;
        box.style.height = 'auto';
        box.style.height = Math.min(box.scrollHeight, 160) + 'px';
      });
    },
    escape() {
      if (this.listening || this.speaking) { this.stopVoice(); return; }
      this.menu = null; this.showVoice = false; this.drawer = false;
    },
    // Fill the screen below the tabs, so only the conversation scrolls.
    fit() {
      var app = this.$refs.app;
      if (!app) return;
      var holder = app.parentElement, below = holder ? parseFloat(getComputedStyle(holder).paddingBottom) || 0 : 0;
      var height = (window.visualViewport ? window.visualViewport.height : window.innerHeight) - app.getBoundingClientRect().top - below;
      app.style.height = Math.max(height, 420) + 'px';
    },
    onScroll() {
      var log = this.$refs.log;
      this.atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 90;
    },
    scroll(force) {
      if (!force && !this.atBottom) return;
      this.$nextTick(() => { var log = this.$refs.log; if (log) { log.scrollTop = log.scrollHeight; this.atBottom = true; } });
    },
    // What she is doing right now, in her own words.
    beeStatus() {
      var working = this.msgs.find(m => m.state === 'working' && m.progress);
      if (working && this.beeState() === 'thinking') return working.progress + '…';
      return voice.beeStatus.call(this);
    },
  });

  Object.defineProperty(chat, 'busy', {
    enumerable: true, configurable: true,
    get() { return this.sending || this.msgs.some(m => m.state === 'working' && !m.stalled); },
    set() {},
  });
  Object.defineProperty(chat, 'groups', {
    enumerable: true, configurable: true,
    get() { return beeGroups(this.chats, new Date()); },
  });
  return chat;
}
