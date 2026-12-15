"""Transcription vocale locale via faster-whisper (offline, modele 'small').

Tout ici est synchrone et CPU-bound : le serveur appelle `transcribe` via
`asyncio.to_thread` et lance `warm_up` dans un thread au demarrage pour que la
premiere requete ne paie pas le chargement du modele.

Chaine audio : le navigateur envoie du WAV PCM 16 bits (voir static/app.js), decode ici
par le module `wave` de la stdlib. PyAV/FFmpeg ne sont jamais sollicites — leurs DLL sont
bloquees par Smart App Control sur ce poste.
"""

import logging
import sys
import threading
import types
import wave
from pathlib import Path

import numpy as np

# faster-whisper fait `import av` au niveau module (faster_whisper/audio.py) uniquement pour
# `decode_audio`. Sur ce poste les DLL de PyAV sont bloquees par Smart App Control, ce qui
# faisait planter tout le serveur a l'import. On neutralise cette dependance par un module
# vide : on ne passe que des ndarray a `transcribe`, donc `decode_audio` n'est jamais appelee.
try:
    import av  # noqa: F401
except Exception:
    sys.modules["av"] = types.ModuleType("av")

try:
    from faster_whisper import WhisperModel
    _IMPORT_ERROR: str | None = None
except Exception as exc:  # ImportError, mais aussi OSError selon la DLL bloquee
    WhisperModel = None  # type: ignore[assignment]
    _IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

from config import WHISPER_COMPUTE_TYPE, WHISPER_DEVICE, WHISPER_MODEL_SIZE

logger = logging.getLogger("omega.stt")

if _IMPORT_ERROR:
    logger.warning("faster-whisper indisponible, STT desactive — %s", _IMPORT_ERROR)

SAMPLE_RATE = 16000  # taux attendu par Whisper
_INT16_FULL_SCALE = 32768.0

_model: "WhisperModel | None" = None
_model_lock = threading.Lock()  # un seul chargement, meme si warm-up et 1re requete se croisent
_load_error: str | None = _IMPORT_ERROR


def _get_model() -> "WhisperModel":
    """Charge le modele une seule fois (thread-safe). A appeler hors de l'event loop."""
    global _model, _load_error
    if WhisperModel is None:
        raise RuntimeError(f"faster-whisper indisponible ({_IMPORT_ERROR})")
    with _model_lock:
        if _model is None:
            logger.info(
                "Chargement du modele Whisper '%s' (%s / %s)...",
                WHISPER_MODEL_SIZE, WHISPER_DEVICE, WHISPER_COMPUTE_TYPE,
            )
            try:
                _model = WhisperModel(
                    WHISPER_MODEL_SIZE,
                    device=WHISPER_DEVICE,
                    compute_type=WHISPER_COMPUTE_TYPE,
                )
            except Exception as exc:
                _load_error = f"{type(exc).__name__}: {exc}"
                raise
            _load_error = None
            logger.info("Modele Whisper '%s' pret.", WHISPER_MODEL_SIZE)
        return _model


def warm_up() -> None:
    """Pre-charge le modele (a lancer dans un thread au demarrage). Ne leve jamais."""
    try:
        _get_model()
    except Exception:
        logger.exception("Pre-chargement Whisper impossible (la 1re requete /stt reessaiera)")


def status() -> dict:
    """Etat du modele pour le cockpit (lecture memoire, instantane)."""
    label = f"whisper {WHISPER_MODEL_SIZE} ({WHISPER_DEVICE}/{WHISPER_COMPUTE_TYPE})"
    if _IMPORT_ERROR:
        return {"status": "error", "detail": f"faster-whisper indisponible — {_IMPORT_ERROR}"}
    if _model is not None:
        return {"status": "ready", "detail": f"pret — {label}"}
    if _load_error:
        return {"status": "error", "detail": _load_error}
    return {"status": "loading", "detail": f"chargement — {label}"}


def _resample(samples: np.ndarray, src_rate: int) -> np.ndarray:
    """Reechantillonne vers SAMPLE_RATE par interpolation lineaire.

    Filet de securite : le navigateur capture deja en 16 kHz (AudioContext creee a ce taux).
    Ce chemin ne sert que si le materiel refuse ce taux et impose le sien.
    """
    if src_rate == SAMPLE_RATE or samples.size == 0:
        return samples
    n_out = round(samples.size * SAMPLE_RATE / src_rate)
    if n_out <= 0:
        return np.zeros(0, dtype=np.float32)
    positions = np.linspace(0, samples.size - 1, n_out)
    return np.interp(positions, np.arange(samples.size), samples).astype(np.float32)


def _read_wav(audio_path: Path) -> np.ndarray:
    """Lit un WAV PCM 16 bits en mono float32 [-1, 1] a SAMPLE_RATE.

    Remplace `faster_whisper.decode_audio` (qui passe par PyAV) : seule la stdlib est utilisee.
    """
    with wave.open(str(audio_path), "rb") as wav:
        n_channels = wav.getnchannels()
        sample_width = wav.getsampwidth()
        src_rate = wav.getframerate()
        raw = wav.readframes(wav.getnframes())

    if sample_width != 2:
        raise ValueError(f"WAV attendu en PCM 16 bits, recu {sample_width * 8} bits")
    if n_channels < 1:
        raise ValueError("WAV sans canal audio")

    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / _INT16_FULL_SCALE
    if n_channels > 1:
        # Une trame incomplete en fin de fichier casserait le reshape : on la tronque.
        samples = samples[: samples.size - samples.size % n_channels]
        samples = samples.reshape(-1, n_channels).mean(axis=1)
    return _resample(samples, src_rate)


def transcribe(audio_path: Path) -> str:
    """Transcrit un fichier WAV en texte francais. VAD active pour couper les silences.

    Synchrone et CPU-bound : appeler via `asyncio.to_thread` depuis le serveur.
    """
    model = _get_model()  # avant le decodage : sans modele, inutile de lire le fichier
    audio = _read_wav(audio_path)
    if audio.size == 0:
        return ""
    segments, _info = model.transcribe(audio, vad_filter=True, language="fr")
    return "".join(segment.text for segment in segments).strip()
