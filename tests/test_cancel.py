import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from choir import cancellation
from choir.bridge import Bridge
from choir.crew import init_home, parse_agent_spec
from choir.providers.claude import ClaudeProvider
from choir.store import ChoirError
from tests.test_cli import run


class Cancel(unittest.TestCase):
    def test_command_interrupts_real_cli_and_leaves_workspace_intact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            crew = init_home(root / "state", [parse_agent_spec("helper=claude")])
            store = crew.store()
            fake = root / "test-cli"
            ready = root / "started"
            fake.write_text(f"#!{sys.executable}\nimport pathlib, time\n"
                            f"pathlib.Path({str(ready)!r}).touch()\ntime.sleep(12)\n")
            fake.chmod(0o700)
            bridge = Bridge(crew, store, provider_factory=lambda a: ClaudeProvider(str(fake)))
            msg = store.send("you", "helper", "synthetic job")
            turn = store.claim_wake("helper", provider="claude")
            t = threading.Thread(target=bridge.run_turn, args=(crew.agents["helper"], turn))
            t.start()
            until = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < until:
                time.sleep(.05)
            self.assertTrue(ready.exists())
            env = dict(CHOIR_HOME=str(crew.home), CHOIR_AGENT="", CHOIR_TURN="")
            self.assertEqual(run("cancel", msg.id, env=env)[:2], (0, "cancel_requested\n"))
            t.join(6)
            self.assertFalse(t.is_alive())
            self.assertEqual(store.get_turn(turn.id).state, "cancelled", bridge.log)
            self.assertIn("cancelled", store.result_for(msg.id).body)
            self.assertEqual(run("cancel", msg.id, env=env)[:2], (0, "cancelled\n"))
            self.assertTrue(ready.exists())
            self.assertFalse(store.holds())

    def test_reading_another_brief_cannot_give_its_sender_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            crew = init_home(Path(tmp)/"state", [parse_agent_spec("helper=claude"),
                                                  parse_agent_spec("other=offline")])
            store = crew.store()
            first = store.send("you", "helper", "first")
            turn = store.claim_wake("helper", provider="claude")
            second = store.send("other", "helper", "second")
            self.assertTrue(store.pickup(second.id, "helper", turn.id))
            with self.assertRaises(ChoirError):
                cancellation.request(store,second.id,"other")
            cancellation.request(store,first.id,"you")
            self.assertTrue(cancellation.confirm(store,turn.id))
            self.assertEqual(store.get(second.id).state,"unread")
            self.assertEqual(store.claim_wake("helper").message_ids,[second.id])
