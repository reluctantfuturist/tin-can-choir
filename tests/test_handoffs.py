"""Handoff size, full retrieval and the receipt boundary."""
import json

from choir.crew import AgentConfig
from choir.handoffs import reply_page
from choir.providers.base import parse_messages
from tests.test_bridge import BridgeCase
from tests.test_cli import run
from tests.test_delegation import DelegationCase


class Handoffs(BridgeCase):
    def cli(self, *args, agent="lead"):
        return run(*args, env={"CHOIR_HOME": str(self.crew.home), "CHOIR_AGENT": agent,
                               "CHOIR_TURN": ""})

    def test_large_batch_one_wake_and_full_retrieval_after_completion(self):
        ids = [self.store.send("helper", "lead", "界" * 1500 + str(i), kind="note").id
               for i in range(75)]
        self.assertEqual(self.bridge.run_until_quiet(), 1)
        request, = self.provider.calls
        tid = request.env["CHOIR_TURN"]
        self.assertIn("updates " + tid, request.prompt)
        self.assertLess(len(request.prompt.encode()), 12000)
        self.assertNotIn("界" * 121, request.prompt)
        found = []
        offset = 0
        while offset is not None:
            code, out, err = self.cli("updates", tid, "--offset", str(offset))
            self.assertEqual(code, 0, err)
            self.assertLess(len(out.encode()), 6200)
            page = json.loads(out)
            found.extend(r["id"] for r in page["updates"])
            offset = page["next_offset"]
        self.assertEqual(found, ids)
        self.assertIn("界" * 1500 + "74", self.cli("read", ids[-1])[1])
        self.assertNotEqual(self.cli("updates", tid, agent="helper")[0], 0)
        self.assertNotEqual(self.cli("updates", tid, "--offset", "-1")[0], 0)
        self.assertEqual(self.store.unread_count("lead"), 0)

    def test_text_only_leaves_whole_updates_for_next_turn(self):
        self.crew.agents["lead"] = AgentConfig("lead", "gateway", model="demo")
        texts = ["α" * 1850, "β" * 1850, "γ" * 1850, "z" * 9000]
        for body in texts:
            self.store.send("helper", "lead", body, kind="note")
        self.store.send("you", "lead", "new job")
        self.assertEqual(self.bridge.run_until_quiet(), 4)
        self.assertEqual([[m["body"] for m in parse_messages(req.prompt)]
                          for req in self.provider.calls],
                         [texts[:2], texts[2:3], texts[3:], ["new job"]])
        self.assertTrue(all("--offset" not in req.prompt for req in self.provider.calls))

    def test_failed_indexed_turn_does_not_lose_mail(self):
        msg = self.store.send("helper", "lead", "x" * 18500, kind="note")
        turn = self.store.claim_wake("lead")
        self.assertIn("updates " + turn.id, self.bridge._prompt("lead", turn.message_ids))
        self.store.fail_turn(turn.id, "crash", "interrupted")
        self.assertEqual(self.store.get(msg.id).state, "unread")
        self.assertEqual(self.store.claim_wake("lead").message_ids, [msg.id])

    def test_identical_briefs_are_separate_work(self):
        rows = [dict(id=str(i), sender="lead", parent="goal", kind="brief", body="test")
                for i in range(2)]
        self.assertEqual(reply_page(rows)["total"], 2)


class History(DelegationCase):
    def test_long_history_keeps_goal_and_previous_results_reachable(self):
        turn = self.store.claim_wake("lead")
        jobs = [self.store.send("lead", "helper", "check", parent=self.root.id) for _ in range(8)]
        self.store.complete_turn(turn.id, "waiting")
        results = []
        for job in jobs:
            results.append(self.store.reply(job.id, "helper", "x" * 3900 + job.id))
            turn = self.store.claim_wake("lead")
            prompt = self.bridge._prompt("lead", turn.message_ids)
            self.store.complete_turn(turn.id, "waiting")
        self.assertLess(len(prompt.encode()), 13000)
        self.assertIn("thread GOAL_ID --index", prompt)
        self.assertIn(self.root.id, prompt)
        env = {"CHOIR_HOME": str(self.crew.home), "CHOIR_AGENT": "lead", "CHOIR_TURN": ""}
        updates = json.loads(run("updates", turn.id, env=env)[1])
        self.assertEqual(updates["updates"][0]["goal"], self.root.id)
        index = json.loads(run("thread", self.root.id, "--index", env=env)[1])
        self.assertIn(results[0].id, {m["id"] for m in index["updates"]})
        self.assertIsNone(self.store.result_for(self.root.id))
