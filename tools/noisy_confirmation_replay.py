"""Replay four recorded C029 source histories with their original Nova observations and receiver clocks."""

import argparse
import asyncio
from hashlib import sha256
import json
from math import ceil, floor
from pathlib import Path
from unittest.mock import patch

import soundfile as sf

from tools.duplex_evidence_review import at, one, validate_segment
from tools.live_receipt_stages import turn_output
from tools.replay_nova_source import nova_result
from tools.workflow_affirmative_audio import RATE, ROOT, audit_affirmative, read, require


AREA = ROOT / "docs/evidence"
CASES = (("workflow-fix", "r3-hinglish-line"), ("workflow-followup", "r1-hinglish-line"),
         ("workflow-followup", "r2-hinglish-line"), ("workflow-followup", "r1-hinglish"))
REPORT = AREA / "noisy-confirmation-repair/replay.json"
WIDTH = RATE // 50


def folder_for(phase, case):
    return AREA / (phase + "-voice-panel") / f"public-voice-{phase}-v1-{case}"


def archived_final(trace, segments, after_ms, clip_start, clip_end):
    """The late-event schema has no segment ID. Accept only an exclusive one-to-one temporal correspondence."""
    candidates = [e for e in trace if e["t_ms"] > after_ms and
                  (e["kind"] == "late_caller_final" or e["kind"] == "caller_transcript" and e.get("final") is True)]
    event = one(candidates)
    require(event, "No unique caller recognition after the readback")
    used = [i for e in at(trace, "caller_transcript", final=True) if e is not event for i in e.get("source_segment_ids", [])]
    remaining = [s for s in segments if s["id"] not in used]
    segment = one(remaining)
    require(segment and segment is segments[-1] and sorted(used) == list(range(1, segment["id"])),
            "Prior transcript segments do not uniquely account for the rest of the call")
    if event["kind"] == "caller_transcript":
        require(event.get("source_segment_ids") == [segment["id"]], "Final transcript segment ID differs")
        link = "explicit_trace_segment_id"
    else:
        require(not event.get("source_segment_ids") and at(trace, "late_caller_final") == [event],
                "Ambiguous late-final correspondence")
        link = "sole_remaining_segment_and_sole_late_event"
    words = segment.get("words")
    require(event.get("source_occurrence") == segment.get("source_occurrence") and segment.get("socket_index") == 0
            and words and all(round(start*RATE) < clip_end and clip_start < round(end*RATE) for start, end in words)
            and all(0 <= a < b <= segment["submitted_samples"]/RATE for a, b in words)
            and all(left[1] <= right[0] for left, right in zip(words, words[1:])), "Final words do not align to the caller WAV")
    return event, segment, link


def inspect_call(folder):
    folder = Path(folder)
    acoustic = audit_affirmative(folder)
    require(acoustic["status"] == "speech_observed_in_decoded_uplink", "Decoded affirmative or independent clocks were unavailable")
    browser, speech = read(folder, "browser.json"), read(folder, "speech.json")
    trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
    bank = one(at(trace, "bank_audit"))["events"]
    proposal = one(at(bank, "proposal"))
    decision = one([d for d in read(folder, "caller-decisions.json") if d["source"] == "confirm"])
    turn = decision["response_turn"]
    delivered = one(at(trace, "assistant_played", turn_id=turn, text=proposal["readback"]))
    played = one(at(bank, "played", proposal_id=proposal["proposal_id"], completed=True, text=proposal["readback"]))
    require(delivered and played and proposal["seq"] < played["seq"] <= decision["bank_cursor"]
            and proposal["account_id"] == "C029" and proposal["action"] == "block_card", "Unproven archived proposal delivery")
    stereo, rate = sf.read(folder / "audio.flac", dtype="int16", always_2d=True)
    output = turn_output(turn, trace, browser, stereo[:, 1])
    require(output["browser_and_server_played"] and output["right_pcm"]["active_ms"] > 0
            and output["browser_played_frame"] < browser["inputs"][-1]["start_frame"], "The receiver did not complete the terms first")
    offsets = [a["clock_offset_samples"] for a in acoustic["clock_anchors"]]
    # Use the latest clock anchor and the next full input frame. No pre-readback samples may benefit from the reply gate.
    edge = ceil(output["browser_played_frame"] * RATE/rate + max(offsets))
    pcm, pcm_rate = sf.read(folder / "uplink.flac", dtype="int16")
    start, end = acoustic["decoded_start_sample"], acoustic["decoded_end_sample"]
    require(pcm.ndim == 1 and pcm_rate == RATE and 0 < edge < start < end <= len(pcm), "Invalid decoded audio clock")
    for m in speech["matches"]:
        validate_segment(m, pcm)
    event, segment, link = archived_final(trace, speech["live_stt_segments"], delivered["t_ms"], start, end)
    require(round(segment["words"][0][0] * RATE) > edge, "The provider word begins before verified playout")
    earlier = [m for m in speech["matches"] if m["end_sample"] <= edge]
    stops = [s for s in at(trace, "speech_ended") if s["t_ms"] < delivered["t_ms"]]
    require(len(earlier) == len(stops) >= 2, "Missing live endpoint clock anchors")
    # Server t_ms logs the stop observation. pipeline_t_ms separately subtracts the configured VAD hangover.
    clock_ms = [s["t_ms"] - m["end_sample"] * 1000/RATE for s, m in zip(stops, earlier)]
    require(max(clock_ms) - min(clock_ms) < 40, "Server and decoded clocks diverged before the reply")
    later = bank[played["seq"]:]
    disarm = next(e for e in later if e.get("proposal_id") == proposal["proposal_id"] and
                  (e["kind"] == "proposal_closed" or e["kind"] == "caller" and e.get("intent") == "affirmative"))
    close = edge + ceil((disarm["t_ms"] - played["t_ms"]) * RATE/1000)
    require(close >= end, "Proposal closed before the spoken response")
    return {"folder": folder, "acoustic": acoustic, "pcm": pcm, "speech": speech, "event": event, "segment": segment,
            "offer_sample": edge, "close_sample": close, "server_clock_offsets_ms": clock_ms, "segment_link": link,
            "bank_affirmative_seq": disarm["seq"] if disarm["kind"] == "caller" else None,
            "readback": {"proposal_id": proposal["proposal_id"], "bank_played_seq": played["seq"], "turn_id": turn,
                         "text": delivered["text"], "server_played_ms": delivered["t_ms"], "browser_played_frame": output["browser_played_frame"],
                         "decoded_gate_boundary_sample": edge, "observed_disarm_bank_seq": disarm["seq"],
                         "observed_disarm_bank_event": disarm["kind"], "mapped_disarm_sample": close,
                         "clock_anchors": acoustic["clock_anchors"]}}


class ReplaySource:
    """Track exact submitted PCM, then resolve each recorded word span at its original submission landmark."""

    def __init__(self, segments):
        from agent.voice.providers import _SourceIntervals
        self.intervals = _SourceIntervals()
        self.pending = iter(segments)
        self.next_segment = next(self.pending, None)
        self.last_id = segments[-1]["id"]
        self.submitted = 0
        self.raw_sample = 0
        self.digest = sha256()
        self.segments = []
        self.spans = {}

    async def push(self, frame, direction):
        from pipecat.frames.frames import InputAudioRawFrame
        from agent.voice.browser_source import BROWSER_PCM
        from agent.voice.core import SOURCE_OCCURRENCE
        if not isinstance(frame, InputAudioRawFrame):
            return
        first = self.submitted
        self.digest.update(frame.audio)
        self.submitted += len(frame.audio)//2
        occurrence = frame.metadata.get(SOURCE_OCCURRENCE)
        if type(occurrence) is int and occurrence > 0 and frame.metadata.get(BROWSER_PCM) is True:
            self.intervals.add_browser(first, frame.audio, occurrence)
            self.spans.setdefault(occurrence, [first, self.submitted])[1] = self.submitted
        else:
            self.intervals.add(first, len(frame.audio)//2, None)
        while self.next_segment and self.next_segment["submitted_samples"] <= self.submitted:
            s = self.next_segment
            require(s["submitted_samples"] == self.submitted, "Original submission does not land on a replayed frame")
            resolved = {"id": s["id"], "original_occurrence": s["source_occurrence"],
                        "resolved_occurrence": self.intervals.resolve(nova_result(s)),
                        "submitted_samples": self.submitted, "input_sample_at_submission_landmark": self.raw_sample}
            if s["id"] == self.last_id:
                resolved["resolved_word_occurrences"] = [self.intervals.resolve(nova_result({**s, "words": [word]}))
                                                         for word in s["words"]]
            self.segments.append(resolved)
            self.next_segment = next(self.pending, None)


async def reconstruct(context, *, candidate):
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams, VADState
    from pipecat.frames.frames import EndFrame, InputAudioRawFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
    from pipecat.processors.frame_processor import FrameDirection
    from agent.voice.browser_source import BrowserSpeechSources
    from agent.voice.confirmation_vad import ConfirmationVAD
    from agent.voice.core import VAD_START, VAD_STOP

    pcm = context["pcm"]
    params = VADParams(start_secs=VAD_START, stop_secs=VAD_STOP)
    listening = False
    if candidate:
        detector = ConfirmationVAD(sample_rate=RATE, params=params, awaiting_confirmation=lambda: False,
                                   listening_for_reply=lambda: listening)
    else:
        detector = SileroVADAnalyzer(sample_rate=RATE, params=params)
    detector.set_sample_rate(RATE)
    source = ReplaySource(context["speech"]["live_stt_segments"])
    tagger = BrowserSpeechSources(lambda _: None)
    tagger.push_frame = source.push
    down = FrameDirection.DOWNSTREAM
    settled = VADState.QUIET
    first = len(pcm) % WIDTH or WIDTH
    data = pcm.astype("<i2", copy=False).tobytes()
    edges = []
    gate_block = None
    loop = asyncio.get_running_loop()
    dispatch = loop.run_in_executor

    def inline_analyzer(executor, function, *args):
        if executor is not detector._executor:
            return dispatch(executor, function, *args)
        # Public analyze_audio still runs every mode transition and its exact CPU routine in order.
        done = loop.create_future()
        done.set_result(function(*args))
        return done

    lo = 0
    try:
        with patch.object(loop, "run_in_executor", inline_analyzer):
            for hi in range(first, len(pcm)+1, WIDTH):
                opened = context["offer_sample"] <= lo < context["close_sample"]
                if opened and not listening:
                    gate_block = lo
                    if candidate:
                        tagger.mark_reply_boundary()
                listening = opened
                audio = data[2*lo:2*hi]
                source.raw_sample = hi
                await tagger.process_frame(InputAudioRawFrame(audio, RATE, 1), down)
                state = await detector.analyze_audio(audio)
                if state in (VADState.QUIET, VADState.SPEAKING) and state != settled:
                    settled = state
                    if state == VADState.SPEAKING:
                        await tagger.process_frame(VADUserStartedSpeakingFrame(start_secs=detector.params.start_secs), down)
                        edges.append({"kind": "start", "source_occurrence": tagger.current, "sample": hi})
                    else:
                        await tagger.process_frame(VADUserStoppedSpeakingFrame(stop_secs=detector.params.stop_secs), down)
                        edges.append({"kind": "stop", "source_occurrence": tagger.current, "sample": hi})
                lo = hi
            await tagger.process_frame(EndFrame(), down)
    finally:
        await detector.cleanup()
    require(source.submitted == len(pcm) and source.next_segment is None and source.digest.digest() == sha256(data).digest(),
            "Replay did not preserve the complete recorded PCM or every submitted final")
    target = source.segments[-1]
    post = [e for e in edges if e["sample"] > context["offer_sample"]]
    spans = [{"source_occurrence": k, "start_sample": v[0], "end_sample": v[1]} for k, v in source.spans.items()]
    return {"mode": "delivered_proposal" if candidate else "historical_ordinary", "processed_input_samples": len(pcm),
            "submitted_pcm_sha256": source.digest.hexdigest(), "first_input_frame_samples": first,
            "first_full_frame_after_readback": gate_block, "edges": edges, "source_spans": spans, "segments": source.segments,
            "reply": reply_order(context, target, post, source.spans)}


def reply_order(context, target, post, spans):
    from agent.voice.core import EMPTY_REPLY_STT_LIMIT, STT_SETTLE_SECONDS
    occurrence = target["resolved_occurrence"]
    starts = [e["sample"] for e in post if e["kind"] == "start"]
    stops = [e["sample"] for e in post if e["kind"] == "stop"]
    bound = (type(occurrence) is int and len(starts) == len(stops) == 1 and target.get("resolved_word_occurrences")
             and all(i == occurrence for i in target["resolved_word_occurrences"])
             and all(e["source_occurrence"] == occurrence for e in post)
             and context["offer_sample"] <= spans[occurrence][0] <= starts[0] < stops[0])
    elapsed = None
    historical = round(1000 * STT_SETTLE_SECONDS)
    extended = round(1000 * EMPTY_REPLY_STT_LIMIT)
    limits = {"ordinary_settle": historical, "empty_reply_to_delivered_terms": extended}
    timing = {k: "no_fresh_bound_endpoint" for k in limits}
    if bound:
        # The archived final happened on the session clock. Decode timing is bounded by all preceding
        # real stop landmarks and one 20 ms media frame, independently of the provider's buffered sample count.
        offset = context["server_clock_offsets_ms"]
        diff = context["event"]["t_ms"] - stops[0]*1000/RATE
        elapsed = [floor(diff-max(offset)-20), ceil(diff-min(offset)+20)]
        for k, limit in limits.items():
            if elapsed[0] + (stops[0]-starts[0])*1000/RATE < 0:
                timing[k] = "unproven_order_after_onset"
            elif elapsed[0] > limit:
                timing[k] = "after_window"
            elif elapsed[1] <= limit:
                timing[k] = "within_window"
            else:
                timing[k] = "indeterminate_at_deadline"
    return {"onsets": starts, "endpoints": stops, "resolved_occurrence": occurrence,
            "word_source_occurrences": target.get("resolved_word_occurrences"), "fresh_bound_endpoint": bool(bound),
            "recorded_final_ms_after_replayed_endpoint_range": elapsed, "settle_limits_ms": limits,
            "arrival_at_observed_wall_time": timing}


async def replay_call(folder):
    c = inspect_call(folder)
    before = await reconstruct(c, candidate=False)
    after = await reconstruct(c, candidate=True)
    original_matches = [{k: m[k] for k in ("source_occurrence", "start_sample", "end_sample")} for m in c["speech"]["matches"]]
    require(before["source_spans"] == original_matches and all(s["resolved_occurrence"] == s["original_occurrence"]
            for s in before["segments"]), "Historical reconstruction differs from original source or provider ownership")
    def earlier(arm):
        return ([e for e in arm["edges"] if e["sample"] < c["offer_sample"]],
                [s for s in arm["source_spans"] if s["end_sample"] <= c["offer_sample"]], arm["segments"][:-1])
    unchanged = earlier(before) == earlier(after)
    event, segment = c["event"], c["segment"]
    names = ("admission.json", "caller-decisions.json", "result.json")
    files = {**c["acoustic"]["evidence_sha256"], **{name: sha256((c["folder"]/name).read_bytes()).hexdigest() for name in names}}
    from bank.bank import _AFFIRMATIVES, _normal_reply
    return {"batch": c["acoustic"]["batch"], "input_files_sha256": files, "provider_requests": 0,
            "caller_wav_sha256": c["acoustic"]["caller_wav_sha256"], "readback": c["readback"],
            "caller_start_sample": c["acoustic"]["decoded_start_sample"], "caller_end_sample": c["acoustic"]["decoded_end_sample"],
            "all_pre_readback_edges_spans_and_segment_sources_unchanged": unchanged,
            "recorded_final": {"trace_kind": event["kind"], "text": event["text"], "server_t_ms": event["t_ms"],
                               "text_is_affirmative": _normal_reply(event["text"]) in _AFFIRMATIVES,
                               "source_occurrence": event.get("source_occurrence"), "trace_input_turn_id": event["input_turn_id"],
                               "bank_affirmative_seq": c["bank_affirmative_seq"], "segment_link": c["segment_link"],
                               "provider_segment": segment},
            "before": before, "after": after}


async def build():
    calls = [await replay_call(folder_for(*key)) for key in CASES]
    from importlib.metadata import version
    files = ("agent/voice/core.py", "agent/voice/confirmation_vad.py", "agent/voice/browser_source.py",
             "agent/voice/providers.py", "tools/noisy_confirmation_replay.py")
    return {"schema": 1, "scope": "recorded_pcm_nova_finals_and_original_proposal_state", "provider_requests": 0, "calls": calls,
            "runtime_source_sha256_lf": {f: sha256((ROOT/f).read_bytes().replace(b"\r\n", b"\n")).hexdigest() for f in files},
            "software": {key: version(key) for key in ("pipecat-ai", "onnxruntime", "webrtcvad-wheels")}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--write", action="store_true")
    action.add_argument("--check", action="store_true")
    args = parser.parse_args()
    from tools.frozen_noisy_confirmation import historical
    report = asyncio.run(historical("replay"))
    if args.write:
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        with REPORT.open("x", encoding="utf8", newline="\n") as f:
            json.dump(report, f, indent=2, ensure_ascii=False, allow_nan=False)
            f.write("\n")
    else:
        require(json.loads(REPORT.read_bytes()) == report, "Saved noisy confirmation replay differs from reconstruction")
    print(json.dumps({r["batch"]: r["after"]["reply"] for r in report["calls"]}))
