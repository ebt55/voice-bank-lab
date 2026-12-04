"""Compare the two reply detectors at the receiver acknowledgement with controlled public caller audio."""

import argparse
import asyncio
from hashlib import sha256
from importlib.metadata import version
import json
from unittest.mock import patch

import numpy as np
import soundfile as sf

from battery.audio.pcm import PCM, resample
from tools.duplex_evidence_review import at, one
from tools.frozen_noisy_confirmation import historical_runtime, SNAPSHOT_SHA256
from tools.noisy_confirmation_replay import folder_for
from tools.replay_nova_source import nova_result
from tools.workflow_affirmative_audio import ROOT, RATE, references, read


OUT = ROOT / "docs/evidence/confirmation-reply-edges/acceptance.json"
GAPS = (-160, -80, -40, 0, 40, 80, 120, 400)
ACK = 2 * RATE
PACKET = RATE // 50


def stimuli():
    inputs = []
    for case, condition in (("r1-hinglish", "clean"), ("r1-hinglish-line", "noise_codec")):
        folder = folder_for("workflow-followup", case)
        item = read(folder, "browser.json")["inputs"][-1]
        wav = (folder / "caller/confirm.wav").read_bytes()
        if item["source_id"] != "confirm" or sha256(wav).hexdigest() != item["source_sha256"]:
            raise ValueError("Caller affirmative differs from its scheduled WAV")
        captured = read(ROOT / "docs/evidence/noisy-confirmation-repair", "replay.json")
        historic = one([c for c in captured["calls"] if c["batch"] == folder.name])
        span = historic["recorded_final"]["provider_segment"]["words"]
        words = [(round(a*RATE)-historic["caller_start_sample"], round(b*RATE)-historic["caller_start_sample"]) for a,b in span]
        inputs.extend((condition, gap, PCM.from_wav(wav), words) for gap in GAPS)
    _, noise = references(item, wav)
    inputs.append(("noise_only", 0, PCM.from_samples(noise, RATE), []))
    inputs.append(("silence", 0, PCM(bytes(RATE*2), RATE), []))
    # A controlled tail from the actual remote readback overlaps the ACK. Its acoustic
    # response and provenance are measured without injecting words or calling it a yes.
    browser = read(folder, "browser.json")
    turn = one([d for d in read(folder, "caller-decisions.json") if d["source"] == "confirm"])["response_turn"]
    end = one(at(browser["events"], "assistant_played", turn_id=turn))["frame"] - browser["first_frame"]
    stereo, rate = sf.read(folder / "audio.flac", dtype="int16")
    right = resample(PCM.from_samples(stereo[max(0,end-2*rate):end, 1], rate), RATE).array()
    active = np.flatnonzero(np.abs(right.astype(np.int32)) > .01*32768)
    tail = right[max(0,int(active[-1])-RATE//2):int(active[-1])+1]
    inputs.extend((name, -300, PCM.from_samples(tail.astype(float) * gain, RATE), [])
                  for name, gain in (("readback_echo", .125), ("readback_echo_half_gain", .5), ("readback_echo_unattenuated", 1.0)))
    return inputs


async def measure(rows):
    from pipecat.audio.vad.vad_analyzer import VADParams, VADState
    from pipecat.frames.frames import EndFrame, InputAudioRawFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
    from pipecat.processors.frame_processor import FrameDirection
    from agent.voice.browser_source import BROWSER_PCM, BrowserSpeechSources
    from agent.voice.confirmation_vad import ConfirmationVAD
    from agent.voice.core import SOURCE_OCCURRENCE, VAD_START, VAD_STOP
    from agent.voice.providers import _SourceIntervals

    verdicts = []
    down = FrameDirection.DOWNSTREAM
    loop = asyncio.get_running_loop()
    dispatch = loop.run_in_executor
    for kind, gap, pcm, word_offsets in rows:
        first = ACK + gap*RATE//1000
        data = bytes(first*2) + pcm.data + bytes(2*RATE*2)
        detector = ConfirmationVAD(sample_rate=RATE, params=VADParams(start_secs=VAD_START, stop_secs=VAD_STOP),
                                   awaiting_confirmation=lambda: False, listening_for_reply=lambda: lo >= ACK)
        detector.set_sample_rate(RATE)
        source = BrowserSpeechSources(lambda _: None)
        intervals = _SourceIntervals()
        submitted = 0
        onsets, stops = [], []
        async def capture(frame, _direction):
            nonlocal submitted
            if isinstance(frame, InputAudioRawFrame):
                occurrence = frame.metadata.get(SOURCE_OCCURRENCE)
                if frame.metadata.get(BROWSER_PCM):
                    intervals.add_browser(submitted, frame.audio, occurrence)
                else:
                    intervals.add(submitted, len(frame.audio)//2, None)
                submitted += len(frame.audio)//2
        source.push_frame = capture
        def inline(executor, fn, *args):
            if executor is not detector._executor:
                return dispatch(executor, fn, *args)
            future = loop.create_future()
            future.set_result(fn(*args))
            return future
        try:
            with patch.object(loop, "run_in_executor", inline):
                for lo in range(0, len(data)//2, PACKET):
                    if lo == ACK:
                        source.mark_reply_boundary()
                    audio = data[lo*2:(lo+PACKET)*2]
                    await source.process_frame(InputAudioRawFrame(audio, RATE, 1), down)
                    state = await detector.analyze_audio(audio)
                    if state == VADState.SPEAKING and not source.speaking:
                        await source.process_frame(VADUserStartedSpeakingFrame(start_secs=detector.params.start_secs), down)
                        onsets.append(lo + len(audio)//2)
                    elif state == VADState.QUIET and source.speaking:
                        await source.process_frame(VADUserStoppedSpeakingFrame(stop_secs=detector.params.stop_secs), down)
                        stops.append(lo + len(audio)//2)
                await source.process_frame(EndFrame(), down)
        finally:
            await detector.cleanup()
        def owner(spans):
            return intervals.resolve(nova_result({"words": [[a/RATE,b/RATE] for a,b in spans],
                                                  "start": 0, "duration": submitted/RATE}))
        replayed = [[first+a, first+b] for a,b in word_offsets]
        # Separate synthetic late-word probe: can words wholly after the ACK be attributed
        # even if the containing utterance started early? This is not a Nova recognition.
        interior = max(first + RATE//5, ACK + RATE//25)
        tail_source = owner([(interior, interior+RATE//10)]) if interior+RATE//10 <= first+pcm.samples else None
        verdicts.append({"condition": kind, "gap_ms": gap, "pcm16_sha256": pcm.digest, "onsets": onsets, "endpoints": stops,
                         "shifted_recorded_word_source": owner(replayed) if word_offsets else None,
                         "shifted_recorded_word_samples": replayed, "synthetic_interior_span_source": tail_source})
    return verdicts


async def report():
    rows = stimuli()
    with historical_runtime():
        before = await measure(rows)
    after = await measure(rows)
    runtime = ("agent/voice/browser_source.py", "agent/voice/caller_source.py", "agent/voice/confirmation_vad.py",
               "agent/voice/core.py", "agent/voice/providers.py", "tools/confirmation_reply_edges.py")
    return {"schema": 1, "sample_rate": RATE, "ack_sample": ACK, "packet_samples": PACKET,
            "provider_requests": 0, "prior_source_archive_sha256": SNAPSHOT_SHA256, "gaps_ms": list(GAPS),
            "candidate_source_sha256_lf": {f: sha256((ROOT/f).read_bytes().replace(b"\r\n",b"\n")).hexdigest() for f in runtime},
            "pinned_dependencies": {k: version(k) for k in ("pipecat-ai", "onnxruntime", "webrtcvad-wheels")},
            "word_timing_source": "workflow-followup-v1-r1; retained Nova word offsets translated from the recorded caller start onto each controlled gap",
            "acoustic_scope": "An acoustic onset or an isolated synthetic word span grants no authority. Translated Nova timestamps are a source-boundary stress test. The split-final trials separately use explicitly scripted provider frames.",
            "before": before, "after": after, "scripted_transcript_sqlite_trials": await conversation_trials()}


async def conversation_trials():
    """Inject provider-style final frames on the real monotonic clock and check the local bank."""
    from pipecat.frames.frames import TranscriptionFrame
    from pipecat.processors.frame_processor import FrameDirection
    from agent.voice.core import SOURCE_OCCURRENCE, SOURCE_SEGMENT_ID
    from tests.test_voice_consent_ordering import VoiceConsentOrderingTests

    harness = VoiceConsentOrderingTests()
    rows = []
    reoffer_cases = {"split_after_deadline", "unbound_then_fresh", "late_without_first_part", "incomplete_at_deadline", "unbound_twice"}
    for mode in ("split_across_900ms", "split_after_deadline", "unbound_then_fresh", "incomplete_at_deadline",
                 "late_without_first_part", "unbound_twice", "withdraw_at_one_second"):
        async with harness.call() as session:
            bank, pipe = session.bank, session.pipeline
            initial = bank._pending()
            events = []
            start = asyncio.get_running_loop().time()
            async def final(words, source, segment, *, finalized=False):
                frame = TranscriptionFrame(words, "local-fixture", "", finalized=finalized)
                frame.metadata[SOURCE_SEGMENT_ID] = segment
                if source is not None:
                    frame.metadata[SOURCE_OCCURRENCE] = session.identity_occurrences + source
                await pipe._conversation.process_frame(frame, FrameDirection.DOWNSTREAM)

            await harness.onset(session)
            await harness.endpoint(session)
            if mode != "late_without_first_part":
                await final("Yes, I" if mode == "incomplete_at_deadline" else "Yes.",
                            None if mode.startswith("unbound_") else 1, 1,
                            finalized=mode == "withdraw_at_one_second" or mode.startswith("unbound_"))
            if mode.startswith("split_"):
                await asyncio.sleep(1.10)
                harness.assertEqual(pipe._conversation._input_serial, 1)
                harness.assert_writes(session, 0)
                events.append("no_dispatch_at_1100ms")
                if mode == "split_across_900ms":
                    await final("I confirm.", 1, 2)
                else:
                    wait = await harness.event(session, "confirmation_wait")
                    harness.assertEqual(wait.wait_ms, 1300)
                    harness.assertGreaterEqual(asyncio.get_running_loop().time() - start, 2.5)
                    events.append("confirmation_wait_after_2500ms")
                    await final("I confirm.", 1, 2)
            if mode in reoffer_cases:
                offered = await harness.event(session, "agent_text")
                await harness.event(session, "audio_end")
                harness.assertEqual(offered.text, initial["readback"])
                harness.assertFalse(bank.has_delivered_proposal)
                harness.assert_writes(session, 0)
                events.append("exact_terms_reoffered_old_ack_cleared")
                if mode == "late_without_first_part":
                    await final("Yes, I confirm.", 1, 3, finalized=True)
                    harness.assertFalse(bank.has_delivered_proposal)
                    harness.assert_writes(session, 0)
                    events.append("late_original_cannot_authorize")
                harness.assertTrue(pipe.ack_played(offered.turn_id, completed=True, delivered_text=offered.text))
                harness.assertGreater(bank._pending()["played_seq"], initial["played_seq"])
                harness.assert_writes(session, 0)
                events.append("fresh_terms_played")
                if mode == "unbound_then_fresh":
                    await harness.onset(session)
                    await harness.endpoint(session)
                    await final("Yes, I confirm.", 2, 4, finalized=True)
                elif mode == "unbound_twice":
                    await harness.onset(session)
                    await harness.endpoint(session)
                    await final("Yes, I confirm.", None, 4, finalized=True)
                    await harness.event(session, "agent_text")
                    harness.assertFalse(bank.has_pending_proposal)
                    harness.assertTrue(any(e["kind"] == "proposal_closed" and e.get("reason") == "confirmation_remained_unclear" for e in bank.audit))
                    events.append("closed_after_second_ambiguous_reply")
                else:
                    await final("Yes, I confirm.", 1, 4, finalized=True)
                    harness.assert_writes(session, 0)
                    events.append("old_occurrence_cannot_authorize")
            writes = int(mode in ("split_across_900ms", "unbound_then_fresh"))
            if writes or mode == "withdraw_at_one_second":
                wait = await harness.event(session, "confirmation_wait")
                harness.assertEqual(wait.wait_ms, 1300)
                events.append("full_1300ms_window")
                if mode == "withdraw_at_one_second":
                    await asyncio.sleep(1.0)
                    harness.assert_writes(session, 0)
                    await harness.onset(session)
                    await harness.endpoint(session)
                    await final("No, wait.", 2, 2, finalized=True)
                    events.append("new_withdrawal_onset")
                await harness.event(session, "agent_text")
            harness.assert_writes(session, writes)
            callers = [r for r in bank.audit if r["seq"] > session.consent_start and r["kind"] == "caller"]
            if writes:
                harness.assertEqual([r["text"] for r in callers if r["intent"] == "affirmative"], ["Yes. I confirm." if mode.startswith("split_") else "Yes, I confirm."])
            rows.append({"case": mode, "observations": events, "sqlite_domain_writes": writes,
                         "caller_intents": [r["intent"] for r in callers],
                         "repeat_reasons": [r["reason"] for r in bank.audit if r["kind"] == "confirmation_repeat_requested"],
                         "source_segment_ids": [list(f.source_segment_ids or ()) for f in pipe.caller_finals if (f.input_turn_id or 0) > 1]})
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    result = asyncio.run(report())
    if args.write:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        with OUT.open("x", encoding="utf8", newline="\n") as stream:
            stream.write(json.dumps(result, indent=2, allow_nan=False) + "\n")
    elif read(OUT.parent, OUT.name) != result:
        raise ValueError("Immediate reply evidence differs from its saved measurement")
    print(json.dumps({mode: [(r["condition"], r["gap_ms"], r["onsets"], r["shifted_recorded_word_source"])
                             for r in result[mode]] for mode in ("before", "after")}))
