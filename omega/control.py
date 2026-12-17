"""Mode Controle : raccourcis vocaux locaux instantanes (musique, volume, ouvrir un dossier/app).

`match(text)` compare la phrase entendue aux phrases de commands.json (similarite difflib sur la
phrase entiere, seuil strict + marge d'ambiguite). Au moindre doute -> None : la phrase part alors
a Claude. `execute(match)` lance l'action, limitee a une whitelist sans risque (touches media,
ouvrir URL http(s), ouvrir un dossier existant, lancer une app). Stdlib uniquement.
"""

import asyncio
import ctypes
import difflib
import json
import logging
import os
import re
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

COMMANDS_FILE: Path = Path(__file__).resolve().parent / "data" / "commands.json"

MATCH_THRESHOLD = 0.85
AMBIGUITY_MARGIN = 0.05
MAX_REPEAT = 20
KEYEVENTF_KEYUP = 0x2
KEY_DELAY_S = 0.02
UNDO_FAILED_SAY = "Je ne peux pas annuler ça."

# Mots d'adresse : retires du texte entendu, mais aussi testes tels quels (cf. _variants) pour que
# "ouvre omega" reste une commande valide.
WAKE_WORDS = ("omega", "jarvis")
# Politesse / parasites, du plus long au plus court (le premier qui matche gagne).
NOISE_PHRASES = (
    "est ce que tu peux",
    "s il vous plait",
    "s il te plait",
    "tu peux",
    "peux tu",
    "merci",
    "please",
    "stp",
)

MEDIA_VK = {
    "play_pause": 0xB3,
    "next": 0xB0,
    "prev": 0xB1,
    "volume_up": 0xAF,
    "volume_down": 0xAE,
    "mute": 0xAD,
}
MEDIA_INVERSE = {
    "volume_up": "volume_down",
    "volume_down": "volume_up",
    "mute": "mute",
    "play_pause": "play_pause",
    "next": "prev",
    "prev": "next",
}
ACTION_TYPES = ("media", "open_url", "open_path", "launch", "undo")
URL_SCHEMES = ("http://", "https://")

log = logging.getLogger("omega.control")


class ControlError(RuntimeError):
    """Echec d'execution d'une commande ; le message est en francais, pret a etre affiche/dit."""


@dataclass(frozen=True)
class Match:
    command_id: str
    label: str  # libelle court affiche
    heard: str  # texte original entendu
    score: float
    action: dict
    say: str  # phrase a dire apres execution


@dataclass(frozen=True)
class _Command:
    id: str
    label: str
    phrases: tuple  # phrases normalisees
    action: dict
    say: str


_cache: dict = {}  # chemin -> (mtime, [_Command])
_state_lock = threading.Lock()
_last_media = None  # (key, repeat) de la derniere action media, None sinon


# --- Normalisation ---

def _fold(text: str) -> str:
    """Minuscules, accents retires, ponctuation/apostrophes -> espace."""
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(c for c in text if unicodedata.category(c) != "Mn")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return text.strip()


def _strip_words(text: str, words) -> str:
    for w in words:
        text = re.sub(rf"(?:^| ){w}(?= |$)", " ", text)
    return " ".join(text.split())


def _normalize(text: str) -> str:
    """Normalisation d'une phrase : parasites de politesse retires, mots d'adresse conserves."""
    return _strip_words(_fold(text), NOISE_PHRASES)


def _variants(text: str) -> list:
    """Phrase normalisee, et la meme sans mots d'adresse (omega/jarvis)."""
    base = _normalize(text)
    stripped = _strip_words(base, WAKE_WORDS)
    return [v for v in dict.fromkeys((base, stripped)) if v]


# --- Chargement de commands.json ---

def _validate(raw) -> "_Command | None":
    """Commande valide ou None (avec warning)."""
    try:
        cid, label, phrases, action = raw["id"], raw["label"], raw["phrases"], raw["action"]
        if not (isinstance(cid, str) and cid and isinstance(label, str)):
            raise ValueError("id/label")
        if not (isinstance(phrases, list) and phrases and all(isinstance(p, str) for p in phrases)):
            raise ValueError("phrases")
        if not (isinstance(action, dict) and action.get("type") in ACTION_TYPES):
            raise ValueError("action.type hors whitelist")
        atype = action["type"]
        if atype == "media":
            if action.get("key") not in MEDIA_VK:
                raise ValueError("media.key")
            repeat = action.get("repeat", 1)
            if isinstance(repeat, bool) or not isinstance(repeat, int) or not 1 <= repeat <= MAX_REPEAT:
                raise ValueError("media.repeat")
        elif atype in ("open_url", "open_path", "launch"):
            field = {"open_url": "url", "open_path": "path", "launch": "target"}[atype]
            if not (isinstance(action.get(field), str) and action[field].strip()):
                raise ValueError(f"{atype}.{field}")
        say = raw.get("say", label)
        if not isinstance(say, str):
            raise ValueError("say")
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        ident = raw.get("id") if isinstance(raw, dict) else raw
        log.warning("Commande ignoree (%s) : %r", e, ident)
        return None
    norm = tuple(n for n in (_normalize(p) for p in phrases) if n)
    if not norm:
        log.warning("Commande ignoree (phrases vides) : %r", cid)
        return None
    return _Command(cid, label, norm, dict(action), say)


def _load(path) -> list:
    """Commandes valides du fichier, cache jusqu'au prochain changement de mtime. Jamais d'exception."""
    path = Path(path)
    try:
        mtime = path.stat().st_mtime_ns
    except OSError as e:
        log.warning("commands.json illisible (%s) : %s", path, e)
        return []
    cached = _cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data["commands"]
        if not isinstance(items, list):
            raise ValueError("'commands' doit etre une liste")
    except (OSError, ValueError, KeyError, TypeError) as e:
        log.warning("commands.json invalide (%s) : %s", path, e)
        _cache[path] = (mtime, [])
        return []
    commands = [c for c in (_validate(r) for r in items) if c]
    seen = set()
    unique = []
    for c in commands:
        if c.id in seen:
            log.warning("Commande ignoree (id duplique) : %r", c.id)
            continue
        seen.add(c.id)
        unique.append(c)
    _cache[path] = (mtime, unique)
    return unique


# --- Reconnaissance ---

def match(text: str, commands_file=None) -> "Match | None":
    """Commande reconnue pour `text`, ou None (vide, sous le seuil, ou ambigu)."""
    if not isinstance(text, str):
        return None
    variants = _variants(text)
    if not variants:
        return None
    commands = _load(commands_file or COMMANDS_FILE)
    scored = []
    for cmd in commands:
        best = max(
            difflib.SequenceMatcher(None, v, p).ratio() for v in variants for p in cmd.phrases
        )
        scored.append((best, cmd))
    if not scored:
        return None
    scored.sort(key=lambda s: s[0], reverse=True)
    best, cmd = scored[0]
    if best < MATCH_THRESHOLD:
        return None
    if len(scored) > 1 and scored[1][0] >= best - AMBIGUITY_MARGIN:
        log.info("Ambigu (%s %.2f / %s %.2f) : %r", cmd.id, best, scored[1][1].id, scored[1][0], text)
        return None
    return Match(cmd.id, cmd.label, text, round(best, 3), dict(cmd.action), cmd.say)


# --- Execution ---

def _send_key(vk: int) -> None:
    """Appui puis relache d'une touche virtuelle (Windows uniquement)."""
    user32 = ctypes.windll.user32
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)


def _startfile(target: str) -> None:
    os.startfile(target)  # type: ignore[attr-defined]  # Windows uniquement


def _media(key: str, repeat: int) -> None:
    if sys.platform != "win32":
        raise ControlError("Les touches média ne sont disponibles que sous Windows.")
    try:
        for _ in range(repeat):
            _send_key(MEDIA_VK[key])
            time.sleep(KEY_DELAY_S)
    except OSError as e:
        raise ControlError(f"Impossible d'envoyer la touche média : {e}") from e


def _run(m: Match) -> str:
    """Execution synchrone (appelee hors event loop)."""
    global _last_media
    action = m.action
    atype = action.get("type")
    with _state_lock:
        if atype == "undo":
            last, _last_media = _last_media, None
            if last is None:
                return UNDO_FAILED_SAY
            key, repeat = last
            _media(MEDIA_INVERSE[key], repeat)
            log.info("Execution %s (annule %s x%d) score=%.2f", m.command_id, key, repeat, m.score)
            return m.say
        if atype == "media":
            key, repeat = action.get("key"), action.get("repeat", 1)
            if key not in MEDIA_VK or not isinstance(repeat, int) or not 1 <= repeat <= MAX_REPEAT:
                raise ControlError("Commande média invalide.")
            _last_media = None
            _media(key, repeat)
            _last_media = (key, repeat)
        else:
            _last_media = None
            try:
                if atype == "open_url":
                    url = str(action.get("url", ""))
                    if not url.lower().startswith(URL_SCHEMES):
                        raise ControlError(f"Adresse refusée (http ou https uniquement) : {url}")
                    _startfile(url)
                elif atype == "open_path":
                    path = os.path.expanduser(os.path.expandvars(str(action.get("path", ""))))
                    if not os.path.exists(path):
                        raise ControlError(f"Dossier introuvable : {path}")
                    _startfile(path)
                elif atype == "launch":
                    target = str(action.get("target", ""))
                    try:
                        _startfile(target)
                    except OSError as e:
                        raise ControlError(f"Impossible de lancer {target} : {e}") from e
                else:
                    raise ControlError(f"Type d'action non autorisé : {atype}")
            except OSError as e:
                raise ControlError(f"Action impossible : {e}") from e
    log.info("Execution %s score=%.2f", m.command_id, m.score)
    return m.say


async def execute(m: Match) -> str:
    """Execute l'action hors event loop ; renvoie la phrase a dire. Leve ControlError si echec."""
    try:
        return await asyncio.to_thread(_run, m)
    except ControlError:
        raise
    except Exception as e:  # filet : une action ne doit jamais faire tomber le serveur
        log.exception("Erreur inattendue pendant %s", m.command_id)
        raise ControlError(f"Erreur pendant l'action : {e}") from e
