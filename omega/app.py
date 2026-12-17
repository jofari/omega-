"""Omega — backend FastAPI local : STT, TTS, pont vers Claude Code (PC local ou VPS en SSH).

Regle n°1 (fluidite) : rien de bloquant dans l'event loop. Le CPU (Whisper), les
subprocess et les appels HTTP synchrones tournent dans des threads ; le TTS est streame.
"""

import asyncio
import json
import logging
import secrets
import shlex
import subprocess
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager
from html import escape
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from .agents import AGENTS
from .bridge import BRIDGES, SPONTANEOUS, SSH_BIN, SSH_OPTIONS, BridgeError, ClaudeBridge
from .config import (
    OMEGA_TOKEN,
    PC_CLAUDE_BIN,
    PLAN_CACHE_TTL,
    STATIC_DIR,
    TMP_DIR,
    TRUSTED_HOSTS,
    VPS_CLAUDE_BIN,
    VPS_HOST,
    force_utf8_console,
)
from . import control, stt, tts
from .hotkey import HOTKEY

force_utf8_console()  # console Windows cp1252 : accents dans les logs/exceptions sans crash

logger = logging.getLogger("omega")
if not logging.getLogger().handlers:  # uvicorn ne configure pas le logger racine
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s:     %(name)s — %(message)s")
logger.setLevel(logging.INFO)  # nos logs (warm-up Whisper, echecs) en INFO, sans le bruit des libs


class ChatRequest(BaseModel):
    text: str
    target: str = Field(default="pc", pattern="^(pc|vps|control)$")


class TTSRequest(BaseModel):
    text: str


def _clean_tmp_dir() -> None:
    """Supprime les fichiers temporaires orphelins (anciens mp3 TTS, uploads STT interrompus)."""
    for path in TMP_DIR.iterdir():
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    _clean_tmp_dir()
    # Warm-up Whisper dans un thread daemon : le serveur repond tout de suite, la 1re requete
    # /stt ne paie pas le chargement du modele, et un arret n'attend pas la fin du chargement.
    threading.Thread(target=stt.warm_up, name="whisper-warmup", daemon=True).start()
    # Raccourci global Ctrl+Alt+V (thread daemon dedie ; ne leve jamais si la touche est prise).
    HOTKEY.start(asyncio.get_running_loop())
    # Pre-lance les sessions Claude (ne levent jamais) : le 1er message ne paie pas le demarrage.
    await asyncio.gather(*(b.start() for b in BRIDGES.values()))
    try:
        yield
    finally:
        HOTKEY.stop()
        await asyncio.gather(*(b.close() for b in BRIDGES.values()))


app = FastAPI(title="Omega", lifespan=lifespan)


@app.exception_handler(StarletteHTTPException)
async def _http_exception_as_json(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
    # Toutes les erreurs HTTP en {"error": "..."} : app.js n'a qu'un seul format a gerer.
    return JSONResponse(
        {"error": str(exc.detail)}, status_code=exc.status_code, headers=getattr(exc, "headers", None)
    )


# --- Securite locale -------------------------------------------------------------------
# Claude Code execute de VRAIES actions sur le VPS : n'importe quelle page web ouverte
# dans le meme navigateur pourrait sinon faire fetch("http://127.0.0.1:8000/chat", ...).


def _is_trusted(value: str | None) -> bool:
    """Vrai si un header Host, ou une URL (Origin/Referer), pointe vers un hote de confiance."""
    if not value:
        return False
    try:
        hostname = urlsplit(value if "//" in value else f"//{value}").hostname
    except ValueError:
        return False
    return hostname in TRUSTED_HOSTS


async def require_local_host(request: Request) -> None:
    """Le header Host doit etre local : bloque le DNS rebinding (attacker.com -> 127.0.0.1)."""
    if not _is_trusted(request.headers.get("host")):
        raise HTTPException(
            status_code=403,
            detail="Hôte non autorisé : accès local uniquement (ou OMEGA_ALLOWED_HOSTS dans .env)",
        )


async def require_local_client(request: Request) -> None:
    """Garde anti-CSRF des routes qui agissent (/chat /stt /tts).

    1. Host local (voir require_local_host) ;
    2. Origin (ou Referer a defaut) local — une page tierce envoie son propre Origin, ou
       'null', et est rejetee ; les clients hors navigateur (curl) n'en envoient pas ;
    3. token partage : injecte dans index.html, renvoye par app.js dans X-Omega-Token.
    """
    await require_local_host(request)
    origin = request.headers.get("origin")
    source = origin if origin is not None else request.headers.get("referer")
    if source is not None and not _is_trusted(source):
        raise HTTPException(status_code=403, detail="Origine non autorisée")
    token = request.headers.get("x-omega-token", "")
    if not secrets.compare_digest(token.encode("utf-8", "replace"), OMEGA_TOKEN.encode("utf-8")):
        raise HTTPException(
            status_code=403, detail="Token Omega manquant ou invalide (recharge la page)"
        )


# --- STT ---------------------------------------------------------------------------------


def _transcribe_upload(data: bytes, suffix: str) -> str:
    """Ecrit l'audio sur disque puis transcrit : I/O + CPU, entierement hors event loop."""
    tmp_path = TMP_DIR / f"{uuid4().hex}{suffix}"
    try:
        tmp_path.write_bytes(data)
        return stt.transcribe(tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)


@app.post("/stt", dependencies=[Depends(require_local_client)])
async def stt_endpoint(file: UploadFile) -> JSONResponse:
    suffix = Path(file.filename or "").suffix.lower()
    if not (suffix.startswith(".") and suffix[1:].isalnum() and len(suffix) <= 8):
        suffix = ".wav"
    data = await file.read()
    if not data:
        return JSONResponse({"text": ""})
    try:
        text = await asyncio.to_thread(_transcribe_upload, data, suffix)
    except Exception as exc:
        logger.exception("Transcription impossible")
        return JSONResponse({"error": f"Transcription impossible : {exc}", "text": ""}, status_code=500)
    return JSONResponse({"text": text})


# --- Raccourci global ---------------------------------------------------------------------


@app.get("/hotkey/wait", dependencies=[Depends(require_local_client)])
async def hotkey_wait(since: int = -1) -> JSONResponse:
    """Long-poll : repond des qu'un appui sur Ctrl+Alt+V est arrive apres `since` (ou a 25 s).

    since < 0 = premiere connexion : on renvoie le compteur actuel sans declencher d'appui.
    """
    if since < 0:
        return JSONResponse({"seq": HOTKEY.seq})
    return JSONResponse({"seq": await HOTKEY.wait(since, 25.0)})


# --- Messages spontanes de Claude (fin d'un sous-agent en arriere-plan...) -----------------


@app.get("/spontaneous/wait", dependencies=[Depends(require_local_client)])
async def spontaneous_wait(since: int = -1) -> JSONResponse:
    """Long-poll : phrases des tours spontanes de Claude arrivees apres `since` (ou vide a 25 s).

    since < 0 = premiere connexion : on renvoie le compteur actuel sans rejouer l'historique.
    """
    if since < 0:
        return JSONResponse({"seq": SPONTANEOUS.seq, "sentences": []})
    sentences, seq = await SPONTANEOUS.wait(since, 25.0)
    return JSONResponse({"seq": seq, "sentences": sentences})


# --- Sous-agents de Claude (registre alimente par bridge.py) --------------------------------


@app.get("/agents/wait", dependencies=[Depends(require_local_client)])
async def agents_wait(since: int = -1) -> JSONResponse:
    """Long-poll : liste des sous-agents des que sa version depasse `since` (ou a 25 s).

    since < 0 = premiere connexion : liste et version actuelles, tout de suite.
    """
    if since < 0:
        return JSONResponse({"version": AGENTS.version, "agents": AGENTS.snapshot()})
    agents, version = await AGENTS.wait(since, 25.0)
    return JSONResponse({"version": version, "agents": agents})


# --- TTS ---------------------------------------------------------------------------------


@app.post("/tts", dependencies=[Depends(require_local_client)])
async def tts_endpoint(payload: TTSRequest) -> StreamingResponse:
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Texte vide")

    chunks = tts.stream(text)
    # On attend le 1er chunk avant de repondre : une panne edge-tts devient une vraie erreur
    # HTTP (pas un 200 tronque), et le navigateur commence a lire des sa reception.
    try:
        first = await anext(chunks)
    except StopAsyncIteration:
        raise HTTPException(status_code=502, detail="edge-tts n'a renvoyé aucun audio")
    except Exception as exc:
        logger.warning("edge-tts indisponible : %s", exc)
        raise HTTPException(status_code=502, detail=f"edge-tts indisponible : {exc}") from exc

    async def body() -> AsyncIterator[bytes]:
        try:
            yield first
            async for chunk in chunks:
                yield chunk
        finally:
            await chunks.aclose()

    # Rien n'est ecrit dans tmp/ : plus de mp3 orphelins.
    return StreamingResponse(
        body(),
        media_type="audio/mpeg",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


# --- Chat (pont vers Claude Code : PC ou VPS) ----------------------------------------------


def _ndjson(event: dict) -> bytes:
    return (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")


async def _chat_events(bridge: ClaudeBridge, text: str) -> AsyncIterator[bytes]:
    """Flux NDJSON : `sentence`* puis `done`, ou `error` (fin du flux) si echec en cours de route."""
    try:
        async with aclosing(bridge.ask_stream(text)) as sentences:
            async for sentence in sentences:
                yield _ndjson({"type": "sentence", "text": sentence})
        yield _ndjson({"type": "done"})
    except (TimeoutError, BridgeError) as exc:
        yield _ndjson({"type": "error", "error": str(exc)})
    except Exception as exc:  # erreurs OS/reseau : toujours un evenement propre pour le front
        logger.exception("Échange avec Claude %s en échec", bridge.label)
        yield _ndjson({"type": "error", "error": f"{type(exc).__name__}: {exc}"})


async def _control_events(m: control.Match) -> AsyncIterator[bytes]:
    """Raccourci local reconnu : `action` puis la phrase a dire et `done`, ou `error`."""
    try:
        say = await control.execute(m)
    except control.ControlError as exc:
        yield _ndjson({"type": "error", "error": str(exc)})
        return
    yield _ndjson({"type": "action", "label": m.label, "heard": m.heard})
    if say:
        yield _ndjson({"type": "sentence", "text": say})
    yield _ndjson({"type": "done"})


@app.post("/chat", dependencies=[Depends(require_local_client)])
async def chat_endpoint(payload: ChatRequest) -> Response:
    text = payload.text.strip()
    if not text:
        return JSONResponse({"error": "Texte vide"})
    if payload.target == "control" and (m := control.match(text)) is not None:
        events = _control_events(m)
    else:
        bridge = BRIDGES[payload.target]
        if not bridge.configured:
            return JSONResponse({"error": bridge.not_configured_msg})
        events = _chat_events(bridge, text)
    return StreamingResponse(
        events,
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


# --- Abonnement Claude (`claude auth status`) ----------------------------------------------

PLAN_LABELS = {"free": "Free", "pro": "Pro", "max": "Max", "team": "Team", "enterprise": "Enterprise"}
PC_AUTH_TIMEOUT = 10
VPS_AUTH_TIMEOUT = 20


def _parse_plan(output: str) -> dict:
    """Abonnement lisible depuis la sortie JSON de `claude auth status` ; jamais l'email."""
    try:
        data = json.loads(output)
    except ValueError:
        return {"status": "error", "detail": "réponse illisible"}
    if not isinstance(data, dict) or not data.get("loggedIn"):
        return {"status": "error", "detail": "non connecté"}
    plan = str(data.get("subscriptionType") or data.get("planTier") or "").lower()
    if plan:
        return {"status": "ok", "plan": PLAN_LABELS.get(plan, plan.capitalize())}
    return {"status": "ok", "plan": "API" if data.get("authMethod") != "claude.ai" else "?"}


def _run_auth_status(argv: list[str], timeout: float) -> dict:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except Exception as exc:  # subprocess.TimeoutExpired, OSError, etc.
        return {"status": "error", "detail": type(exc).__name__}
    if result.returncode != 0:
        return {"status": "error", "detail": f"code {result.returncode}"}
    return _parse_plan(result.stdout)


def _pc_plan() -> dict:
    if not PC_CLAUDE_BIN:
        return {"status": "error", "detail": "Claude Code introuvable"}
    return _run_auth_status([PC_CLAUDE_BIN, "auth", "status"], PC_AUTH_TIMEOUT)


def _vps_plan() -> dict:
    if not VPS_HOST:
        return {"status": "error", "detail": "non configuré"}
    remote = f"{shlex.quote(VPS_CLAUDE_BIN)} auth status"
    return _run_auth_status([SSH_BIN, *SSH_OPTIONS, VPS_HOST, remote], VPS_AUTH_TIMEOUT)


class _CachedMetric:
    """Metrique calculee dans un thread, en cache `ttl` s, servie perimee pendant un rafraichissement.

    Sans cache, chaque poll de /status relancerait un subprocess (voire un SSH) ; sans thread,
    l'event loop gelerait. Une metrique qui echoue renvoie {"status": "error"} sans faire tomber
    /status.
    """

    def __init__(self, name: str, compute: Callable[[], dict], ttl: float) -> None:
        self.name = name
        self._compute = compute
        self._ttl = ttl
        self._value: dict | None = None
        self._at = 0.0
        self._refresh: asyncio.Task | None = None

    async def get(self) -> dict:
        fresh = self._value is not None and (time.monotonic() - self._at) < self._ttl
        if not fresh and (self._refresh is None or self._refresh.done()):
            self._refresh = asyncio.create_task(self._run())
        if self._value is None:  # 1er appel : on attend le resultat
            await self._refresh
        # Sinon : valeur (eventuellement perimee) tout de suite, rafraichie en arriere-plan.
        return self._value or {"status": "error", "detail": "indisponible"}

    async def _run(self) -> None:
        try:
            value = await asyncio.to_thread(self._compute)
        except Exception as exc:
            logger.warning("Métrique %s en échec : %s", self.name, exc)
            value = {"status": "error", "detail": type(exc).__name__}
        self._value = value
        self._at = time.monotonic()


_plans = {
    "pc": _CachedMetric("plan_pc", _pc_plan, PLAN_CACHE_TTL),
    "vps": _CachedMetric("plan_vps", _vps_plan, PLAN_CACHE_TTL),
}
_plans["control"] = _plans["pc"]  # meme Claude Code, meme abonnement : un seul subprocess


@app.get("/status", dependencies=[Depends(require_local_host)])
async def status_endpoint() -> JSONResponse:
    names = list(BRIDGES)
    plans = await asyncio.gather(*(_plans[n].get() for n in names))
    return JSONResponse(
        {"targets": {n: {**BRIDGES[n].status(), "plan": plan} for n, plan in zip(names, plans)}}
    )


# --- Frontend -----------------------------------------------------------------------------

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.middleware("http")
async def _revalidate_static(request: Request, call_next: Callable) -> Response:
    # Sans ca, le navigateur garde un ancien style.css apres une mise a jour d'Omega et la page
    # s'affiche cassee (nouveau HTML + ancien CSS). no-cache = revalidation par ETag, pas de
    # retelechargement si rien n'a change.
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/", dependencies=[Depends(require_local_host)])
async def index() -> HTMLResponse:
    # Le token anti-CSRF est injecte dans la page. Une page tierce ne peut pas lire cette
    # reponse (same-origin policy), donc ne peut pas obtenir le token.
    html = await asyncio.to_thread((STATIC_DIR / "index.html").read_text, encoding="utf-8")
    # escape(quote=True) : un OMEGA_SECRET contenant " ou & tronquerait l'attribut content=""
    # du <meta>, et tout repondrait 403 sans cause visible. Le navigateur decode les entites.
    return HTMLResponse(
        html.replace("__OMEGA_TOKEN__", escape(OMEGA_TOKEN, quote=True)),
        headers={"Cache-Control": "no-store"},
    )
