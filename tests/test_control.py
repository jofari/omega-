"""Tests de control.py (unittest). Aucune touche pressee, aucune fenetre ouverte : tout est mocke."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from omega import control


def _cmd(cid, phrases, action, label=None):
    return {"id": cid, "label": label or cid, "phrases": phrases, "action": action}


class ControlTestBase(unittest.TestCase):
    def setUp(self):
        control._last_media = None
        control._cache.clear()
        self.keys = []
        patches = [
            mock.patch.object(control, "_send_key", side_effect=self.keys.append),
            mock.patch.object(control, "_startfile"),
            mock.patch.object(control.time, "sleep"),
            mock.patch.object(control.sys, "platform", "win32"),
        ]
        self.mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.startfile = self.mocks[1]

    def run_exec(self, m):
        return asyncio.run(control.execute(m))

    def ids(self, text):
        m = control.match(text)
        return m.command_id if m else None


class TestMatching(ControlTestBase):
    def test_default_file_valid(self):
        cmds = control._load(control.COMMANDS_FILE)
        raw = json.loads(control.COMMANDS_FILE.read_text(encoding="utf-8"))["commands"]
        self.assertEqual(len(cmds), len(raw))

    def test_normalisation(self):
        self.assertEqual(self.ids("Omega, lance la musique s'il te plaît !"), "music_start")
        self.assertEqual(self.ids("JARVIS mets de la MUSIQUE stp"), "music_start")
        self.assertEqual(self.ids("Est-ce que tu peux mets pause merci"), "play_pause")
        self.assertEqual(self.ids("précédent"), "prev")

    def test_exact_phrases_all_match_own_command(self):
        for cmd in control._load(control.COMMANDS_FILE):
            for phrase in cmd.phrases:
                m = control.match(phrase)
                self.assertIsNotNone(m, phrase)
                self.assertEqual(m.command_id, cmd.id, phrase)

    def test_tolerance(self):
        self.assertEqual(self.ids("lance la musik"), "music_start")
        self.assertEqual(self.ids("monte le sont"), "vol_up")

    def test_no_confusion(self):
        self.assertEqual(self.ids("monte le son"), "vol_up")
        self.assertEqual(self.ids("baisse le son"), "vol_down")
        self.assertEqual(self.ids("suivant"), "next")
        self.assertEqual(self.ids("précédent"), "prev")
        self.assertEqual(self.ids("ouvre omega"), "open_omega")
        self.assertEqual(self.ids("ouvre arit"), "open_arit")
        self.assertEqual(self.ids("omega ouvre arit"), "open_arit")

    def test_out_of_list_is_none(self):
        for text in ("supprime le dossier ARIT", "lance un backtest sur BTC", "quelle heure est-il", "", "   ",
                     "omega", "s'il te plaît"):
            self.assertIsNone(control.match(text), text)

    def test_non_string(self):
        self.assertIsNone(control.match(None))

    def test_ambiguity(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.json"
            f.write_text(json.dumps({"commands": [
                _cmd("a", ["ouvre le projet alpha"], {"type": "launch", "target": "x"}),
                _cmd("b", ["ouvre le projet alpho"], {"type": "launch", "target": "y"}),
            ]}), encoding="utf-8")
            self.assertIsNone(control.match("ouvre le projet alpha", commands_file=f))

    def test_same_command_two_phrases_not_ambiguous(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.json"
            f.write_text(json.dumps({"commands": [
                _cmd("a", ["ouvre le projet alpha", "ouvre le projet alpho"], {"type": "launch", "target": "x"}),
            ]}), encoding="utf-8")
            m = control.match("ouvre le projet alpha", commands_file=f)
            self.assertEqual(m.command_id, "a")
            self.assertEqual(m.say, "a")  # say par defaut = label

    def test_missing_and_invalid_file(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(control.match("lance la musique", commands_file=Path(d) / "absent.json"))
            bad = Path(d) / "bad.json"
            bad.write_text("{pas du json", encoding="utf-8")
            self.assertIsNone(control.match("lance la musique", commands_file=bad))
            wrong = Path(d) / "wrong.json"
            wrong.write_text('{"commands": 3}', encoding="utf-8")
            self.assertIsNone(control.match("lance la musique", commands_file=wrong))

    def test_validation_ignores_bad_commands(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.json"
            f.write_text(json.dumps({"commands": [
                _cmd("evil", ["supprime tout"], {"type": "shell", "cmd": "del *"}),
                _cmd("nophrase", [], {"type": "undo"}),
                _cmd("badkey", ["fais un truc"], {"type": "media", "key": "power"}),
                _cmd("badrepeat", ["fais un autre truc"], {"type": "media", "key": "mute", "repeat": 99}),
                _cmd("ok", ["fais le muet"], {"type": "media", "key": "mute"}),
                "pas un dict",
            ]}), encoding="utf-8")
            self.assertEqual([c.id for c in control._load(f)], ["ok"])
            self.assertIsNone(control.match("supprime tout", commands_file=f))

    def test_reload_on_mtime_change(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.json"
            f.write_text(json.dumps({"commands": [_cmd("a", ["bonjour toi"], {"type": "undo"})]}), encoding="utf-8")
            self.assertEqual(control.match("bonjour toi", commands_file=f).command_id, "a")
            f.write_text(json.dumps({"commands": [_cmd("b", ["bonjour toi"], {"type": "undo"})]}), encoding="utf-8")
            import os
            st = f.stat()
            os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
            self.assertEqual(control.match("bonjour toi", commands_file=f).command_id, "b")


class TestExecute(ControlTestBase):
    def make(self, action, say="ok"):
        return control.Match("t", "T", "heard", 1.0, action, say)

    def test_media_repeat(self):
        say = self.run_exec(control.match("monte le son"))
        self.assertEqual(say, "Je monte le son.")
        self.assertEqual(self.keys, [control.MEDIA_VK["volume_up"]] * 5)

    def test_undo_volume(self):
        self.run_exec(control.match("monte le son"))
        self.keys.clear()
        self.run_exec(control.match("annule"))
        self.assertEqual(self.keys, [control.MEDIA_VK["volume_down"]] * 5)
        self.keys.clear()
        say = self.run_exec(control.match("annule"))  # pas d'undo d'undo
        self.assertEqual(say, "Je ne peux pas annuler ça.")
        self.assertEqual(self.keys, [])

    def test_undo_next_prev(self):
        self.run_exec(control.match("suivant"))
        self.keys.clear()
        self.run_exec(self.make({"type": "undo"}))
        self.assertEqual(self.keys, [control.MEDIA_VK["prev"]])

    def test_undo_without_history(self):
        self.assertEqual(self.run_exec(self.make({"type": "undo"})), "Je ne peux pas annuler ça.")
        self.assertEqual(self.keys, [])

    def test_undo_after_non_media(self):
        self.run_exec(control.match("monte le son"))
        self.run_exec(self.make({"type": "open_url", "url": "https://example.com"}))
        self.keys.clear()
        self.assertEqual(self.run_exec(self.make({"type": "undo"})), "Je ne peux pas annuler ça.")
        self.assertEqual(self.keys, [])

    def test_open_url_ok_and_refused(self):
        self.run_exec(self.make({"type": "open_url", "url": "https://music.youtube.com"}))
        self.startfile.assert_called_once_with("https://music.youtube.com")
        self.startfile.reset_mock()
        for url in ("ftp://exemple.com/x", "file:///C:/Windows/notepad.exe", "calc.exe"):
            with self.assertRaises(control.ControlError):
                self.run_exec(self.make({"type": "open_url", "url": url}))
        self.startfile.assert_not_called()

    def test_open_path(self):
        with tempfile.TemporaryDirectory() as d:
            self.run_exec(self.make({"type": "open_path", "path": d}))
            self.startfile.assert_called_once_with(d)
        with self.assertRaises(control.ControlError) as cm:
            self.run_exec(self.make({"type": "open_path", "path": r"C:\dossier\qui\nexiste\pas"}))
        self.assertIn("Dossier introuvable", str(cm.exception))

    def test_launch_and_oserror(self):
        self.run_exec(self.make({"type": "launch", "target": "msedge"}))
        self.startfile.assert_called_once_with("msedge")
        self.startfile.side_effect = OSError("introuvable")
        with self.assertRaises(control.ControlError):
            self.run_exec(self.make({"type": "launch", "target": "nimportequoi"}))

    def test_unknown_action_type(self):
        with self.assertRaises(control.ControlError):
            self.run_exec(self.make({"type": "shell", "cmd": "del *"}))

    def test_media_non_windows(self):
        with mock.patch.object(control.sys, "platform", "linux"):
            with self.assertRaises(control.ControlError):
                self.run_exec(self.make({"type": "media", "key": "mute"}))
        self.assertEqual(self.keys, [])

    def test_media_oserror(self):
        with mock.patch.object(control, "_send_key", side_effect=OSError("boom")):
            with self.assertRaises(control.ControlError):
                self.run_exec(self.make({"type": "media", "key": "mute"}))


if __name__ == "__main__":
    unittest.main()
