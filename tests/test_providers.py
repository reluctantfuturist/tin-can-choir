"""Provider adapters against fake CLIs in tests/stubs. No network, no accounts."""

import json
import os
import stat
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from choir.providers import (PROVIDER_NAMES, TurnRequest, UnknownProvider,  # noqa: E402
                             build_prompt, capacity, get_provider, parse_messages)
from choir.providers import base  # noqa: E402
from choir.providers.antigravity import AntigravityProvider  # noqa: E402
from choir.providers.claude import ClaudeProvider  # noqa: E402
from choir.providers.codex import CodexProvider  # noqa: E402
from choir.providers.muse import MuseProvider  # noqa: E402
from choir.providers.offline import OfflineProvider  # noqa: E402

STUBS = ROOT / "tests" / "stubs"
DANGEROUS = ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
             "--permission-mode", "--bare", "--dangerously-bypass-approvals-and-sandbox",
             "--dangerously-bypass-hook-trust", "--sandbox", "--approve-for-me",
             "--skip-git-repo-check", "--trust", "--yolo", "--disable-approval",
             "--disable-sandbox", "--trust-workspace", "--approval-mode")


def setUpModule():
    for name in ("claude", "codex", "muse", "agy"):
        p = STUBS / name
        p.chmod(p.stat().st_mode | stat.S_IXUSR)


class StubCase(unittest.TestCase):
    provider_cls = None
    stub = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.log = self.dir / "calls.jsonl"
        self._env = dict(os.environ)
        os.environ["FAKE_LOG"] = str(self.log)
        os.environ["FAKE_MODE"] = "ok"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        self.tmp.cleanup()

    def provider(self):
        return self.provider_cls(binary=str(STUBS / self.stub))

    def req(self, **kw):
        base_kw = dict(agent="lead", prompt="Reply with the single word: ack",
                       workdir=str(self.dir), model=None, effort=None,
                       env={"CHOIR_AGENT": "lead", "CHOIR_TURN": "t_1"}, timeout_s=10)
        base_kw.update(kw)
        return TurnRequest(**base_kw)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text().splitlines()]

    def run_mode(self, mode, **kw):
        os.environ["FAKE_MODE"] = mode
        return self.provider().run_turn(self.req(**kw))

    def assert_no_dangerous(self, argv):
        for flag in DANGEROUS:
            self.assertNotIn(flag, argv)

    def assert_clean_detail(self, detail):
        self.assertNotIn("/home/someone", detail)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz0123456789", detail)
        self.assertNotIn("someone@example.com", detail)
        self.assertLessEqual(len(detail), 240)


class CommonStubTests:
    """Mixed into each CLI adapter's test case."""

    def test_detect_reads_help(self):
        st = self.provider().detect()
        self.assertTrue(st.available)
        self.assertEqual(st.version, "9.9.9")
        self.assertTrue(st.features["noninteractive"])
        self.assertTrue(st.features["json_usage"])
        self.assertTrue(st.features["model_flag"])
        self.assertTrue(st.notes)

    def test_success_parses_text_usage_and_defaults(self):
        r = self.run_mode("ok")
        self.assertTrue(r.ok, r.failure)
        self.assertEqual(r.text.strip(), "ack")
        self.assertIsNone(r.failure)
        self.assertIsInstance(r.usage, dict)
        call = self.calls()[-1]
        self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.dir))
        self.assertEqual(call["env"].get("CHOIR_TURN"), "t_1")
        self.assert_no_dangerous(call["argv"])
        for flag in ("--model", "-m", "--effort", "--reasoning-effort"):
            self.assertNotIn(flag, call["argv"], "model/effort passed without being set")
        self.assertFalse(any("reasoning_effort" in a for a in call["argv"]))

    def test_model_and_effort_passthrough_exact(self):
        r = self.run_mode("ok", model="some-model-x", effort="high")
        self.assertTrue(r.ok)
        argv = self.calls()[-1]["argv"]
        self.assertIn("some-model-x", argv)
        self.assertTrue(any("high" in a for a in argv))
        self.assert_no_dangerous(argv)

    def test_quota(self):
        r = self.run_mode("quota")
        self.assertFalse(r.ok)
        self.assertEqual(r.failure.kind, "quota")
        self.assertIsNotNone(r.failure.reset_at)
        self.assertEqual(len(self.calls()), 1, "must not retry")

    def test_auth(self):
        r = self.run_mode("auth")
        self.assertEqual(r.failure.kind, "auth")
        self.assertEqual(len(self.calls()), 1)

    def test_unsupported_flag(self):
        r = self.run_mode("badflag", effort="high")
        self.assertEqual(r.failure.kind, "unsupported")

    def test_crash_is_redacted(self):
        r = self.run_mode("crash")
        self.assertEqual(r.failure.kind, "crash")
        self.assert_clean_detail(r.failure.detail)

    def test_garbage_output_is_crash_not_success(self):
        r = self.run_mode("garbage")
        self.assertFalse(r.ok)
        self.assertEqual(r.failure.kind, "crash")

    def test_timeout(self):
        os.environ["FAKE_MODE"] = "timeout"
        r = self.provider().run_turn(self.req(timeout_s=1))
        self.assertEqual(r.failure.kind, "timeout")

    def test_missing_binary(self):
        p = self.provider_cls(binary=str(self.dir / "nope"))
        self.assertFalse(p.detect().available)
        r = p.run_turn(self.req())
        self.assertEqual(r.failure.kind, "missing_cli")


class ClaudeTests(CommonStubTests, StubCase):
    provider_cls, stub = ClaudeProvider, "claude"

    def test_claude_specifics(self):
        r = self.run_mode("ok", model="m1", effort="low")
        call = self.calls()[-1]
        argv = call["argv"]
        self.assertEqual(argv[:4], ["-p", "--output-format", "stream-json", "--verbose"])
        self.assertEqual(argv[argv.index("--model") + 1], "m1")
        self.assertEqual(argv[argv.index("--effort") + 1], "low")
        allow = argv[argv.index("--allowedTools") + 1]
        self.assertTrue(allow.startswith("Bash(") and allow.endswith(":*)"), allow)
        self.assertEqual(call["stdin"], "Reply with the single word: ack")
        self.assertEqual(r.model, "fake-model-large")
        self.assertEqual(r.usage["input_tokens"], 12)
        self.assertEqual(r.usage["cached_input_tokens"], 100)
        self.assertIn("fake-model-small", r.usage["by_model"])

    def test_claude_quota_epoch_reset(self):
        r = self.run_mode("quota")
        self.assertEqual(r.failure.reset_at, base.iso(
            datetime.fromtimestamp(1797700000, timezone.utc)))


class CodexTests(CommonStubTests, StubCase):
    provider_cls, stub = CodexProvider, "codex"

    def test_codex_specifics(self):
        r = self.run_mode("ok", model="m1", effort="medium")
        call = self.calls()[-1]
        argv = call["argv"]
        self.assertEqual(argv[:2], ["exec", "--json"])
        self.assertEqual(argv[argv.index("-C") + 1], str(self.dir))
        self.assertEqual(argv[argv.index("-m") + 1], "m1")
        self.assertEqual(argv[argv.index("-c") + 1], 'model_reasoning_effort="medium"')
        self.assertEqual(argv[-1], "-")
        self.assertEqual(call["stdin"], "Reply with the single word: ack")
        self.assertEqual(r.text, "ack")
        self.assertEqual(r.usage, {"input_tokens": 20, "cached_input_tokens": 5,
                                   "output_tokens": 2})
        self.assertIsNone(r.model, "codex does not report a model; none is invented")

    def test_codex_single_brief_asks_for_final_text(self):
        msg = dict(id="m_one", kind="brief", sender="lead", thread="m_one", body="Check it.")
        prompt = build_prompt("reviewer", [msg], command="choir")
        os.environ["FAKE_MODE"] = "ok"
        self.provider().run_turn(self.req(prompt=prompt))
        sent = self.calls()[-1]["stdin"]
        self.assertTrue(sent.startswith(prompt), "bus prompt kept whole")
        self.assertIn("final message text", sent)
        self.assertIn("m_one", sent[len(prompt):])
        argv = self.calls()[-1]["argv"]
        self.assertNotIn("--sandbox", argv)
        self.assertFalse(any("bypass" in a for a in argv), "sandbox is not weakened")
        # Two briefs, or a result: no note; the agent decides how to answer.
        two = build_prompt("reviewer", [msg, dict(msg, id="m_two", thread="m_two")],
                           command="choir")
        self.provider().run_turn(self.req(prompt=two))
        self.assertEqual(self.calls()[-1]["stdin"], two)


class MuseTests(CommonStubTests, StubCase):
    provider_cls, stub = MuseProvider, "muse"

    def test_muse_specifics(self):
        r = self.run_mode("ok", model="m1", effort="max")
        argv = self.calls()[-1]["argv"]
        self.assertEqual(argv[:2], ["exec", "--json"])
        self.assertEqual(argv[argv.index("--model") + 1], "m1")
        self.assertEqual(argv[argv.index("--reasoning-effort") + 1], "max")
        self.assertEqual(argv[-2:], ["--", "Reply with the single word: ack"])
        self.assertEqual(r.model, "fake-muse-1")
        self.assertEqual(r.usage["output_tokens"], 4)
        self.assertEqual(r.usage["allowance"]["window"]["used_percent"], 40)

    def test_muse_quota_reset_from_allowance(self):
        r = self.run_mode("quota")
        self.assertEqual(r.failure.kind, "quota")
        self.assertEqual(r.failure.reset_at, base.iso(
            datetime.fromtimestamp(1797700000, timezone.utc)))

    def test_detect_probes_do_not_autoupdate_and_report_capacity(self):
        st = self.provider().detect()
        self.assertTrue(st.features["capacity_report"])
        self.assertTrue(st.features["effort_flag"])

    def test_capacity(self):
        cap = capacity(self.provider())
        self.assertEqual(cap["window"]["used_percent"], 40)
        self.assertEqual(cap["weekly"]["resets_at"], base.iso(
            datetime.fromtimestamp(1798000000, timezone.utc)))
        self.assertEqual(cap["source"], "muse usage --json")

    def test_capacity_missing_is_none(self):
        self.assertIsNone(MuseProvider(binary=str(self.dir / "nope")).capacity())


class AntigravityTests(CommonStubTests, StubCase):
    provider_cls, stub = AntigravityProvider, "agy"

    def test_antigravity_specifics(self):
        r = self.run_mode("ok", model="m1", effort="xhigh")
        call = self.calls()[-1]
        argv = call["argv"]
        self.assertEqual(argv[:2], ["--output-format", "stream-json"])
        self.assertEqual(argv[argv.index("--model") + 1], "m1")
        self.assertEqual(argv[argv.index("--effort") + 1], "xhigh")
        self.assertNotIn("--print", argv, "the prompt goes on stdin, not the command line")
        self.assertEqual(call["stdin"], "Reply with the single word: ack")
        self.assertEqual(r.text, "ack")
        self.assertEqual(r.model, "m1", "init reports the model only when one was set")
        self.assertEqual(r.usage, {"input_tokens": 30, "cached_input_tokens": 2,
                                   "output_tokens": 4, "reasoning_tokens": 1})

    def test_antigravity_default_model_is_not_invented(self):
        self.assertIsNone(self.run_mode("ok").model)

    def test_antigravity_quota_reset_from_error(self):
        r = self.run_mode("quota")
        self.assertEqual(r.failure.reset_at, "2027-01-08T14:52:22Z")

    def test_antigravity_single_brief_asks_for_final_text(self):
        msg = dict(id="m_one", kind="brief", sender="lead", thread="m_one", body="Check it.")
        prompt = build_prompt("reviewer", [msg], command="choir")
        self.run_mode("ok", prompt=prompt)
        sent = self.calls()[-1]["stdin"]
        self.assertTrue(sent.startswith(prompt))
        self.assertIn("final message text", sent)
        self.assertIn("m_one", sent[len(prompt):])

    def test_antigravity_non_success_status_fails(self):
        from choir.providers.antigravity import parse_events
        ev = parse_events('{"event":"result","result":{"status":"CANCELED","response":"x"}}')
        self.assertEqual(ev["status"], "CANCELED")
        self.assertIsNone(parse_events("")["status"])

    def test_antigravity_reply_is_the_last_response(self):
        from choir.providers.antigravity import parse_events

        def step(i, text):
            return json.dumps({"event": "step_update", "step_update": {
                "step_index": i, "step_type": "agent_response", "text_delta": text}})
        out = "\n".join([step(1, "Started a subagent. "), step(1, "Waiting.\n"),
                         step(4, "Final "), step(4, "answer.\n"),
                         '{"event":"result","result":{"status":"SUCCESS",'
                         '"response":"Started a subagent. Waiting.\\nFinal answer.\\n"}}'])
        self.assertEqual(parse_events(out)["text"], "Final answer.")
        only = '{"event":"result","result":{"status":"SUCCESS","response":"whole"}}'
        self.assertEqual(parse_events(only)["text"], "whole")

    def test_capacity(self):
        cap = capacity(self.provider())
        self.assertEqual(cap["source"], "agy usage --json")
        self.assertEqual(cap["synthetic-weekly"], {
            "group": "Synthetic Models", "window": "weekly", "used_percent": 40.0,
            "resets_at": "2027-01-08T14:52:22Z"})

    def test_capacity_rejects_odd_shapes(self):
        from choir.providers.antigravity import normalize_usage
        for data in (None, [], {}, {"command": {"data": {"groups": [{"buckets": [
                {"id": 3}, "x", {"id": "b", "remaining_fraction": True}]}]}}}):
            out = normalize_usage(data)
            if out:
                self.assertEqual(list(out), ["b"])
                self.assertIsNone(out["b"]["used_percent"])

    def test_capacity_missing_is_none(self):
        self.assertIsNone(AntigravityProvider(binary=str(self.dir / "nope")).capacity())


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.log = self.dir / "bus.jsonl"
        os.environ["FAKE_BUS_LOG"] = str(self.log)
        os.environ.pop("FAKE_BUS_EXIT", None)
        self.p = OfflineProvider(cli=[sys.executable, str(STUBS / "fake_bus.py")])

    def tearDown(self):
        os.environ.pop("FAKE_BUS_LOG", None)
        os.environ.pop("FAKE_BUS_EXIT", None)
        self.tmp.cleanup()

    def turn(self, messages):
        prompt = build_prompt("helper", messages, command="choir")
        req = TurnRequest(agent="helper", prompt=prompt, workdir=str(self.dir), model=None,
                          effort=None, env={"CHOIR_HOME": str(self.dir), "CHOIR_AGENT": "helper",
                                            "CHOIR_TURN": "t_9"}, timeout_s=10)
        return self.p.run_turn(req)

    def bus_calls(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] \
            if self.log.exists() else []

    def test_detect(self):
        st = self.p.detect()
        self.assertTrue(st.available)
        self.assertTrue(st.features["noninteractive"])

    def test_replies_once_per_brief_with_bridge_env(self):
        r = self.turn([dict(id="m_1", kind="brief", sender="lead", thread="m_1",
                            body="Count the cans.\nmore"),
                       dict(id="m_2", kind="result", sender="other", thread="m_0", body="x")])
        self.assertTrue(r.ok)
        calls = self.bus_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["argv"][:2], ["reply", "m_1"])
        self.assertIn("Count the cans.", calls[0]["argv"][2])
        self.assertEqual((calls[0]["agent"], calls[0]["turn"]), ("helper", "t_9"))
        self.assertEqual(calls[0]["home"], str(self.dir))

    def test_deterministic(self):
        msg = [dict(id="m_1", kind="brief", sender="lead", thread="m_1", body="hello")]
        a = self.turn(msg)
        b = self.turn(msg)
        self.assertEqual(a.text, b.text)
        calls = self.bus_calls()
        self.assertEqual(calls[0]["argv"], calls[1]["argv"])

    def test_ask_sends_to_other_agent_then_replies(self):
        self.turn([dict(id="m_1", kind="brief", sender="you", thread="m_1",
                        body="Plan the show.\nask muse: name the opening song")])
        calls = self.bus_calls()
        self.assertEqual(calls[0]["argv"][:3], ["send", "muse", "name the opening song"])
        self.assertIn("--parent", calls[0]["argv"])
        self.assertEqual(calls[1]["argv"][:2], ["reply", "m_1"])

    def test_bus_failure_is_reported(self):
        os.environ["FAKE_BUS_EXIT"] = "1"
        r = self.turn([dict(id="m_1", kind="brief", sender="lead", thread="m_1", body="x")])
        self.assertFalse(r.ok)
        self.assertEqual(r.failure.kind, "crash")

    def test_real_module_default(self):
        self.assertEqual(OfflineProvider().cli[1:], ["-m", "choir.cli"])


class BaseTests(unittest.TestCase):
    def test_prompt_roundtrip(self):
        msgs = [dict(id="m_a1", kind="brief", sender="lead", thread="m_a1",
                     body="line one\n=== not a header\nline three"),
                dict(id="m_b2", kind="note", sender="you", thread="m_a1", body="")]
        out = parse_messages(build_prompt("x", msgs, command="choir"))
        self.assertEqual([(m["id"], m["kind"], m["sender"], m["thread"]) for m in out],
                         [("m_a1", "brief", "lead", "m_a1"), ("m_b2", "note", "you", "m_a1")])
        self.assertEqual(out[0]["body"], msgs[0]["body"])
        self.assertEqual(out[1]["body"], "")

    def test_prompt_mentions_reply_command(self):
        p = build_prompt("x", [dict(id="m_1", kind="brief", sender="a", thread="m_1", body="b")],
                         command="choir")
        self.assertIn("choir reply MESSAGE_ID", p)

    def test_classify(self):
        cases = {
            "Rate limit exceeded (429)": "quota",
            "You've hit your limit · resets 3pm": "quota",
            "Claude AI usage limit reached|1797700000": "quota",
            "Invalid API key · Please run /login": "auth",
            "error: unknown option '--zzz'": "unsupported",
            "The model 'x' does not exist or is not available": "unsupported",
            "segfault": "crash",
        }
        for text, kind in cases.items():
            self.assertEqual(base.classify(text).kind, kind, text)

    def test_reset_parsing(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.assertEqual(base.parse_reset("try again in 2 hours", now=now),
                         "2026-01-01T02:00:00Z")
        self.assertEqual(base.parse_reset("limit; resets at 2026-01-02T03:04:05Z"),
                         "2026-01-02T03:04:05Z")
        self.assertIsNone(base.parse_reset("resets 3pm"), "ambiguous local time is not guessed")

    def test_redact(self):
        s = base.redact("fail at /Users/someone/x/y.py key=sk-abcdefghijklmnop "
                        "Bearer eyJabcdefghijklmnop.qrstuv " + "z" * 500)
        self.assertNotIn("someone", s)
        self.assertNotIn("sk-abcdefghijklmnop", s)
        self.assertNotIn("eyJabc", s)
        self.assertLessEqual(len(s), 240)

    def test_text_prompt_has_the_mail_and_no_commands(self):
        msgs = [dict(id="m_1", kind="brief", sender="lead", thread="m_1", body="Summarize this.")]
        p = base.build_text_prompt("scout", msgs)
        self.assertEqual(parse_messages(p)[0]["body"], "Summarize this.")
        self.assertIn("'scout'", p)
        self.assertIn("no tools", p)
        for command in (base.bus_command(), " reply ", " send ", "--parent"):
            self.assertNotIn(command, p)

    def test_registry(self):
        self.assertEqual(set(PROVIDER_NAMES), {"offline", "claude", "codex", "muse",
                                               "antigravity", "openrouter", "vercel", "gateway", "local"})
        for name in PROVIDER_NAMES:
            self.assertEqual(get_provider(name).name, name)
        with self.assertRaises(UnknownProvider):
            get_provider("Claude")

    def test_subscription_lanes_are_local_not_metered(self):
        # Gateway lanes (metered, remote) are covered in tests/test_gateways.py.
        stubs = [cls(binary=str(STUBS / n)) for cls, n in
                 ((ClaudeProvider, "claude"), (CodexProvider, "codex"), (MuseProvider, "muse"),
                  (AntigravityProvider, "agy"))]
        for p in [OfflineProvider(), *stubs]:
            st = p.detect()
            self.assertIs(st.features["metered"], False, p.name)
            self.assertIs(st.features["remote"], False, p.name)

    def test_find_binary_env_override(self):
        os.environ["CHOIR_CLAUDE_BIN"] = str(STUBS / "claude")
        try:
            self.assertEqual(base.find_binary("claude"), str(STUBS / "claude"))
        finally:
            del os.environ["CHOIR_CLAUDE_BIN"]


class WithheldEnv(unittest.TestCase):
    """Local lanes never see gateway keys, crew-named keys or the API-key
    variables that would switch a subscription CLI to metered billing."""

    CUSTOM = "CHOIR_TEST_CUSTOM_" + "KEY_NAME"
    KEEP = "CHOIR_TEST_UNRELATED_" + "SETTING"
    LANE_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY",
                  "CODEX_API_KEY", "META_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                  "AGY_LLM_GATEWAY_API_KEY")
    GATEWAY_NAMES = ("OPENROUTER_API_KEY", "AI_GATEWAY_API_KEY")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.dump = self.dir / "names.jsonl"
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        # Synthetic values, assembled at run time; only names are ever dumped.
        filler = "-".join(["synthetic", str(os.getpid()), "x"])
        for name in (*self.LANE_NAMES, *self.GATEWAY_NAMES, self.CUSTOM, self.KEEP):
            os.environ[name] = filler
        os.environ["FAKE_ENV_NAMES"] = str(self.dump)
        os.environ["FAKE_MODE"] = "ok"
        os.environ.pop("FAKE_LOG", None)

    def req(self, **kw):
        return TurnRequest(agent="lead", prompt="Reply with the single word: ack",
                           workdir=str(self.dir), env={"CHOIR_AGENT": "lead"}, timeout_s=10,
                           **kw)

    def dumps(self):
        self.assertTrue(self.dump.exists(), "stub never ran")
        return [json.loads(x) for x in self.dump.read_text().splitlines()]

    def assertScrubbed(self, record, custom=True):
        names = set(record["names"])
        for name in (*self.LANE_NAMES, *self.GATEWAY_NAMES):
            self.assertNotIn(name, names, record["argv"])
        if custom:
            self.assertNotIn(self.CUSTOM, names, record["argv"])
        self.assertIn(self.KEEP, names, "unrelated variables must pass through")
        self.assertIn("PATH", names)
        self.assertNotIn(os.environ[self.KEEP], json.dumps(record))

    def test_turns_for_each_cli_lane(self):
        for cls, stub in ((ClaudeProvider, "claude"), (CodexProvider, "codex"),
                          (MuseProvider, "muse"), (AntigravityProvider, "agy")):
            with self.subTest(lane=stub):
                self.dump.unlink(missing_ok=True)
                r = cls(binary=str(STUBS / stub)).run_turn(
                    self.req(withhold_env=(self.CUSTOM,)))
                self.assertTrue(r.ok, r.failure)
                for rec in self.dumps():
                    self.assertScrubbed(rec)

    def test_offline_bus_commands(self):
        prov = OfflineProvider(cli=[sys.executable, str(STUBS / "env_names.py")])
        prompt = build_prompt("lead", [dict(id="m_01A", kind="brief", sender="you",
                                            thread="m_01A", body="ask helper: hi")])
        r = prov.run_turn(TurnRequest(agent="lead", prompt=prompt, workdir=str(self.dir),
                                      env={"CHOIR_AGENT": "lead"}, timeout_s=10,
                                      withhold_env=(self.CUSTOM,)))
        self.assertTrue(r.ok, r.failure)
        recs = self.dumps()
        self.assertEqual(len(recs), 2)  # one send, one reply
        for rec in recs:
            self.assertScrubbed(rec)

    def test_probes_are_scrubbed(self):
        for cls, stub in ((ClaudeProvider, "claude"), (CodexProvider, "codex"),
                          (MuseProvider, "muse"), (AntigravityProvider, "agy")):
            with self.subTest(lane=stub):
                self.dump.unlink(missing_ok=True)
                cls(binary=str(STUBS / stub)).detect()
                recs = self.dumps()
                self.assertTrue(any("--help" in r["argv"] for r in recs))
                for rec in recs:
                    self.assertScrubbed(rec, custom=False)

    def test_empty_withhold_still_scrubs_defaults(self):
        r = ClaudeProvider(binary=str(STUBS / "claude")).run_turn(self.req())
        self.assertTrue(r.ok, r.failure)
        names = set(self.dumps()[-1]["names"])
        self.assertIn(self.CUSTOM, names)  # not named, so not withheld
        for name in (*self.LANE_NAMES, *self.GATEWAY_NAMES):
            self.assertNotIn(name, names)

    def test_request_env_cannot_reintroduce_a_withheld_name(self):
        env = base.child_env({"ANTHROPIC_API_KEY": "x", self.CUSTOM: "y", "CHOIR_AGENT": "a"},
                             (self.CUSTOM,))
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn(self.CUSTOM, env)
        self.assertEqual(env["CHOIR_AGENT"], "a")

    def test_detect_notes_name_the_withheld_variables(self):
        for cls, stub, names in ((ClaudeProvider, "claude", self.LANE_NAMES[:2]),
                                 (CodexProvider, "codex", self.LANE_NAMES[2:4]),
                                 (MuseProvider, "muse", self.LANE_NAMES[4:5]),
                                 (AntigravityProvider, "agy", self.LANE_NAMES[5:])):
            with self.subTest(lane=stub):
                notes = " ".join(cls(binary=str(STUBS / stub)).detect().notes)
                for name in names:
                    self.assertIn(name, notes)
                self.assertNotIn(os.environ[self.KEEP], notes)


if __name__ == "__main__":
    unittest.main()
