"""Configuration centralisee d'Omega : chemins et variables d'environnement (.env).

Aucune valeur invalide ou absente ne doit faire planter l'import : tout a un defaut sur
ou vaut None, et c'est le code appelant qui degrade proprement (ex. /chat -> {"error": ...}).
"""

import os
import secrets
import shutil
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
PKG = Path(__file__).resolve().parent
STATIC_DIR = PKG / "static"
TMP_DIR = ROOT / "tmp"
TMP_DIR.mkdir(exist_ok=True)
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

load_dotenv(ROOT / ".env")


def force_utf8_console() -> None:
    """Force stdout/stderr en UTF-8.

    Sur Windows la console est souvent en cp1252 : un accent dans un print() ou un message
    d'exception leve UnicodeEncodeError. Idempotent, sans effet si le flux est absent
    (pythonw) ou non reconfigurable. Alternative : `set PYTHONUTF8=1`.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def _env(name: str, default: str = "") -> str:
    """Valeur d'environnement nettoyee ; une variable vide vaut le defaut."""
    return os.getenv(name, "").strip() or default


def _float_or_default(raw: str, default: float) -> float:
    try:
        value = float(raw.strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


# --- Pont Claude Code : deux cibles, le PC local et le VPS (SSH) ---
# PC : vide = `claude` trouve dans le PATH ; None = Claude Code absent, cible desactivee.
PC_CLAUDE_BIN = _env("PC_CLAUDE_BIN") or shutil.which("claude")
PC_WORKDIR = _env("PC_WORKDIR", str(Path.home()))
# Vide = on ne passe pas --permission-mode : les reglages ~/.claude du PC s'appliquent.
PC_PERMISSION_MODE = _env("PC_PERMISSION_MODE")

# --- Mode Controle : raccourcis locaux + Claude Code PC « chef d'orchestre » ---
CONTROL_PROMPT_FILE = PKG / "data" / "control_prompt.md"
# Vide = meme mode que la cible PC.
CONTROL_PERMISSION_MODE = _env("CONTROL_PERMISSION_MODE") or PC_PERMISSION_MODE

VPS_HOST = _env("VPS_HOST")  # alias ~/.ssh/config ou IP ; vide = cible VPS desactivee
# Chemin absolu obligatoire : ~/.local/bin n'est pas dans le PATH d'un SSH non interactif.
VPS_CLAUDE_BIN = _env("VPS_CLAUDE_BIN", "/root/.local/bin/claude")
VPS_WORKDIR = _env("VPS_WORKDIR", "/root")
VPS_PERMISSION_MODE = _env("VPS_PERMISSION_MODE")

# Delai d'INACTIVITE max (aucune ligne recue du flux) par tour. Les vraies taches de Claude Code
# prennent de 30 s a plusieurs minutes.
CLAUDE_REPLY_TIMEOUT = _float_or_default(os.getenv("CLAUDE_REPLY_TIMEOUT", ""), 300.0)
# Consigne ajoutee au prompt systeme de Claude Code (reponses courtes, sans markdown : c'est lu
# a voix haute). `none` dans .env = desactive (une valeur vide vaut le defaut, cf. _env).
# VPS_VOICE_PROMPT reste accepte (ancien nom).
_DEFAULT_VOICE_PROMPT = (
    "Tu réponds à l'oral via un assistant vocal : phrases courtes et naturelles, pas de markdown, "
    "pas de listes à puces, pas de blocs de code sauf demande explicite. "
    "Si tu fais une tâche, annonce brièvement le résultat."
)
_voice_prompt = _env("VOICE_PROMPT") or _env("VPS_VOICE_PROMPT", _DEFAULT_VOICE_PROMPT)
VOICE_PROMPT = "" if _voice_prompt.lower() == "none" else _voice_prompt

# --- STT (faster-whisper) ---
WHISPER_MODEL_SIZE = _env("WHISPER_MODEL_SIZE", "small")
WHISPER_DEVICE = _env("WHISPER_DEVICE", "cpu")
WHISPER_COMPUTE_TYPE = _env("WHISPER_COMPUTE_TYPE", "int8")

# --- TTS (edge-tts) ---
TTS_VOICE = _env("TTS_VOICE", "fr-FR-DeniseNeural")

# --- Abonnement (`claude auth status`, lent : subprocess / SSH) ---
PLAN_CACHE_TTL = _float_or_default(os.getenv("PLAN_CACHE_TTL", ""), 600.0)

# --- Securite locale (anti-CSRF sur /chat /stt /tts : Claude Code execute de VRAIES actions sur le VPS) ---
# Secret partage backend <-> page : injecte dans index.html par GET /, renvoye par app.js dans
# le header X-Omega-Token. Sans OMEGA_SECRET dans .env, un token aleatoire est genere a chaque
# demarrage (suffisant en usage local ; fixe-le pour utiliser --reload ou curl).
OMEGA_TOKEN = _env("OMEGA_SECRET") or secrets.token_urlsafe(32)
# Hotes acceptes (header Host, et Origin/Referer des requetes navigateur), sans port.
# Pour un acces depuis le LAN : OMEGA_ALLOWED_HOSTS=192.168.1.10,mon-pc.local
TRUSTED_HOSTS = frozenset(
    {"127.0.0.1", "localhost", "::1"}
    | {h.strip().lower() for h in os.getenv("OMEGA_ALLOWED_HOSTS", "").split(",") if h.strip()}
)

