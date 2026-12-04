"""One capped, unformatted Nova-3 replay of the existing live diagnostic mobile read-back."""

import argparse
import asyncio
import json
from pathlib import Path

from pipecat.frames.frames import TranscriptionFrame

from agent import Agent, ModelReply, ScriptedModel
from bank import Bank
from battery.audio.pcm import resample
from runner.budget import Bound, Caps, atomic_lines, speech_cost_nusd
from runner.journal import run_lock
from .calibration import _digits, _listen, _load_wav, _rows
from .core import INPUT_RATE, VoicePipeline
from .providers import DEEPGRAM_REGION, STT_MODEL, FakeTTS, deepgram_services


def _source(directory):
    plans = _rows(directory / "plan.jsonl")
    matches = [r for r in _rows(directory / "checks.jsonl") if r.get("check") == "agent-mobile"]
    if (len(plans) != 1 or plans[0].get("mode") != "live" or plans[0].get("region") != DEEPGRAM_REGION
            or plans[0].get("stt_model") != STT_MODEL or len(matches) != 1):
        raise ValueError("Expected an existing live India voice probe with one mobile read-back")
    row = matches[0]
    if row.get("mode") != "live" or row.get("wav") != "agent-mobile.wav" or row["stt"]["outcome"] != "caller_final":
        raise ValueError("Expected the original saved and transcribed mobile WAV")
    waveform = resample(_load_wav(directory, row), INPUT_RATE)
    seconds = (waveform.samples + 2 * INPUT_RATE - 1) // INPUT_RATE  # include _feed's 1 s trailing silence
    if not waveform.samples or seconds > 24:
        raise ValueError("Mobile WAV exceeds its original diagnostic STT input cap")
    return plans[0], row, waveform, seconds


def _segment(frame):
    if not isinstance(frame, TranscriptionFrame):
        return None
    result = frame.result
    channel = getattr(result, "channel", None)
    alternatives = getattr(channel, "alternatives", [])
    if not alternatives or not getattr(result, "is_final", False):
        return None
    top = alternatives[0]
    return {"display":top.transcript, "words":[{k:getattr(w, k, None) for k in
             ("word", "punctuated_word", "start", "end", "confidence", "language")}
             for w in (top.words or [])]}


async def _replay(waveform, seconds, key):
    caps = Caps(audio_seconds=seconds)
    stt, _ = deepgram_services(key, caps, smart_format=False)
    segments = []
    @stt.event_handler("on_before_push_frame")
    async def capture(_, frame):
        segment = _segment(frame)
        if segment is not None:
            segments.append(segment)

    bank = Bank()
    model = ScriptedModel([ModelReply("Okay.")])
    model.caps = caps
    voice = VoicePipeline(Agent(model, bank), stt, FakeTTS(), vad=True)
    try:
        async with asyncio.timeout(65):
            await voice.start()
            if stt._connection is None:
                raise RuntimeError("The regional STT socket did not connect")
            result = await _listen(voice, stt, waveform, "")
    finally:
        try:
            await asyncio.wait_for(voice.close(), 15)
        finally:
            bank.close()
    result.update(segments=segments, meter_uncertain=stt.uncertain,
                  stt_connection_samples=list(stt.samples_per_connection.values()))
    return result


def replay_once(directory, ledger, key):
    if not ledger.calibration:
        raise ValueError("A replay must use the shared calibration ledger")
    plan, source, waveform, seconds = _source(directory)
    out = directory / "diagnostics/mobile-no-smart-format"
    ticket = f"{plan['batch']}/mobile-no-smart-format/{source['wav_sha256']}"
    with run_lock(out):
        path = out / "replay.jsonl"
        prior = _rows(path)
        if prior:
            if len(prior) == 1 and prior[0].get("ticket") == ticket:
                return prior[0]
            raise ValueError("Saved replay identity changed")
        bound = Bound(deepgram=speech_cost_nusd(seconds, 0, margin=True))
        ledger.reserve(plan["batch"], [(ticket, bound)])
        record = {"mode":"live", "region":DEEPGRAM_REGION, "stt_model":STT_MODEL, "smart_format":False,
                  "punctuate":True, "numerals":False, "ticket":ticket, "state":"started",
                  "source_wav":source["wav"], "wav_sha256":source["wav_sha256"],
                  "input_pcm_sha256":waveform.digest, "source_stt_request_ids":source["stt"]["stt_request_ids"],
                  "original_display":source["stt"]["recognized_text"], "expected_digits":source["expected_digits"],
                  "cap_seconds":seconds, "reserved_deepgram_nusd":bound.deepgram}
        atomic_lines(path, [record])
        try:
            from runner.speech_lease import provider_lease
            with provider_lease(ledger,ticket):
                result = asyncio.run(_replay(waveform, seconds, key))
        except Exception as error:
            record.update(state="failed", error=type(error).__name__)
            atomic_lines(path, [record])
            raise
        rounded = sum((n + INPUT_RATE - 1) // INPUT_RATE for n in result["stt_connection_samples"])
        words = [word["word"] for segment in result["segments"] for word in segment["words"] if word["word"]]
        record.update(state="completed", result=result, display_digits=_digits(result["recognized_text"]),
                      raw_word_digits=_digits(" ".join(words)) if words else None,
                      rounded_stt_seconds=rounded, modeled_deepgram_nusd=speech_cost_nusd(rounded, 0))
        atomic_lines(path, [record])
        # Keep the original full Deepgram reservation, including on failure or process death.
        return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", type=Path, required=True)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--confirm-rules-approved", action="store_true", required=True)
    args = parser.parse_args()
    from runner.__main__ import key_from_local, project_ledger
    row = replay_once(args.probe, project_ledger(calibration=True), key_from_local("DEEPGRAM_API_KEY"))
    print(json.dumps({k:row.get(k) for k in ("state","expected_digits","display_digits","raw_word_digits",
                                             "cap_seconds","reserved_deepgram_nusd")}))
    return int(row["state"] != "completed" or row["result"]["outcome"] != "caller_final")


if __name__ == "__main__":
    raise SystemExit(main())
