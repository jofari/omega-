"""Pont Omega -> Claude Code : une session persistante en streaming par cible.

Deux cibles, meme protocole (`claude -p --input-format stream-json --output-format stream-json`) :
- `pc`  : Claude Code lance directement sur ce PC ;
- `vps` : Claude Code lance sur le VPS via UNE session SSH persistante.

Chaque message est une ligne JSON ecrite sur stdin, la reponse revient en NDJSON et est
decoupee en phrases completes (pour le TTS). Le demarrage de Claude Code (~3 s) n'est paye
qu'une fois par cible.

Le texte de l'utilisateur transite UNIQUEMENT par stdin (json.dumps) : jamais dans une ligne
de commande, donc pas d'injection shell. Chaque cible a sa propre conversation, qui survit a
un redemarrage (--resume + fichier de session) et a la mort du process (relance automatique).
"""

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import shlex
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .agents import AGENTS
from .config import (
    DATA_DIR,
    ROOT,
    CLAUDE_REPLY_TIMEOUT,
    CONTROL_PERMISSION_MODE,
    CONTROL_PROMPT_FILE,
    PC_CLAUDE_BIN,
    PC_PERMISSION_MODE,
    PC_WORKDIR,
    VOICE_PROMPT,
    VPS_CLAUDE_BIN,
    VPS_HOST,
    VPS_PERMISSION_MODE,
    VPS_WORKDIR,
)

logger = logging.getLogger("omega.bridge")

# OpenSSH natif Windows de preference : le ssh de Git for Windows (souvent en tete du PATH)
# n'utilise pas ~/.ssh de l'utilisateur de la meme facon et echoue en publickey.
_WIN_SSH = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "OpenSSH", "ssh.exe")
SSH_BIN = _WIN_SSH if os.path.isfile(_WIN_SSH) else "ssh"
SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=30")
SESSION_ID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SESSION_LOST_MARKERS = ("no conversation found", "session not found", "no session found")
STREAM_FLAGS = (
    "-p", "--input-format", "stream-json", "--output-format", "stream-json",
    "--verbose", "--include-partial-messages",
)
# Variables posees par une session Claude Code parente : un `claude` enfant qui les herite
# peut refuser de demarrer (session imbriquee) si Omega est lance depuis Claude Code.
NESTED_ENV_VARS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")
ERROR_SNIPPET_LEN = 300
SHORT_ID_LEN = 8
STREAM_LIMIT = 16 * 1024 * 1024  # la ligne `system` init peut etre tres grosse
STDERR_KEEP = 4096
DEATH_WAIT = 2.0  # attente (s) de la fin du process / de stderr apres un EOF
CLOSE_WAIT = 5.0

_SENTENCE_END = re.compile(r"[.!?…:]+[\"'»)\]]*(?=\s)|\n+")
_BULLET_ONLY = re.compile(r"^(?:[-*•]|\d+[.)])$")
_TRAILING_WORD = re.compile(r"(\w+)\.$")
_ABBREVIATIONS = frozenset({"etc", "mr", "mme", "mlle", "dr", "pr", "st", "ex", "cf", "env", "vs"})


class BridgeError(RuntimeError):
    """Echec du pont : SSH, Claude Code ou reponse illisible."""


class _SessionLost(Exception):
    """--resume pointe vers une conversation que la cible ne connait plus (interne)."""


# --- Decoupage en phrases ------------------------------------------------------------------


def _clean(text: str) -> str:
    """Retire le markdown residuel (le TTS le lirait a voix haute) et normalise les espaces."""
    text = re.sub(r"[*`]+", "", text)
    text = re.sub(r"^\s*(?:#+|[-•>])\s+", "", text)
    return " ".join(text.split())


def _split_sentences(buf: str) -> tuple[list[str], str]:
    """Renvoie (phrases completes nettoyees, reste non termine).

    Fin de phrase = `.!?…:` suivi d'un espace, ou un saut de ligne. `3.5` n'est pas coupe
    (pas d'espace apres le point) ; les abreviations courantes (etc., Mme...) et les puces
    numerotees seules (`1.`) sont fusionnees avec la suite.
    """
    sentences: list[str] = []
    start = 0
    for match in _SENTENCE_END.finditer(buf):
        stripped = buf[start:match.end()].strip()
        if match.group().startswith("."):
            word = _TRAILING_WORD.search(stripped)
            if word and word.group(1).lower() in _ABBREVIATIONS:
                continue
        if _BULLET_ONLY.match(stripped):
            continue
        cleaned = _clean(stripped)
        if cleaned:
            sentences.append(cleaned)
        start = match.end()
    return sentences, buf[start:]


def _flush(buf: str) -> list[str]:
    sentences, rest = _split_sentences(buf)
    tail = _clean(rest)
    return sentences + [tail] if tail else sentences


def _session_lost(*texts: str) -> bool:
    blob = " ".join(texts).lower()
    return any(marker in blob for marker in SESSION_LOST_MARKERS)


# --- Lignes de commande par cible ------------------------------------------------------------


def _checked_session(session_id: str | None) -> str | None:
    if session_id and not SESSION_ID_RE.match(session_id):
        raise BridgeError("session_id invalide")
    return session_id


def _local_argv(session_id: str | None, system_prompt: str, permission_mode: str) -> list[str]:
    """Pas de shell : chaque argument part tel quel (accents compris) via CreateProcess."""
    argv = [PC_CLAUDE_BIN or "claude", *STREAM_FLAGS]
    if session_id := _checked_session(session_id):
        argv += ["--resume", session_id]
    if system_prompt:
        argv += ["--append-system-prompt", system_prompt]
    if permission_mode:
        argv += ["--permission-mode", permission_mode]
    return argv


def _pc_argv(session_id: str | None) -> list[str]:
    return _local_argv(session_id, VOICE_PROMPT, PC_PERMISSION_MODE)


def _control_prompt() -> str:
    """Consigne vocale + consigne chef d'orchestre, relue a chaque lancement (editable a chaud)."""
    try:
        orchestrator = CONTROL_PROMPT_FILE.read_text(encoding="utf-8").strip()
    except OSError as exc:
        logger.warning("Lecture de %s impossible : %s", CONTROL_PROMPT_FILE.name, exc)
        orchestrator = ""
    return "\n\n".join(p for p in (VOICE_PROMPT, orchestrator) if p)


def _control_argv(session_id: str | None) -> list[str]:
    return _local_argv(session_id, _control_prompt(), CONTROL_PERMISSION_MODE)


def _vps_argv(session_id: str | None) -> list[str]:
    # Claude tourne en root sur le VPS : sans IS_SANDBOX=1, Claude Code refuse bypassPermissions.
    sandbox = ["IS_SANDBOX=1"] if VPS_PERMISSION_MODE == "bypassPermissions" else []
    parts = ["cd", shlex.quote(VPS_WORKDIR), "&&", *sandbox, shlex.quote(VPS_CLAUDE_BIN), *STREAM_FLAGS]
    if session_id := _checked_session(session_id):
        parts += ["--resume", shlex.quote(session_id)]
    if VOICE_PROMPT:
        # base64 : les accents ne survivent pas toujours a la ligne de commande Windows -> ssh.
        encoded = base64.b64encode(VOICE_PROMPT.encode("utf-8")).decode("ascii")
        parts += ["--append-system-prompt", f'"$(printf %s {encoded} | base64 -d)"']
    if VPS_PERMISSION_MODE:
        parts += ["--permission-mode", shlex.quote(VPS_PERMISSION_MODE)]
    return [SSH_BIN, *SSH_OPTIONS, VPS_HOST, " ".join(parts)]


def _pc_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in NESTED_ENV_VARS}


# --- Session persistante d'une cible ---------------------------------------------------------


SPONTANEOUS_KEEP = 50  # phrases spontanees gardees en attente d'un client


class SpontaneousBuffer:
    """Phrases des tours spontanes de Claude (hors message de Jonas), numerotees.

    Meme principe que HOTKEY : un compteur croissant `seq` et un long-poll (`wait`). Tout se
    passe dans la boucle asyncio, donc pas de verrou.
    """

    def __init__(self) -> None:
        self.seq = 0
        self._items: list[tuple[int, str, str]] = []  # (seq, cible, phrase)
        self._waiters: set[asyncio.Future[None]] = set()

    def push(self, target: str, sentences: list[str]) -> None:
        for sentence in sentences:
            self.seq += 1
            self._items.append((self.seq, target, sentence))
        del self._items[:-SPONTANEOUS_KEEP]
        if sentences:
            for fut in self._waiters:
                if not fut.done():
                    fut.set_result(None)

    def since(self, since: int) -> list[dict]:
        return [{"seq": n, "target": t, "text": x} for n, t, x in self._items if n > since]

    async def wait(self, since: int, timeout: float) -> tuple[list[dict], int]:
        """(nouvelles phrases, compteur) des que seq > since, ou au bout de `timeout` s."""
        if since > self.seq:  # serveur redemarre : le client repart du compteur actuel
            return [], self.seq
        if self.seq == since:
            fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._waiters.add(fut)
            try:
                await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                pass
            finally:
                self._waiters.discard(fut)
        return self.since(since), self.seq


SPONTANEOUS = SpontaneousBuffer()


@dataclass
class _Proc:
    proc: asyncio.subprocess.Process
    resumed: bool
    stderr: bytearray = field(default_factory=bytearray)
    stderr_task: asyncio.Task | None = None
    reader_task: asyncio.Task | None = None
    # Routage de stdout (ecrit uniquement par le lecteur, sauf turn_q/skip a l'ouverture d'un tour)
    turn_q: asyncio.Queue | None = None  # file du tour de Jonas en cours, sinon None
    skip: int = 0  # `result` de tours spontanes deja en cours a ignorer avant celui de Jonas
    active: bool = False  # un tour est en cours cote Claude (evenements vus depuis le dernier result)
    eof: bool = False
    buf: str = ""
    got_delta: bool = False


class ClaudeBridge:
    def __init__(
        self,
        label: str,
        configured: bool,
        not_configured_msg: str,
        argv: Callable[[str | None], list[str]],
        session_file: Path,
        cwd: str | None = None,
        env: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        self.label = label
        self.configured = configured
        self.not_configured_msg = not_configured_msg
        self._argv = argv
        self._session_file = session_file
        self._cwd = cwd
        self._env = env
        self._lock = asyncio.Lock()
        self._current: _Proc | None = None
        self._session_id = self._load_session_id()

    # -- persistance du session_id --

    def _load_session_id(self) -> str | None:
        try:
            data = json.loads(self._session_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.warning("Lecture de %s impossible : %s", self._session_file.name, exc)
            return None
        session_id = data.get("session_id") if isinstance(data, dict) else None
        return session_id if isinstance(session_id, str) and SESSION_ID_RE.match(session_id) else None

    def _save_session_id(self, session_id: str | None) -> None:
        self._session_id = session_id
        try:
            self._session_file.write_text(json.dumps({"session_id": session_id}), encoding="utf-8")
        except OSError as exc:
            logger.warning("Ecriture de %s impossible : %s", self._session_file.name, exc)

    def status(self) -> dict:
        return {
            "label": self.label,
            "configured": self.configured,
            "connected": self._current is not None and self._current.proc.returncode is None,
        }

    # -- process --

    async def _drain_stderr(self, p: _Proc) -> None:
        """Vide stderr en continu (un pipe plein bloquerait le process) en gardant la fin."""
        try:
            while chunk := await p.proc.stderr.read(1024):
                p.stderr += chunk
                del p.stderr[:-STDERR_KEEP]
        except (OSError, ValueError):
            pass

    @staticmethod
    def _stderr_text(p: _Proc) -> str:
        return bytes(p.stderr).decode("utf-8", "replace").strip()[-ERROR_SNIPPET_LEN:]

    async def _spawn(self, session_id: str | None) -> _Proc:
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._argv(session_id),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=STREAM_LIMIT,
                cwd=self._cwd,
                env=self._env() if self._env else None,
            )
        except OSError as exc:
            raise BridgeError(f"Lancement de Claude ({self.label}) impossible : {exc}") from exc
        p = _Proc(proc=proc, resumed=session_id is not None)
        p.stderr_task = asyncio.create_task(self._drain_stderr(p))
        p.reader_task = asyncio.create_task(self._reader(p))
        logger.info(
            "Session Claude %s lancée (%s)",
            self.label,
            f"resume {session_id[:SHORT_ID_LEN]}" if session_id else "nouvelle",
        )
        return p

    @staticmethod
    async def _kill(p: _Proc) -> None:
        if p.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                p.proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(p.proc.wait(), DEATH_WAIT)
        if p.stderr_task and not p.stderr_task.done():
            p.stderr_task.cancel()
        if p.reader_task and not p.reader_task.done() and p.reader_task is not asyncio.current_task():
            p.reader_task.cancel()

    async def _kill_current(self) -> None:
        if self._current is not None:
            p, self._current = self._current, None
            await self._kill(p)

    async def _ensure(self, fresh: bool = False) -> _Proc:
        """Process vivant (relance au besoin). `fresh` : repart sans --resume."""
        if self._current is not None and self._current.proc.returncode is None and not fresh:
            return self._current
        await self._kill_current()
        self._current = await self._spawn(None if fresh else self._session_id)
        return self._current

    async def start(self) -> None:
        """Pre-lance la session au demarrage d'Omega ; ne bloque ni ne leve jamais."""
        if not self.configured:
            return
        try:
            async with self._lock:
                await self._ensure()
        except Exception as exc:
            logger.warning("Pré-lancement de la session Claude %s impossible : %s", self.label, exc)

    async def close(self) -> None:
        """Arret propre : ferme stdin (Claude Code quitte), puis tue le process s'il traine."""
        async with self._lock:
            if self._current is None:
                return
            p, self._current = self._current, None
            with contextlib.suppress(Exception):
                p.proc.stdin.close()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(p.proc.wait(), CLOSE_WAIT)
            await self._kill(p)

    # -- un tour de conversation --

    async def _reader(self, p: _Proc) -> None:
        """UNIQUE lecteur de stdout : route chaque evenement vers le tour de Jonas ou, sans tour
        actif, vers le tampon des messages spontanes. Tourne tant que le process vit."""
        try:
            while True:
                try:
                    line = await p.proc.stdout.readline()
                except ValueError as exc:  # ligne trop longue : flux desynchronise
                    with contextlib.suppress(ProcessLookupError):
                        p.proc.kill()
                    self._post(p, ("error", BridgeError(f"Ligne de flux Claude illisible : {exc}")))
                    return
                if not line:
                    p.eof = True
                    AGENTS.reset(self.label)
                    self._post(p, ("eof",))
                    return
                try:
                    event = json.loads(line)
                except ValueError:
                    logger.debug("Ligne stdout non-JSON ignorée : %r", line[:100])
                    continue
                if isinstance(event, dict):
                    AGENTS.observe(self.label, event)  # registre des sous-agents (lecture seule)
                    self._route(p, event)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Lecteur stdout de Claude %s en échec", self.label)
            p.eof = True
            self._post(p, ("eof",))

    @staticmethod
    def _post(p: _Proc, item: tuple) -> None:
        if p.turn_q is not None:
            p.turn_q.put_nowait(item)

    def _route(self, p: _Proc, event: dict) -> None:
        """Un evenement : va au tour de Jonas s'il est actif et n'attend plus de result d'un tour
        spontane deja en cours (`skip`), sinon au tampon spontane. Le decoupage en phrases est
        le meme des deux cotes."""
        to_turn = p.turn_q is not None and p.skip == 0
        etype = event.get("type")
        if p.turn_q is not None and not to_turn:
            # Tour de Jonas en attente derriere un tour spontane : heartbeat pour que _next
            # remette a zero le delai d'inactivite (ignore par _turn, aucun effet sur le texte).
            p.turn_q.put_nowait(("hb",))

        if etype == "stream_event":
            if event.get("parent_tool_use_id"):  # texte d'un sous-agent : pas pour la voix
                return
            inner = event.get("event") or {}
            if inner.get("type") == "message_start":
                p.active = True
                if p.got_delta:
                    p.buf += "\n"  # nouveau message assistant dans le meme tour (apres un outil)
            elif inner.get("type") == "content_block_delta":
                p.active = True
                delta = inner.get("delta") or {}
                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                    p.got_delta = True
                    p.buf += delta["text"]
                    sentences, p.buf = _split_sentences(p.buf)
                    if sentences:
                        if to_turn:
                            p.turn_q.put_nowait(("sentences", sentences))
                        else:
                            SPONTANEOUS.push(self.label, sentences)
        elif etype == "assistant":
            p.active = True
        elif etype == "result":
            result_text = str(event.get("result") or "")
            # Sans streaming (aucun delta), on retombe sur le texte final.
            tail = _flush(p.buf if p.got_delta else result_text)
            p.buf, p.got_delta, p.active = "", False, False
            if to_turn:
                p.turn_q.put_nowait(("result", event, tail))
                return
            if p.skip:
                p.skip -= 1
            if event.get("is_error"):
                logger.warning("Tour spontané Claude %s en échec : %s", self.label, result_text[:ERROR_SNIPPET_LEN])
                return
            new_id = event.get("session_id")
            if isinstance(new_id, str) and SESSION_ID_RE.match(new_id) and new_id != self._session_id:
                self._save_session_id(new_id)
            if tail:
                logger.info("Message spontané Claude %s : %d phrase(s)", self.label, len(tail))
                SPONTANEOUS.push(self.label, tail)

    async def _next(self, p: _Proc) -> tuple:
        """Prochain element du tour. Delai d'INACTIVITE : chaque element recu remet le compteur
        CLAUDE_REPLY_TIMEOUT a zero."""
        try:
            return await asyncio.wait_for(p.turn_q.get(), CLAUDE_REPLY_TIMEOUT)
        except asyncio.TimeoutError:
            await self._kill(p)  # relance avec --resume au tour suivant
            raise TimeoutError(
                f"Claude {self.label} n'a rien envoyé pendant {CLAUDE_REPLY_TIMEOUT:.0f} s"
            ) from None

    async def _death(self, p: _Proc, nothing_emitted: bool) -> Exception:
        """Exception a lever quand le process est mort pendant un tour."""
        with contextlib.suppress(Exception):
            await asyncio.wait_for(p.proc.wait(), DEATH_WAIT)
        if p.stderr_task:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(p.stderr_task), DEATH_WAIT)
        await self._kill(p)
        err = self._stderr_text(p)
        if p.resumed and nothing_emitted and _session_lost(err):
            return _SessionLost()
        return BridgeError(f"Connexion à Claude {self.label} interrompue : {err or 'process arrêté'}")

    async def _turn(self, p: _Proc, payload: bytes) -> AsyncIterator[str]:
        emitted = False
        # Si un tour spontane est deja en cours, son `result` n'est pas le notre : on l'ignore.
        p.skip = 1 if p.active else 0
        p.turn_q = asyncio.Queue()
        try:
            try:
                p.proc.stdin.write(payload)
                await p.proc.stdin.drain()
            except OSError:
                raise await self._death(p, True) from None
            if p.eof:  # le lecteur a vu la fin du flux avant l'ouverture du tour
                raise await self._death(p, True)

            while True:
                item = await self._next(p)
                kind = item[0]
                if kind == "eof":
                    raise await self._death(p, not emitted)
                if kind == "error":
                    raise item[1]
                if kind == "hb":
                    continue
                if kind == "sentences":
                    for sentence in item[1]:
                        emitted = True
                        yield sentence
                    continue
                _, event, tail = item  # result
                result_text = str(event.get("result") or "")
                if event.get("is_error"):
                    errors = str(event.get("errors") or "")
                    if p.resumed and not emitted and _session_lost(result_text, errors, self._stderr_text(p)):
                        raise _SessionLost()
                    detail = result_text.strip()[:ERROR_SNIPPET_LEN] or "erreur inconnue"
                    raise BridgeError(f"Claude {self.label} en échec : {detail}")
                new_id = event.get("session_id")
                if isinstance(new_id, str) and SESSION_ID_RE.match(new_id) and new_id != self._session_id:
                    self._save_session_id(new_id)
                if not tail and not emitted:
                    raise BridgeError("Claude a renvoyé une réponse vide")
                for sentence in tail:
                    yield sentence
                return
        finally:
            p.turn_q = None

    async def ask_stream(self, text: str) -> AsyncIterator[str]:
        """Envoie `text` a Claude Code et yield la reponse phrase par phrase, au fil de l'eau.

        Un tour a la fois par cible (verrou). Si la conversation reprise est introuvable, une
        seule relance sans --resume est tentee. Tout echec/annulation en cours de tour tue le
        process (flux desynchronise) : il repart avec --resume au tour suivant.
        """
        if not self.configured:
            raise BridgeError(self.not_configured_msg)
        payload = (
            json.dumps({"type": "user", "message": {"role": "user", "content": text}}, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        async with self._lock:
            fresh = False
            for _ in range(2):
                p = await self._ensure(fresh)
                try:
                    async for sentence in self._turn(p, payload):
                        yield sentence
                    return
                except _SessionLost:
                    logger.warning(
                        "Session %s introuvable (%s) : nouvelle conversation",
                        (self._session_id or "?")[:SHORT_ID_LEN],
                        self.label,
                    )
                    self._save_session_id(None)
                    fresh = True
                except BridgeError:
                    raise
                except BaseException:
                    await self._kill_current()
                    raise
            raise BridgeError(f"Impossible de démarrer une session Claude ({self.label})")



def _migrate_legacy_sessions() -> None:
    """Deplace les anciens fichiers de session (racine) vers DATA_DIR, sans ecraser l'existant."""
    for name in ("pc_session.json", "vps_session.json", "control_session.json"):
        old, new = ROOT / name, DATA_DIR / name
        if old.exists() and not new.exists():
            try:
                old.replace(new)
                logger.info("Session migree : %s -> %s", old, new)
            except OSError as exc:
                logger.warning("Migration de %s impossible : %s", old, exc)


_migrate_legacy_sessions()

BRIDGES: dict[str, ClaudeBridge] = {
    "pc": ClaudeBridge(
        label="PC",
        configured=PC_CLAUDE_BIN is not None,
        not_configured_msg="Claude Code introuvable sur ce PC (PC_CLAUDE_BIN dans .env)",
        argv=_pc_argv,
        session_file=DATA_DIR / "pc_session.json",
        cwd=PC_WORKDIR,
        env=_pc_env,
    ),
    "control": ClaudeBridge(
        label="Contrôle",
        configured=PC_CLAUDE_BIN is not None,
        not_configured_msg="Claude Code introuvable sur ce PC (PC_CLAUDE_BIN dans .env)",
        argv=_control_argv,
        session_file=DATA_DIR / "control_session.json",
        cwd=PC_WORKDIR,
        env=_pc_env,
    ),
    "vps": ClaudeBridge(
        label="VPS",
        configured=bool(VPS_HOST),
        not_configured_msg="VPS non configuré — renseigne VPS_HOST dans .env",
        argv=_vps_argv,
        session_file=DATA_DIR / "vps_session.json",
    ),
}
