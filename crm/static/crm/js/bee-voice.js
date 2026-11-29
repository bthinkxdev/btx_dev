/*
 * BEE, the admin's voice assistant. Tapping the mic works exactly as in assistant-voice.js:
 * the browser takes one sentence and it is sent when the admin finishes. This file adds:
 *  - an optional wake word: "Okay BEE", "Listen BEE", "Hey BEE" or a sentence that starts with "BEE"
 *  - talking over her: saying the wake word while she speaks stops her and she listens
 *  - a spoken welcome when the page opens, and whenever BEE herself is clicked; then she listens
 *  - the most human-sounding voice the browser has, which the admin can change
 * The wake word is off until switched on. It has its own microphone session, which is closed
 * while the mic button is taking a question (browsers allow only one session at a time).
 */
var BEE_NAME = '(?:bee|beee|bees|bea|be|bi|b)';                // how speech services spell "BEE"
var BEE_WAKE = new RegExp('\\b(?:okay|ok|hey|hi|hello|listen|stop)[\\s,.!?-]+' + BEE_NAME + '\\b[\\s,.!?-]*', 'i');
var BEE_FIRST = /^\s*(?:bee|bea|b)\b[\s,.!?-]*/i;              // "be" is too common a word to count on its own
var BEE_PAUSE_MS = 2000;      // this much quiet ends a question asked with the wake word
var BEE_SILENCE_MS = 8000;    // she was called but nothing was asked

// Where she was called in what was heard, and what was said after it. null when she was not called.
function beeFindWake(text) {
  var m = BEE_FIRST.exec(text), bare = !!m;
  if (!m) m = BEE_WAKE.exec(text);
  return m ? { phrase: m[0], rest: text.slice(m.index + m[0].length), bare: bare } : null;
}

// A sentence reaches the page in several pieces: put them together, starting at piece `from`.
function beeJoin(results, from) {
  var text = '';
  for (var i = from; i < results.length; i++) {
    var part = results[i][0].transcript.trim();
    // some phones repeat the whole sentence so far in every piece
    if (text && part.toLowerCase().indexOf(text.toLowerCase()) === 0) text = part;
    else if (part) text += (text ? ' ' : '') + part;
  }
  return text;
}

function beePlain(text) {
  return ' ' + String(text).toLowerCase().replace(/[^a-z0-9]+/g, ' ')
    .replace(/\b(?:be|b|bea|bi|bees|beee)\b/g, 'bee').replace(/\bok\b/g, 'okay').trim() + ' ';
}

function beeIsStop(text) {
  var t = String(text).toLowerCase().replace(/[^a-z ]+/g, '').trim();
  return /^(?:please )?(?:stop|quiet|be quiet|wait|hold on|pause|enough|cancel|never ?mind|shut up)(?: (?:please|talking|speaking|now))?$/.test(t);
}

var BEE_HUMAN = /natural|neural|premium|enhanced/i;           // the lifelike voices say so in their names
var BEE_FEMALE = /female|google us english|neerja|\bava\b|emma|aria|jenny|michelle|sonia|libby|emily|natasha|heera|zira|hazel|susan|samantha|serena|veena|isha|karen|moira|tessa/i;

// How well a voice suits her: lifelike first, then Google's, then the plain ones built into the computer.
function beeVoiceScore(v) {
  var lang = v.lang.replace('_', '-').toLowerCase();
  if (lang.indexOf('en') !== 0) return -1;
  var score = BEE_HUMAN.test(v.name) ? 400 : /^google/i.test(v.name) ? 200 : 0;
  if (BEE_FEMALE.test(v.name)) score += 100;
  else if (/\bmale\b/i.test(v.name)) score -= 100;
  return score + ({ 'en-in': 30, 'en-ie': 25, 'en-gb': 20, 'en-us': 10 }[lang] || 0);
}

function beeRankVoices(voices) {
  return voices.filter(function (v) { return beeVoiceScore(v) >= 0; })
    .sort(function (a, b) { return beeVoiceScore(b) - beeVoiceScore(a); });
}

// A long answer is not read to the end: the first sentences, any closing question, and "the rest is on screen".
function beeSpoken(text) {
  var plain = speakableText(text);
  if (plain.length <= 600) return text;
  var sentences = plain.match(/[^.!?]+(?:[.!?]+(?!\s)[^.!?]*)*[.!?]*\s*/g) || [plain];
  var out = '';
  for (var i = 0; i < sentences.length && (out + sentences[i]).length <= 450; i++) out += sentences[i];
  var last = sentences[sentences.length - 1].trim();
  return (out || plain.slice(0, 450) + '. ') + 'The rest is on your screen.' + (/\?$/.test(last) ? ' ' + last : '');
}

function beeVoice() {
  var base = assistantVoice();
  var Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  var rec = null, restartTimer = null, silenceTimer = null, listenTimer = null, quickEnds = 0;
  var taking = false, start = 0, words = '';       // a question being taken through the wake word session
  var asked = 0, echo = '', echoUntil = 0, greetTimer = null, sentences = 0;

  function remember(on) { try { localStorage.setItem('bee.wakeword', on ? '1' : '0'); } catch (e) {} }
  function remembered() { try { return localStorage.getItem('bee.wakeword') === '1'; } catch (e) { return false; } }

  return Object.assign({}, base, {
    wakeOn: false, micOn: false,
    voices: [], voiceName: '', welcomed: false, owner: '', greeting: '', said: 0,

    beeState() {
      if (this.listening) return 'listening';
      if (this.speaking) return 'speaking';
      if (this.busy) return 'thinking';
      return this.wakeOn && this.micOn ? 'standby' : 'idle';
    },
    beeStatus() {
      return {
        listening: 'I’m listening…',
        speaking: this.wakeOn && this.micOn ? 'BEE is speaking. Say “Okay BEE” to interrupt.' : 'BEE is speaking…',
        thinking: 'Let me check that…',
        standby: 'Say “Okay BEE” and ask your question.',
        idle: this.canListen ? 'Tap me to say hello, or tap the mic and ask.' : 'Type your question for BEE.',
      }[this.beeState()];
    },

    beeInit(greeting) {
      if (window.isSecureContext === false && this.canListen) {
        this.canListen = false;                        // browsers only open the microphone on https (or this computer)
        this.voiceError = 'Voice input needs a secure (https) address. You can still type, and BEE can still talk.';
      }
      if (this.canSpeak) this.loadVoices();
      window.addEventListener('pagehide', () => this.shutDown());
      document.addEventListener('visibilitychange', () => {
        if (document.hidden) this.shutDown();
        else this.startWake();
      });
      if (this.canListen && remembered()) { this.wakeOn = true; this.startWake(); }
      if (!this.canSpeak) return;
      // some browsers refuse to speak until the page has been touched: greet on the first tap on empty space
      document.addEventListener('click', (e) => {
        if (this.speechBlocked && !this.said && !e.target.closest('button, a, input, select, textarea, label, form, summary')) this.greet(greeting);
      });
      window.speechSynthesis.onvoiceschanged = () => this.loadVoices();     // lifelike voices can arrive late
      greetTimer = setTimeout(() => this.greet(greeting), 1500);            // give them a moment first
    },

    greet(text) {
      if (this.listening || this.busy || this.speaking || this.said > 0) return;       // already talking
      this.speechBlocked = false;
      this.speak(text);
      var mine = sentences;
      greetTimer = setTimeout(() => {          // silent after four seconds: the browser wants a tap first
        if (mine === sentences && this.speaking && !this.speechStarted) { this.quiet(); this.speechBlocked = true; }
      }, 4000);
    },
    heardStart() { this.welcomed = true; },

    // Clicking BEE herself: she welcomes the admin, then listens. Click again to skip straight to listening.
    wakeUp() {
      if (this.listening) { this.toggleMic(); return; }
      if (this.busy) return;
      clearTimeout(greetTimer);                   // this click replaces the automatic welcome
      this.speechBlocked = false;
      this.voiceError = '';
      if (this.speaking && this.speechStarted) { this.quiet(); this.listen(); return; }
      var short = [
        'Yes, ' + this.owner + '?',
        'Right here, ' + this.owner + '. What do you need?',
        'At your service, ' + this.owner + '.',
        'Go ahead, ' + this.owner + ', I’m all ears.',
      ];
      var line = this.welcomed ? short[Math.floor(Math.random() * short.length)] : this.greeting;
      if (this.canSpeak) window.speechSynthesis.speak(new SpeechSynthesisUtterance(''));   // iPhones need a tap first
      this.speak(line, () => this.listen());
    },

    // ------------------------------------------------------------ choosing how she sounds
    loadVoices() {
      var ranked = beeRankVoices(window.speechSynthesis.getVoices());
      var saved = '';
      try { saved = localStorage.getItem('bee.voice') || ''; } catch (e) {}
      this.voices = ranked.map(function (v) {              // plain objects: browser voices break inside Alpine
        var label = v.name.replace(/^Microsoft /, '').replace(/ Online \(Natural\)/, ' (natural)');
        return { name: v.name, label: label + (v.localService ? ' · on this computer' : ' · online') };
      });
      this.voiceName = ranked.some(function (v) { return v.name === saved; }) ? saved : (ranked[0] ? ranked[0].name : '');
    },
    chooseVoice(voices) {
      var ranked = beeRankVoices(voices);
      if (this.onlineVoiceFailed) ranked = ranked.filter(function (v) { return v.localService; });
      var name = this.voiceName;
      return ranked.filter(function (v) { return v.name === name; })[0] || ranked[0] || null;
    },
    setVoice(name) {
      this.voiceName = name;
      this.onlineVoiceFailed = false;
      try { localStorage.setItem('bee.voice', name); } catch (e) {}
      this.speak('This is how I sound, ' + this.owner + '. Shall we keep this one?');
    },

    // ------------------------------------------------------------ her voice
    speak(text, done) {
      sentences++;
      if (this.listening) { this.cancelTaking(); base.stopVoice.call(this); }   // never listen to herself on purpose
      var spoken = beeSpoken(text);
      echo = beePlain(speakableText(spoken));
      base.speak.call(this, spoken, () => {
        echoUntil = Date.now() + 2000;
        if (done) done();
        this.stopWake();                          // a fresh session, without her own words in it
        this.restartWake();
      });
    },
    quiet() {
      if (this.speaking) echoUntil = Date.now() + 2000;
      base.quiet.call(this);
    },
    // Her own words coming back through the microphone must not wake her.
    isEcho(wake) {
      if (!this.speaking && Date.now() > echoUntil) return false;
      return wake.bare || echo.indexOf(beePlain(wake.phrase)) >= 0;
    },

    // ------------------------------------------------------------ the mic button
    toggleMic() {
      this.speechBlocked = false;
      if (taking) { this.finishTaking(); return; }
      base.toggleMic.call(this);
    },
    // One sentence, sent when the admin finishes. Also used by "keep listening after answers".
    listen() {
      if (this.busy || this.listening) return;
      clearTimeout(listenTimer);
      clearTimeout(restartTimer);
      var go = () => { base.listen.call(this); if (!this.listening) this.restartWake(); };
      if (!rec) { go(); return; }
      this.stopWake();                            // give the browser a moment to let go of the microphone
      listenTimer = setTimeout(go, 250);
    },
    afterListen() { this.restartWake(); },

    // ------------------------------------------------------------ the wake word
    setWake(on) {
      this.wakeOn = on;
      remember(on);
      this.voiceError = '';
      if (on) this.startWake();
      else { this.cancelTaking(); this.stopWake(); }
    },

    startWake() {
      clearTimeout(restartTimer);
      if (!this.wakeOn || !this.canListen || rec || document.hidden) return;
      if (this.listening && !taking) return;      // the mic button has the microphone
      var r = new Recognition(), startedAt = Date.now();
      r.lang = this.speechLang;
      r.continuous = true;
      r.interimResults = true;
      r.onresult = (e) => { if (r === rec) this.wakeHeard(e); };
      r.onerror = (e) => {
        if (r !== rec || e.error === 'aborted' || e.error === 'no-speech') return;
        if (e.error === 'language-not-supported' && this.speechLang !== 'en-US') { this.speechLang = 'en-US'; return; }
        this.micFailed({
          'not-allowed': 'The microphone is blocked. Allow it in your browser settings and try again.',
          'service-not-allowed': 'Voice input is turned off in this browser. You can still type.',
          'audio-capture': 'No microphone was found.',
          'network': 'The voice service could not be reached. Use Chrome, Edge or Safari, or type your question.',
        }[e.error] || 'Voice input did not work. Please try again, or type your question.');
      };
      // browsers end a session after a silence: open the next one while she is still wanted
      r.onend = () => {
        if (r !== rec) return;
        rec = null; this.micOn = false;
        if (taking && words) { this.finishTaking(); return; }
        start = 0;                                // called but not yet asked: the next session holds the question
        quickEnds = Date.now() - startedAt < 1000 ? quickEnds + 1 : 0;
        if (quickEnds >= 5) { this.micFailed('The microphone keeps stopping. Switch the wake word on to try again.'); return; }
        this.restartWake();
      };
      try { r.start(); } catch (e) { this.micFailed('Voice input could not start. Please try again.'); return; }
      rec = r; this.micOn = true;
    },
    restartWake() {
      clearTimeout(restartTimer);
      restartTimer = setTimeout(() => this.startWake(), 300);
    },
    stopWake() {
      clearTimeout(restartTimer);
      var r = rec;
      rec = null; this.micOn = false;
      if (r) r.abort();
    },
    micFailed(message) {
      quickEnds = 0;
      this.voiceError = message;
      this.wakeOn = false;                        // for this visit only: the saved choice is kept
      this.cancelTaking();
      this.stopWake();
    },

    wakeHeard(e) {
      var results = e.results;
      if (!taking) {                              // waiting to be called, perhaps while speaking
        if (this.listening) return;
        // also look one piece back: "okay" and "bee" can arrive separately
        for (var i = Math.max(0, e.resultIndex - 1); i < results.length; i++) {
          var wake = beeFindWake(beeJoin(results, i));
          if (wake && !this.isEcho(wake)) { this.startTaking(i); break; }
        }
        if (!taking) return;
      }
      var said = beeJoin(results, start), found = beeFindWake(said);
      words = (found ? found.rest : said).trim().slice(0, 500);
      this.draft = words;
      this.waitForPause();
    },
    startTaking(index) {
      asked++;
      base.stopVoice.call(this);                  // stop talking, and forget any answer still on its way
      taking = true; start = index; words = '';
      this.listening = true;
      this.speechBlocked = false;
      this.voiceError = '';
    },
    // Every new word restarts the clock, so a pause for thought does not cut the question short.
    waitForPause() {
      clearTimeout(silenceTimer);
      silenceTimer = setTimeout(() => this.finishTaking(), words ? BEE_PAUSE_MS : BEE_SILENCE_MS);
    },
    finishTaking() {
      if (!taking) return;
      var question = words;
      this.cancelTaking();
      this.stopWake();
      this.restartWake();
      if (question && !beeIsStop(question)) this.askAloud(question);
    },
    cancelTaking() {
      clearTimeout(silenceTimer);
      if (!taking) return;
      taking = false; words = '';
      this.listening = false;
      this.draft = '';
    },

    // A spoken question gets a spoken answer. A newer question waits for the earlier answer, which stays unspoken.
    async askAloud(text) {
      var mine = ++asked;
      while (this.busy) {
        await new Promise(function (resolve) { setTimeout(resolve, 200); });
        if (mine !== asked) return;
      }
      await base.askAloud.call(this, text);
    },

    // The Stop button: be quiet and drop the question, but stay ready for the wake word.
    stopVoice() {
      this.shutDown();
      this.restartWake();
    },
    shutDown() {
      asked++;
      clearTimeout(listenTimer);
      this.cancelTaking();
      base.stopVoice.call(this);
      this.stopWake();
    },
  });
}
