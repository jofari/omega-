// Omega — logique frontend : push-to-talk, pipeline STT -> chat -> TTS, cockpit.

const talkBtn = document.getElementById("talk-btn");
const talkBtnLabel = document.getElementById("talk-btn-label");
const statusDot = document.getElementById("status-dot");
const statusText = document.getElementById("status-text");
const lastUserEl = document.getElementById("last-user");
const lastHermesEl = document.getElementById("last-hermes");
const metricTelegram = document.getElementById("metric-telegram");
const metricQueue = document.getElementById("metric-queue");
const metricStt = document.getElementById("metric-stt");
const metricClaude = document.getElementById("metric-claude");
const metricOpenrouter = document.getElementById("metric-openrouter");
const ttsAudio = document.getElementById("tts-audio");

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

const STATES = {
  idle: { label: "pret", dot: "" },
  listening: { label: "j'ecoute", dot: "listening" },
  transcribing: { label: "je transcris", dot: "busy" },
  thinking: { label: "en reflexion (Hermes)", dot: "busy" },
  speaking: { label: "je reponds", dot: "speaking" },
  error: { label: "erreur", dot: "error" },
};

let currentState = "idle";

function setState(name) {
  const s = STATES[name] || STATES.idle;
  currentState = STATES[name] ? name : "idle";
  statusText.textContent = s.label;
  statusDot.className = "dot" + (s.dot ? ` ${s.dot}` : "");
}

function showError(message) {
  lastHermesEl.textContent = message;
  setState("error");
}

// --- Enregistrement micro (PCM brut -> WAV) ------------------------------------------------
// Pas de MediaRecorder : il produit du WebM/Opus, que le backend ne saurait decoder qu'avec
// PyAV, dont les DLL sont bloquees par Smart App Control sur ce poste. On capture le PCM brut
// et on l'emballe en WAV 16 bits, que Python lit avec le module `wave` de la stdlib.

const TARGET_SAMPLE_RATE = 16000; // taux attendu par Whisper ; le backend reechantillonne sinon
const FALLBACK_BUFFER_SIZE = 4096;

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

let recorder = null; // { stop(): Promise<Blob|null> } pendant un enregistrement
let recording = false; // vrai des l'appui (meme pendant la demande de permission micro)
let recordSession = 0; // invalide un demarrage arrive apres un relachement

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

async function createRecorder(stream) {
  let ctx;
  try {
    ctx = new AudioContext({ sampleRate: TARGET_SAMPLE_RATE });
  } catch (err) {
    ctx = new AudioContext(); // materiel qui impose son taux : le backend reechantillonnera
  }
  const sampleRate = ctx.sampleRate; // lu avant close(), qui precede l'encodage
  const source = ctx.createMediaStreamSource(stream);
  const chunks = [];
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
    node.port.onmessage = (e) => chunks.push(e.data);
  } catch (err) {
    // Navigateur sans AudioWorklet : ScriptProcessor, deprecie mais universel.
    console.warn("AudioWorklet indisponible, repli sur ScriptProcessor", err);
    node = ctx.createScriptProcessor(FALLBACK_BUFFER_SIZE, 1, 1);
    node.onaudioprocess = (e) => chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
  }
  source.connect(node);
  node.connect(sink);

  let stopped = false;
  return {
    async stop() {
      if (stopped) return null; // stopRecording est idempotent, celui-ci doit l'etre aussi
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

async function startRecording() {
  if (recording) return;
  recording = true;
  const session = ++recordSession;
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (err) {
    recording = false;
    console.error(err);
    showError("micro inaccessible : " + (err.message || err));
    return;
  }
  if (!recording || session !== recordSession) {
    // Relache pendant la demande de permission : on ne laisse pas le micro ouvert.
    stream.getTracks().forEach((t) => t.stop());
    return;
  }
  stopTtsPlayback(); // barge-in : on coupe la reponse en cours (et le micro ne l'entend pas)

  let rec;
  try {
    rec = await createRecorder(stream);
  } catch (err) {
    recording = false;
    stream.getTracks().forEach((t) => t.stop());
    console.error(err);
    showError("enregistrement impossible : " + (err.message || err));
    return;
  }
  // createRecorder est asynchrone (chargement du worklet) : un relachement a pu arriver avant.
  if (!recording || session !== recordSession) {
    await rec.stop();
    return;
  }
  recorder = rec;
  setState("listening");
  talkBtn.classList.add("recording");
  talkBtnLabel.textContent = "...";
}

// Idempotent : peut etre appele plusieurs fois (pointerup + lostpointercapture + blur...).
async function stopRecording() {
  if (!recording) return null;
  recording = false;
  talkBtn.classList.remove("recording");
  talkBtnLabel.textContent = "Parler";
  const rec = recorder;
  recorder = null;
  if (!rec) {
    // Relache avant que le recorder soit pret : startRecording s'occupe du nettoyage.
    if (currentState === "listening") setState("idle");
    return null;
  }
  setState("transcribing");
  let blob = null;
  try {
    blob = await rec.stop();
  } catch (err) {
    console.error(err);
  }
  // Appui trop bref (aucun echantillon) ou echec : sans ce garde-fou l'UI resterait sur
  // "transcribing", l'appelant ne declenchant pipeline() que sur un blob non vide.
  if (!blob || blob.size === 0) {
    setState("idle");
    return null;
  }
  return blob;
}

// --- Lecture TTS (streaming MediaSource si possible, sinon blob complet) -------------------

let currentObjectUrl = null;
let playback = null; // session de lecture en cours : { cancel() }

function stopTtsPlayback() {
  if (playback) {
    const p = playback;
    playback = null;
    p.cancel();
  }
  try {
    ttsAudio.pause();
  } catch (err) {
    /* ignore */
  }
}

function setAudioSource(url) {
  if (currentObjectUrl) URL.revokeObjectURL(currentObjectUrl);
  currentObjectUrl = url;
  ttsAudio.src = url;
}

function once(target, type) {
  return new Promise((resolve) => target.addEventListener(type, resolve, { once: true }));
}

function canStreamMp3() {
  return (
    typeof MediaSource !== "undefined" &&
    typeof MediaSource.isTypeSupported === "function" &&
    MediaSource.isTypeSupported("audio/mpeg")
  );
}

function appendChunk(sourceBuffer, chunk) {
  return new Promise((resolve, reject) => {
    const cleanup = () => {
      sourceBuffer.removeEventListener("updateend", onEnd);
      sourceBuffer.removeEventListener("error", onErr);
    };
    const onEnd = () => {
      cleanup();
      resolve();
    };
    const onErr = () => {
      cleanup();
      reject(new Error("SourceBuffer error"));
    };
    sourceBuffer.addEventListener("updateend", onEnd);
    sourceBuffer.addEventListener("error", onErr);
    try {
      sourceBuffer.appendBuffer(chunk);
    } catch (err) {
      cleanup();
      reject(err);
    }
  });
}

// Relaie le flux mp3 dans un MediaSource : la lecture demarre au 1er chunk recu,
// sans attendre la fin de la synthese.
async function streamIntoAudio(body, signal) {
  const mediaSource = new MediaSource();
  setAudioSource(URL.createObjectURL(mediaSource));
  await once(mediaSource, "sourceopen");
  const sourceBuffer = mediaSource.addSourceBuffer("audio/mpeg");
  const reader = body.getReader();
  let playPromise = null;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done || signal.aborted || mediaSource.readyState !== "open") break;
      await appendChunk(sourceBuffer, value);
      if (!playPromise) {
        playPromise = ttsAudio.play();
        playPromise.catch(() => {}); // remonte plus bas, une fois le flux consomme
      }
    }
    if (mediaSource.readyState === "open") {
      if (sourceBuffer.updating) await once(sourceBuffer, "updateend");
      mediaSource.endOfStream();
    }
  } catch (err) {
    reader.cancel().catch(() => {});
    if (!signal.aborted && mediaSource.readyState === "open") {
      try {
        mediaSource.endOfStream("network");
      } catch (e) {
        /* ignore */
      }
    }
    throw err;
  }
  if (!playPromise) throw new Error("aucun audio recu");
  await playPromise; // un refus d'autoplay devient une erreur visible
}

// Synthetise et lit `text`. Resout a la fin de la lecture (ou si elle est interrompue),
// rejette si la synthese ou la lecture echoue.
async function speak(text) {
  stopTtsPlayback();
  const controller = new AbortController();
  let settle;
  const done = new Promise((resolve, reject) => {
    settle = { resolve, reject };
  });
  const onEnded = () => settle.resolve();
  const onError = () => settle.reject(new Error("lecture audio impossible"));
  ttsAudio.addEventListener("ended", onEnded);
  ttsAudio.addEventListener("error", onError);
  const session = {
    cancel() {
      controller.abort();
      settle.resolve();
    },
  };
  playback = session;
  try {
    const res = await apiFetch("/tts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
      signal: controller.signal,
    });
    if (!res.ok) {
      const data = await readJson(res);
      throw new Error(data.error || `TTS HTTP ${res.status}`);
    }
    if (canStreamMp3() && res.body) {
      await streamIntoAudio(res.body, controller.signal);
    } else {
      // Repli (navigateur sans MediaSource mp3) : tout telecharger puis lire.
      const blob = await res.blob();
      setAudioSource(URL.createObjectURL(blob));
      await ttsAudio.play();
    }
    await done;
  } catch (err) {
    if (!controller.signal.aborted) throw err; // sinon : interrompu volontairement
  } finally {
    ttsAudio.removeEventListener("ended", onEnded);
    ttsAudio.removeEventListener("error", onError);
    if (playback === session) playback = null;
  }
}

// --- Pipeline voix : STT -> chat (Hermes) -> TTS ------------------------------------------

async function pipeline(blob) {
  try {
    setState("transcribing");
    const form = new FormData();
    form.append("file", blob, "speech.wav");
    const sttRes = await apiFetch("/stt", { method: "POST", body: form });
    const sttData = await readJson(sttRes);
    if (sttData.error) {
      showError(sttData.error);
      return;
    }
    const text = (sttData.text || "").trim();
    lastUserEl.textContent = text || "(vide)";
    if (!text) {
      setState("idle");
      return;
    }

    setState("thinking");
    const chatRes = await apiFetch("/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    const chatData = await readJson(chatRes);
    if (chatData.error) {
      showError(chatData.error);
      return;
    }

    const reply = chatData.reply || "";
    lastHermesEl.textContent = reply;
    if (!reply.trim()) {
      setState("idle");
      return;
    }

    setState("speaking");
    await speak(reply);
    if (currentState === "speaking") setState("idle"); // sauf si l'utilisateur a repris la parole
  } catch (err) {
    console.error(err);
    showError(err.message || String(err));
  }
}

// --- Push-to-talk (Pointer Events : souris, tactile, stylet) -------------------------------
// L'enregistrement s'arrete sur pointerup, mais aussi pointercancel / pointerleave /
// lostpointercapture / perte de focus : relacher hors du bouton ne laisse plus le micro
// ouvert avec l'UI figee sur « j'ecoute ».

function onPressStart(e) {
  if (e.button !== undefined && e.button !== 0) return; // bouton principal uniquement
  e.preventDefault();
  try {
    talkBtn.setPointerCapture(e.pointerId); // relacher n'importe ou termine l'enregistrement
  } catch (err) {
    /* ignore */
  }
  startRecording();
}

async function onPressEnd(e) {
  if (e && e.pointerId !== undefined && talkBtn.hasPointerCapture && talkBtn.hasPointerCapture(e.pointerId)) {
    try {
      talkBtn.releasePointerCapture(e.pointerId);
    } catch (err) {
      /* ignore */
    }
  }
  const blob = await stopRecording();
  if (blob && blob.size > 0) pipeline(blob);
  else if (blob) setState("idle");
}

talkBtn.addEventListener("pointerdown", onPressStart);
talkBtn.addEventListener("pointerup", onPressEnd);
talkBtn.addEventListener("pointercancel", onPressEnd);
talkBtn.addEventListener("pointerleave", onPressEnd);
talkBtn.addEventListener("lostpointercapture", onPressEnd);
talkBtn.addEventListener("contextmenu", (e) => e.preventDefault()); // appui long mobile
// Sur blur, on ne coupe que si l'enregistrement a vraiment demarre : le prompt de permission
// micro fait perdre le focus a la fenetre pendant que getUserMedia est en attente, et couper
// a ce moment annulait le 1er enregistrement sans feedback (a chaque chargement de page).
window.addEventListener("blur", () => {
  if (recorder) onPressEnd();
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) onPressEnd();
});

// --- Cockpit -------------------------------------------------------------------------------

async function refreshStatus() {
  try {
    const res = await apiFetch("/status");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();

    if (!data.telegram_configured) metricTelegram.textContent = "à configurer";
    else if (!data.hermes_target_configured) metricTelegram.textContent = "HERMES_TARGET manquant";
    else metricTelegram.textContent = "configuré";

    const pending = data.queue.pending_chat_requests;
    metricQueue.textContent = pending > 0 ? `${pending} en cours` : "inactif";

    const sttMetric = data.metrics.stt || {};
    metricStt.textContent = sttMetric.detail || "—";

    const claude = data.metrics.claude_code;
    metricClaude.textContent = claude.status === "ok" ? claude.detail : (claude.detail || "à configurer");

    const or = data.metrics.openrouter;
    metricOpenrouter.textContent =
      or.status === "ok" ? JSON.stringify(or.detail) : (or.detail || "à configurer");

    // Uniquement au repos : pendant un echange (transcription, reflexion, lecture) ou apres
    // une erreur, le poll ecraserait le texte live (nouvelle transcription, message d'erreur)
    // par l'ancien echange.
    if (data.queue.last_exchange && currentState === "idle") {
      lastUserEl.textContent = data.queue.last_exchange.user;
      lastHermesEl.textContent = data.queue.last_exchange.hermes;
    }
  } catch (err) {
    metricTelegram.textContent = "indisponible";
  }
}

setState("idle");
refreshStatus();
setInterval(refreshStatus, 5000);

// Orbe violette animee (canvas), purement decoratif.
const canvas = document.getElementById("orb");
const ctx = canvas.getContext("2d");
let t = 0;
function drawOrb() {
  t += 0.02;
  const { width, height } = canvas;
  ctx.clearRect(0, 0, width, height);
  const cx = width / 2;
  const cy = height / 2;
  const baseR = 90;
  for (let i = 0; i < 3; i++) {
    const r = baseR + Math.sin(t + i) * 10 + i * 14;
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.strokeStyle = `rgba(124, 58, 237, ${0.35 - i * 0.1})`;
    ctx.lineWidth = 2;
    ctx.stroke();
  }
  const gradient = ctx.createRadialGradient(cx, cy, 10, cx, cy, baseR);
  gradient.addColorStop(0, "rgba(167, 139, 250, 0.9)");
  gradient.addColorStop(1, "rgba(124, 58, 237, 0.05)");
  ctx.beginPath();
  ctx.arc(cx, cy, baseR - 20, 0, Math.PI * 2);
  ctx.fillStyle = gradient;
  ctx.fill();
  requestAnimationFrame(drawOrb);
}
drawOrb();
