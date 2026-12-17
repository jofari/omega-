"""Routage de stdout (faux flux) : tours spontanes vs tour de Jonas. Lancer : python tests/test_spontaneous.py"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bridge  # noqa: E402

SID = "12345678-1234-1234-1234-123456789abc"


def delta(text):
    return {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}}


START = {"type": "stream_event", "event": {"type": "message_start"}}


def result(text=""):
    return {"type": "result", "result": text, "session_id": SID}


class FakeStdin:
    def __init__(self):
        self.data = b""

    def write(self, b):
        self.data += b

    async def drain(self):
        pass


def make(tmp):
    b = bridge.ClaudeBridge("T", True, "", lambda s: [], Path(tmp) / "s.json")
    reader = asyncio.StreamReader()
    proc = SimpleNamespace(stdout=reader, stdin=FakeStdin(), returncode=None, stderr=asyncio.StreamReader(),
                           kill=lambda: None, wait=None)
    p = bridge._Proc(proc=proc, resumed=False)
    p.reader_task = asyncio.create_task(b._reader(p))
    return b, p, reader


def feed(reader, *events):
    for e in events:
        reader.feed_data((json.dumps(e) + "\n").encode())


async def collect(b, p):
    return [s async for s in b._turn(p, b"x\n")]


async def main():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        # 1. tour spontane en veille -> tampon ; le tour de Jonas ne le voit pas
        b, p, r = make(tmp)
        feed(r, START, delta("Le sous-agent a fini. "), delta("Resultat pret."), result())
        await asyncio.sleep(0.05)
        assert [i["text"] for i in bridge.SPONTANEOUS.since(0)] == ["Le sous-agent a fini.", "Resultat pret."], bridge.SPONTANEOUS.since(0)
        n = bridge.SPONTANEOUS.seq
        task = asyncio.create_task(collect(b, p))
        await asyncio.sleep(0.05)
        feed(r, START, delta("Bonjour Jonas. "), delta("Ca va."), result())
        assert await task == ["Bonjour Jonas.", "Ca va."]
        assert bridge.SPONTANEOUS.seq == n

        # 2. tour spontane deja en cours quand Jonas parle : son result est ignore
        feed(r, START, delta("Spontane en cours. "))
        await asyncio.sleep(0.05)
        task = asyncio.create_task(collect(b, p))
        await asyncio.sleep(0.05)
        assert p.skip == 1
        feed(r, delta("suite."), result())          # fin du tour spontane
        feed(r, START, delta("Ta vraie reponse."), result())
        assert await task == ["Ta vraie reponse."]
        texts = [i["text"] for i in bridge.SPONTANEOUS.since(n)]
        assert texts == ["Spontane en cours.", "suite."], texts

        # 3. long-poll
        w = asyncio.create_task(bridge.SPONTANEOUS.wait(bridge.SPONTANEOUS.seq, 5))
        await asyncio.sleep(0.05)
        feed(r, START, delta("Autre. "), result())
        items, seq = await w
        assert [i["text"] for i in items] == ["Autre."] and seq == bridge.SPONTANEOUS.seq

        # 3b. heartbeat : tant que skip > 0, chaque evenement spontane remet le delai a zero
        feed(r, START, delta("Spontane long. "))
        await asyncio.sleep(0.05)
        old_timeout = bridge.CLAUDE_REPLY_TIMEOUT
        bridge.CLAUDE_REPLY_TIMEOUT = 0.3
        try:
            task = asyncio.create_task(collect(b, p))
            await asyncio.sleep(0.05)
            assert p.skip == 1
            for _ in range(4):                      # 0,8 s au total > delai de 0,3 s
                await asyncio.sleep(0.2)
                feed(r, delta("x. "))
            feed(r, result())
            feed(r, START, delta("Reponse tardive."), result())
            assert await task == ["Reponse tardive."]
        finally:
            bridge.CLAUDE_REPLY_TIMEOUT = old_timeout

        # 4. EOF pendant un tour -> erreur propre (le faux process n'a pas de wait)
        async def dead(*a, **k):
            return bridge.BridgeError("mort")
        b._death = dead
        task = asyncio.create_task(collect(b, p))
        await asyncio.sleep(0.05)
        r.feed_eof()
        try:
            await task
            raise AssertionError("attendu BridgeError")
        except bridge.BridgeError:
            pass
    print("OK")


asyncio.run(main())
