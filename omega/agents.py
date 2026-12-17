"""Registre en memoire des sous-agents lances par Claude, par cible (pc / vps / control).

Alimente par le lecteur de stdout de bridge.py (`observe`), sans toucher au routage. Formats
observes dans les transcripts Claude Code :
- lancement : message `assistant`, bloc `tool_use` name "Agent" (ou "Task"), `input` avec
  `description`, `model`, `run_in_background` ;
- resultat immediat : message `user`, bloc `tool_result` de meme `tool_use_id` ; en arriere-plan
  le texte contient « agentId: <id> » (et `tool_use_result.agentId` dans les transcripts) ;
- flux stdout REEL (capture du 17/12) : evenements `{"type":"system","subtype":"task_started",
  "task_id","tool_use_id"}`, puis `task_updated` (`patch.status`) et `task_notification`
  (`task_id`, `tool_use_id`, `status` completed/failed/stopped, `summary`) ;
- fin en arriere-plan (transcripts) : message `user` dont le texte contient `<task-notification>` avec
  `<task-id>` (= agentId), `<tool-use-id>`, `<status>` et `<summary>`.
Tout evenement inattendu est ignore : le parseur ne leve jamais.
"""

import asyncio
import logging
import re
import time
from datetime import datetime, timezone

logger = logging.getLogger("omega.agents")

AGENT_TOOLS = frozenset({"Agent", "Task"})
KEEP = 10  # sous-agents gardes par cible
RUNNING, DONE, FAILED, STOPPED, UNKNOWN = "running", "completed", "failed", "stopped", "unknown"
STALE_AFTER = 30 * 60  # s : un agent « en cours » sans nouvelle depuis ce delai s'affiche « inconnu »
_AGENT_ID_RE = re.compile(r"agentId:\s*([\w-]+)")
_TAG_RE = {t: re.compile(rf"<{t}>\s*(.*?)\s*</{t}>", re.S) for t in ("task-id", "tool-use-id", "status", "summary")}
_STATUS = {
    "completed": DONE, "complete": DONE, "done": DONE, "success": DONE,
    "failed": FAILED, "error": FAILED, "errored": FAILED,
    "stopped": STOPPED, "killed": STOPPED, "cancelled": STOPPED, "canceled": STOPPED, "aborted": STOPPED,
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text_of(content) -> str:
    """Texte d'un `content` (str ou liste de blocs), recursif sur les tool_result imbriques."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict):
                parts.append(_text_of(b.get("text") if "text" in b else b.get("content")))
        return "\n".join(parts)
    return ""


class AgentRegistry:
    """Un seul thread (boucle asyncio) : pas de verrou. `version` monte a chaque changement."""

    def __init__(self) -> None:
        self.version = 0
        self._agents: dict[str, dict[str, dict]] = {}  # cible -> tool_use_id -> agent (ordre d'insertion)
        self._by_task: dict[tuple[str, str], str] = {}  # (cible, agentId) -> tool_use_id
        self._waiters: set[asyncio.Future[None]] = set()

    # -- ecriture --

    def _bump(self) -> None:
        self.version += 1
        for fut in self._waiters:
            if not fut.done():
                fut.set_result(None)

    def _finish(self, a: dict, state: str, now: datetime | None = None) -> None:
        if a["state"] == RUNNING:
            a["state"], a["ended_at"] = state, (now or _now()).isoformat()

    def _trim(self, target: str) -> None:
        items = self._agents.get(target, {})
        while len(items) > KEEP:
            old_id = next(iter(items))
            del items[old_id]
            for k in [k for k, v in self._by_task.items() if v == old_id and k[0] == target]:
                del self._by_task[k]

    def observe(self, target: str, event: dict) -> None:
        """Un evenement de stdout. Ne leve jamais."""
        try:
            changed = self._observe(target, event)
        except Exception:
            logger.exception("Evenement sous-agent illisible ignoré")
            return
        if changed:
            self._bump()

    def _observe(self, target: str, event: dict) -> bool:
        etype = event.get("type")
        parent = event.get("parent_tool_use_id")  # activite du sous-agent : il n'est pas fige
        if isinstance(parent, str) and parent in self._agents.get(target, {}):
            self._agents[target][parent]["last_seen"] = time.monotonic()
        if etype == "system":
            return self._system(target, event)
        msg = event.get("message")
        if etype not in ("assistant", "user") or not isinstance(msg, dict):
            return False
        content = msg.get("content")
        changed = False
        if etype == "user" and isinstance(content, str):
            return self._notification(target, content)
        if not isinstance(content, list):
            return False
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if etype == "assistant" and btype == "tool_use" and block.get("name") in AGENT_TOOLS:
                changed |= self._launch(target, block)
            elif etype == "user" and btype == "tool_result":
                changed |= self._result(target, block, event)
            elif etype == "user" and btype == "text":
                changed |= self._notification(target, str(block.get("text") or ""))
        return changed

    def _system(self, target: str, event: dict) -> bool:
        """Evenements `system` du flux reel : task_started / task_updated / task_notification."""
        sub = event.get("subtype")
        task_id, tid = event.get("task_id"), event.get("tool_use_id")
        if sub == "task_started" and task_id and tid:
            self._by_task[(target, str(task_id))] = tid
            return False
        if sub == "task_notification":
            status = str(event.get("status") or "")
        elif sub == "task_updated" and isinstance(event.get("patch"), dict):
            status = str(event["patch"].get("status") or "")
        else:
            return False
        state = _STATUS.get(status.lower())
        tid = self._by_task.get((target, str(task_id))) or tid
        a = self._agents.get(target, {}).get(tid)
        if a is None or state is None or a["state"] != RUNNING:
            return False
        self._finish(a, state)
        logger.info("Sous-agent terminé (%s) : %s -> %s", target, a["name"], state)
        return True

    def _launch(self, target: str, block: dict) -> bool:
        tid = block.get("id")
        if not isinstance(tid, str) or not tid:
            return False
        inp = block.get("input") if isinstance(block.get("input"), dict) else {}
        items = self._agents.setdefault(target, {})
        if tid in items:
            return False
        name = str(inp.get("description") or inp.get("subagent_type") or "Sous-agent").strip()
        items[tid] = {
            "id": tid, "target": target, "name": name[:120], "model": str(inp.get("model") or ""),
            "background": bool(inp.get("run_in_background")), "state": RUNNING,
            "started_at": _now().isoformat(), "ended_at": None, "last_seen": time.monotonic(),
        }
        self._trim(target)
        logger.info("Sous-agent lancé (%s) : %s", target, name[:60])
        return True

    def _result(self, target: str, block: dict, event: dict) -> bool:
        a = self._agents.get(target, {}).get(block.get("tool_use_id"))
        if a is None:
            return False
        tur = event.get("tool_use_result") or event.get("toolUseResult")
        agent_id = tur.get("agentId") if isinstance(tur, dict) else None
        text = _text_of(block.get("content"))
        if not agent_id:
            m = _AGENT_ID_RE.search(text)
            agent_id = m.group(1) if m else None
        async_launch = "async agent launched" in text.lower() or (isinstance(tur, dict) and tur.get("isAsync"))
        if agent_id and (async_launch or a["background"]):
            self._by_task[(target, agent_id)] = a["id"]
            return False  # reste en cours jusqu'a la task-notification
        # Agent au premier plan : le resultat est la fin
        self._finish(a, FAILED if block.get("is_error") else DONE)
        return True

    def _notification(self, target: str, text: str) -> bool:
        if "<task-notification>" not in text:
            return False
        changed = False
        for chunk in text.split("<task-notification>")[1:]:
            tags = {k: (r.search(chunk).group(1) if r.search(chunk) else "") for k, r in _TAG_RE.items()}
            tid = self._by_task.get((target, tags["task-id"])) or tags["tool-use-id"]
            a = self._agents.get(target, {}).get(tid)
            state = _STATUS.get(tags["status"].lower())
            if a is None or state is None or a["state"] != RUNNING:
                continue
            self._finish(a, state)
            logger.info("Sous-agent terminé (%s) : %s -> %s", target, a["name"], state)
            changed = True
        return changed

    def reset(self, target: str) -> None:
        """Process Claude mort : ses sous-agents encore en cours sont arretes."""
        changed = False
        for a in self._agents.get(target, {}).values():
            if a["state"] == RUNNING:
                self._finish(a, STOPPED)
                changed = True
        if changed:
            self._bump()

    # -- lecture --

    def snapshot(self) -> list[dict]:
        out = []
        for items in self._agents.values():
            for a in items.values():
                d = {k: v for k, v in a.items() if k != "last_seen"}
                if a["state"] == RUNNING and time.monotonic() - a["last_seen"] > STALE_AFTER:
                    d["state"] = UNKNOWN  # filet de securite : fin jamais vue
                out.append(d)
        out.sort(key=lambda a: a["started_at"], reverse=True)
        return out[:KEEP]

    async def wait(self, since: int, timeout: float) -> tuple[list[dict], int]:
        """(liste, version) des que version > since, ou au bout de `timeout` s."""
        if since > self.version:  # serveur redemarre : le client repart de la version actuelle
            return self.snapshot(), self.version
        if self.version == since:
            fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._waiters.add(fut)
            try:
                await asyncio.wait_for(fut, timeout)
            except asyncio.TimeoutError:
                pass
            finally:
                self._waiters.discard(fut)
        return self.snapshot(), self.version


AGENTS = AgentRegistry()
