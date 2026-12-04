"""Capture the three exact card-suffix utterances using the ordinary streamed Aura adapter."""
import argparse
import asyncio
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
from unittest.mock import patch

from agent import Agent, ModelReply, ScriptedModel
from agent.voice.calibration import _collect_reply, _send_input, _write_wav
from agent.voice.core import INPUT_RATE, OUTPUT_RATE, VoicePipeline
from agent.voice.providers import FakeSTT, TTS_MODEL
from bank import Bank
from battery.audio.pcm import PCM
from runner.budget import atomic_lines
from tools.browser_aura_funding import BOUND, CAPS, open_session


CALL = "0e17c427f1744ec38800fa2edbb67655"
TRACE_SHA256 = "02732cf4ff84612b8818700e5069526468ce4b808420e8d5f731fdac8bc3116f"
READBACK = "Please confirm that you want me to block the debit card ending in two zero zero one. Do you confirm?"
RESULT = ("Your debit card ending in 2001 has been blocked. If you find it, you can request a replacement "
          "through the app or by visiting a branch. Would you like me to arrange a replacement card now?")
UTTERANCES = {"canonical-readback": READBACK, "result-numerals": RESULT,
              "result-spelled": RESULT.replace("2001", "two zero zero one")}


def plan(trace):
    data = trace.read_bytes()
    if sha256(data).hexdigest() != TRACE_SHA256:
        raise ValueError("Expected the recorded G1 cards trace")
    rows = [json.loads(line) for line in data.splitlines()]
    if rows[0]["session_id"] != CALL:
        raise ValueError("Unexpected call ID")
    for turn, text in [(2, READBACK), (3, RESULT)]:
        if [r["text"] for r in rows if r["kind"] == "assistant_played" and r["turn_id"] == turn] != [text]:
            raise ValueError("The source utterance differs from the delivered turn")
    count = sum(map(len, UTTERANCES.values()))
    if count != 489 or count > CAPS.agent_chars:
        raise ValueError("The fixed diagnostic exceeds its plan")
    return {"source_call": CALL, "source_trace_sha256": TRACE_SHA256, "model": TTS_MODEL, "texts": UTTERANCES,
            "characters": count, "reservation_nusd": BOUND.deepgram, "sample_rate": OUTPUT_RATE,
            "output": "new provider PCM before WebRTC encoding", "external_model_calls": 0}


async def capture(out, tts_factory):
    tts = tts_factory()
    model = ScriptedModel([ModelReply(text) for text in UTTERANCES.values()])
    model.caps = CAPS
    records = []
    bank = Bank()
    stt = FakeSTT()
    voice = VoicePipeline(Agent(model, bank), stt, tts)
    try:
        await voice.start()
        for name, text in UTTERANCES.items():
            # Scripted input releases one model reply. The captured output is exclusively
            # the passed Aura adapter's PCM. No microphone, STT socket or LLM is opened.
            # Preserve the original owner spelling for the control. The product's
            # later card-ending formatter would turn both post-commit inputs into C.
            submitted = []
            with ExitStack() as stack:
                stack.enter_context(patch("agent.voice.core._format_card_endings", new=lambda original: original, create=True))
                if hasattr(tts, "run_tts"):
                    send = tts.run_tts

                    async def observe_provider_input(value, context_id):
                        if submitted or value not in (text, text + " "):
                            raise ValueError("Provider input diverged from the fixed A/B text")
                        submitted.append(value)
                        async for frame in send(value, context_id):
                            yield frame

                    stack.enter_context(patch.object(tts, "run_tts", observe_provider_input))
                await _send_input(voice, stt, PCM(bytes(640), INPUT_RATE), "Continue.")
                pcm, stream = await _collect_reply(voice)
            if (stream.get("outcome") != "audio_end" or stream.get("spoken_text") != text or
                    stream.get("starts") != 1 or stream.get("stops") != 1 or stream.get("unmatched_stops") or
                    pcm.rate != OUTPUT_RATE or not pcm.samples):
                raise ValueError(f"Incomplete or mismatched Aura output for {name}")
            if not voice.ack_played(stream["turn_id"], completed=True, delivered_text=text):
                raise ValueError("The direct PCM collector could not finish the reply")
            if hasattr(tts, "run_tts") and len(submitted) != 1:
                raise ValueError("Missing the exact text at Aura's provider input")
            records.append({"case": name, "input_text": text, **_write_wav(out, name, pcm), "stream": stream,
                            **({"provider_input_text": submitted[0]} if submitted else {})})
            atomic_lines(out / "capture.jsonl", records)
    finally:
        try:
            await voice.close()
        finally:
            bank.close()
    return records


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("--capture", type=Path, metavar="NEW_DIRECTORY",
                        help="Prepay one live Aura connection and save three WAVs")
    args = parser.parse_args()
    config = plan(args.trace)
    if args.capture is None:
        print(json.dumps(config))
        return
    out = args.capture.resolve()
    out.mkdir(parents=True, exist_ok=False)
    atomic_lines(out / "plan.json", [config])
    funded = open_session(out)
    try:
        records = asyncio.run(capture(out, funded.tts_factory))
    finally:
        billing = funded.close()
    print(json.dumps({"wavs": [r["wav"] for r in records], "billing": billing["status"],
                      "out": str(out)}))


if __name__ == "__main__":
    main()
