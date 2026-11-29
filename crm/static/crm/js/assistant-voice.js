/*
 * Talk to the admin AI assistants: speak a question, hear the answer.
 * Uses the speech features built into the browser, so there is no server cost and no new key.
 *
 * Merge into an Alpine chat component that has `msgs`, `draft`, `busy` and `async ask(text, via)`:
 *     return { ...assistantVoice(), msgs: [...], ... };
 * and call voiceInit() from x-init.
 */

// Turn a chat answer into something that sounds right when read out.
function speakableText(text) {
  return String(text || '')
    .replace(/^_.*_$/gm, '')                       // footnotes such as "_Written by the built-in summary..._"
    .replace(/\*\*/g, '')
    .replace(/\bBEE\b/g, 'Bee')                      // a name, not three letters
    .replace(/^\s*[-•]\s+/gm, '')
    .replace(/(\d),(?=\d)/g, '$1')                 // 1,23,456 is read as one number, not three
    .replace(/(?:₹|\bRs\.?)\s*(-?\d+(?:\.\d+)?)(\s*(?:lakhs?|crores?)\b)?/g, '$1$2 rupees')
    .replace(/(\d+)d\b/g, '$1 days')
    .replace(/[ \t]+/g, ' ')
    .split('\n').map(function (l) { return l.trim(); }).filter(Boolean)
    .map(function (l) { return /[.!?:;]$/.test(l) ? l : l + '.'; })   // a pause after headings and bullets
    .join(' ');
}

// Browsers cut long speech off part way, so read it in short pieces.
function speechChunks(text, max) {
  max = max || 180;
  var chunks = [], current = '';
  (text.match(/[^.!?;]+(?:[.!?;]+(?!\s)[^.!?;]*)*[.!?;]*\s*/g) || []).forEach(function (sentence) {
    sentence.split(/(\s+)/).reduce(function (parts, word) {          // a very long sentence is split between words
      if ((parts[parts.length - 1] + word).length > max) parts.push('');
      parts[parts.length - 1] += word;
      return parts;
    }, ['']).forEach(function (part) {
      if (current && (current + part).length > max) { chunks.push(current.trim()); current = ''; }
      current += part;
    });
  });
  if (current.trim()) chunks.push(current.trim());
  return chunks;
}

// A voice installed on the device comes first: the answer can hold client names, and online voices send it away.
function pickVoice(voices) {
  var wanted = ['en-in', 'en-gb', 'en-us', 'en'];
  var pools = [voices.filter(function (v) { return v.localService; }), voices];
  for (var p = 0; p < pools.length; p++) {
    for (var w = 0; w < wanted.length; w++) {
      for (var i = 0; i < pools[p].length; i++) {
        if (pools[p][i].lang.replace('_', '-').toLowerCase().indexOf(wanted[w]) === 0) return pools[p][i];
      }
    }
  }
  return null;
}

function plainWords(text) {
  return ' ' + String(text || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim() + ' ';
}

function assistantVoice() {
  var Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  var synth = window.speechSynthesis;
  // Browser objects stay out of Alpine's reactive data: they break when wrapped in its proxy.
  var recogniser = null, queue = [], speechRun = 0, turn = 0, watchdog = null;
  var ownWords = '', ownUntil = 0, echoes = 0;         // what was just read out, and when it ended

  return {
    canListen: !!Recognition,
    canSpeak: !!(synth && window.SpeechSynthesisUtterance),
    listening: false, speaking: false, handsFree: false, voiceError: '',
    speechStarted: false, speechBlocked: false, speechLang: 'en-IN',

    chooseVoice(voices) { return pickVoice(voices); },

    voiceInit() {
      if (this.canSpeak) synth.getVoices();                       // the list loads in the background
      window.addEventListener('pagehide', () => this.stopVoice());
      document.addEventListener('visibilitychange', () => { if (document.hidden) this.stopVoice(); });
    },

    toggleMic() {
      if (this.listening) { recogniser.stop(); return; }          // finished talking: send what was heard
      this.quiet();
      if (this.canSpeak) synth.speak(new SpeechSynthesisUtterance(''));   // iPhones only allow speech started by a tap
      this.listen();
    },

    listen() {
      if (!this.canListen || this.busy || this.listening) return;
      var mine = ++turn, finalText = '', heard = '', failed = false;
      var rec = new Recognition();
      rec.lang = this.speechLang;
      rec.interimResults = true;
      rec.continuous = false;
      rec.onresult = (e) => {
        if (mine !== turn) return;
        var interim = '';
        finalText = '';
        for (var i = 0; i < e.results.length; i++) {
          if (e.results[i].isFinal) finalText += e.results[i][0].transcript;
          else interim += e.results[i][0].transcript;
        }
        heard = (finalText + interim).trim().slice(0, 500);
        this.draft = heard;                                       // show the words as they are understood
      };
      rec.onerror = (e) => {
        if (mine !== turn || e.error === 'aborted') return;
        failed = true;
        if (e.error === 'language-not-supported' && this.speechLang !== 'en-US') this.speechLang = 'en-US';
        this.voiceError = {
          'not-allowed': 'The microphone is blocked. Allow it in your browser settings and try again.',
          'service-not-allowed': 'Voice input is turned off in this browser. You can still type.',
          'audio-capture': 'No microphone was found.',
          'no-speech': 'I did not hear anything. Tap the microphone to try again.',
          'network': 'The voice service could not be reached. Use Chrome, Edge or Safari, or type your question.',
        }[e.error] || 'Voice input did not work. Please try again, or type your question.';
      };
      var startedAt = Date.now();
      rec.onend = () => {
        if (mine !== turn) return;
        this.listening = false;
        // the end of its own question, picked up as the microphone opens, must never be taken as the answer
        var echo = !failed && heard && startedAt - ownUntil < 1500 && ownWords.indexOf(plainWords(heard)) >= 0;
        if (echo && echoes < 2) { echoes++; this.draft = ''; this.listen(); return; }
        echoes = 0;
        if (!failed && heard) this.askAloud(heard);
        if (this.afterListen) this.afterListen();                 // lets BEE go back to waiting for her name
      };
      this.voiceError = '';
      try { rec.start(); } catch (e) { this.voiceError = 'Voice input could not start. Please try again.'; return; }
      recogniser = rec;
      this.listening = true;
    },

    // A spoken question gets a spoken answer.
    async askAloud(text) {
      var mine = turn, before = this.msgs.length;
      await this.ask(text, 'voice');
      if (mine !== turn || this.msgs.length === before) return;   // stopped while waiting, or nothing was asked
      var last = this.msgs[this.msgs.length - 1];
      if (last.role !== 'user') this.speak(last.text, () => { if (this.handsFree && mine === turn) this.listen(); });
    },

    speak(text, done) {
      this.quiet();
      if (!this.canSpeak) { if (done) done(); return; }
      var run = speechRun, voice = this.chooseVoice(synth.getVoices());
      queue = speechChunks(speakableText(text)).map(function (part) {
        var u = new SpeechSynthesisUtterance(part);
        if (voice) { u.voice = voice; u.lang = voice.lang; } else { u.lang = 'en-IN'; }
        return u;
      });
      if (!queue.length) { if (done) done(); return; }
      var next = (i) => {
        if (run !== speechRun) return;
        clearTimeout(watchdog);
        if (i >= queue.length) {
          ownWords = plainWords(speakableText(text)).slice(-160);
          ownUntil = Date.now();
          this.speaking = false;
          if (done) done();
          return;
        }
        var utterance = queue[i];
        // some browsers now and then never say a piece has finished: move on rather than stay "speaking" for ever
        watchdog = setTimeout(() => {
          if (run !== speechRun) return;
          utterance.onend = utterance.onerror = null;
          synth.cancel();
          next(i + 1);
        }, 6000 + String(utterance.text).length * 130);
        queue[i].onstart = () => { this.speechStarted = true; this.speechBlocked = false; if (this.heardStart) this.heardStart(); };
        queue[i].onend = () => next(i + 1);
        queue[i].onerror = (e) => {
          if (run !== speechRun) return;
          clearTimeout(watchdog);
          this.speaking = false;
          if (e && e.error === 'not-allowed') this.speechBlocked = true;   // the browser wants a tap before it will talk
          // an online voice could not be reached: say it again with one from this device
          else if (voice && !voice.localService && !this.onlineVoiceFailed && e && /network|synthesis|voice-unavailable/.test(e.error)) {
            this.onlineVoiceFailed = true;
            this.speak(text, done);
          }
        };
        synth.speak(queue[i]);
      };
      this.speaking = true;
      this.speechStarted = false;
      next(0);
    },

    // Stop reading aloud.
    quiet() {
      speechRun++;
      clearTimeout(watchdog);
      if (this.canSpeak) synth.cancel();
      this.speaking = false;
    },

    // Stop everything: the microphone, the reading and any reply still on its way.
    stopVoice() {
      turn++;
      if (recogniser && this.listening) recogniser.abort();
      this.listening = false;
      this.quiet();
    },
  };
}
