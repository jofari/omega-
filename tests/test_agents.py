"""Registre des sous-agents (faux evenements stdout). Lancer : python -m tests.test_agents"""

import asyncio

from omega.agents import STALE_AFTER, AgentRegistry


def launch(tid, desc, bg=True):
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "Je lance."},
        {"type": "tool_use", "id": tid, "name": "Agent",
         "input": {"description": desc, "model": "sonnet", "run_in_background": bg, "prompt": "..."}}]}}


def launched(tid, agent_id):
    text = ("Async agent launched successfully.\nagentId: %s (internal ID)\nThe agent is working in the background." % agent_id)
    return {"type": "user", "message": {"role": "user", "content": [
        {"tool_use_id": tid, "type": "tool_result", "content": [{"type": "text", "text": text}]}]},
        "tool_use_result": {"isAsync": True, "status": "async_launched", "agentId": agent_id}}


def notif(agent_id, tid, status):
    text = ("<task-notification>\n<task-id>%s</task-id>\n<tool-use-id>%s</tool-use-id>\n"
            "<status>%s</status>\n<summary>Agent finished</summary>\n</task-notification>" % (agent_id, tid, status))
    return {"type": "user", "message": {"role": "user", "content": text}}


def states(reg):
    return {a["name"]: a["state"] for a in reg.snapshot()}


async def main():
    r = AgentRegistry()
    v0 = r.version
    r.observe("PC", launch("toolu_1", "Cherche A"))
    r.observe("PC", launch("toolu_2", "Cherche B"))
    assert r.version == v0 + 2 and states(r) == {"Cherche A": "running", "Cherche B": "running"}
    a = [x for x in r.snapshot() if x["id"] == "toolu_1"][0]
    assert a["model"] == "sonnet" and a["started_at"].endswith("+00:00") and a["ended_at"] is None

    r.observe("PC", launched("toolu_1", "aaa111"))
    r.observe("PC", launched("toolu_2", "bbb222"))
    assert set(states(r).values()) == {"running"}  # le resultat immediat ne termine pas

    r.observe("PC", notif("aaa111", "toolu_1", "completed"))
    r.observe("PC", notif("bbb222", "toolu_2", "stopped"))
    assert states(r) == {"Cherche A": "completed", "Cherche B": "stopped"}
    assert all(x["ended_at"] for x in r.snapshot())
    v = r.version
    r.observe("PC", notif("aaa111", "toolu_1", "failed"))  # doublon : deja termine, rien ne bouge
    assert r.version == v and states(r)["Cherche A"] == "completed"

    # notification en liste de blocs text, id retrouve par task-id seul ; statut failed
    r.observe("VPS", launch("toolu_3", "Tache C"))
    r.observe("VPS", launched("toolu_3", "ccc333"))
    n = notif("ccc333", "", "failed")
    n["message"]["content"] = [{"type": "text", "text": n["message"]["content"]}]
    r.observe("VPS", n)
    assert [x for x in r.snapshot() if x["name"] == "Tache C"][0]["state"] == "failed"

    # agent au premier plan : le tool_result est la fin ; Task accepte ; erreur -> failed
    fg = launch("toolu_4", "Direct", bg=False)
    fg["message"]["content"][1]["name"] = "Task"
    r.observe("PC", fg)
    r.observe("PC", {"type": "user", "message": {"content": [
        {"tool_use_id": "toolu_4", "type": "tool_result", "content": "fini", "is_error": False}]}})
    assert states(r)["Direct"] == "completed"

    # evenements inconnus ou mal formes : ignores, version inchangee
    v = r.version
    for junk in ({}, {"type": "assistant"}, {"type": "user", "message": "x"}, {"type": "result"},
                 {"type": "assistant", "message": {"content": [None, 3, {"type": "tool_use", "name": "Agent"}]}},
                 {"type": "user", "message": {"content": "<task-notification><status>zzz</status>"}},
                 notif("inconnu", "toolu_zzz", "completed"), {"type": "user", "message": {"content": [{"type": "tool_result"}]}}):
        r.observe("PC", junk)
    assert r.version == v

    # process mort : les agents en cours passent a « arrete »
    r.observe("PC", launch("toolu_5", "Orphelin"))
    r.reset("PC")
    assert states(r)["Orphelin"] == "stopped"

    # on garde les 10 derniers
    for i in range(15):
        r.observe("PC", launch("t%d" % i, "N%d" % i))
    assert len(r.snapshot()) == 10

    # long-poll : reveil sur changement, timeout sinon, version future -> reprise
    task = asyncio.create_task(r.wait(r.version, 5))
    await asyncio.sleep(0.05)
    r.observe("PC", launch("late", "Tardif"))
    _, ver = await asyncio.wait_for(task, 1)
    assert ver == r.version
    assert (await r.wait(r.version, 0.05))[1] == r.version
    assert (await r.wait(r.version + 50, 0.05))[1] == r.version
    # flux stdout REEL de `claude -p --output-format stream-json` (capture du 17/12, ids raccourcis)
    real = [
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_R1", "name": "Agent",
            "input": {"description": "Reply ok", "prompt": "reply just ok", "model": "haiku", "run_in_background": True}}]}},
        {"type": "system", "subtype": "task_started", "task_id": "a598e06c", "tool_use_id": "toolu_R1",
         "description": "Reply ok", "is_backgrounded": True, "task_type": "local_agent"},
        launched("toolu_R1", "a598e06c"),
        {"type": "assistant", "parent_tool_use_id": "toolu_R1", "agent_id": "a598e06c",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}},
        {"type": "system", "subtype": "task_updated", "task_id": "a598e06c", "patch": {"status": "completed", "end_time": 1}},
        {"type": "system", "subtype": "task_notification", "task_id": "a598e06c", "tool_use_id": "toolu_R1",
         "status": "completed", "summary": "ok", "output_file": "x"},
    ]
    rr = AgentRegistry()
    for ev in real[:3]:
        rr.observe("PC", ev)
    assert states(rr) == {"Reply ok": "running"}
    v = rr.version
    for ev in real[3:]:
        rr.observe("PC", ev)
    assert states(rr) == {"Reply ok": "completed"} and rr.version == v + 1  # une seule transition
    assert rr.snapshot()[0]["ended_at"] and "last_seen" not in rr.snapshot()[0]
    # notification seule (sans task_started) : retrouve par tool_use_id
    r3 = AgentRegistry()
    r3.observe("PC", launch("toolu_R2", "Seul"))
    r3.observe("PC", dict(real[5], task_id="zzz", tool_use_id="toolu_R2", status="failed"))
    assert states(r3) == {"Seul": "failed"}

    # filet de securite : « en cours » depuis plus de 30 min sans nouvelle -> « inconnu »
    r4 = AgentRegistry()
    r4.observe("PC", launch("toolu_old", "Vieux"))
    r4._agents["PC"]["toolu_old"]["last_seen"] -= STALE_AFTER + 1
    assert states(r4) == {"Vieux": "unknown"}
    r4.observe("PC", {"type": "assistant", "parent_tool_use_id": "toolu_old", "message": {"content": []}})
    assert states(r4) == {"Vieux": "running"}  # de l'activite le remet en cours
    print("test_agents OK")


if __name__ == "__main__":
    asyncio.run(main())
