// Omega — logique frontend : ecoute en clic unique, STT -> chat (streaming) -> TTS phrase par phrase,
// choix de la cible Claude (PC local ou VPS).

const talkBtn = document.getElementById("talk-btn");
const statusText = document.getElementById("status-text");
const planEl = document.getElementById("plan");
const exchangeEl = document.getElementById("exchange");
const lastUserEl = document.getElementById("last-user");
const lastReplyEl = document.getElementById("last-reply");
const targetBtns = Array.from(document.querySelectorAll(".target"));
const ttsAudio = document.getElementById("tts-audio");

const SPEECH_LANG = "fr-FR";
const TARGET_SAMPLE_RATE = 16000; // taux attendu par Whisper ; le backend reechantillonne sinon
const FALLBACK_BUFFER_SIZE = 4096;
const SILENCE_RMS_THRESHOLD = 0.015; // en dessous : silence (PCM float, -1..1)
const SILENCE_STOP_MS = 3000; // silence apres la voix qui declenche l'envoi
const NO_VOICE_TIMEOUT_MS = 8000; // aucune voix detectee : on abandonne
const MAX_RECORD_MS = 30000; // plafond d'un enregistrement
const STATUS_POLL_MS = 5000;
const TARGET_STORAGE_KEY = "omega-target";
const DEFAULT_TARGET = "pc";
const TARGET_LABELS = { pc: "PC", vps: "VPS", control: "Contrôle" }; // MODIFIÉ
const CONTROL_THINKING_LABEL = "Jarvis réfléchit…"; // MODIFIÉ
const EMPTY_TEXT = "—";

const SpeechRecognitionCtor = window.SpeechRecognition || window.webkitSpeechRecognition || null;

// Token anti-CSRF injecte par le backend dans index.html ; sans lui, /chat /stt /tts repondent 403.
const OMEGA_TOKEN = (document.querySelector('meta[name="omega-token"]') || {}).content || "";

function apiFetch(url, options = {}) {
  const headers = Object.assign({ "X-Omega-Token": OMEGA_TOKEN }, options.headers || {});
  return fetch(url, Object.assign({}, options, { headers }));
}

// Lit un JSON de reponse ; normalise toute erreur HTTP en { error: "..." }.
async function readJson(res) {
  let data;
  try {
    data = await res.json();
  } catch (err) {
    data = {};
  }
  if (!res.ok && !data.error) {
    data.error = data.detail ? JSON.stringify(data.detail) : `HTTP ${res.status}`;
  }
  return data;
}

// --- Cible Claude (PC / VPS), memorisee dans le navigateur --------------------------------

const storedTarget = localStorage.getItem(TARGET_STORAGE_KEY); // MODIFIÉ
let target = Object.hasOwn(TARGET_LABELS, storedTarget) ? storedTarget : DEFAULT_TARGET; // MODIFIÉ
let targetsInfo = {}; // dernier /status : { pc: {label, configured, connected, plan}, vps: {...}, control: {...} }

function targetLabel() {
  return TARGET_LABELS[target]; // MODIFIÉ
}

function renderTargets() {
  targetBtns.forEach((btn) => {
    const name = btn.dataset.target;
    const info = targetsInfo[name];
    btn.setAttribute("aria-checked", String(name === target));
    btn.disabled = !!info && !info.configured;
    document.querySelector(`[data-dot="${name}"]`).classList.toggle("on", !!(info && info.connected));
  });
  const plan = (targetsInfo[target] || {}).plan;
  planEl.textContent = plan ? (plan.status === "ok" ? plan.plan : plan.detail || "?") : EMPTY_TEXT;
  if (currentState === "idle") setState("idle");
}

function selectTarget(name) {
  target = name;
  localStorage.setItem(TARGET_STORAGE_KEY, name);
  renderTargets();
}

targetBtns.forEach((btn) => btn.addEventListener("click", () => selectTarget(btn.dataset.target)));

// --- Etats ---------------------------------------------------------------------------------

const STATES = {
  idle: { label: () => `prêt — Claude ${targetLabel()}`, cls: "" },
  listening: { label: () => "j'écoute…", cls: "listening" },
  transcribing: { label: () => "je transcris…", cls: "busy" },
  thinking: { label: () => (target === "control" ? CONTROL_THINKING_LABEL : `Claude ${targetLabel()} réfléchit…`), cls: "busy" }, // MODIFIÉ
  speaking: { label: () => "je réponds…", cls: "speaking" },
  error: { label: () => "erreur", cls: "error" },
};

let currentState = "idle";

function setState(name) {
  currentState = STATES[name] ? name : "idle";
  const s = STATES[currentState];
  statusText.textContent = s.label();
  statusText.className = "state" + (s.cls ? ` ${s.cls}` : "");
  document.body.dataset.state = currentState;
}

function showExchange() {
  exchangeEl.hidden = !(lastUserEl.textContent || lastReplyEl.textContent);
}

// Efface transcription et reponse de l'ecran et libere l'audio ; aucun historique.
function clearExchange() {
  lastUserEl.classList.remove("action"); // MODIFIÉ
  lastUserEl.textContent = "";
  lastReplyEl.textContent = "";
  showExchange();
  releaseAudio();
}

function showError(message) {
  lastReplyEl.textContent = message;
  showExchange();
  setState("error");
}

// --- Lecture audio (un blob mp3 par phrase) -------------------------------------------------

let currentObjectUrl = null;

function setAudioSource(url) {
  if (currentObjectUrl) URL.revokeObjectURL(currentObjectUrl);
  currentObjectUrl = url;
  ttsAudio.src = url;
}

function releaseAudio() {
  if (currentObjectUrl) {
    URL.revokeObjectURL(currentObjectUrl);
    currentObjectUrl = null;
  }
  ttsAudio.removeAttribute("src");
  ttsAudio.load();
}

// Resout a la fin de la lecture ou si ex.stopPlayback() est appele ; rejette si la lecture echoue.
function playBlob(ex, blob) {
  return new Promise((resolve, reject) => {
    const cleanup = () => {
      ttsAudio.removeEventListener("ended", onEnded);
      ttsAudio.removeEventListener("error", onError);
      ex.stopPlayback = null;
    };
    const onEnded = () => {
      cleanup();
      resolve();
    };
    const onError = () => {
      cleanup();
      reject(new Error("lecture audio impossible"));
    };
    ex.stopPlayback = () => {
      cleanup();
      resolve();
    };
    ttsAudio.addEventListener("ended", onEnded);
    ttsAudio.addEventListener("error", onError);
    setAudioSource(URL.createObjectURL(blob));
    ttsAudio.play().catch((err) => {
      cleanup();
      reject(err);
    });
  });
}

async function fetchTts(text, signal) {
  const res = await apiFetch("/tts", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text }),
    signal,
  });
  if (!res.ok) {
    const data = await readJson(res);
    throw new Error(data.error || (data.detail ? (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail)) : `TTS HTTP ${res.status}`));
  }
  return res.blob();
}

// Retire le markdown residuel avant la synthese vocale.
function cleanForSpeech(text) {
  return text
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1")
    .replace(/[*_#`]/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

// --- Echange : /chat en streaming + file de lecture TTS ------------------------------------

let exchange = null; // echange en cours (un seul a la fois)

function createExchange() {
  return {
    controller: new AbortController(),
    items: [], // { text, blob: Promise<Blob>|null }
    playIndex: 0,
    streamDone: false,
    cancelled: false,
    reply: "",
    played: 0,
    lastTtsError: null,
    stopPlayback: null,
    wake: null,
  };
}

function cancelExchange(ex) {
  if (!ex || ex.cancelled) return;
  ex.cancelled = true;
  ex.controller.abort();
  if (ex.stopPlayback) ex.stopPlayback();
  try {
    ttsAudio.pause();
  } catch (err) {
    /* ignore */
  }
  if (ex.wake) ex.wake();
}

// Lance (idempotent) la synthese de la phrase d'index idx.
function prefetch(ex, idx) {
  const item = ex.items[idx];
  if (!item || item.blob) return;
  item.blob = fetchTts(item.text, ex.controller.signal);
  item.blob.catch(() => {}); // l'erreur est traitee quand la file arrive a cet element
}

// Garde la phrase en cours et la suivante en cours de synthese : pas de trou entre deux phrases.
function pump(ex) {
  prefetch(ex, ex.playIndex);
  prefetch(ex, ex.playIndex + 1);
}

function enqueueSentence(ex, rawText) {
  ex.reply = ex.reply ? `${ex.reply} ${rawText}` : rawText;
  lastReplyEl.textContent = ex.reply;
  showExchange();
  const spoken = cleanForSpeech(rawText);
  if (spoken) ex.items.push({ text: spoken, blob: null });
  if (currentState === "thinking") setState("speaking");
  pump(ex);
  if (ex.wake) ex.wake();
}

// Lit les phrases strictement dans l'ordre ; une phrase en erreur est sautee.
async function playLoop(ex) {
  while (!ex.cancelled) {
    if (ex.playIndex >= ex.items.length) {
      if (ex.streamDone) return;
      await new Promise((resolve) => {
        ex.wake = resolve;
      });
      ex.wake = null;
      continue;
    }
    pump(ex);
    const item = ex.items[ex.playIndex];
    try {
      const blob = await item.blob;
      if (ex.cancelled) return;
      await playBlob(ex, blob);
      if (!ex.cancelled) ex.played++;
    } catch (err) {
      if (ex.cancelled) return;
      console.error(err);
      ex.lastTtsError = err.message || String(err);
    }
    item.blob = null;
    ex.playIndex++;
  }
}

function handleChatEvent(ex, line) {
  let evt;
  try {
    evt = JSON.parse(line);
  } catch (err) {
    return; // ligne illisible : ignoree
  }
  if (evt.type === "sentence" && typeof evt.text === "string" && evt.text.trim()) {
    enqueueSentence(ex, evt.text.trim());
  } else if (evt.type === "action" && typeof evt.label === "string" && typeof evt.heard === "string") { // MODIFIÉ
    lastUserEl.textContent = `« ${evt.heard} » → ${evt.label}`; // MODIFIÉ
    lastUserEl.classList.add("action"); // MODIFIÉ
    showExchange(); // MODIFIÉ
  } else if (evt.type === "error") {
    throw new Error(evt.error || "erreur Claude");
  }
}

async function readChatStream(ex, body) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let nl;
    while ((nl = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, nl).trim();
      buffer = buffer.slice(nl + 1);
      if (line) handleChatEvent(ex, line);
    }
  }
  buffer += decoder.decode();
  if (buffer.trim()) handleChatEvent(ex, buffer.trim());
}

async function runChat(text) {
  cancelExchange(exchange);
  const ex = createExchange();
  exchange = ex;
  lastUserEl.classList.remove("action"); // MODIFIÉ
  lastUserEl.textContent = text;
  lastReplyEl.textContent = "";
  showExchange();
  setState("thinking");
  const player = playLoop(ex);
  try {
    const res = await apiFetch("/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, target }),
      signal: ex.controller.signal,
    });
    const type = res.headers.get("Content-Type") || "";
    if (!res.ok || type.includes("application/json") || !res.body) {
      const data = await readJson(res);
      throw new Error(data.error || "reponse /chat invalide");
    }
    await readChatStream(ex, res.body);
  } catch (err) {
    if (ex.cancelled) return;
    console.error(err);
    cancelExchange(ex);
    showError(err.message || String(err));
    return;
  }
  ex.streamDone = true;
  if (ex.wake) ex.wake();
  await player;
  if (ex.cancelled || exchange !== ex) return;
  exchange = null;
  if (ex.items.length && !ex.played) {
    showError(ex.lastTtsError || "synthese vocale impossible");
    return;
  }
  clearExchange(); // lecture terminee : plus rien a l'ecran
  setState("idle");
}

// --- STT navigateur (Web Speech API) -------------------------------------------------------

let listener = null; // { stop(), abort() } pendant l'ecoute
let listenSession = 0; // invalide les evenements tardifs d'une ecoute annulee

function submitText(text) {
  const clean = (text || "").trim();
  if (!clean) {
    setState("idle");
    return;
  }
  runChat(clean);
}

function startSpeechListening(session) {
  const live = () => session === listenSession;
  let base = ""; // texte des passes de reconnaissance deja terminees (Chrome/Edge peut couper seul)
  let current = ""; // texte de la passe en cours
  let rec = null;
  let silenceTimer = null;
  let stopping = false; // arret voulu (manuel ou minuteur) : onend envoie au lieu de relancer
  let failed = false;
  let sent = false;

  const fullText = () => `${base} ${current}`.trim();
  const clearSilence = () => {
    if (silenceTimer) clearTimeout(silenceTimer);
    silenceTimer = null;
  };
  const armSilence = (ms) => {
    clearSilence();
    silenceTimer = setTimeout(requestStop, ms);
  };
  const send = () => {
    if (sent) return;
    sent = true;
    clearSilence();
    submitText(fullText());
  };
  function requestStop() {
    if (stopping) return;
    stopping = true;
    clearSilence();
    try {
      rec.stop(); // onend declenche l'envoi du texte cumule
    } catch (err) {
      console.error(err);
      send();
    }
  }

  function begin() {
    rec = new SpeechRecognitionCtor();
    rec.lang = SPEECH_LANG;
    rec.interimResults = true;
    rec.continuous = true; // plusieurs phrases : seul le minuteur de silence decide de la fin
    rec.maxAlternatives = 1;
    current = "";
    rec.onresult = (e) => {
      if (!live() || sent) return;
      let text = "";
      for (let i = 0; i < e.results.length; i++) text += e.results[i][0].transcript;
      current = text;
      lastUserEl.classList.remove("action"); // MODIFIÉ
      lastUserEl.textContent = fullText();
      showExchange();
      if (!stopping) armSilence(SILENCE_STOP_MS);
    };
    rec.onerror = (e) => {
      if (!live()) return;
      if (e.error === "no-speech" || e.error === "aborted") return; // onend decide
      failed = true;
      if (e.error === "not-allowed" || e.error === "service-not-allowed") {
        showError("micro refusé : autorise le micro pour ce site dans le navigateur");
      } else if (e.error === "network") {
        showError("reconnaissance vocale indisponible : pas de connexion au service en ligne");
      } else {
        showError(`reconnaissance vocale : ${e.error}`);
      }
    };
    rec.onend = () => {
      if (!live()) return;
      base = fullText();
      current = "";
      if (failed) {
        listener = null;
        return;
      }
      if (!stopping) {
        // Coupure spontanee du navigateur : on relance sans perdre le texte deja cumule.
        try {
          begin();
          rec.start();
          return;
        } catch (err) {
          console.error(err);
        }
      }
      listener = null;
      if (base) send();
      else setState("idle");
    };
  }

  begin();
  listener = {
    stop: requestStop,
    abort: () => {
      stopping = true;
      sent = true;
      clearSilence();
      try {
        rec.abort();
      } catch (err) {
        console.error(err);
      }
    },
  };
  try {
    rec.start();
  } catch (err) {
    listener = null;
    console.error(err);
    return;
  }
  armSilence(NO_VOICE_TIMEOUT_MS); // rien entendu au bout de 8 s : on abandonne
}

// --- Fallback : capture PCM brut -> WAV -> /stt, arret auto sur silence --------------------
// Pas de MediaRecorder : il produit du WebM/Opus, que le backend ne saurait decoder qu'avec
// PyAV, dont les DLL sont bloquees par Smart App Control sur ce poste. On capture le PCM brut
// et on l'emballe en WAV 16 bits, que Python lit avec le module `wave` de la stdlib.

// Collecteur PCM execute dans le thread audio : il ne fait que recopier le buffer d'entree.
const PCM_WORKLET_SRC = `
class PcmCollector extends AudioWorkletProcessor {
  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (channel && channel.length) this.port.postMessage(new Float32Array(channel));
    return true;
  }
}
registerProcessor("pcm-collector", PcmCollector);
`;

function encodeWav(chunks, sampleRate) {
  let total = 0;
  for (const chunk of chunks) total += chunk.length;
  const buffer = new ArrayBuffer(44 + total * 2);
  const view = new DataView(buffer);
  const writeAscii = (offset, text) => {
    for (let i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i));
  };
  writeAscii(0, "RIFF");
  view.setUint32(4, 36 + total * 2, true);
  writeAscii(8, "WAVEfmt ");
  view.setUint32(16, 16, true); // taille du bloc fmt
  view.setUint16(20, 1, true); // 1 = PCM non compresse
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true); // octets par seconde
  view.setUint16(32, 2, true); // alignement de bloc
  view.setUint16(34, 16, true); // bits par echantillon
  writeAscii(36, "data");
  view.setUint32(40, total * 2, true);
  let offset = 44;
  for (const chunk of chunks) {
    for (let i = 0; i < chunk.length; i++, offset += 2) {
      const sample = Math.max(-1, Math.min(1, chunk[i]));
      view.setInt16(offset, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true);
    }
  }
  return new Blob([buffer], { type: "audio/wav" });
}

function rmsOf(samples) {
  let sum = 0;
  for (let i = 0; i < samples.length; i++) sum += samples[i] * samples[i];
  return Math.sqrt(sum / samples.length);
}

// onChunk(Float32Array) est appele pour chaque buffer capture.
async function createRecorder(stream, onChunk) {
  let ctx;
  try {
    ctx = new AudioContext({ sampleRate: TARGET_SAMPLE_RATE });
  } catch (err) {
    ctx = new AudioContext(); // materiel qui impose son taux : le backend reechantillonnera
  }
  const sampleRate = ctx.sampleRate; // lu avant close(), qui precede l'encodage
  const source = ctx.createMediaStreamSource(stream);
  const chunks = [];
  const collect = (data) => {
    chunks.push(data);
    onChunk(data);
  };
  // Gain a zero vers la sortie : un noeud non relie a la destination n'est pas traite par le
  // graphe audio, mais on ne veut surtout pas reentendre le micro (larsen).
  const sink = ctx.createGain();
  sink.gain.value = 0;
  sink.connect(ctx.destination);

  let node;
  try {
    const url = URL.createObjectURL(new Blob([PCM_WORKLET_SRC], { type: "application/javascript" }));
    try {
      await ctx.audioWorklet.addModule(url);
    } finally {
      URL.revokeObjectURL(url);
    }
    node = new AudioWorkletNode(ctx, "pcm-collector");
    node.port.onmessage = (e) => collect(e.data);
  } catch (err) {
    // Navigateur sans AudioWorklet : ScriptProcessor, deprecie mais universel.
    console.warn("AudioWorklet indisponible, repli sur ScriptProcessor", err);
    node = ctx.createScriptProcessor(FALLBACK_BUFFER_SIZE, 1, 1);
    node.onaudioprocess = (e) => collect(new Float32Array(e.inputBuffer.getChannelData(0)));
  }
  source.connect(node);
  node.connect(sink);

  let stopped = false;
  return {
    async stop() {
      if (stopped) return null; // idempotent
      stopped = true;
      if (node.port) node.port.onmessage = null;
      else node.onaudioprocess = null;
      try {
        node.disconnect();
        source.disconnect();
        sink.disconnect();
      } catch (err) {
        /* graphe deja demonte */
      }
      stream.getTracks().forEach((t) => t.stop()); // eteint le voyant micro
      try {
        await ctx.close();
      } catch (err) {
        /* contexte deja ferme */
      }
      return chunks.length ? encodeWav(chunks, sampleRate) : null;
    },
  };
}

async function transcribeAndSend(blob, session) {
  setState("transcribing");
  try {
    const form = new FormData();
    form.append("file", blob, "speech.wav");
    const res = await apiFetch("/stt", { method: "POST", body: form });
    const data = await readJson(res);
    if (session !== listenSession) return; // nouveau clic pendant la transcription
    if (data.error) {
      showError(data.error);
      return;
    }
    submitText(data.text);
  } catch (err) {
    console.error(err);
    if (session !== listenSession) return;
    showError(err.message || String(err));
  }
}

async function startWavListening(session) {
  const live = () => session === listenSession;
  let rec = null;
  let finished = false;
  let voiceSeen = false;
  let lastVoiceAt = 0;
  const timers = [];

  // send=true : on transcrit ce qui a ete capture ; false : on jette.
  const finish = async (send) => {
    if (finished) return;
    finished = true;
    timers.forEach(clearTimeout);
    const wasLive = live();
    if (wasLive) listener = null;
    if (!rec) {
      if (wasLive) setState("idle"); // arret avant que le micro soit pret : rien a envoyer
      return;
    }
    let blob = null;
    try {
      blob = await rec.stop();
    } catch (err) {
      console.error(err);
    }
    if (!wasLive || !live()) return;
    if (send && blob && blob.size > 0 && voiceSeen) transcribeAndSend(blob, session);
    else setState("idle");
  };

  listener = { stop: () => finish(true), abort: () => finish(false) };

  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (err) {
    if (!finished) {
      finished = true;
      listener = null;
      showError("micro refusé ou inaccessible : " + (err.message || err));
    }
    return;
  }
  if (finished) {
    stream.getTracks().forEach((t) => t.stop());
    return;
  }

  const onChunk = (data) => {
    if (finished) return;
    const now = performance.now();
    if (rmsOf(data) >= SILENCE_RMS_THRESHOLD) {
      voiceSeen = true;
      lastVoiceAt = now;
    } else if (voiceSeen && now - lastVoiceAt >= SILENCE_STOP_MS) {
      finish(true);
    }
  };
  try {
    rec = await createRecorder(stream, onChunk);
  } catch (err) {
    stream.getTracks().forEach((t) => t.stop());
    if (!finished) {
      finished = true;
      listener = null;
      console.error(err);
      showError("enregistrement impossible : " + (err.message || err));
    }
    return;
  }
  if (finished) {
    await rec.stop(); // arret demande pendant le chargement du worklet
    return;
  }
  timers.push(
    setTimeout(() => {
      if (!voiceSeen) finish(false);
    }, NO_VOICE_TIMEOUT_MS),
    setTimeout(() => finish(true), MAX_RECORD_MS)
  );
}

// --- Commande : un clic = ecouter / arreter / couper la reponse et reecouter ----------------

function startListening() {
  if (listener) {
    listener.abort();
    listener = null;
  }
  const session = ++listenSession;
  setState("listening");
  if (SpeechRecognitionCtor) startSpeechListening(session);
  else startWavListening(session);
}

function onTalkClick() {
  if (currentState === "listening") {
    if (listener) listener.stop();
    else setState("idle");
    return;
  }
  if (exchange) {
    cancelExchange(exchange);
    exchange = null;
    clearExchange(); // barge-in : on coupe la reponse et on efface l'ecran
  }
  startListening();
}

talkBtn.addEventListener("click", onTalkClick);

function isTypingTarget(el) {
  return !!el && (el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName));
}

// Espace = clic. keydown ET keyup sont neutralises : Firefox declenche le « click » d'un bouton
// focalise sur keyup, ce qui doublerait l'action.
document.addEventListener("keydown", (e) => {
  if (e.code !== "Space" || isTypingTarget(e.target)) return;
  e.preventDefault();
  if (!e.repeat) onTalkClick();
});
document.addEventListener("keyup", (e) => {
  if (e.code === "Space" && !isTypingTarget(e.target)) e.preventDefault();
});

// --- Raccourci global Ctrl+Alt+V : le serveur (hotkey.py) nous previent par long-poll ------

async function hotkeyLoop() {
  let seq = -1;
  for (;;) {
    try {
      const res = await apiFetch(`/hotkey/wait?since=${seq}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const next = (await res.json()).seq;
      if (seq >= 0 && next > seq) onTalkClick();
      seq = next;
    } catch (err) {
      await new Promise((r) => setTimeout(r, 2000)); // serveur coupe : on retente
    }
  }
}
hotkeyLoop();

// --- Messages spontanes de Claude (bridge.py -> /spontaneous/wait), lus a voix haute ----------

let spontaneousEx = null; // echange a la volee, reutilise tant que sa lecture n'est pas finie

async function receiveSpontaneous(texts) {
  // Une reponse a Jonas deja en lecture (flux termine) : on attend la fin, sans rien couper.
  while (exchange && !exchange.cancelled && exchange.streamDone && exchange !== spontaneousEx) {
    await new Promise((r) => setTimeout(r, 300));
  }
  let ex = null;
  let fresh = false;
  if (exchange && !exchange.cancelled) {
    if (exchange !== spontaneousEx || !exchange.finished) ex = exchange; // on met en file
  }
  if (!ex) {
    ex = createExchange();
    ex.streamDone = false; // maintenu ouvert tant que les phrases ne sont pas toutes en file
    spontaneousEx = ex;
    exchange = ex;
    fresh = true;
    lastUserEl.classList.remove("action");
    lastUserEl.textContent = "Message de Claude";
    lastReplyEl.textContent = "";
    setState("thinking");
  } else if (ex === spontaneousEx) {
    ex.streamDone = false; // on rouvre le temps d'ajouter les phrases
  }
  // On remplit la file AVANT de (re)declarer le flux termine : playLoop ne rend pas la main trop tot.
  for (const text of texts) enqueueSentence(ex, text);
  if (ex === spontaneousEx) {
    ex.streamDone = true;
    if (ex.wake) ex.wake();
  }
  if (fresh) {
    playLoop(ex).then(() => {
      ex.finished = true;
      if (ex.cancelled || exchange !== ex) return;
      exchange = null;
      if (ex.items.length && !ex.played) {
        showError(ex.lastTtsError || "synthese vocale impossible");
        return;
      }
      clearExchange();
      setState("idle");
    });
  }
}

// File des textes spontanes recus : le long-poll n'attend jamais la lecture, un consommateur
// separe les lit dans l'ordre d'arrivee, quand aucune reponse a Jonas n'est en cours.
const spontaneousQueue = [];
let spontaneousDraining = false;

async function drainSpontaneous() {
  if (spontaneousDraining) return;
  spontaneousDraining = true;
  try {
    while (spontaneousQueue.length) {
      const texts = spontaneousQueue.shift();
      try {
        await receiveSpontaneous(texts);
      } catch (err) {
        console.error(err);
      }
    }
  } finally {
    spontaneousDraining = false;
  }
}

async function spontaneousLoop() {
  let seq = -1;
  for (;;) {
    try {
      const res = await apiFetch(`/spontaneous/wait?since=${seq}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      seq = data.seq;
      const texts = (data.sentences || []).map((s) => String(s.text || "").trim()).filter(Boolean);
      if (texts.length) {
        spontaneousQueue.push(texts);
        drainSpontaneous(); // sans await : le long-poll repart tout de suite
      }
    } catch (err) {
      await new Promise((r) => setTimeout(r, 2000)); // serveur coupe : on retente
    }
  }
}
spontaneousLoop();

// --- Sous-agents de Claude (/agents/wait) : nom, etat, duree --------------------------------

const AGENT_LABELS = { running: "en cours", completed: "terminé", failed: "échoué", stopped: "arrêté", unknown: "inconnu" };
const agentsBox = document.getElementById("agents");
const agentsList = document.getElementById("agents-list");
const agentsCount = document.getElementById("agents-count");
let agentsData = [];

function formatDuration(ms) {
  const s = Math.max(0, Math.floor(ms / 1000));
  const m = Math.floor(s / 60);
  return m >= 60 ? `${Math.floor(m / 60)} h ${String(m % 60).padStart(2, "0")}` : m ? `${m} min ${String(s % 60).padStart(2, "0")}` : `${s} s`;
}

function agentDuration(a) {
  const start = Date.parse(a.started_at);
  const end = a.ended_at ? Date.parse(a.ended_at) : Date.now();
  return Number.isNaN(start) || Number.isNaN(end) ? "" : formatDuration(end - start);
}

function renderAgents() {
  if (!agentsBox) return;
  agentsBox.hidden = agentsData.length === 0;
  const running = agentsData.filter((a) => a.state === "running").length;
  agentsCount.textContent = running ? `${running} en cours` : String(agentsData.length);
  agentsList.replaceChildren(...agentsData.map((a) => {
    const li = document.createElement("li");
    li.dataset.state = a.state;
    const dot = document.createElement("span");
    dot.className = "ag-dot";
    const name = document.createElement("span");
    name.className = "ag-name";
    name.textContent = a.name || "Sous-agent";
    name.title = `${a.name || ""} — ${AGENT_LABELS[a.state] || a.state}${a.model ? ` (${a.model})` : ""}`;
    const time = document.createElement("span");
    time.className = "ag-time";
    time.textContent = agentDuration(a);
    time.dataset.start = a.started_at || "";
    li.append(dot, name, time);
    return li;
  }));
}

// La duree des agents en cours defile : on ne rafraichit que les textes, une fois par seconde.
setInterval(() => {
  if (!agentsData.some((a) => a.state === "running")) return;
  const times = agentsList.querySelectorAll("li[data-state=running] .ag-time");
  const running = agentsData.filter((a) => a.state === "running");
  times.forEach((el, i) => { if (running[i]) el.textContent = agentDuration(running[i]); });
}, 1000);

async function agentsLoop() {
  let version = -1;
  for (;;) {
    try {
      const res = await apiFetch(`/agents/wait?since=${version}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      version = data.version;
      agentsData = Array.isArray(data.agents) ? data.agents.slice(0, 10) : [];
      renderAgents();
    } catch (err) {
      await new Promise((r) => setTimeout(r, 2000)); // serveur coupe : on retente
    }
  }
}
agentsLoop();

// --- Etat des cibles et abonnement ------------------------------------------------------------

async function refreshStatus() {
  try {
    const res = await apiFetch("/status");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    targetsInfo = (await res.json()).targets || {};
    const current = targetsInfo[target];
    if (current && !current.configured) {
      const other = Object.keys(targetsInfo).find((n) => targetsInfo[n].configured);
      if (other) target = other; // pas memorise : la cible preferee revient si elle est reconfiguree
    }
  } catch (err) {
    targetsInfo = {};
  }
  renderTargets();
}

setState("idle");
renderTargets();
refreshStatus();
setInterval(refreshStatus, STATUS_POLL_MS);

// --- Horloge ---------------------------------------------------------------------------------

const CLOCK_TICK_MS = 1000;
const clockTime = document.getElementById("clock-time");
const clockDate = document.getElementById("clock-date");
const timeFmt = new Intl.DateTimeFormat("fr-FR", { hour: "2-digit", minute: "2-digit" });
const dateFmt = new Intl.DateTimeFormat("fr-FR", { weekday: "long", day: "numeric", month: "long", year: "numeric" });

function tickClock() {
  const now = new Date();
  clockTime.textContent = timeFmt.format(now);
  clockDate.textContent = dateFmt.format(now);
}
tickClock();
setInterval(tickClock, CLOCK_TICK_MS);

// --- Sphere de particules (canvas plein ecran), reagit a l'etat --------------------------------

const canvas = document.getElementById("orb");
const ctx = canvas.getContext("2d");
const PARTICLES = 6000;
const SPHERE_RATIO = 0.22; // rayon / plus petit cote de l'ecran
const TILT = 0.35; // inclinaison de l'axe de rotation (rad)
const DOT_SIZE = 1.6;
// vitesse de rotation (rad/frame), amplitude de respiration, couleur des particules
const ORB_STYLES = {
  idle: { speed: 0.0015, breathe: 0.012, color: "180, 150, 255" },
  listening: { speed: 0.004, breathe: 0.05, color: "196, 181, 253" },
  transcribing: { speed: 0.008, breathe: 0.02, color: "167, 139, 250" },
  thinking: { speed: 0.012, breathe: 0.02, color: "139, 92, 246" },
  speaking: { speed: 0.004, breathe: 0.035, color: "192, 132, 252" },
  error: { speed: 0.001, breathe: 0.01, color: "248, 113, 113" },
};
const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

// Repartition aleatoire uniforme sur la sphere (pas de motif en grille) + leger bruit radial.
const points = Array.from({ length: PARTICLES }, () => {
  const y = Math.random() * 2 - 1;
  const r = Math.sqrt(1 - y * y);
  const phi = Math.random() * Math.PI * 2;
  const jitter = 1 + (Math.random() - 0.5) * 0.05;
  return [Math.cos(phi) * r * jitter, y * jitter, Math.sin(phi) * r * jitter];
});

let viewW = 0;
let viewH = 0;
function resizeOrb() {
  const dpr = window.devicePixelRatio || 1;
  viewW = window.innerWidth;
  viewH = window.innerHeight;
  canvas.width = Math.round(viewW * dpr);
  canvas.height = Math.round(viewH * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}
window.addEventListener("resize", resizeOrb);
resizeOrb();

let angle = 0;
let t = 0;
function drawOrb() {
  const style = ORB_STYLES[currentState] || ORB_STYLES.idle;
  if (!reduceMotion) {
    angle += style.speed;
    t += 0.03;
  }
  ctx.clearRect(0, 0, viewW, viewH);
  const cx = viewW / 2;
  const cy = viewH / 2;
  const radius = Math.min(viewW, viewH) * SPHERE_RATIO * (1 + Math.sin(t) * style.breathe);

  const halo = ctx.createRadialGradient(cx, cy, radius * 0.2, cx, cy, radius * 1.5);
  halo.addColorStop(0, `rgba(${style.color}, 0.16)`);
  halo.addColorStop(1, "rgba(0, 0, 0, 0)");
  ctx.fillStyle = halo;
  ctx.fillRect(0, 0, viewW, viewH);

  const cosA = Math.cos(angle);
  const sinA = Math.sin(angle);
  const cosT = Math.cos(TILT);
  const sinT = Math.sin(TILT);
  ctx.fillStyle = `rgb(${style.color})`;
  for (const [x, y, z] of points) {
    const x1 = x * cosA - z * sinA; // rotation autour de Y
    const z1 = x * sinA + z * cosA;
    const y2 = y * cosT - z1 * sinT; // inclinaison autour de X
    const z2 = y * sinT + z1 * cosT;
    const depth = (z2 + 1) / 2; // 0 = arriere, 1 = devant
    ctx.globalAlpha = 0.2 + depth * 0.8;
    const size = DOT_SIZE * (0.6 + depth * 0.6);
    ctx.fillRect(cx + x1 * radius, cy + y2 * radius, size, size);
  }
  ctx.globalAlpha = 1;
  requestAnimationFrame(drawOrb);
}
drawOrb();
