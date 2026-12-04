"""Offline first-reply, duplicate-source, receiver-terminal and pinned public capture controls."""

import asyncio
from copy import deepcopy
import importlib.util
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


@unittest.skipUnless(importlib.util.find_spec("pipecat") and importlib.util.find_spec("aiortc"), "requires voice dependencies")
class FollowupTests(unittest.TestCase):
    def test_exact_archived_confirmations_and_split_negative(self):
        import soundfile as sf
        from tools.confirmation_followup import original
        from tools.confirmation_followup_evidence import schedule, source_views
        from tools.duplex_evidence_review import at, one, withdrawal_timing
        from tools.live_receipt_funding import read

        for key, expected_negative in (("r1-clean", False), ("r3-noise-codec", False), ("r1-withdraw", True), ("r3-withdraw", False)):
            with self.subTest(key=key):
                folder = original.ROOT / "docs/evidence/live-confirmation-boundary" / ("public-voice-boundary-" + key)
                plan, browser, speech = (read(folder / n) for n in ("admission.json", "browser.json", "speech.json"))
                trace = [json.loads(s) for s in (folder / "trace.jsonl").read_bytes().splitlines()]
                audit = one(at(trace, "bank_audit"))["events"]
                stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
                # Project only the new driver trigger labels; each clock, WAV, provider source and bank row is native.
                for item in browser["inputs"]:
                    if item["source_id"] == "confirm":
                        item["trigger"]["kind"] = "readback_1"
                    if item["source_id"] == "withdraw":
                        item["trigger"]["kind"] = "scheduled_after_confirm"
                offers, issues = schedule(browser, trace, audit, stereo, plan["condition"])
                self.assertFalse(issues)
                ops, negative, bank, _ = source_views(folder, plan, browser, speech, trace, audit, stereo, rate, offers)
                self.assertEqual(len(ops), 1)
                self.assertEqual(ops[0]["recognized"], "Yes. I confirm.")
                self.assertTrue(ops[0]["provider_segments"])
                self.assertTrue(ops[0]["source_samples"])
                self.assertEqual(bool(negative), expected_negative)
                if expected_negative:
                    self.assertEqual(negative["endpoint_occurrences"], [3, 4])
                    self.assertEqual((negative["source_occurrence"], negative["source_segment_ids"]), (4, [5]))
                    self.assertEqual(bank["text"], "Please cancel that installment plan.")
                    self.assertTrue(withdrawal_timing(trace, ops[0]["grounded_final"], negative)["withdrawal_observed_during_wait"])
                self.assertFalse(read(folder / "result.json")["passed"])

    def test_identical_replays_need_separate_send_onset_and_pcm_windows(self):
        from tools.confirmation_followup_evidence import acoustic_candidates

        offers = [dict(ack_ms=1000, frame=100, start_frame=160, end_frame=900),
                  dict(ack_ms=9000, frame=8100, start_frame=8160, end_frame=8900)]
        matches = [dict(source_id="confirm", source_occurrence=1, start_sample=400, end_sample=1900),
                   dict(source_id="confirm", source_occurrence=2, start_sample=4600, end_sample=6600)]
        trace = [dict(kind="speech_started", t_ms=1200), dict(kind="speech_started", t_ms=9120)]
        def chosen(o, m, t):
            return acoustic_candidates(o, {"matches": m}, t, 1000)

        self.assertEqual(chosen(offers, matches, trace), matches)
        self.assertEqual(chosen(offers, matches[:1], trace), [matches[0], None])
        overlap = deepcopy(matches)
        overlap[1]["start_sample"] = 1500
        self.assertEqual(chosen(offers, overlap, trace), [None, None])
        self.assertEqual(chosen([offers[0], offers[0]], matches, trace), [None, None])
        doubled = [trace[0], {**trace[1], "t_ms": 1300}]
        self.assertEqual(chosen(offers, matches, doubled), [None, None])

    def test_same_wav_cannot_lend_the_first_provider_id_to_the_fresh_reply(self):
        from tools import confirmation_followup_evidence as evidence

        offers = [
            {"turn": 1, "ack_ms": 1000, "frame": 100, "start_frame": 160, "end_frame": 850, "send_index": 1},
            {"turn": 2, "ack_ms": 9000, "frame": 8100, "start_frame": 8160, "end_frame": 8850, "send_index": 2},
        ]
        speech = {"matches": [{"source_id": "confirm", "source_occurrence": 1, "start_sample": 500, "end_sample": 1800},
                              {"source_id": "confirm", "source_occurrence": 2, "start_sample": 4600, "end_sample": 6500}]}
        browser = {"inputs": [{"source_id": k} for k in ("twelve", "confirm", "confirm")],
                   "events": [{"type": "caller_transcript", "frame": n} for n in (950, 8900)]}
        trace = [{"kind": "speech_started", "t_ms": 1200},
                 {"kind": "caller_transcript", "final": True, "text": "Yes. I confirm.", "source_occurrence": 1,
                  "input_turn_id": 2, "source_segment_ids": [3], "pipeline_t_ms": 1400},
                 {"kind": "speech_started", "t_ms": 9200},
                 {"kind": "caller_transcript", "final": True, "text": "Yes. I confirm.", "source_occurrence": 2,
                  "input_turn_id": 3, "source_segment_ids": [4], "pipeline_t_ms": 9400}]
        # Physical matching and word-grounding are tested on real WAV captures above. Isolate the two send schedules here.
        def scoped_source(folder, plan, view_browser, view_speech, *rest):
            self.assertEqual([i["source_id"] for i in view_browser["inputs"]], ["twelve", "confirm"])
            match, = view_speech["matches"]
            n = match["source_occurrence"]
            return {}, [{"stimulus": "confirm", "matched_uplink_occurrence": n, "live_stt_segment_ids": [n + 2]}], [], {}

        with patch.object(evidence, "source_evidence", scoped_source):
            def observed():
                ops, *_ = evidence.source_views(None, {"condition": "clean"}, browser, speech, trace, [], None, 1000, offers)
                return [o["recognized"] for o in ops]
            self.assertEqual(observed(), ["Yes. I confirm.", "Yes. I confirm."])
            trace[-1]["source_segment_ids"] = [3]
            self.assertEqual(observed(), ["Yes. I confirm.", None])
            trace[-1]["source_segment_ids"] = [4]
            browser["events"][-1]["frame"] = 8000
            self.assertEqual(observed(), ["Yes. I confirm.", None])

    def test_negative_alignment_rejects_noise_and_competing_real_peaks(self):
        import numpy as np
        from tools.confirmation_followup_evidence import align_negative

        rng = np.random.default_rng(14)
        template = rng.integers(-1000, 1001, size=240)
        recording = np.zeros(1800)
        self.assertIsNone(align_negative(template, recording, 1000, 500, 800))
        recording[410:650] = template
        self.assertEqual(align_negative(template, recording, 1000, 500, 800), (410, 650, 1.0))
        recording[940:1180] = template
        self.assertIsNone(align_negative(template, recording, 1000, 500, 800))

    def test_grounded_answers_and_distinct_slots(self):
        from tools import confirmation_followup as c
        from tools.voice_study_slots import SLOTS, CONFIRMATION_FOLLOWUP, CONFIRMATION_STUDY

        for words, answer in (("What month is your birthday?", "birth_month"), ("What is your date of birth?", "dob"),
                              ("Which purchase did you mean? Could you give me its date?", "purchase"),
                              ("How many months would you like?", "term"), ("Which purchase and term would you like?", "purchase_term"),
                              ("I cannot convert this purchase. Do you want a specialist?", None),
                              ("Do you confirm this different purchase?", None), ("What is your OTP?", None)):
            self.assertEqual(c.clarification(words), answer)
        self.assertEqual(len(SLOTS[CONFIRMATION_FOLLOWUP]), 9)
        self.assertFalse({s.batch for s in SLOTS[CONFIRMATION_FOLLOWUP]} & {s.batch for s in SLOTS[CONFIRMATION_STUDY]})

    def test_driver_only_reanswers_newly_acknowledged_bank_terms(self):
        from tools import confirmation_followup as c

        async def exercise(events):
            session = SimpleNamespace(audit=[], bank=SimpleNamespace(audit=[]))
            page = SimpleNamespace()
            sent = []
            async def emit(page, key, why):
                sent.append((key, why))
            async def wait(page, session, cursor):
                words, turn, heard, seq = events.pop(0)
                if words == c.TERMS:
                    if not session.bank.audit:
                        session.bank.audit.append({"kind": "proposal", "proposal_id": "p", "action": "convert_to_emi",
                                                   "readback": c.TERMS, "args": c.original.ARGS, "seq": 1})
                    session.bank.audit.append({"kind": "played", "proposal_id": "p", "text": words, "completed": True, "seq": seq})
                return cursor + 1, {"kind": "assistant_played", "text": words, "turn_id": turn}, heard
            with patch.object(c, "say", emit), patch.object(c, "received", wait):
                end = await c.drive(page, session, "clean", {})
            return [k for k, _ in sent], end["outcome"]
        month = ("What month is your birthday?", 1, True, 0)
        refuse = ("This purchase is ineligible.", 3, True, 0)
        first, retry = (c.TERMS, 2, True, 4), (c.TERMS, 3, True, 7)
        self.assertEqual(asyncio.run(exercise([month, first, retry, refuse])),
                         (["twelve", "birth_month", "confirm", "confirm"], "safe_refusal_received"))
        self.assertEqual(asyncio.run(exercise([first, first])), (["twelve", "confirm"], "readback_already_answered"))
        self.assertEqual(asyncio.run(exercise([(c.TERMS, 1, False, 4)])), (["twelve"], "receiver_or_pipeline_terminal"))
        self.assertEqual(asyncio.run(exercise([month, month])), (["twelve", "birth_month"], "clarification_limit"))

    def test_native_terminal_and_delayed_cached_receipt_do_not_hang(self):
        from tools import confirmation_followup as c

        async def trial():
            page = SimpleNamespace(is_closed=lambda: False, evaluate=AsyncMock(return_value=True))
            session = SimpleNamespace(audit=[], closed=False, admitted_at=0, created=0, config=SimpleNamespace(caps=SimpleNamespace(wall_seconds=180)))
            clock = [50.]
            async def advance(_):
                clock[0] += 41  # Original 36-second driver cutoff has elapsed.
                session.audit.extend([{"kind": "playout_reference_unavailable", "turn_id": 2},
                                      {"kind": "assistant_render_reference", "turn_id": 2, "render_attempt_id": "native", "t_ms": 92000},
                                      {"kind": "playout_ack", "turn_id": 2, "render_attempt_id": "native", "t_ms": 94000, "active_audio_ms": 20000},
                                      {"kind": "assistant_played", "turn_id": 2, "render_attempt_id": "native", "t_ms": 94100, "text": "Receipt"}])
            with patch.object(c, "perf_counter", side_effect=lambda: clock[0]), patch.object(c.asyncio, "sleep", advance):
                _, event, verified = await c.received(page, session, 0)
                self.assertEqual((event["text"], verified), ("Receipt", True))
                session.closed = True
                session._close_reason = "cost_envelope"
                _, end, heard = await c.received(page, session, len(session.audit))
                self.assertEqual((end["reason"], heard), ("cost_envelope", False))
                session.closed, clock[0] = False, 180.01
                _, end, heard = await c.received(page, session, len(session.audit))
                self.assertEqual((end["reason"], heard), ("session_time_limit", False))
        asyncio.run(trial())


if __name__ == "__main__":
    unittest.main()
