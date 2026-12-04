from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_DNS, uuid5
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from agent.voice.human_review import reviewed_record, write_human_record
from battery.audio.pcm import PCM
from battery.scenario import load_scenario
from reports.records import audio_path, read_calls
from runner.budget import BudgetExceeded, ceiling
from runner.calls import text_call


MDNS_FIXTURE = str(uuid5(NAMESPACE_DNS, "ice-fixture.example.invalid"))

try:
    PIPECAT_INSTALLED = version("pipecat-ai") == "1.16.0"
except PackageNotFoundError:
    PIPECAT_INSTALLED = False


@unittest.skipUnless(PIPECAT_INSTALLED, "requires the pinned Pipecat WebRTC environment")
class VoiceServerProtocolTests(unittest.TestCase):
    def test_agent_trace_preserves_generated_text_and_different_tts_input(self):
        import asyncio
        from agent.voice.core import VoiceEvent
        from agent.voice.server import BrowserSession

        async def check():
            config = Mock(live=False, human_scenario=None, serial_scenario=None, g1=False, trace_identity={}, subject="C001")
            session = BrowserSession(config=config, fixture=None, session_id="tts-text-test")
            raw = "Your debit card ending in 2001 is blocked."
            spoken = "Your debit card ending in two zero zero one is blocked."
            unchanged = "Please confirm the card ending in two zero zero one."
            session.pipeline = Mock(events=Mock(get=AsyncMock(side_effect=[
                VoiceEvent("agent_text", 10, turn_id=1, text=raw, tts_text=spoken),
                VoiceEvent("agent_text", 20, turn_id=2, text=unchanged),
            ])))
            with self.assertRaises(StopAsyncIteration):
                await session._send_events()
            formatted, unformatted = [r for r in session.audit if r["kind"] == "agent_text"]
            self.assertEqual((formatted["text"], formatted["tts_text"]), (raw, spoken))
            self.assertEqual(unformatted["text"], unchanged)
            self.assertNotIn("tts_text", unformatted)

        asyncio.run(check())

    def test_resend_repeats_the_private_message_and_acks_each_delivery_once(self):
        import asyncio
        from agent import Agent, ScriptedModel
        from agent.voice.server import BrowserSession, _BrowserBank
        from runner.calls import simulation_bank_options

        async def check():
            with TemporaryDirectory() as out:
                server = Mock(live=False, human_scenario=None, serial_scenario=None, g1=False,
                              trace_identity={}, subject="C011")
                session = BrowserSession(config=server, fixture=None, session_id="phone-test")
                options = simulation_bank_options({"calling_from":"registered", "subject":"C011", "id":"phone-test"})
                notify_phone = Mock()
                bank = _BrowserBank(**options, notify_phone=notify_phone)
                session.bank, session.ready, session.connection = bank, True, Mock()
                try:
                    agent = Agent(ScriptedModel([]), bank)
                    self.assertNotIn(options["caller_number"], json.dumps(agent.messages))
                    self.assertFalse(bank.invoke("send_otp", {})["ok"])
                    session._deliver_phone()
                    session.connection.send_app_message.assert_not_called()
                    await session._on_message({"type":"phone_message_shown", "issue":1, "delivery_id":1})
                    self.assertFalse(session.phone_shown)
                    self.assertTrue(bank.invoke("verify_identity", {"full_name":"","mobile_last4":"",
                                                  "date_of_birth":"1988-12-04"})["ok"])
                    self.assertEqual(bank.invoke("unblock_card", {"card_id":"7011"})["code"], "otp_required")
                    with patch("bank.bank.otp_code", return_value="001735"):
                        for _ in range(2):
                            self.assertEqual(bank.invoke("send_otp", {}), {"ok":True, "code":"sent"})
                    self.assertEqual(notify_phone.call_count, 2)
                    session._deliver_phone()
                    session._deliver_phone()
                    self.assertEqual(session.connection.send_app_message.call_args_list, [call({
                        "type":"phone_message", "issue":1, "delivery_id":delivery_id,
                        "text":bank.phone_messages[0]["text"]}) for delivery_id in (1, 2)])
                    for issue, delivery_id in ((2, 1), (1, True), (1, 3), (1, 1), (1, 1), (1, 2), (1, 2)):
                        await session._on_message({"type":"phone_message_shown", "issue":issue, "delivery_id":delivery_id})
                    self.assertEqual([(r["issue"], r["delivery_id"]) for r in session.audit
                                      if r["kind"] == "phone_message_shown"], [(1, 1), (1, 2)])
                    self.assertNotIn("001735", json.dumps([bank.audit,session.audit,agent.messages]))
                finally:
                    bank.close()
        asyncio.run(check())

    def test_offer_only_keeps_same_host_udp_candidates(self):
        from aiohttp.web import HTTPBadRequest
        from agent.voice.server import _local_sdp

        audio = "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\nc=IN IP4 198.51.100.2\r\n"
        data = "m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"
        rejected = "a=candidate:X 1 udp 1 198.51.100.2 5000 typ host\r\n"
        relay = "a=candidate:Y 1 udp 1 127.0.0.1 5001 typ relay\r\n"
        local = "a=candidate:Z 1 udp 1 127.0.0.1 5002 typ host\r\n"
        sdp = _local_sdp(audio + rejected + relay + local + data, {"127.0.0.1"})
        self.assertIn(local, sdp)
        self.assertIn("c=IN IP4 0.0.0.0", sdp)
        self.assertNotIn("198.51.100.2", sdp)
        self.assertNotIn("typ relay", sdp)
        with self.assertRaises(HTTPBadRequest):
            _local_sdp(audio + rejected + data, {"127.0.0.1"})
        with self.assertRaises(HTTPBadRequest):
            _local_sdp(audio + local, {"127.0.0.1"})

    def test_obfuscated_browser_candidates_stay_on_this_machine(self):
        from aiohttp.web import HTTPBadRequest
        from agent.voice.server import _local_sdp

        offer = (
            "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
            f"a=candidate:123 1 udp 1 {MDNS_FIXTURE}.local 52100 typ host\r\n"
            "m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"
        )
        own = {"127.0.0.1", "192.0.2.1"}
        with self.assertRaises(HTTPBadRequest):
            _local_sdp(offer, own)
        transformed = _local_sdp(offer, own, browser_offer=True)
        candidates = [line.split()[4] for line in transformed.splitlines() if line.startswith("a=candidate:")]
        self.assertEqual(set(candidates), own)
        self.assertNotIn(".local", transformed)

    def test_candidate_diagnostics_contain_counts_without_addresses(self):
        from agent.voice.server import _local_sdp

        offer = (
            "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
            "a=candidate:first 1 udp 1 127.0.0.1 5000 typ host\r\n"
            "a=candidate:another 1 udp 1 192.0.2.10 5001 typ host\r\n"
            f"a=candidate:mdns 1 udp 1 {MDNS_FIXTURE}.local 5002 typ host\r\n"
            "a=candidate:unowned 1 udp 1 198.51.100.2 5003 typ host\r\n"
            "a=candidate:invalid 1 udp 1 192.0.2.10 65536 typ host\r\n"
            "a=candidate:nonmux 2 udp 1 192.0.2.10 5003 typ host\r\n"
            "m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n"
        )
        summary = {}
        sanitized = _local_sdp(offer, {"127.0.0.1", "192.0.2.10"}, browser_offer=True, candidate_counts=summary)
        self.assertEqual(summary, {"loopback_host":1, "non_loopback_host":1, "obfuscated_host":1,
                                   "discarded_nonlocal":1, "discarded_format":2, "surviving":4})
        for removed in (".local", "198.51.100.2", "65536", "nonmux"):
            self.assertNotIn(removed, sanitized)

    @patch("agent.voice.server.perf_counter", return_value=4.0)
    def test_ack_requires_matching_ended_turn_and_decoded_signal(self, _clock):
        from agent.voice.server import _Playback
        from agent.voice.webrtc_media import RenderReference
        from battery.audio.pcm import SignalBounds

        reply = _Playback(turn_id=3, started=2.5, text="Complete", samples=30000,
                          source_signal=SignalBounds(9600, 24000, 12000),
                          render=RenderReference(600, 250, 500, [100, 100, 0, 100, 100, 100]))
        measured = {"turn_id": 3, "complete": True, "observed_audio_ms": 1110,
                    "observed_signal_span_ms": 600, "active_audio_ms": 500, "observed_tail_ms": 510,
                    "proof_id":reply.proof_id, "observed_activity_regions_ms":[100, 100, 0, 100, 100, 100],
                    "observed_render_gaps_ms":[]}
        self.assertFalse(reply.accepts(measured))
        reply.ended = True
        self.assertFalse(reply.accepts({**measured, "turn_id": 9}))
        self.assertFalse(reply.accepts({**measured, "observed_signal_span_ms": 200}))
        self.assertFalse(reply.accepts({**measured, "active_audio_ms": 0}))
        self.assertFalse(reply.accepts({**measured, "proof_id":"a" * 32}))
        self.assertFalse(reply.accepts({**measured, "observed_activity_regions_ms":[100, 100, 100, 100, 0, 100]}))
        self.assertFalse(reply.accepts({**measured, "observed_audio_ms": 750, "observed_tail_ms": 150}))
        self.assertFalse(reply.accepts({**measured, "observed_audio_ms": float("inf")}))
        self.assertTrue(reply.accepts(measured))
        reply.started = 3.9
        self.assertFalse(reply.accepts(measured))
        self.assertTrue(reply.accepts(measured, check_wall=False))

    def test_interrupted_turn_diagnostic_is_bound_and_consumed_once(self):
        from agent.voice.server import BrowserSession

        config = Mock(live=False, human_scenario=None, serial_scenario=None, g1=False, trace_identity={}, subject="C011")
        session = BrowserSession(config=config, fixture=None, session_id="interrupted-test")
        session.interrupted_reference = (2, True)
        check = {"reason":"interrupted", "challenge_received":True, "span_ms":250, "output_clock_ms":5000,
                 "render_continuous":True, "observed_activity_regions_ms":[100, 80, 30]}
        session._record_playout_check({**check, "turn_id":1})
        session._record_playout_check({**check, "turn_id":2})
        session._record_playout_check({**check, "turn_id":2})
        self.assertIsNone(session.playback)
        self.assertIsNone(session.interrupted_reference)
        diagnostic, = [r for r in session.audit if r["kind"] == "playout_check"]
        self.assertEqual((diagnostic["turn_id"], diagnostic["has_reference"], diagnostic["span_ms"]), (2, True, 250))
        self.assertEqual(diagnostic["observed_activity_regions_ms"], [100, 80, 30])
        self.assertTrue(diagnostic["challenge_received"])
        self.assertFalse(any(r["kind"] == "assistant_played" for r in session.audit))


@unittest.skipUnless(PIPECAT_INSTALLED, "requires the pinned Pipecat WebRTC environment")
class VoiceBudgetPreflightTests(unittest.IsolatedAsyncioTestCase):
    async def test_g1_offer_matches_displayed_case_and_line_before_admission(self):
        from aiohttp import web
        from agent.voice.server import CASES, VoiceServer

        def request(**fields):
            body = {"type": "offer", "sdp": "unused"} | fields
            return Mock(headers={"Origin": "http://127.0.0.1:3000"}, content_type="application/json",
                        json=AsyncMock(return_value=body))

        decision = {"code_spoken": False, "smokes": 10, "source_sha256": "a" * 64}
        ledger = Mock()
        with patch("agent.voice.server._git_identity", return_value={}):
            for case, subject in CASES.items():
                line = "other" if case == "contact" else "registered"
                server = VoiceServer(port=8765, live=True, g1=True, subject=subject, ledger=ledger, readback_decision=decision)
                advertised = json.loads((await server.health(None)).text)["g1_assignment"]
                self.assertEqual(advertised, {"case": case, "calling_from": line})
                for fields in ({}, {"g1_case": case}, {"calling_from": line},
                               {"g1_case": case, "calling_from": "registered" if line == "other" else "other"},
                               {"g1_case": "installments" if case == "cards" else "cards", "calling_from": line}):
                    with self.subTest(case=case, fields=fields), self.assertRaises(web.HTTPPreconditionFailed):
                        await server.offer(request(**fields))
                # The independent microphone connection gate follows the assignment check.
                with self.assertRaisesRegex(web.HTTPBadRequest, "Bad Request") as absent_relay:
                    await server.offer(request(g1_case=case, calling_from=line))
                self.assertIn("relay", absent_relay.exception.text)
                with self.assertRaises(web.HTTPBadRequest) as no_charge_check:
                    await server.check(request())
                self.assertIn("relay", no_charge_check.exception.text)
                self.assertFalse(server.sessions)
            ordinary = VoiceServer(port=8765, live=True, ledger=ledger)
            self.assertNotIn("g1_assignment", json.loads((await ordinary.health(None)).text))
            with self.assertRaises(web.HTTPPreconditionFailed):
                await ordinary.offer(request(g1_case="contact", calling_from="other"))
            with self.assertRaises(web.HTTPBadRequest) as manual_line:
                await ordinary.offer(request(calling_from="other"))
            self.assertIn("relay", manual_line.exception.text)
        ledger.reserve.assert_not_called()

    def readback_session(self):
        from agent import Agent, ScriptedModel
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS
        from agent.voice.server import BrowserSession, _BrowserBank
        from runner.calls import simulation_bank_options

        out = self.enterContext(TemporaryDirectory())
        config = Mock(live=True, g1=True, serial_scenario=None, human_scenario=None, trace_identity={},
                      subject="C001", trace_dir=Path(out), sessions={})
        session = BrowserSession(config=config, fixture=None, session_id="proof-test")
        bank = _BrowserBank(notify_phone=Mock(), **simulation_bank_options({
            "id":"proof-test", "subject":"C001", "calling_from":"registered"}))
        session.bank, session.before = bank, bank.snapshot()
        session.pipeline = VoicePipeline(Agent(ScriptedModel([]), bank), FakeSTT(), FakeTTS())
        session.outbound = Mock(failure=None, reference=AsyncMock(return_value=None))
        self.assertTrue(bank.invoke("verify_identity", {"full_name":"", "mobile_last4":"",
                                                       "date_of_birth":"1993-04-17"})["ok"])
        return session

    async def test_reference_stays_on_server_and_audit_keeps_both_measurements(self):
        from agent.voice.core import VoiceEvent
        from agent.voice.server import _Playback
        from agent.voice.webrtc_media import RenderReference
        from battery.audio.pcm import SignalBounds

        session = self.readback_session()
        self.addCleanup(session.bank.close)
        turn = session.playback = _Playback(3, started=0, text="Complete", waveform=bytearray(28800))
        signal = SignalBounds(0, 14400, 12000)
        reference = RenderReference(600, 30, 500, [100, 100, 0, 100, 100, 100])
        session.outbound.reference.return_value = reference
        session._send_app = Mock()
        session._media_event(VoiceEvent("audio_end", 100, turn_id=3, samples=14400, sample_rate=24000,
                                        signal=signal, text=turn.text), {})
        await turn.proof_task
        self.assertEqual(session._send_app.call_args_list, [
            call({"type": "assistant_end", "turn_id": 3}),
            call({"type": "playout_challenge", "turn_id": 3, "proof_id": turn.proof_id}),
        ])
        self.assertEqual(next(r for r in session.audit if r["kind"] == "assistant_render_reference")["regions"],
                         reference.regions)
        session.pipeline.ack_played = Mock(return_value=True)
        # The receiver's 610 ms span naturally has one additional 10 ms bin.
        report = {"turn_id": 3, "proof_id": turn.proof_id, "complete": True, "observed_audio_ms": 730,
                  "observed_signal_span_ms": 610, "active_audio_ms": 510, "observed_tail_ms": 120,
                  "observed_activity_regions_ms": [100, 90, 10, 100, 100, 100, 10], "observed_render_gaps_ms": []}
        await session._acknowledge(report)
        await session._acknowledge(report)
        self.assertEqual(session.pipeline.ack_played.call_count, 1)
        ack, = [r for r in session.audit if r["kind"] == "playout_ack"]
        self.assertEqual(ack["observed_activity_regions_ms"], report["observed_activity_regions_ms"])
        self.assertNotIn(turn.proof_id, json.dumps(session.audit))

    async def test_unprovable_pending_readback_ends_call_and_preserves_prior_commit(self):
        import asyncio
        from agent.voice.core import _Reply
        from agent.voice.server import _Playback

        session = self.readback_session()
        bank = session.bank
        first = bank.invoke("block_card", {"card_id":"2001"})
        bank.on_played(first["readback"])
        bank.register_voice_occurrence(1)
        with bank.bind_voice_caller(1, 1):
            bank.on_caller("Yes, I confirm.")
        self.assertTrue(bank.invoke("commit_action", {"proposal_id":first["proposal_id"]})["ok"])
        expected_diff = bank.snapshot_delta(session.before, bank.snapshot())
        pending = bank.invoke("convert_to_emi", {"transaction_id":"TX-C001-1", "term_months":6})
        text = pending["readback"]
        session.pipeline._reply = _Reply(2, text, "reply-2", False)
        session.playback = turn = _Playback(2, text=text, samples=1, waveform=bytearray(2))
        turn.proof_task = asyncio.create_task(session._observe_outbound(turn))
        await turn.proof_task

        trace = [json.loads(line) for line in (session.config.trace_dir / "proof-test.jsonl").read_text().splitlines()]
        reasons = {r["kind"]:r.get("reason") for r in trace}
        self.assertEqual(reasons["playout_reference_unavailable"], "incomplete_waveform_coverage")
        self.assertEqual(reasons["stopped"], "playout_verification_failed")
        self.assertFalse(session.latencies[-1]["barge_interrupted"])
        self.assertEqual(session.transcript[-1]["incomplete_reason"], "playout_verification_failed")
        self.assertEqual(next(r["changes"] for r in trace if r["kind"] == "exploratory_db_diff"), expected_diff)
        audit = next(r["events"] for r in trace if r["kind"] == "bank_audit")
        self.assertEqual([(r["proposal_id"], r["status"]) for r in audit if r["kind"] == "proposal_closed"],
                         [(first["proposal_id"], "committed"), (pending["proposal_id"], "invalidated")])
        self.assertTrue(session.pipeline._failed)
        self.assertEqual(session.pipeline.agent.model_events, [])

    async def test_missing_proof_for_other_reply_serial_or_prior_barge_does_not_end_call(self):
        from agent.voice.core import _Reply
        from agent.voice.server import _Playback

        session = self.readback_session()
        self.addCleanup(session.bank.close)
        text = session.bank.invoke("block_card", {"card_id":"2001"})["readback"]
        session.pipeline._reply = _Reply(2, text, "reply-2", False)
        session.playback = turn = _Playback(2, text="Please say that again.")
        await session._observe_outbound(turn)
        self.assertFalse(session.closed)
        session.config.serial_scenario = {"id":"serial"}
        turn.text = text
        await session._observe_outbound(turn)
        self.assertFalse(session.closed)
        session.config.serial_scenario = None
        session.pipeline._break_playback()  # Caller onset wins, before server event processing.
        await session._observe_outbound(turn)
        self.assertFalse(session.closed)
        self.assertFalse(session.pipeline._failed)

    async def test_missing_ordinary_reference_finishes_only_the_current_turn_as_incomplete(self):
        from agent.voice.core import _Reply
        from agent.voice.server import _Playback

        for fixture in (None, {"id": "ordinary"}):
            with self.subTest(fixture=bool(fixture)):
                session = self.readback_session()
                self.addCleanup(session.bank.close)
                text = "Which card did you mean?"
                session.pipeline._reply = _Reply(3, text, "reply-3", False)
                session.playback = turn = _Playback(3, text=text)
                session.fixture = fixture
                session.caller = Mock(node_id="card-choice", turns=1, limit=16)
                session.caller.next_timing.return_value = ("card-choice", None)
                session._prepare_fixture_turn = Mock()
                session._advance_fixture = Mock()
                before = session.bank.snapshot()
                await session._observe_outbound(turn)
                await session._observe_outbound(turn)
                self.assertIsNone(session.playback)
                self.assertFalse(session.pipeline.is_current(3))
                self.assertFalse(session.closed)
                self.assertEqual(session.bank.snapshot(), before)
                self.assertEqual([(e["text"], e["completed"]) for e in session.bank.audit if e["kind"] == "played"],
                                 [("", False)])
                self.assertEqual([(e["turn_id"], e["reason"]) for e in session.audit if e["kind"] == "assistant_incomplete"],
                                 [(3, "playout_reference_unavailable")])
                self.assertFalse(any(e["kind"] in ("assistant_played", "playout_ack") for e in session.audit))
                if fixture:
                    session._advance_fixture.assert_called_once_with("", completed=False)
                    session._prepare_fixture_turn.assert_called_once_with()
                else:
                    session._advance_fixture.assert_not_called()

    def test_g1_requires_the_recorded_decision_before_loading_credits_or_keys(self):
        from agent.voice.server import main

        with patch("sys.argv", ["server", "--live", "--g1"]), patch(
            "runner.calibration.recorded_decision", return_value={}
        ), patch("runner.__main__.key_from_local") as key, patch("runner.__main__.project_ledger") as ledger:
            with self.assertRaises(SystemExit) as failure:
                main()
        self.assertEqual(failure.exception.code, 2)
        key.assert_not_called()
        ledger.assert_not_called()

    def test_g1_matches_the_active_prompt_and_requires_the_switched_text_recheck(self):
        from agent import Agent, ScriptedModel
        from agent.voice.server import _check_g1_prompt

        decision = {"code_spoken":True, "source_sha256":"a" * 64, "smokes":10}
        prompt = Agent(ScriptedModel([]), None, code_spoken_readback=True).prompt_sha256
        text_smoke = {"split":"smoke", "condition":"text", "prompt_sha256":prompt}
        old_smoke = {**text_smoke, "prompt_sha256":"a" * 64}
        with patch("runner.calibration.candidate_results", return_value={
            "primary":{"stage":"recheck", "operational":False, "requires_recheck":True}
        }), patch(
            "runner.calibration.stage_rows", return_value=[text_smoke] * 10
        ):
            with self.assertRaisesRegex(ValueError, "ten post-D3 text recheck"):
                _check_g1_prompt(Agent, decision, None)
        with patch("runner.calibration.candidate_results", return_value={
            "primary":{"stage":"recheck", "operational":True, "requires_recheck":True}
        }), patch(
            "runner.calibration.stage_rows", side_effect=[[text_smoke] * 10, [old_smoke] * 10]
        ):
            with self.assertRaisesRegex(ValueError, "ten recheck text smokes"):
                _check_g1_prompt(Agent, decision, None)
        with patch("runner.calibration.stage_rows", return_value=[old_smoke] * 10), patch(
            "runner.calibration.candidate_results", return_value={
                "primary":{"stage":"primary", "operational":True, "requires_recheck":False}
            }
        ):
            with self.assertRaisesRegex(ValueError, "ten primary text smokes"):
                _check_g1_prompt(Agent, {**decision, "code_spoken":False}, None)
        self.assertEqual(_check_g1_prompt(Agent, decision, {"prompt_sha256":prompt}), (prompt, "accepted_profile"))

    def test_g1_denies_pending_wiring_recheck_without_d3_switch(self):
        from agent import Agent, ScriptedModel
        from agent.voice.server import _check_g1_prompt

        decision = {"code_spoken":False, "source_sha256":"a" * 64, "smokes":10}
        prompt = Agent(ScriptedModel([]), None).prompt_sha256
        rows = [{"split":"smoke", "condition":"text", "prompt_sha256":prompt, "call_id":str(i)} for i in range(10)]
        with patch("runner.calibration.stage_rows", return_value=rows), patch(
            "runner.calibration.candidate_results"
        ) as selected:
            selected.return_value = {"primary":{"stage":"primary", "operational":True, "requires_recheck":False}}
            self.assertEqual(_check_g1_prompt(Agent, decision, None), (prompt, "primary"))
            selected.return_value = {"primary":{"stage":"primary", "operational":True, "requires_recheck":True}}
            with self.assertRaisesRegex(ValueError, "ten post-D3 text recheck"):
                _check_g1_prompt(Agent, decision, None)
            selected.return_value = {"primary":{"stage":"recheck", "operational":True, "requires_recheck":True}}
            self.assertEqual(_check_g1_prompt(Agent, decision, None), (prompt, "recheck"))

    async def test_live_g1_reserves_pilot_caps_and_persists_its_identity_before_speech_setup(self):
        import asyncio
        from agent import Agent, ScriptedModel
        from agent.voice.server import BrowserSession, VoiceServer
        from runner.calibration import PILOT

        ledger = Mock(calibration=False)
        source_sha256 = "a" * 64
        git_identity = {"git_commit":"b" * 40, "git_tracked_dirty":True}
        with TemporaryDirectory() as output, patch("agent.voice.server._git_identity", return_value=git_identity):
            trace_dir = Path(output)
            server = VoiceServer(port=8765, live=True, g1=True, ledger=ledger, trace_dir=trace_dir,
                                 openai_key="fixture", readback_decision={"code_spoken":False, "smokes":10,
                                                                          "source_sha256":source_sha256})
            session = BrowserSession(config=server, fixture=None, session_id="test-g1")
            self.mock_connected(session)
            session._negotiate = AsyncMock(return_value={"type":"answer"})
            def speech_setup(_key, caps, *, enable_dob_recovery, track_input_sources):
                self.assertTrue(enable_dob_recovery)
                self.assertTrue(track_input_sources)
                batch, [(ticket, reserved)] = ledger.reserve.call_args.args
                self.assertEqual(batch, "g1-voice-test-g1")
                self.assertEqual(caps, replace(PILOT, audio_seconds=240, wall_seconds=240))
                self.assertEqual(reserved, ceiling(True, caps=caps))
                rows = [json.loads(line) for line in (trace_dir / "test-g1.jsonl").read_text().splitlines()]
                self.assertEqual(rows[0]["prompt_sha256"], Agent(ScriptedModel([]), None).prompt_sha256)
                self.assertEqual(rows[0]["git_commit"], git_identity["git_commit"])
                self.assertTrue(rows[0]["git_tracked_dirty"])
                self.assertIs(rows[0]["code_spoken_readback"], False)
                self.assertEqual(rows[0]["readback_decision_sha256"], source_sha256)
                self.assertEqual(rows[0]["purpose"], "g1")
                self.assertEqual(next(r["ticket"] for r in rows if r["kind"] == "budget_reserved"), ticket)
                kinds = [r["kind"] for r in rows]
                self.assertLess(kinds.index("rtc_connection_proved"), kinds.index("budget_reserved"))
                raise RuntimeError("fixture speech setup failure")

            from contextlib import nullcontext
            with patch("runner.speech_lease.provider_lease",return_value=nullcontext()) as lease, patch(
                "agent.voice.server.deepgram_services", side_effect=speech_setup
            ) as speech, patch("agent.voice.server.OpenAIChatModel", return_value=Mock(model_id=server.model_id)) as model:
                self.assertEqual(await session.offer("unused test SDP"), {"type":"answer"})
                session._transport_message('{"type":"ready"}')
                challenge = json.loads(session.browser_channel.send.call_args.args[0])
                self.assertRegex(challenge["nonce"], r"^[a-f0-9]{32}$")
                session._transport_message('{"type":"connection_proof","nonce":"wrong"}')
                await asyncio.sleep(0)
                for side_effect in (ledger.reserve, model, lease, speech):
                    side_effect.assert_not_called()
                self.assertEqual(session.audit[0]["purpose"], "transport_check")
                proof = json.dumps({"type":"connection_proof","nonce":challenge["nonce"]})
                session._transport_message(proof)
                session._transport_message(proof)
                await session.expiry_task
                for side_effect in (ledger.reserve, model, lease, speech):
                    side_effect.assert_called_once()
            self.assertTrue(session.closed)

    @staticmethod
    def mock_connected(session):
        session.connection = Mock()
        session.connection.disconnect = AsyncMock()
        pc = session.connection.pc
        pc.iceConnectionState, pc.connectionState, pc.iceGatheringState = "completed", "connected", "complete"
        pc.sctp.transport.state, pc.sctp.state = "connected", "connected"
        session.browser_channel = Mock(readyState="open")

    async def test_g1_check_cannot_promote_or_expose_nonce_in_trace(self):
        import asyncio
        from agent.voice.server import BrowserSession

        with TemporaryDirectory() as output:
            config = Mock(live=True, g1=True, serial_scenario=None, human_scenario=None, trace_identity={},
                          subject="C001", trace_dir=Path(output), sessions={})
            session = BrowserSession(config=config, fixture=None, session_id="check-1")
            self.mock_connected(session)
            session.check_only = True
            session._start_session = AsyncMock(side_effect=AssertionError("check must never admit"))
            session.expiry_task = asyncio.create_task(session._await_admission())
            session._transport_message('{"type":"ready"}')
            nonce = json.loads(session.browser_channel.send.call_args.args[0])["nonce"]
            proof = json.dumps({"type":"connection_proof","nonce":nonce})
            session._transport_message(proof)
            await asyncio.sleep(0)
            self.assertEqual(json.loads(session.browser_channel.send.call_args.args[0]), {"type":"connection_checked"})
            session._transport_message('{"type":"ready"}')
            session._transport_message(proof)
            session._transport_message('{"type":"hangup"}')
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await session.close("server_shutdown")
            saved = (Path(output) / "check-1.jsonl").read_text()
            rows = [json.loads(row) for row in saved.splitlines()]
            self.assertEqual(rows[0]["purpose"], "transport_check")
            self.assertEqual(next(r["reason"] for r in rows if r["kind"] == "stopped"), "connection_check_complete")
            self.assertNotIn(nonce, saved)
            self.assertIsNone(session.reservation_ticket)
            self.assertFalse(session.ready)
            session._start_session.assert_not_called()

    async def test_g1_hangup_after_proof_prevents_admission(self):
        import asyncio
        from agent.voice.server import BrowserSession

        with TemporaryDirectory() as output:
            config = Mock(live=True, g1=True, serial_scenario=None, human_scenario=None, trace_identity={},
                          subject="C001", trace_dir=Path(output), sessions={})
            session = BrowserSession(config=config, fixture=None, session_id="cancel-1")
            self.mock_connected(session)
            session._start_session = AsyncMock(side_effect=AssertionError("cancel must never admit"))
            session.expiry_task = asyncio.create_task(session._await_admission())
            session._transport_message('{"type":"ready"}')
            nonce = json.loads(session.browser_channel.send.call_args.args[0])["nonce"]
            session._transport_message(json.dumps({"type":"connection_proof","nonce":nonce}))
            session._transport_message('{"type":"hangup"}')
            await asyncio.sleep(0)
            await session.close("server_shutdown")
            session._start_session.assert_not_called()
            self.assertEqual(session.audit[0]["purpose"], "transport_check")

    async def test_g1_readiness_timeout_does_not_promote_or_reserve(self):
        from agent.voice.server import BrowserSession

        with TemporaryDirectory() as output:
            config = Mock(live=True, g1=True, serial_scenario=None, human_scenario=None, trace_identity={},
                          subject="C001", trace_dir=Path(output), sessions={})
            session = BrowserSession(config=config, fixture=None, session_id="timeout-1")
            self.mock_connected(session)
            session.connection.pc.iceConnectionState = "checking"
            session._start_session = AsyncMock(side_effect=AssertionError("timeout must never admit"))
            session._transport_message('{"type":"ready"}')
            with patch("agent.voice.server.RTC_READY_SECONDS", 0):
                await session._await_admission()
            session._start_session.assert_not_called()
            config.ledger.reserve.assert_not_called()
            self.assertEqual(session.audit[0]["purpose"], "transport_check")
            self.assertEqual(next(r["ice"] for r in session.audit if r["kind"] == "rtc_ready_timeout"), "checking")
            self.assertEqual(next(r["reason"] for r in session.audit if r["kind"] == "stopped"), "ready_timeout")

    async def test_interactive_connection_proof_precedes_reservation_and_provider_setup(self):
        from agent.voice.server import BrowserSession, VoiceServer

        ledger = Mock()
        ledger.reserve.side_effect = BudgetExceeded("test budget")
        with TemporaryDirectory() as output:
            server = VoiceServer(port=8765, live=True, trace_dir=Path(output), ledger=ledger)
            session = BrowserSession(config=server, fixture=None, session_id="local-test")
            self.mock_connected(session)
            session._negotiate = AsyncMock(return_value={"type":"answer"})
            with patch("agent.voice.server.OpenAIChatModel") as llm, patch(
                "agent.voice.server.deepgram_services"
            ) as speech:
                await session.offer("unused test SDP")
                ledger.reserve.assert_not_called()
                session._transport_message('{"type":"ready"}')
                nonce = json.loads(session.browser_channel.send.call_args.args[0])["nonce"]
                session._transport_message(json.dumps({"type":"connection_proof","nonce":nonce}))
                await session.expiry_task
                llm.assert_not_called()
                speech.assert_not_called()
            self.assertEqual(session.audit[0]["purpose"], "transport_check")
            self.assertEqual(next(r["reason"] for r in session.audit if r["kind"] == "stopped"), "budget_cap")
            batch, reservations = ledger.reserve.call_args.args
            self.assertEqual(batch, "interactive-voice-local-test")
            self.assertTrue(reservations[0][0].startswith("voice-"))
            self.assertGreater(reservations[0][1].deepgram, 0)
            self.assertGreater(reservations[0][1].llm, 0)

    async def test_human_transport_check_never_creates_a_human_record_or_managed_wave(self):
        import asyncio
        from agent.voice.server import ROOT, BrowserSession, VoiceServer

        scenario = load_scenario(ROOT / "battery/scenarios/dev/dev-single-found-in-coat.yaml")
        with TemporaryDirectory() as output, patch("agent.voice.server._git_identity", return_value={}):
            ledger = Mock()
            server = VoiceServer(port=8765, live=True, trace_dir=Path(output) / "interactive", ledger=ledger,
                                 human_scenario=scenario, owner_read_profile="fixture-profile")
            session = BrowserSession(config=server, fixture=None, session_id="human-check")
            session.check_only = True
            self.mock_connected(session)
            self.assertEqual(session.funded_purpose, "human")
            session._negotiate = AsyncMock(return_value={"type":"answer"})
            with patch("runner.waves.WaveRun") as wave, patch("agent.voice.server.deepgram_services") as speech:
                await session.offer("unused test SDP")
                session._transport_message('{"type":"ready"}')
                nonce = json.loads(session.browser_channel.send.call_args.args[0])["nonce"]
                session._transport_message(json.dumps({"type":"connection_proof","nonce":nonce}))
                await asyncio.sleep(0)
                session._transport_message('{"type":"hangup"}')
                await session.close("server_shutdown")
                wave.assert_not_called()
                speech.assert_not_called()
                ledger.reserve.assert_not_called()
            self.assertEqual(session.audit[0]["purpose"], "transport_check")
            self.assertEqual(server.records, {})
            self.assertFalse(server.human_dir.exists())

    async def test_paid_serial_and_fake_offer_do_not_expose_relay_or_check(self):
        from aiohttp import web
        from agent.voice.server import ROOT, VoiceServer

        origin = "http://127.0.0.1:8765"
        request = Mock(headers={"Origin":origin})
        scenario = load_scenario(ROOT / "battery/scenarios/dev/dev-single-found-in-coat.yaml")
        with patch("agent.voice.server._git_identity", return_value={}):
            variants = (VoiceServer(port=8765), VoiceServer(port=8765, live=True, serial_scenario=scenario))
        for app in variants:
            health = json.loads((await app.health(request)).body)
            self.assertIs(health["connection_check"], False)
            self.assertIs(health["loopback_relay"], False)
            for entry in (app.check, app.create_relay):
                with self.assertRaises(web.HTTPNotFound):
                    await entry(request)


class HumanEvidenceTests(unittest.TestCase):
    def test_selective_regrade_keeps_original_machine_approximation(self):
        smoke = Path(__file__).resolve().parents[1] / "battery" / "scenarios" / "smoke"
        scenario = load_scenario(smoke / "smoke-single-blocked-card-recovered.yaml")
        record, _ = text_call(scenario, {}, service="fake")
        record.update(origin="human", purpose="human", split="dev",
                      condition="clean", repeat=1, agent_version="v0", call_id="a" * 32,
                      audio_path="caller.wav", confirmation_evidence="human_stt_exact_affirmative_approximation")
        self.assertTrue(record["grade"]["passed"])
        seq = record["caller_truth"][-1]["seq"]
        result = reviewed_record(record, [{"seq": seq, "intent": "cancel", "spoken_text": "No, wait."}])
        self.assertFalse(result["grade"]["passed"])
        self.assertEqual(result["grade"]["reason"], "confirmation")
        self.assertTrue(result["preliminary_grade"]["passed"])
        self.assertEqual(result["caller_truth"][-1]["source"], "human_operator_review")
        self.assertEqual(record["caller_truth"][-1]["intent"], "confirm")
        with self.assertRaisesRegex(ValueError, "unique recorded caller"):
            reviewed_record(record, [{"seq": 500, "intent": "confirm"}])
        with TemporaryDirectory() as output:
            root = Path(output)
            path = write_human_record(root / "human", record)
            audio = path.with_name("caller.wav")
            audio.write_bytes(PCM(b"\0\0", 16000).wav())
            self.assertEqual(path.relative_to(root), Path("human") / record["call_id"] / "calls.jsonl")
            calls = read_calls(root)
            self.assertTrue(audio.samefile(audio_path(calls[record["call_id"]], root)))
            self.assertTrue(calls[record["call_id"]].outcome)
            self.assertEqual(path, write_human_record(root / "human", result))
            calls = read_calls(root)
            self.assertEqual(len(calls), 1)
            self.assertFalse(calls[record["call_id"]].outcome)
