"""Replay the public month question, split opening, loss and disconnect without provider calls."""

import asyncio
from copy import deepcopy
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from battery.audio.pcm import PCM
from tools import branching_voice_panel as original, workflow_panel_caller as workflow
from tools.voice_panel_network import loss_metrics


EVIDENCE = Path(__file__).resolve().parents[1] / "docs/evidence"


def archived(case, repeat=1, *, repaired=True):
    archive = "identity-fix-voice-panel" if repaired else "branching-voice-panel"
    prefix = "identity-fix" if repaired else "panel"
    return EVIDENCE / archive / f"public-voice-{prefix}-v1-r{repeat}-{case}"


def read(folder, name):
    return json.loads((folder / name).read_bytes())


def heard(text):
    return {"kind": "played", "completed": True, "text": text}


class MonthReplyTests(unittest.TestCase):
    def test_recorded_noisy_dob_and_scripted_month_need_two_trusted_bank_turns(self):
        from agent import ModelReply, ScriptedModel, ToolCall
        from agent.v1 import Agent
        from agent.voice.caller_source import VoiceSourceBank
        from bank.fixtures import fixture

        folder = archived("hinglish-line")
        trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
        recognized = next(e for e in trace if e["kind"] == "caller_transcript" and e["final"]
                          and e["text"] == "My date of birth is 04/03/1991.")
        request = {"date_of_birth": "1991-04-03", "full_name": "", "mobile_last4": ""}
        for trusted in (True, False):
            bank = VoiceSourceBank(subject_id="C029", caller_number=fixture()["accounts"]["C029"]["mobile"])
            self.addCleanup(bank.close)
            agent = Agent(ScriptedModel([ModelReply(tool_calls=(ToolCall("verify_identity", request),)),
                                         ModelReply("Which card?")]), bank)
            caller = workflow.PanelCaller("hinglish-line")
            caller.start()
            turn, source = recognized["input_turn_id"], recognized["source_occurrence"]
            for occurrence in range(1, source + 1):
                bank.register_voice_occurrence(occurrence)
            with bank.bind_voice_caller(turn, source):
                question = agent.respond(recognized["text"])
                agent.mark_played(question)
            decision = caller.after(question, bank.audit, delivered=True)
            self.assertEqual(decision.source, "birth_month")
            bank.register_voice_occurrence(source + 1)
            with bank.bind_voice_caller(turn + 1, source + 1 if trusted else None):
                agent.respond(workflow.case_manifest("hinglish-line")["caller_definition"][decision.source])
            checks = [r["args"] for r in bank.audit if r["kind"] == "tool_call" and r["name"] == "verify_identity"]
            self.assertEqual(checks, [request] if trusted else [])
            self.assertEqual(bank._verified, trusted)
            if trusted:
                basis, = [r for r in bank.audit if r["kind"] == "identity_verification_basis"]
                self.assertEqual(basis["factor_caller_seqs"]["date_of_birth"],
                                 [r["seq"] for r in bank.audit if r["kind"] == "caller"])

    def test_recorded_month_question_chooses_a_single_month_in_both_arms(self):
        for case_id in ("hinglish", "hinglish-line"):
            for repeat in (1, 2, 3):
                previous = read(archived("hinglish-line", repeat), "caller-decisions.json")
                question = next(e["response_text"] for e in previous if e["source"] == "dob_repeat")
                self.assertEqual(question, "What is your birth month? Please say just the month name.")
                for kind, source in ((original.PanelCaller, "dob_repeat"), (workflow.PanelCaller, "birth_month")):
                    caller = kind(case_id)
                    caller.start()
                    dob = "What's your date of birth?"
                    self.assertEqual(caller.after(dob, [heard(dob)], delivered=True).source, "dob")
                    self.assertEqual(caller.after(question, [heard(question)], delivered=True).source, source)
                    self.assertIsNone(caller.after(question, [heard(question)], delivered=True).source)
                self.assertEqual(workflow.case_manifest(case_id)["caller_definition"]["birth_month"], "April.")

    def test_generic_forms_and_existing_full_date_requests_are_distinct(self):
        for question in ("Which month were you born in?", "Please tell me your birth month.",
                         "In what month were you born?", "Could you confirm the month of your birth?"):
            caller = workflow.PanelCaller("fallback")
            caller.start()
            self.assertEqual(caller.after(question, [heard(question)], delivered=True).source, "birth_month", question)
        full = "Could you say your full date of birth, including the month name?"
        caller = workflow.PanelCaller("hinglish-line")
        caller.start()
        self.assertEqual(caller.after(full, [heard(full)], delivered=True).source, "dob")
        asked = "Please say just the month name."
        self.assertEqual(caller.after(asked, [heard(asked)], delivered=True).source, "birth_month")
        for text in ("What month was the purchase?", "What is the month?", "Do you confirm the change?",
                     "Tell me the month and year of your birth.", "Please give your full name and birth month."):
            caller = workflow.PanelCaller("fallback")
            caller.start()
            self.assertNotEqual(caller.after(text, [heard(text)], delivered=True).source, "birth_month")

    def test_clipped_questions_verified_accounts_and_unintended_terms_never_release_the_month(self):
        q = "What's your birth month?"
        granted = {"kind": "tool_result", "name": "verify_identity", "result": {"code": "identity_verified"}}
        for audit, delivered in (([heard(q)], False), ([{**heard(q), "completed": False}], True),
                                 ([heard(q + " Earlier.")], True), ([granted, heard(q)], True),
                                 ([{**heard(q), "proposal_id": "wrong-terms"}], True)):
            caller = workflow.PanelCaller("contact")
            caller.start()
            self.assertNotIn(caller.after(q, audit, delivered=delivered).source, ("birth_month", "confirm", "otp_1", "otp_2"))

    def test_only_the_new_wav_is_conditioned_with_the_same_clean_caller(self):
        pcm = PCM.from_samples(np.tile([1000, -2000, 800, 500], 8000), 16000)
        with patch.object(original, "clean_source", return_value=(pcm.wav(), {"kind": "offline_test_voice"})) as synth:
            clean, cm = workflow.additional_inputs("hinglish")["birth_month"]
            line, lm = workflow.additional_inputs("hinglish-line")["birth_month"]
            self.assertEqual(synth.call_count, 2)
            self.assertEqual(cm["text"], lm["text"])
            self.assertEqual(cm["source_sha256"], lm["clean_source_sha256"])
            self.assertEqual(sha256(clean).hexdigest(), lm["clean_source_sha256"])
            self.assertNotEqual(sha256(line).hexdigest(), cm["source_sha256"])
            self.assertEqual(lm["signal"]["noise"]["target_input_snr_db"], 10.0)
            self.assertEqual(lm["signal"]["codec"]["rate"], 8000)
        for case_id in original.CASES:
            current = workflow.case_manifest(case_id)
            current["caller_definition"].pop("birth_month")
            self.assertEqual(current, original.case_manifest(case_id))


@unittest.skipUnless(find_spec("pipecat") and find_spec("soundfile"), "requires the native voice environment")
class CapturedAudioTests(unittest.TestCase):
    def test_split_retired_opening_keeps_separate_provider_and_bank_turns_and_original_grade(self):
        from tools.branching_voice_review import review
        for repeat in (1, 2, 3):
            folder = archived("retired", repeat)
            self.assertFalse(review(folder, "retired")["passed"])
            reviewed = review(folder, "retired", join_openings=True)
            opening, = [r for r in reviewed["caller_sources"] if r["stimulus"] == "opening"]
            self.assertTrue(opening["bound_to_bank_caller"])
            self.assertEqual(opening["endpoint_occurrences"], [1, 2])
            self.assertEqual([p["live_stt_segment_ids"] for p in opening["fragments"]], [[1], [2]])
            self.assertEqual([p["input_turn_id"] for p in opening["fragments"]], [1, 2])
            self.assertIn("birthday", opening["fragments"][1]["recognized_text"])
            self.assertEqual(reviewed["passed"], repeat in (1, 3))
            self.assertEqual((reviewed["writes"], reviewed["delivered_receipts"]), (0, 0))
        self.assertFalse(review(archived("retired", 2, repaired=False), "retired", join_openings=True)["evidence_complete"])

    def test_joins_exclude_codes_affirmatives_a_second_browser_input_and_stale_or_unbound_turns(self):
        from tools.panel_opening_evidence import joined_opening
        folder = archived("retired")
        plan, browser, speech = [read(folder, f) for f in ("admission.json", "browser.json", "speech.json")]
        trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
        bank = next(e["events"] for e in trace if e["kind"] == "bank_audit")
        for key in ("confirm", "otp_1", "otp_2", "correct"):
            other = deepcopy(browser)
            other["inputs"][0]["source_id"] = key
            self.assertIsNone(joined_opening(folder, plan, other, speech, trace, bank))
        clipped = deepcopy(browser)
        clipped["events"] = [e for e in clipped["events"] if e["type"] != "assistant_played"]
        self.assertIsNone(joined_opening(folder, plan, clipped, speech, trace, bank))
        for field, value in (("trusted", False), ("source_occurrence", 1), ("text", "unsupported birthday"),
                             ("proposal_id", "pending"), ("intent", "affirmative")):
            edited = deepcopy(bank)
            next(e for e in edited if e["kind"] == "caller" and e["source_occurrence"] == 2)[field] = value
            self.assertIsNone(joined_opening(folder, plan, browser, speech, trace, edited))
        changed = deepcopy(speech)
        changed["matches"][0]["pcm_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "Decoded endpoint hash"):
            joined_opening(folder, plan, browser, changed, trace, bank)

    def test_disconnected_recording_maps_all_raw_pcm_but_has_no_final_ack(self):
        import soundfile as sf
        from tools.live_receipt_stages import turn_output
        from web.check_receipt_journey import align_capture
        folder = archived("fallback", 2)
        observation = read(folder, "unmapped-browser.json")
        raw, rate = sf.read(folder / "unmapped-stereo.flac", dtype="int16")
        self.assertEqual(sha256(raw.astype("<i2", copy=False).tobytes()).hexdigest(), observation["observed_pcm_sha256"])
        stereo = align_capture(raw, observation)
        self.assertEqual(len(stereo), observation["end_frame"] - observation["first_frame"])
        self.assertEqual(len(observation["repeated_quantum_observed_offsets"]), 28)
        self.assertEqual(observation["capture_gaps"], [])
        self.assertEqual(observation["sample_rate"], rate)
        np.testing.assert_array_equal(stereo, raw)
        trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
        self.assertTrue(turn_output(1, trace, observation, stereo[:, 1])["browser_and_server_played"])
        self.assertFalse(turn_output(2, trace, observation, stereo[:, 1])["browser_and_server_played"])

    def test_rtp_counters_do_not_substitute_for_decoded_pcm_or_a_submitted_sample(self):
        folder = archived("card-packet", 3)
        network = read(folder, "network.json")
        self.assertEqual(loss_metrics(network), network["metrics"])
        counters = {"pipeline_decoded_samples": 0, "submitted_stt_samples": 0}
        with_media = {**network, "media_before": counters, "media_after": counters}
        result = loss_metrics(with_media)
        self.assertEqual((result["receiver_packets_received_delta"], result["receiver_packets_lost_delta"]), (5531, 230))
        self.assertEqual((result["pipeline_decoded_samples_delta"], result["submitted_stt_samples_delta"]), (0, 0))
        self.assertEqual(read(folder, "speech.json")["live_stt_segments"], [])
        with self.assertRaisesRegex(ValueError, "sample counter"):
            loss_metrics({**with_media, "media_after": {**counters, "submitted_stt_samples": -1}})


@unittest.skipUnless(find_spec("pipecat"), "requires the native voice environment")
class MediaReadyTests(unittest.IsolatedAsyncioTestCase):
    def session(self, *, attached):
        from agent.voice.server import BrowserSession
        session = Mock(closed=False)
        session._connected_channel.return_value = True
        session.pipeline = SimpleNamespace(first_input_audio=asyncio.Event(), input_samples=0)
        stats = {"audio": SimpleNamespace(type="inbound-rtp", kind="audio", packetsReceived=5531, packetsLost=230)}
        track = SimpleNamespace(kind="audio", sender=SimpleNamespace(track=object() if attached else None),
                                receiver=SimpleNamespace(getStats=AsyncMock(return_value=stats)))
        session.connection.pc.getTransceivers.return_value = [track]
        session.connection.connect = AsyncMock()
        return session, BrowserSession._microphone_audio_ready

    async def test_connected_rtp_with_no_pipeline_pcm_cannot_signal_ready_or_replace_an_attached_track(self):
        session, wait = self.session(attached=True)
        with patch("agent.voice.server.RTC_FIRST_AUDIO_SECONDS", .001):
            self.assertFalse(await wait(session))
        session.connection.connect.assert_not_awaited()
        session._record.assert_called_with("rtc_waiting_for_decoded_input", input_samples=0, sender_track_attached=True,
                                           receiver_packets=5531, receiver_lost=230)

    async def test_missing_media_attaches_once_to_the_same_peer_and_requires_real_pipeline_frames(self):
        session, wait = self.session(attached=False)
        async def attach():
            session.pipeline.input_samples = 320
            session.pipeline.first_input_audio.set()
        session.connection.connect.side_effect = attach
        with patch("agent.voice.server.RTC_FIRST_AUDIO_SECONDS", .001):
            self.assertTrue(await wait(session))
        session.connection.connect.assert_awaited_once_with()
        session._record.assert_called_with("rtc_decoded_input_ready", input_samples=320, sample_rate=16000,
                                           media_reattached=True)
        session.closed = True
        self.assertFalse(await wait(session))
        session.connection.connect.assert_awaited_once()
