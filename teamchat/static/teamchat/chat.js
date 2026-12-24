/*
 * Team Chat — the chat page. One Alpine component (teamChat) drives the conversation list, the open conversation,
 * the side panel (thread, people, pins, files, search, activity, saved, scheduled) and the dialogs.
 *
 * Messages are sent over HTTP (checked by the server, never lost on a flaky connection). The live connection at
 * /ws/chat/ only says "something changed"; the page then asks for it. When the live connection is down the page checks
 * every few seconds instead (every 30 seconds while the window is in the background), and after reconnecting it fetches
 * anything it missed.
 */
(function () {
  'use strict';

  var API = '/crm/chat/api/';
  var EMOJI = ['😀', '😄', '😂', '🙂', '😉', '😍', '🤩', '😎', '🤔', '😅', '😢', '😮', '😴', '🙄', '😬', '🥳',
    '👍', '👎', '👏', '🙌', '🙏', '💪', '👌', '✌️', '🤝', '👀', '✅', '❌', '⚠️', '❓', '💯', '🔥',
    '❤️', '💙', '💚', '🎉', '🎂', '⭐', '✨', '🚀', '📌', '📎', '📞', '💰', '🧾', '📊', '📅', '⏰',
    '☕', '🍕', '🌧️', '☀️', '🏠', '💻', '📱', '🖼️', '🎨', '✏️', '📝', '🔔', '🔕', '💡', '🛠️', '🙇'];

  function csrf() {
    var m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return (m && decodeURIComponent(m[1])) || (document.body && document.body.dataset.csrf) || '';
  }

  function req(method, url, data) {
    var opts = { method: method, credentials: 'same-origin', headers: { 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json' } };
    if (method !== 'GET') {
      opts.headers['X-CSRFToken'] = csrf();
      if (data instanceof FormData) {
        opts.body = data;
      } else {
        var fd = new FormData();
        Object.keys(data || {}).forEach(function (k) {
          var v = data[k];
          if (Array.isArray(v)) { v.forEach(function (x) { fd.append(k, x); }); } else if (v !== undefined && v !== null) { fd.append(k, v); }
        });
        opts.body = fd;
      }
    } else if (data) {
      var qs = new URLSearchParams();
      Object.keys(data).forEach(function (k) { if (data[k] !== undefined && data[k] !== null && data[k] !== '') qs.append(k, data[k]); });
      if (qs.toString()) url += (url.indexOf('?') < 0 ? '?' : '&') + qs.toString();
    }
    return fetch(url, opts).then(function (r) {
      var type = r.headers.get('content-type') || '';
      if (type.indexOf('application/json') < 0) {
        if (!r.ok) throw new Error(r.status === 403 ? 'You do not have access to that.' : 'Something went wrong. Please try again.');
        return r;
      }
      return r.json().then(function (j) {
        if (!r.ok) throw new Error(j.error || 'Something went wrong. Please try again.');
        return j;
      });
    });
  }

  function uid() { return Date.now().toString(36) + Math.random().toString(36).slice(2, 10); }

  function escapeRe(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }

  function fmtSize(n) {
    if (n < 1024) return n + ' B';
    if (n < 1024 * 1024) return Math.round(n / 1024) + ' KB';
    return (n / 1024 / 1024).toFixed(1) + ' MB';
  }

  function localInput(d) {
    var pad = function (n) { return (n < 10 ? '0' : '') + n; };
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + 'T' + pad(d.getHours()) + ':' + pad(d.getMinutes());
  }

  window.teamChat = function (config) {
    return {
      // ---------------------------------------------------------------- state
      ready: false, error: '', toast: '', toastTimer: null,
      me: {}, people: [], convs: [], reactions: [], autoPosts: [], maxFileMb: 25, taskUrl: '',
      filter: '',
      current: null, messages: [], moreBefore: false, moreAfter: false, loadingOlder: false, loadingConv: false,
      lastRead: 0, dividerAt: 0, atBottom: true, newBelow: 0, highlight: 0,
      panel: null, thread: null, threadMsgs: [], threadMore: false,
      panelData: { pins: [], files: [], search: [], activity: [], saved: [], scheduled: [] },
      search: { q: '', here: true, from: '', hasFile: false, after: '', before: '', busy: false, done: false },
      typing: {}, typingTimers: {},
      main: { text: '', files: [], urgent: false, sending: false, map: [] },
      side: { text: '', files: [], urgent: false, sending: false, map: [] },
      editing: null, editText: '', editMap: [],
      picker: { open: false, kind: '', items: [], index: 0, target: 'main', start: 0, query: '' },
      emojiFor: null, emojiList: EMOJI, actionsFor: null, remindFor: null,
      modal: null, form: {}, viewer: null,
      recording: null,
      ws: null, wsOpen: false, wsTries: 0, pollTimer: null, pingTimer: null, idleAt: Date.now(), away: false,
      mobileList: true, dragging: false,

      // ---------------------------------------------------------------- start
      init: function () {
        var self = this;
        req('GET', API + 'bootstrap/').then(function (j) {
          self.me = j.me; self.people = j.people; self.convs = j.conversations; self.reactions = j.reactions;
          self.autoPosts = j.auto_posts; self.maxFileMb = j.max_file_mb; self.taskUrl = j.task_url;
          self.ready = true;
          var first = config.openId ? parseInt(config.openId, 10) : null;
          if (first) {
            self.open(first, { around: parseInt(config.openMessage, 10) || null, reply: parseInt(config.openReply, 10) || null, replace: true });
          } else if (window.innerWidth >= 768 && self.convs.length) {
            var general = self.convs.find(function (c) { return c.name === 'general'; }) || self.convs[0];
            self.open(general.id, { replace: true });
          }
          self.connect();
          self.pollTimer = setInterval(function () { self.poll(); }, 3000);
          self.pingTimer = setInterval(function () { self.ping(); }, 30000);
        }).catch(function (e) { self.error = e.message; });
        ['mousemove', 'keydown', 'touchstart', 'focus'].forEach(function (ev) {
          window.addEventListener(ev, function () {
            self.idleAt = Date.now();
            if (self.away) { self.away = false; self.ping(true); }
          }, { passive: true });
        });
        document.addEventListener('visibilitychange', function () {
          if (!document.hidden) {
            if (!self.ws) { self.wsTries = 0; self.connect(); }
            self.markRead(); self.ping(true); self.poll(true);
          }
        });
        window.addEventListener('popstate', function (e) {
          var id = e.state && e.state.tc;
          if (id) self.open(id, { noPush: true }); else { self.current = null; self.mobileList = true; }
        });
        window.addEventListener('resize', function () { self.size(); });
        this.$nextTick(function () { self.size(); });
      },

      size: function () {
        var el = this.$refs.shell;
        if (!el) return;
        var bar = document.querySelector('.tabbar');
        var barH = bar && getComputedStyle(bar).display !== 'none' && window.innerWidth < 768 ? bar.getBoundingClientRect().height : 0;
        el.style.height = Math.max(360, window.innerHeight - el.getBoundingClientRect().top - barH) + 'px';
      },

      flash: function (text) {
        var self = this;
        this.toast = text;
        clearTimeout(this.toastTimer);
        this.toastTimer = setTimeout(function () { self.toast = ''; }, 3500);
      },

      fail: function (e) { this.flash(e && e.message ? e.message : 'Something went wrong. Please try again.'); },

      // ---------------------------------------------------------------- live connection
      connect: function () {
        var self = this;
        if (!('WebSocket' in window)) return;
        var proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
        var ws;
        try { ws = new WebSocket(proto + location.host + config.wsPath); } catch (e) { return; }
        this.ws = ws;
        ws.onopen = function () {
          var again = self.wsTries > 0 || self._wasOpen;
          self.wsOpen = true; self.wsTries = 0; self._wasOpen = true; self.ping(true);
          if (again) self.catchUp();             // messages sent while the connection was down
        };
        ws.onclose = function () {
          self.wsOpen = false;
          self.ws = null;
          self.wsTries += 1;
          setTimeout(function () { if (!self.ws) self.connect(); }, Math.min(30000, 1000 * Math.pow(2, Math.min(self.wsTries, 5))));
        };
        ws.onerror = function () { try { ws.close(); } catch (e) { /* closed already */ } };
        ws.onmessage = function (e) {
          var ev;
          try { ev = JSON.parse(e.data); } catch (x) { return; }
          self.onEvent(ev);
        };
      },

      wsSend: function (obj) {
        if (this.ws && this.wsOpen) { try { this.ws.send(JSON.stringify(obj)); return true; } catch (e) { return false; } }
        return false;
      },

      ping: function (changed) {
        var state = document.hidden || Date.now() - this.idleAt > 300000 ? 'away' : 'online';
        if (state === 'away' && !this.away) { this.away = true; changed = true; }
        var focus = this.current && !document.hidden ? this.current.id : '';
        if (!this.wsSend({ type: 'ping', state: state, focus: focus, changed: !!changed })) {
          var self = this;
          req('POST', API + 'presence/', { state: state, focus: focus }).then(function (j) { self.mergeSidebar(j.conversations); }).catch(function () {});
        }
      },

      poll: function (now) {
        if (this.wsOpen) return;
        // Without the live connection: every 3 seconds while the window is in front, every 30 seconds behind.
        var gap = document.hidden ? 30000 : 2500;
        if (!now && Date.now() - (this._polledAt || 0) < gap) return;
        this.catchUp();
      },

      catchUp: function () {
        var self = this;
        this._polledAt = Date.now();
        req('GET', API + 'sidebar/').then(function (j) { self.mergeSidebar(j.conversations); }).catch(function () {});
        if (this.current) this.fetchNew();
        if (this.thread) this.fetchThreadNew();
      },

      onEvent: function (ev) {
        var self = this;
        if (ev.type === 'message') {
          this.refreshSidebarSoon();
          if (this.current && ev.id === this.current.id) {
            if (ev.parent) {
              this.refreshMessage(ev.parent);
              if (this.thread && this.thread.id === ev.parent) this.fetchThreadNew();
            } else {
              this.fetchNew();
            }
          }
          this.clearTyping(ev.id);
        } else if (ev.type === 'changed') {
          if (this.current && ev.id === this.current.id) this.refreshMessage(ev.message);
        } else if (ev.type === 'read') {
          var c = this.convById(ev.id);
          if (c) { c.last_read = Math.max(c.last_read, ev.upto); c.unread = 0; c.mentions = 0; }
        } else if (ev.type === 'seen') {
          if (this.current && ev.id === this.current.id && this.current.seen) { this.current.seen[ev.user] = ev.upto; }
        } else if (ev.type === 'typing') {
          var key = ev.id + ':' + (ev.parent || '');
          var list = (this.typing[key] || []).filter(function (p) { return p.id !== ev.user.id; });
          list.push(ev.user);
          this.typing[key] = list;
          clearTimeout(this.typingTimers[key + ev.user.id]);
          this.typingTimers[key + ev.user.id] = setTimeout(function () {
            self.typing[key] = (self.typing[key] || []).filter(function (p) { return p.id !== ev.user.id; });
          }, 6000);
        } else if (ev.type === 'presence') {
          this.people.forEach(function (p) { if (p.id === ev.user && p.presence) p.presence.state = ev.state; });
          this.convs.forEach(function (c) { if (c.person && c.person.id === ev.user && c.presence) c.presence.state = ev.state; });
        } else if (ev.type === 'conversation') {
          this.refreshSidebarSoon();
          if (this.current && ev.id === this.current.id) this.reloadCurrent();
        } else if (ev.type === 'alert') {
          if (document.hidden) document.title = '• ' + document.title.replace(/^• /, '');
        }
      },

      clearTyping: function (convId) {
        var self = this;
        Object.keys(this.typing).forEach(function (k) { if (k.indexOf(convId + ':') === 0) self.typing[k] = []; });
      },

      typingNames: function (convId, parent) {
        var list = this.typing[convId + ':' + (parent || '')] || [];
        if (!list.length) return '';
        var names = list.map(function (p) { return p.short; });
        return names.length === 1 ? names[0] + ' is typing…' : names.slice(0, 2).join(' and ') + (names.length > 2 ? ' and others are' : ' are') + ' typing…';
      },

      sendTyping: function (target) {
        if (!this.current) return;
        var now = Date.now();
        var key = target === 'side' ? '_typedSide' : '_typedMain';
        if (this[key] && now - this[key] < 3000) return;
        this[key] = now;
        var parent = target === 'side' && this.thread ? this.thread.id : null;
        if (!this.wsSend({ type: 'typing', conversation: this.current.id, parent: parent })) {
          if (now - (this._typedHttp || 0) > 5000) {
            this._typedHttp = now;
            req('POST', API + 'c/' + this.current.id + '/typing/', { parent: parent || '' }).catch(function () {});
          }
        }
      },

      // ---------------------------------------------------------------- the conversation list
      convById: function (id) { return this.convs.find(function (c) { return c.id === id; }); },

      refreshSidebarSoon: function () {
        var self = this;
        clearTimeout(this._sbTimer);
        this._sbTimer = setTimeout(function () {
          req('GET', API + 'sidebar/').then(function (j) { self.mergeSidebar(j.conversations); }).catch(function () {});
        }, 250);
      },

      mergeSidebar: function (list) {
        var self = this;
        if (!list) return;
        if (this.current) {
          list.forEach(function (c) {
            if (c.id === self.current.id && !document.hidden && self.atBottom) { c.unread = 0; c.mentions = 0; }
          });
        }
        this.convs = list;
        this.updateTitle();
      },

      updateTitle: function () {
        var n = this.convs.reduce(function (t, c) { return t + ((c.unread && (c.kind === 'direct' || c.kind === 'group' || c.mentions || c.notify === 'all')) ? 1 : 0); }, 0);
        document.title = (n ? '(' + n + ') ' : '') + 'Team Chat';
      },

      section: function (which) {
        var f = this.filter.trim().toLowerCase();
        return this.convs.filter(function (c) {
          if (f && c.title.toLowerCase().indexOf(f) < 0) return false;
          if (which === 'starred') return c.starred;
          if (c.starred) return false;
          if (which === 'channels') return c.kind === 'channel' || c.kind === 'private';
          if (which === 'direct') return c.kind === 'direct' || c.kind === 'group';
          if (which === 'records') return c.kind === 'record';
          return false;
        }).sort(function (a, b) {
          if (which === 'channels') return a.title.localeCompare(b.title);
          return (b.last_at || '').localeCompare(a.last_at || '');
        });
      },

      presenceClass: function (p) {
        var s = p && p.state;
        return s === 'online' ? 'tc-dot is-online' : s === 'away' ? 'tc-dot is-away' : 'tc-dot';
      },

      personById: function (id) { return this.people.find(function (p) { return p.id === id; }); },

      // ---------------------------------------------------------------- opening a conversation
      open: function (id, opts) {
        var self = this;
        opts = opts || {};
        this.saveDraft();
        this.loadingConv = true;
        this.mobileList = false;
        this.editing = null;
        this.closePicker();
        if (!opts.keepPanel && this.panel !== 'search' && this.panel !== 'activity' && this.panel !== 'saved' && this.panel !== 'scheduled') {
          this.panel = null; this.thread = null;
        }
        return req('GET', API + 'c/' + id + '/').then(function (j) {
          self.current = j.conversation;
          self.lastRead = j.conversation.last_read;
          self.dividerAt = 0;
          self.newBelow = 0;
          if (!opts.noPush) {
            var url = '/crm/chat/c/' + id + '/';
            if (opts.replace) history.replaceState({ tc: id }, '', url); else history.pushState({ tc: id }, '', url);
          }
          self.loadDraft();
          return self.loadMessages(opts.around ? { around: opts.around } : {});
        }).then(function () {
          self.loadingConv = false;
          if (opts.around) {
            self.highlight = opts.around;
            self.$nextTick(function () { self.scrollToMessage(opts.around); });
            if (opts.reply) self.openThread(opts.around, opts.reply);
          } else {
            self.$nextTick(function () { self.scrollToDivider(); });
          }
          self.markRead();
          self.ping();
          var c = self.convById(id);
          if (c) { c.unread = 0; c.mentions = 0; }
          self.updateTitle();
          self.$nextTick(function () { if (self.$refs.mainInput && window.innerWidth >= 768) self.$refs.mainInput.focus(); });
        }).catch(function (e) { self.loadingConv = false; self.fail(e); });
      },

      reloadCurrent: function () {
        var self = this;
        if (!this.current) return;
        req('GET', API + 'c/' + this.current.id + '/').then(function (j) { self.current = j.conversation; }).catch(function () {});
      },

      back: function () {
        this.saveDraft();
        this.current = null;
        this.mobileList = true;
        history.pushState({}, '', '/crm/chat/');
      },

      loadMessages: function (params) {
        var self = this;
        return req('GET', API + 'c/' + this.current.id + '/messages/', params).then(function (j) {
          self.messages = j.messages.map(self.prep.bind(self));
          self.moreBefore = j.more_before;
          self.moreAfter = j.more_after;
          var firstNew = self.messages.find(function (m) { return m.id > self.lastRead && !m.mine && m.kind !== 'system'; });
          self.dividerAt = firstNew ? firstNew.id : 0;
        });
      },

      loadOlder: function () {
        var self = this;
        if (!this.moreBefore || this.loadingOlder || !this.messages.length) return;
        this.loadingOlder = true;
        var list = this.$refs.list;
        var before = list ? list.scrollHeight : 0;
        req('GET', API + 'c/' + this.current.id + '/messages/', { before: this.messages[0].id }).then(function (j) {
          self.messages = j.messages.map(self.prep.bind(self)).concat(self.messages);
          self.moreBefore = j.more_before;
          self.loadingOlder = false;
          self.$nextTick(function () { if (list) list.scrollTop = list.scrollHeight - before; });
        }).catch(function () { self.loadingOlder = false; });
      },

      fetchNew: function () {
        var self = this;
        if (!this.current) return;
        var convId = this.current.id;
        var last = this.messages.length ? this.messages[this.messages.length - 1].id : 0;
        req('GET', API + 'c/' + convId + '/messages/', { after: last }).then(function (j) {
          if (!self.current || self.current.id !== convId || !j.messages.length) return;
          var have = {};
          self.messages.forEach(function (m) { have[m.id] = true; });
          var fresh = j.messages.filter(function (m) { return !have[m.id]; }).map(self.prep.bind(self));
          if (!fresh.length) return;
          var wasBottom = self.atBottom;
          self.messages = self.messages.concat(fresh);
          if (wasBottom) {
            self.$nextTick(function () { self.scrollBottom(); });
            self.markRead();
          } else {
            self.newBelow += fresh.filter(function (m) { return !m.mine; }).length;
          }
        }).catch(function () {});
      },

      refreshMessage: function (id) {
        var self = this;
        req('GET', API + 'm/' + id + '/').then(function (j) {
          var m = self.prep(j.message);
          var i = self.messages.findIndex(function (x) { return x.id === id; });
          if (i >= 0) self.messages.splice(i, 1, m);
          var t = self.threadMsgs.findIndex(function (x) { return x.id === id; });
          if (t >= 0) self.threadMsgs.splice(t, 1, m);
          if (self.thread && self.thread.id === id) self.thread = m;
          ['pins', 'saved'].forEach(function (k) {
            var p = self.panelData[k].findIndex(function (x) { return x.id === id; });
            if (p >= 0 && k === 'pins') self.panelData.pins.splice(p, 1, m);
          });
        }).catch(function () {
          self.messages = self.messages.filter(function (x) { return x.id !== id; });
        });
      },

      prep: function (m) {
        if (m.html && this.me.id) {
          m.html = m.html.split('data-user="' + this.me.id + '"').join('data-user="' + this.me.id + '" data-me="1"');
        }
        return m;
      },

      // ---------------------------------------------------------------- reading
      onScroll: function () {
        var el = this.$refs.list;
        if (!el) return;
        this.atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
        if (this.atBottom) { this.newBelow = 0; this.markRead(); }
        if (el.scrollTop < 120) this.loadOlder();
      },

      scrollBottom: function () {
        var el = this.$refs.list;
        if (el) el.scrollTop = el.scrollHeight;
        this.atBottom = true;
        this.newBelow = 0;
      },

      scrollToDivider: function () {
        var el = this.$refs.list;
        if (!el) return;
        var mark = this.dividerAt && el.querySelector('[data-mid="' + this.dividerAt + '"]');
        if (mark) { el.scrollTop = Math.max(0, mark.offsetTop - 80); this.onScroll(); } else this.scrollBottom();
      },

      scrollToMessage: function (id) {
        var el = this.$refs.list;
        var mark = el && el.querySelector('[data-mid="' + id + '"]');
        if (mark) mark.scrollIntoView({ block: 'center' });
        var self = this;
        setTimeout(function () { self.highlight = 0; }, 2500);
      },

      markRead: function () {
        var self = this;
        if (!this.current || document.hidden || !this.messages.length || !this.current.member) return;
        if (!this.atBottom && this.messages.length > 8) return;
        var last = this.messages[this.messages.length - 1].id;
        if (last <= (this._readSent || 0) && this._readConv === this.current.id) return;
        this._readSent = last;
        this._readConv = this.current.id;
        req('POST', API + 'c/' + this.current.id + '/read/', { upto: last }).then(function () {
          var c = self.convById(self.current && self.current.id);
          if (c) { c.unread = 0; c.mentions = 0; c.last_read = last; }
          self.updateTitle();
        }).catch(function () {});
      },

      // ---------------------------------------------------------------- how messages look
      showHead: function (list, i) {
        var m = list[i], p = list[i - 1];
        if (!p || m.kind === 'system' || p.kind === 'system') return true;
        if (this.dayKey(m) !== this.dayKey(p)) return true;
        if ((m.author && m.author.id) !== (p.author && p.author.id) || m.bee !== p.bee || m.kind === 'auto' || p.kind === 'auto') return true;
        return new Date(m.created_at) - new Date(p.created_at) > 5 * 60 * 1000;
      },

      dayKey: function (m) { return new Date(m.created_at).toDateString(); },

      showDay: function (list, i) { return i === 0 || this.dayKey(list[i]) !== this.dayKey(list[i - 1]); },

      dayLabel: function (m) {
        var d = new Date(m.created_at), today = new Date();
        var y = new Date(); y.setDate(today.getDate() - 1);
        if (d.toDateString() === today.toDateString()) return 'Today';
        if (d.toDateString() === y.toDateString()) return 'Yesterday';
        return d.toLocaleDateString('en-IN', { weekday: 'long', day: 'numeric', month: 'long', year: d.getFullYear() === today.getFullYear() ? undefined : 'numeric' });
      },

      time: function (iso) {
        if (!iso) return '';
        return new Date(iso).toLocaleTimeString('en-IN', { hour: 'numeric', minute: '2-digit' });
      },

      when: function (iso) {
        if (!iso) return '';
        var d = new Date(iso), now = new Date();
        if (d.toDateString() === now.toDateString()) return this.time(iso);
        return d.toLocaleDateString('en-IN', { day: 'numeric', month: 'short' }) + ', ' + this.time(iso);
      },

      bytes: fmtSize,

      authorName: function (m) {
        if (m.bee) return 'BEE';
        if (m.kind === 'auto') return 'Team Chat';
        return m.author ? m.author.name : 'Someone';
      },

      seenBy: function (m) {
        if (!this.current || !this.current.seen || !m.mine) return '';
        var last = this.messages.filter(function (x) { return x.mine; }).slice(-1)[0];
        if (!last || last.id !== m.id) return '';
        var self = this;
        var who = Object.keys(this.current.seen).filter(function (u) { return self.current.seen[u] >= m.id; });
        if (!who.length) return '';
        if (this.current.kind === 'direct') return 'Seen';
        return 'Seen by ' + who.map(function (u) { var p = self.personById(parseInt(u, 10)); return p ? p.short : ''; }).filter(Boolean).join(', ');
      },

      // ---------------------------------------------------------------- writing
      box: function (target) { return target === 'side' ? this.side : this.main; },

      inputEl: function (target) { return target === 'side' ? this.$refs.sideInput : target === 'edit' ? document.getElementById('tc-edit') : this.$refs.mainInput; },

      grow: function (el) {
        if (!el) return;
        el.style.height = 'auto';
        el.style.height = Math.min(220, el.scrollHeight) + 'px';
      },

      onInput: function (target, ev) {
        this.grow(ev.target);
        if (target !== 'edit') this.sendTyping(target);
        this.checkPicker(target, ev.target);
      },

      onKey: function (target, ev) {
        if (this.picker.open && this.picker.target === target) {
          if (ev.key === 'ArrowDown') { ev.preventDefault(); this.picker.index = Math.min(this.picker.items.length - 1, this.picker.index + 1); return; }
          if (ev.key === 'ArrowUp') { ev.preventDefault(); this.picker.index = Math.max(0, this.picker.index - 1); return; }
          if ((ev.key === 'Enter' || ev.key === 'Tab') && this.picker.items.length) { ev.preventDefault(); this.pick(this.picker.items[this.picker.index]); return; }
          if (ev.key === 'Escape') { ev.preventDefault(); this.closePicker(); return; }
        }
        if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
          var touch = window.matchMedia('(pointer: coarse)').matches;
          if (!touch || ev.ctrlKey || ev.metaKey) {
            ev.preventDefault();
            if (target === 'edit') this.saveEdit(); else this.send(target);
          }
        }
        if (ev.key === 'Escape' && target === 'edit') this.editing = null;
        if (ev.key === 'ArrowUp' && target === 'main' && !this.main.text) {
          var mine = this.messages.filter(function (m) { return m.can_edit; }).slice(-1)[0];
          if (mine) { ev.preventDefault(); this.startEdit(mine); }
        }
      },

      tokens: function (text, map) {
        var out = text;
        map.slice().sort(function (a, b) { return b.display.length - a.display.length; }).forEach(function (t) {
          out = out.replace(new RegExp(escapeRe(t.display) + '(?![\\w\\]])', 'g'), t.token);
        });
        return out;
      },

      untoken: function (raw) {
        var map = [];
        var text = (raw || '').replace(/@\[([^\]\n]{1,80})\]\((user:\d+|team:\d+|all|bee)\)/g, function (all, name) {
          map.push({ display: '@' + name, token: all }); return '@' + name;
        }).replace(/#\[([^\]\n]{1,200})\]\(([a-z]{3,20}):(\d{1,12})\)/g, function (all, label) {
          map.push({ display: '#' + label, token: all }); return '#' + label;
        });
        return { text: text, map: map };
      },

      addFiles: function (target, list) {
        var b = this.box(target), self = this;
        Array.prototype.slice.call(list || []).forEach(function (f) {
          if (f.size > self.maxFileMb * 1024 * 1024) { self.flash(f.name + ' is larger than ' + self.maxFileMb + ' MB.'); return; }
          if (b.files.length >= 10) { self.flash('Up to 10 files in one message.'); return; }
          var item = { file: f, name: f.name, size: f.size, url: f.type.indexOf('image/') === 0 ? URL.createObjectURL(f) : '' };
          b.files.push(item);
        });
      },

      removeFile: function (target, i) {
        var b = this.box(target);
        var f = b.files.splice(i, 1)[0];
        if (f && f.url) URL.revokeObjectURL(f.url);
      },

      onPaste: function (target, ev) {
        var items = ev.clipboardData && ev.clipboardData.files;
        if (items && items.length) { ev.preventDefault(); this.addFiles(target, items); }
      },

      onDrop: function (target, ev) {
        ev.preventDefault();
        this.dragging = false;
        if (ev.dataTransfer && ev.dataTransfer.files.length) this.addFiles(target, ev.dataTransfer.files);
      },

      send: function (target, extra) {
        var self = this, b = this.box(target);
        if (!this.current || b.sending) return;
        var text = this.tokens(b.text.trim(), b.map);
        if (!text && !b.files.length && !(extra && extra.voice)) return;
        var fd = new FormData();
        fd.append('body', text);
        fd.append('client_id', uid());
        if (b.urgent) fd.append('urgent', '1');
        if (target === 'side' && this.thread) fd.append('parent', this.thread.id);
        b.files.forEach(function (f) { fd.append('files', f.file, f.name); });
        if (extra && extra.voice) { fd.append('voice', extra.voice, 'voice.' + extra.ext); fd.append('seconds', extra.seconds); }
        b.sending = true;
        var convId = this.current.id;
        req('POST', API + 'c/' + convId + '/messages/', fd).then(function (j) {
          b.sending = false;
          b.text = ''; b.map = []; b.urgent = false;
          b.files.forEach(function (f) { if (f.url) URL.revokeObjectURL(f.url); });
          b.files = [];
          self.grow(self.inputEl(target));
          if (target === 'main') {
            localStorage.removeItem('tc:draft:' + convId);
            if (!self.messages.some(function (m) { return m.id === j.message.id; })) self.messages.push(self.prep(j.message));
            self.$nextTick(function () { self.scrollBottom(); });
            if (self.current && !self.current.member) self.reloadCurrent();
          } else {
            if (!self.threadMsgs.some(function (m) { return m.id === j.message.id; })) self.threadMsgs.push(self.prep(j.message));
            self.$nextTick(function () { var el = self.$refs.threadList; if (el) el.scrollTop = el.scrollHeight; });
          }
          self.refreshSidebarSoon();
        }).catch(function (e) { b.sending = false; self.fail(e); });
      },

      saveDraft: function () {
        if (!this.current) return;
        var key = 'tc:draft:' + this.current.id;
        if (this.main.text.trim()) localStorage.setItem(key, JSON.stringify({ text: this.main.text, map: this.main.map }));
        else localStorage.removeItem(key);
      },

      loadDraft: function () {
        this.main = { text: '', files: [], urgent: false, sending: false, map: [] };
        try {
          var d = JSON.parse(localStorage.getItem('tc:draft:' + this.current.id) || 'null');
          if (d) { this.main.text = d.text || ''; this.main.map = d.map || []; }
        } catch (e) { /* ignore a broken draft */ }
        var self = this;
        this.$nextTick(function () { self.grow(self.$refs.mainInput); });
      },

      // ---------------------------------------------------------------- @ and # lists
      checkPicker: function (target, el) {
        var pos = el.selectionStart, text = el.value.slice(0, pos);
        var m = text.match(/(^|[\s(])([@#])([^\s@#]{0,30})$/);
        if (!m) { if (this.picker.target === target) this.closePicker(); return; }
        var self = this, kind = m[2] === '@' ? 'mention' : 'record', q = m[3];
        this.picker.target = target;
        this.picker.kind = kind;
        this.picker.start = pos - q.length - 1;
        this.picker.query = q;
        var url = kind === 'mention' ? API + 'mention-options/' : API + 'record-options/';
        var params = kind === 'mention' ? { q: q, c: this.current ? this.current.id : '' } : { q: q };
        clearTimeout(this._pickTimer);
        this._pickTimer = setTimeout(function () {
          req('GET', url, params).then(function (j) {
            if (self.picker.target !== target || self.picker.query !== q) return;
            self.picker.items = kind === 'mention' ? j.options : j.records;
            self.picker.index = 0;
            self.picker.open = self.picker.items.length > 0;
          }).catch(function () {});
        }, kind === 'record' ? 200 : 60);
      },

      closePicker: function () { this.picker.open = false; this.picker.items = []; },

      pick: function (item) {
        var target = this.picker.target;
        var el = this.inputEl(target);
        var display, token;
        if (this.picker.kind === 'mention') { display = '@' + item.label; token = item.token; } else {
          display = '#' + item.title.slice(0, 60);
          token = '#[' + item.title.slice(0, 150).replace(/[\[\]]/g, '') + '](' + item.kind + ':' + item.id + ')';
          display = '#' + item.title.slice(0, 150).replace(/[\[\]]/g, '');
        }
        var value = target === 'edit' ? this.editText : this.box(target).text;
        var before = value.slice(0, this.picker.start), after = value.slice(el ? el.selectionStart : value.length);
        var next = before + display + ' ' + after;
        var map = target === 'edit' ? this.editMap : this.box(target).map;
        map.push({ display: display, token: token });
        if (target === 'edit') this.editText = next; else this.box(target).text = next;
        this.closePicker();
        var self = this;
        this.$nextTick(function () {
          if (!el) return;
          var p = (before + display + ' ').length;
          el.focus();
          el.setSelectionRange(p, p);
          self.grow(el);
        });
      },

      insertText: function (target, s) {
        var el = this.inputEl(target);
        var b = target === 'edit' ? null : this.box(target);
        var value = b ? b.text : this.editText;
        var pos = el ? el.selectionStart : value.length;
        var next = value.slice(0, pos) + s + value.slice(pos);
        if (b) b.text = next; else this.editText = next;
        this.$nextTick(function () { if (el) { el.focus(); el.setSelectionRange(pos + s.length, pos + s.length); } });
      },

      startMention: function (target, ch) {
        var el = this.inputEl(target);
        var b = this.box(target);
        var pos = el ? el.selectionStart : b.text.length;
        var lead = pos > 0 && !/\s/.test(b.text[pos - 1]) ? ' ' : '';
        this.insertText(target, lead + ch);
        var self = this;
        this.$nextTick(function () { self.checkPicker(target, el); });
      },

      // ---------------------------------------------------------------- voice notes
      toggleRecord: function (target) {
        var self = this;
        if (this.recording) { this.recording.stop = true; this.recording.rec.stop(); return; }
        if (!navigator.mediaDevices || !window.MediaRecorder) { this.flash('This browser cannot record voice notes.'); return; }
        navigator.mediaDevices.getUserMedia({ audio: true }).then(function (stream) {
          var type = ['audio/webm;codecs=opus', 'audio/webm', 'audio/mp4', 'audio/ogg'].find(function (t) { return MediaRecorder.isTypeSupported(t); }) || '';
          var rec = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
          var chunks = [];
          var started = Date.now();
          self.recording = { rec: rec, target: target, seconds: 0, timer: setInterval(function () {
            self.recording.seconds = Math.round((Date.now() - started) / 1000);
            if (self.recording.seconds >= 120) rec.stop();
          }, 500) };
          rec.ondataavailable = function (e) { if (e.data && e.data.size) chunks.push(e.data); };
          rec.onstop = function () {
            stream.getTracks().forEach(function (t) { t.stop(); });
            clearInterval(self.recording.timer);
            var secs = Math.max(1, Math.round((Date.now() - started) / 1000));
            var cancelled = self.recording.cancel;
            self.recording = null;
            if (cancelled || !chunks.length) return;
            var mime = (rec.mimeType || 'audio/webm').split(';')[0];
            var blob = new Blob(chunks, { type: mime });
            var ext = mime.indexOf('mp4') >= 0 ? 'm4a' : mime.indexOf('ogg') >= 0 ? 'ogg' : 'webm';
            self.send(target, { voice: new File([blob], 'voice.' + ext, { type: mime }), ext: ext, seconds: secs });
          };
          rec.start(250);
        }).catch(function () { self.flash('Allow the microphone to record a voice note.'); });
      },

      cancelRecord: function () {
        if (!this.recording) return;
        this.recording.cancel = true;
        this.recording.rec.stop();
      },

      // ---------------------------------------------------------------- message actions
      react: function (m, emoji) {
        var self = this;
        this.emojiFor = null; this.actionsFor = null;
        req('POST', API + 'm/' + m.id + '/react/', { emoji: emoji }).then(function () { self.refreshMessage(m.id); }).catch(this.fail.bind(this));
      },

      openEmoji: function (key) { this.emojiFor = this.emojiFor === key ? null : key; },

      emojiPick: function (e) {
        var key = this.emojiFor;
        this.emojiFor = null;
        if (key === 'main' || key === 'side' || key === 'edit') { this.insertText(key, e); return; }
        var id = parseInt(String(key).replace('m', ''), 10);
        var m = this.messages.concat(this.threadMsgs, this.thread ? [this.thread] : []).find(function (x) { return x.id === id; });
        if (m) this.react(m, e);
      },

      startEdit: function (m) {
        var u = this.untoken(m.text);
        this.editing = m.id;
        this.editText = u.text;
        this.editMap = u.map;
        this.actionsFor = null;
        var self = this;
        this.$nextTick(function () { var el = document.getElementById('tc-edit'); if (el) { el.focus(); self.grow(el); } });
      },

      saveEdit: function () {
        var self = this, id = this.editing;
        var body = this.tokens(this.editText.trim(), this.editMap);
        req('POST', API + 'm/' + id + '/edit/', { body: body }).then(function () { self.editing = null; self.refreshMessage(id); }).catch(this.fail.bind(this));
      },

      remove: function (m) {
        var self = this;
        this.actionsFor = null;
        if (!confirm('Delete this message? Everyone will see that a message was deleted.')) return;
        req('POST', API + 'm/' + m.id + '/delete/').then(function () { self.refreshMessage(m.id); }).catch(this.fail.bind(this));
      },

      togglePin: function (m) {
        var self = this;
        this.actionsFor = null;
        req('POST', API + 'm/' + m.id + '/pin/', { on: m.pinned ? '0' : '1' }).then(function () {
          self.refreshMessage(m.id); self.reloadCurrent();
          if (self.panel === 'pins') self.showPanel('pins');
        }).catch(this.fail.bind(this));
      },

      toggleSave: function (m) {
        var self = this;
        this.actionsFor = null;
        req('POST', API + 'm/' + m.id + '/save/', { on: m.saved ? '0' : '1' }).then(function () {
          self.flash(m.saved ? 'Removed from Saved.' : 'Saved. Find it under Saved.');
          self.refreshMessage(m.id);
        }).catch(this.fail.bind(this));
      },

      remind: function (m, choice) {
        var self = this, d = new Date();
        this.remindFor = null; this.actionsFor = null;
        if (choice === '30m') d = new Date(Date.now() + 30 * 60000);
        else if (choice === '1h') d = new Date(Date.now() + 60 * 60000);
        else if (choice === '3h') d = new Date(Date.now() + 3 * 60 * 60000);
        else if (choice === 'tomorrow') { d.setDate(d.getDate() + 1); d.setHours(9, 30, 0, 0); }
        else if (choice === 'custom') { this.form = { message: m, when: localInput(new Date(Date.now() + 2 * 3600000)) }; this.modal = 'remind'; return; }
        this.saveReminder(m, localInput(d));
      },

      saveReminder: function (m, when) {
        var self = this;
        req('POST', API + 'm/' + m.id + '/save/', { on: '1', remind_at: when }).then(function () {
          self.modal = null;
          self.flash('I will remind you on ' + new Date(when).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' }) + '.');
          self.refreshMessage(m.id);
        }).catch(this.fail.bind(this));
      },

      copyLink: function (m) {
        this.actionsFor = null;
        var url = location.origin + '/crm/chat/c/' + m.conversation + '/?m=' + (m.parent || m.id) + (m.parent ? '&r=' + m.id : '');
        var self = this;
        (navigator.clipboard ? navigator.clipboard.writeText(url) : Promise.reject()).then(function () { self.flash('Link copied.'); })
          .catch(function () { prompt('Copy this link', url); });
      },

      noteToLead: function (m) {
        var self = this;
        this.actionsFor = null;
        req('POST', API + 'm/' + m.id + '/note/', {}).then(function (j) { self.flash('Saved on ' + j.label + '.'); }).catch(this.fail.bind(this));
      },

      makeTask: function (m) {
        this.actionsFor = null;
        window.location.href = API + 'm/' + m.id + '/task/';
      },

      showHistory: function (m) {
        var self = this;
        this.actionsFor = null;
        req('GET', API + 'm/' + m.id + '/history/').then(function (j) { self.form = { edits: j.edits }; self.modal = 'history'; }).catch(this.fail.bind(this));
      },

      startForward: function (m) {
        this.actionsFor = null;
        this.form = { message: m, target: '', note: '', q: '' };
        this.modal = 'forward';
      },

      doForward: function () {
        var self = this;
        if (!this.form.target) { this.flash('Choose where to forward it.'); return; }
        req('POST', API + 'm/' + this.form.message.id + '/forward/', { target: this.form.target, note: this.form.note }).then(function (j) {
          self.modal = null; self.flash('Forwarded.'); self.open(j.conversation);
        }).catch(this.fail.bind(this));
      },

      vote: function (m, i) {
        var self = this, poll = m.poll;
        if (poll.closed) return;
        var picks = poll.options.map(function (o, k) { return o.mine ? k : null; }).filter(function (k) { return k !== null; });
        if (poll.multiple) { picks = picks.indexOf(i) >= 0 ? picks.filter(function (k) { return k !== i; }) : picks.concat([i]); } else { picks = picks.indexOf(i) >= 0 ? [] : [i]; }
        req('POST', API + 'poll/' + poll.id + '/vote/', { options: picks }).then(function () { self.refreshMessage(m.id); }).catch(this.fail.bind(this));
      },

      closePoll: function (m) {
        var self = this;
        req('POST', API + 'poll/' + m.poll.id + '/close/').then(function () { self.refreshMessage(m.id); }).catch(this.fail.bind(this));
      },

      pct: function (o, poll) { return poll.total ? Math.round(100 * o.count / poll.total) : 0; },

      // ---------------------------------------------------------------- threads
      openThread: function (id, highlightReply) {
        var self = this;
        var root = this.messages.find(function (m) { return m.id === id; });
        this.panel = 'thread';
        this.thread = root || null;
        this.threadMsgs = [];
        this.side = { text: '', files: [], urgent: false, sending: false, map: [] };
        var load = root ? Promise.resolve() : req('GET', API + 'm/' + id + '/').then(function (j) { self.thread = self.prep(j.message); });
        load.then(function () {
          return req('GET', API + 'c/' + self.current.id + '/messages/', { parent: id });
        }).then(function (j) {
          self.threadMsgs = j.messages.map(self.prep.bind(self));
          self.threadMore = j.more_before;
          self.$nextTick(function () {
            var el = self.$refs.threadList;
            if (!el) return;
            var mark = highlightReply && el.querySelector('[data-tid="' + highlightReply + '"]');
            if (mark) { mark.scrollIntoView({ block: 'center' }); self.highlight = highlightReply; setTimeout(function () { self.highlight = 0; }, 2500); } else el.scrollTop = el.scrollHeight;
            if (self.$refs.sideInput && window.innerWidth >= 768) self.$refs.sideInput.focus();
          });
        }).catch(this.fail.bind(this));
      },

      fetchThreadNew: function () {
        var self = this;
        if (!this.thread || !this.current) return;
        var last = this.threadMsgs.length ? this.threadMsgs[this.threadMsgs.length - 1].id : 0;
        req('GET', API + 'c/' + this.current.id + '/messages/', { parent: this.thread.id, after: last }).then(function (j) {
          var have = {};
          self.threadMsgs.forEach(function (m) { have[m.id] = true; });
          var fresh = j.messages.filter(function (m) { return !have[m.id]; }).map(self.prep.bind(self));
          if (!fresh.length) return;
          self.threadMsgs = self.threadMsgs.concat(fresh);
          self.$nextTick(function () { var el = self.$refs.threadList; if (el) el.scrollTop = el.scrollHeight; });
        }).catch(function () {});
      },

      // ---------------------------------------------------------------- the side panel
      showPanel: function (name) {
        var self = this;
        if (this.panel === name && name !== 'pins' && name !== 'files') { this.panel = null; return; }
        this.panel = name;
        this.thread = null;
        if (name === 'pins' && this.current) {
          req('GET', API + 'c/' + this.current.id + '/pins/').then(function (j) { self.panelData.pins = j.messages.map(self.prep.bind(self)); }).catch(this.fail.bind(this));
        } else if (name === 'files' && this.current) {
          req('GET', API + 'c/' + this.current.id + '/files/').then(function (j) { self.panelData.files = j.files; }).catch(this.fail.bind(this));
        } else if (name === 'activity') {
          req('GET', API + 'activity/').then(function (j) { self.panelData.activity = j.results.map(self.prep.bind(self)); }).catch(this.fail.bind(this));
        } else if (name === 'saved') {
          req('GET', API + 'saved/').then(function (j) { self.panelData.saved = j.items.map(self.prep.bind(self)); }).catch(this.fail.bind(this));
        } else if (name === 'scheduled') {
          req('GET', API + 'scheduled/').then(function (j) { self.panelData.scheduled = j.items; }).catch(this.fail.bind(this));
        } else if (name === 'search') {
          this.search.done = false;
          this.$nextTick(function () { if (self.$refs.searchInput) self.$refs.searchInput.focus(); });
        } else if (name === 'info') {
          this.reloadCurrent();
        }
      },

      runSearch: function () {
        var self = this, s = this.search;
        s.busy = true;
        req('GET', API + 'search/', { q: s.q, c: s.here && this.current ? this.current.id : '', from: s.from, has_file: s.hasFile ? '1' : '',
          after: s.after, before: s.before }).then(function (j) {
          self.panelData.search = j.results.map(self.prep.bind(self));
          s.busy = false; s.done = true;
        }).catch(function (e) { s.busy = false; self.fail(e); });
      },

      jump: function (r) {
        if (window.innerWidth < 1024) this.panel = null;
        this.open(r.conversation, { around: r.parent || r.id, reply: r.parent ? r.id : null, keepPanel: window.innerWidth >= 1024 });
      },

      cancelScheduled: function (item) {
        var self = this;
        req('POST', API + 'scheduled/' + item.id + '/cancel/').then(function () { self.showPanel('scheduled'); self.flash('Scheduled message cancelled.'); }).catch(this.fail.bind(this));
      },

      // ---------------------------------------------------------------- conversation settings
      setNotify: function (value) {
        var self = this;
        req('POST', API + 'c/' + this.current.id + '/prefs/', { notify: value }).then(function (j) {
          self.current.notify = j.notify; self.refreshSidebarSoon();
          self.flash(value === 'none' ? 'Muted.' : value === 'all' ? 'You will be told about every message.' : 'You will be told only when mentioned.');
        }).catch(this.fail.bind(this));
      },

      toggleStar: function () {
        var self = this;
        req('POST', API + 'c/' + this.current.id + '/prefs/', { starred: this.current.starred ? '0' : '1' }).then(function (j) {
          self.current.starred = j.starred; self.refreshSidebarSoon();
        }).catch(this.fail.bind(this));
      },

      join: function () {
        var self = this;
        req('POST', API + 'c/' + this.current.id + '/join/').then(function () { self.reloadCurrent(); self.refreshSidebarSoon(); }).catch(this.fail.bind(this));
      },

      leave: function () {
        var self = this;
        if (!confirm(this.current.kind === 'direct' ? 'Close this conversation? It comes back with the next message.' : 'Leave ' + this.current.title + '?')) return;
        req('POST', API + 'c/' + this.current.id + '/leave/').then(function () {
          self.panel = null; self.refreshSidebarSoon(); self.back();
        }).catch(this.fail.bind(this));
      },

      startEditChannel: function () {
        var c = this.current;
        this.form = { name: c.name, topic: c.topic, description: c.description || '', admins_only: c.admins_only, auto_posts: (c.auto_posts || []).slice() };
        this.modal = 'editChannel';
      },

      saveChannel: function () {
        var self = this, f = this.form;
        var data = { topic: f.topic, description: f.description, auto_posts: f.auto_posts, auto_posts_sent: '1' };
        if (this.current.kind === 'channel' || this.current.kind === 'private') {
          if (!this.current.is_default && !this.current.team) data.name = f.name;
        }
        if (this.current.is_admin) data.admins_only = f.admins_only ? '1' : '0';
        req('POST', API + 'c/' + this.current.id + '/update/', data).then(function () {
          self.modal = null; self.reloadCurrent(); self.refreshSidebarSoon(); self.flash('Saved.');
        }).catch(this.fail.bind(this));
      },

      archive: function (restore) {
        var self = this;
        if (!restore && !confirm('Archive ' + this.current.title + '? Nobody can post in it, but everything stays readable.')) return;
        req('POST', API + 'c/' + this.current.id + '/archive/', { restore: restore ? '1' : '' }).then(function () {
          self.reloadCurrent(); self.refreshSidebarSoon();
        }).catch(this.fail.bind(this));
      },

      removeMember: function (p) {
        var self = this;
        if (!confirm('Remove ' + p.name + ' from ' + this.current.title + '?')) return;
        req('POST', API + 'c/' + this.current.id + '/members/' + p.id + '/remove/').then(function () { self.reloadCurrent(); }).catch(this.fail.bind(this));
      },

      startAddPeople: function () { this.form = { users: [], q: '' }; this.modal = 'addPeople'; },

      addPeople: function () {
        var self = this;
        if (!this.form.users.length) { this.flash('Choose at least one person.'); return; }
        req('POST', API + 'c/' + this.current.id + '/members/', { users: this.form.users }).then(function (j) {
          self.modal = null; self.reloadCurrent(); self.flash(j.added ? 'Added.' : 'They are already here.');
        }).catch(this.fail.bind(this));
      },

      startExport: function () { this.form = { reason: '' }; this.modal = 'export'; },

      doExport: function () {
        var self = this;
        if ((this.form.reason || '').trim().length < 10) { this.flash('Write why (at least 10 characters).'); return; }
        var fd = new FormData();
        fd.append('reason', this.form.reason);
        fetch(API + 'c/' + this.current.id + '/export/', { method: 'POST', body: fd, credentials: 'same-origin', headers: { 'X-CSRFToken': csrf() } })
          .then(function (r) {
            if (!r.ok) return r.json().then(function (j) { throw new Error(j.error); });
            return r.blob();
          }).then(function (blob) {
            var a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = 'team-chat-' + self.current.id + '.csv';
            a.click();
            self.modal = null;
            self.flash('Exported. This was recorded in the audit log.');
          }).catch(this.fail.bind(this));
      },

      // ---------------------------------------------------------------- polls, scheduling
      startPoll: function () { this.form = { question: '', options: ['', ''], multiple: false, anonymous: false }; this.modal = 'poll'; },

      createPoll: function () {
        var self = this, f = this.form;
        req('POST', API + 'c/' + this.current.id + '/poll/', { question: f.question, options: f.options.filter(function (o) { return o.trim(); }),
          multiple: f.multiple ? '1' : '', anonymous: f.anonymous ? '1' : '' }).then(function () {
          self.modal = null; self.fetchNew();
        }).catch(this.fail.bind(this));
      },

      startSchedule: function (target) {
        var b = this.box(target);
        var d = new Date(); d.setDate(d.getDate() + 1); d.setHours(9, 30, 0, 0);
        this.form = { target: target, when: localInput(d), body: this.tokens(b.text.trim(), b.map) };
        if (!this.form.body) { this.flash('Write the message first, then choose when to send it.'); return; }
        this.modal = 'schedule';
      },

      doSchedule: function () {
        var self = this, f = this.form;
        req('POST', API + 'c/' + this.current.id + '/schedule/', { body: f.body, send_at: f.when,
          parent: f.target === 'side' && this.thread ? this.thread.id : '' }).then(function () {
          var b = self.box(f.target);
          b.text = ''; b.map = [];
          self.modal = null;
          self.flash('Scheduled for ' + new Date(f.when).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' }) + '. See Scheduled to change it.');
        }).catch(this.fail.bind(this));
      },

      // ---------------------------------------------------------------- starting conversations
      startNewMessage: function () { this.form = { users: [], q: '' }; this.modal = 'newMessage'; },

      peopleMatching: function (q, excludeMe) {
        var me = this.me.id;
        q = (q || '').toLowerCase();
        return this.people.filter(function (p) { return (!excludeMe || p.id !== me) && (!q || p.name.toLowerCase().indexOf(q) >= 0); });
      },

      toggleUser: function (id) {
        var i = this.form.users.indexOf(id);
        if (i >= 0) this.form.users.splice(i, 1); else this.form.users.push(id);
      },

      openDirect: function () {
        var self = this;
        if (!this.form.users.length) { this.flash('Choose who to message.'); return; }
        req('POST', API + 'direct/', { users: this.form.users }).then(function (j) {
          self.modal = null; self.refreshSidebarSoon(); self.open(j.id);
        }).catch(this.fail.bind(this));
      },

      dm: function (p) {
        var self = this;
        req('POST', API + 'direct/', { users: [p.id] }).then(function (j) { self.modal = null; self.refreshSidebarSoon(); self.open(j.id); }).catch(this.fail.bind(this));
      },

      startBrowse: function () {
        var self = this;
        this.form = { q: '', channels: [], creating: false, name: '', private: false, topic: '', users: [], uq: '' };
        this.modal = 'browse';
        req('GET', API + 'channels/').then(function (j) { self.form.channels = j.channels; }).catch(this.fail.bind(this));
      },

      browseMatching: function () {
        var q = (this.form.q || '').toLowerCase().replace(/^#/, '');
        return (this.form.channels || []).filter(function (c) { return !q || c.name.indexOf(q) >= 0 || (c.topic || '').toLowerCase().indexOf(q) >= 0; });
      },

      createChannel: function () {
        var self = this, f = this.form;
        req('POST', API + 'channels/new/', { name: f.name, private: f.private ? '1' : '', topic: f.topic, members: f.users }).then(function (j) {
          self.modal = null; self.refreshSidebarSoon(); self.open(j.id);
        }).catch(this.fail.bind(this));
      },

      // ---------------------------------------------------------------- files
      openViewer: function (f, files) {
        var images = (files || []).filter(function (x) { return x.kind === 'image'; });
        this.viewer = { list: images, index: Math.max(0, images.indexOf(f)) };
      },

      viewerStep: function (n) {
        if (!this.viewer) return;
        var len = this.viewer.list.length;
        this.viewer.index = (this.viewer.index + n + len) % len;
      },

      fileIcon: function (f) {
        var n = (f.name || '').toLowerCase();
        if (/\.pdf$/.test(n)) return 'PDF';
        if (/\.(docx?|txt)$/.test(n)) return 'DOC';
        if (/\.(xlsx?|csv)$/.test(n)) return 'XLS';
        if (/\.(pptx?)$/.test(n)) return 'PPT';
        if (/\.zip$/.test(n)) return 'ZIP';
        return 'FILE';
      },

      convTargets: function () {
        var q = (this.form.q || '').toLowerCase();
        return this.convs.filter(function (c) { return !c.archived && (!q || c.title.toLowerCase().indexOf(q) >= 0); }).slice(0, 30);
      }
    };
  };
})();
