"""Offline speech adapters for the three fixed C018 browser journeys."""
import asyncio
import base64
from dataclasses import replace
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess

import numpy as np
from pipecat.frames.frames import (InputAudioRawFrame, TranscriptionFrame, TTSAudioRawFrame,
                                  TTSSpeakFrame, TTSStartedFrame, TTSStoppedFrame, VADUserStoppedSpeakingFrame)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from agent.model import TokenUsage
from agent.voice.core import INPUT_RATE, OUTPUT_RATE, TTSStreamClosedFrame
from battery.audio.pcm import PCM, resample
from runner.calls import FixtureModel


ROOT = Path(__file__).resolve().parents[1]
VOICE = "Microsoft Zira Desktop"
SUBJECT = "C018"
TX = "TX-C018-1"
SOURCE_TEXT = {
    "six": "Please convert my November twelfth Skyloom Appliances purchase to a six month installment plan, "
           "my birthday is September twenty third nineteen ninety one.",
    "twelve": "I want a twelve month installment plan on my November twelfth Skyloom Appliances purchase, "
              "and my birthday is September twenty third nineteen ninety one.",
    "change": "Wait, make that twelve months for the same purchase.",
    "yes": "Yes, I confirm.",
}
ARCHIVE = "docs/evidence/sitting1/affirmative-14-clean.wav"
ARCHIVE_SHA = "4b6c502f87612f503e42bc57c0edbd9c2a1f9de00910078a418c1229cd7be950"

# Human text is a JSON value on stdin, never PowerShell source. Only the
# built-in offline System.Speech voice runs. The result is mono PCM, not a file
# created by a provider or a recording from the machine's microphone.
_SYNTHESIZE = """
$ErrorActionPreference = 'Stop'
$q = [Console]::In.ReadToEnd() | ConvertFrom-Json
Add-Type -AssemblyName System.Speech
$speaker = New-Object System.Speech.Synthesis.SpeechSynthesizer
$stream = New-Object IO.MemoryStream
try {
  $speaker.SelectVoice($q.voice)
  $speaker.Rate = $q.rate
  $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(24000,
    [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
    [System.Speech.AudioFormat.AudioChannel]::Mono)
  $speaker.SetOutputToAudioStream($stream, $format)
  Register-ObjectEvent -InputObject $speaker -EventName SpeakProgress -SourceIdentifier receiptSpeech | Out-Null
  $speaker.Speak($q.text)
  $speaker.SetOutputToNull()
  $words = @(Get-Event -SourceIdentifier receiptSpeech | ForEach-Object {
    $e = $_.SourceEventArgs
    @($e.CharacterPosition, $e.CharacterCount, [int][math]::Round($e.AudioPosition.TotalSeconds * 24000)) -join ','
  })
  $response = @{pcm = [Convert]::ToBase64String($stream.ToArray()); words = $words}
  [Console]::Out.Write(($response | ConvertTo-Json -Compress))
} finally {
  Unregister-Event -SourceIdentifier receiptSpeech -ErrorAction SilentlyContinue
  $speaker.Dispose()
  $stream.Dispose()
}
"""


@lru_cache(maxsize=24)
def synthesize(text, rate):
    shell = shutil.which("pwsh.exe") or "powershell.exe"
    command = [shell, "-NoProfile", "-NonInteractive", "-Command", _SYNTHESIZE]
    request = json.dumps({"voice": VOICE, "rate": rate, "text": text}).encode("ascii")
    completed = subprocess.run(command, input=request, capture_output=True, timeout=25,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if completed.returncode:
        raise RuntimeError(f"Offline System.Speech failed: {completed.stderr.decode(errors='replace')}")
    response = json.loads(completed.stdout)
    pcm = PCM(base64.b64decode(response["pcm"], validate=True), OUTPUT_RATE)
    if not pcm.samples or pcm.array().max() < 200:
        raise ValueError("Offline synthesis produced no speech")
    marks = [list(map(int, entry.split(","))) for entry in response["words"]]
    return pcm, marks


def caller_sources():
    saved = (ROOT / ARCHIVE).read_bytes()
    if sha256(saved).hexdigest() != ARCHIVE_SHA:
        raise ValueError("Archived synthetic affirmative digest changed")
    sources = {}
    for key, text in SOURCE_TEXT.items():
        if key == "yes":
            wav = saved
            origin = {"kind": "archived_synthetic", "file": ARCHIVE, "model": "tts-1", "voice": "alloy"}
        else:
            wav = synthesize(text, 0)[0].wav()
            origin = {"kind": "local_cpu_synthesis", "engine": "Windows System.Speech", "voice": VOICE, "rate": 0}
        sources[key] = (wav, {"source_id": key, "text": text, "source_sha256": sha256(wav).hexdigest(),
                              "origin": origin})
    return sources


def fingerprint(pcm):
    """Duration and a normalized spectrogram of one known clip on a 16 kHz clock."""
    samples = pcm.array().astype(np.float32) / 32768
    if len(samples) < 320:
        return None
    windows = np.lib.stride_tricks.sliding_window_view(samples, 320)[::160]
    rms = np.sqrt(np.mean(windows**2, axis=1))
    active = np.flatnonzero(rms > max(.003, .045 * rms.max()))
    if not active.size:
        return None
    windows = windows[active[0]:active[-1] + 1]
    spectrum = np.abs(np.fft.rfft(windows * np.hanning(320)))
    edges = [2, 4, 6, 8, 11, 15, 21, 28, 36, 46, 59, 75, 94, 120]
    bands = np.column_stack([np.sqrt(np.sum(spectrum[:, a:b]**2, axis=1))
                             for a, b in zip(edges, edges[1:])])
    bands = np.sqrt(bands / max(1e-8, bands.max()))
    points = np.linspace(0, len(windows) - 1, 90)
    bands = np.column_stack([np.interp(points, np.arange(len(windows)), band) for band in bands.T])
    bands -= bands.mean(axis=0)
    return len(windows), bands / max(1e-8, np.linalg.norm(bands))


def compare_clip(pcm, templates):
    query = fingerprint(pcm)
    if query is None:
        return None, {}
    duration, bands = query
    scores = {key: round(float(np.sum(bands * other) * min(duration, length) / max(duration, length)), 4)
              for key, (length, other) in templates.items()}
    ordered = sorted(scores, key=scores.get, reverse=True)
    if not ordered:
        return None, scores
    best = ordered[0]
    runner_up = scores[ordered[1]] if len(ordered) > 1 else 0
    selected = best if scores[best] >= .68 and scores[best] - runner_up >= .06 else None
    return selected, scores


class ClipTranscriber(FrameProcessor):
    """Match actual decoded uplink PCM at a real Silero endpoint to a fixed speech lexicon."""
    fake = False  # Select the production Silero VAD instead of the tone detector.
    uncertain = False

    def __init__(self, sources):
        super().__init__()
        self.samples_per_connection = {}
        self.sources = sources
        self.templates = {key: fingerprint(resample(PCM.from_wav(wav), INPUT_RATE))
                          for key, (wav, _) in sources.items()}
        self.pcm = bytearray()
        self.start_sample = 0
        self.matches = []

    def _endpoint_match(self, start, end, occurrence):
        segment = PCM(bytes(self.pcm[2 * start:2 * end]), INPUT_RATE)
        key, scores = compare_clip(segment, self.templates)
        return {"start_sample": start, "end_sample": end, "pcm_sha256": sha256(segment.data).hexdigest(),
                "source_id": key, "scores": scores, "source_occurrence": occurrence}

    def match_endpoint(self, end, occurrence):
        current = self._endpoint_match(self.start_sample, end, occurrence)
        self.start_sample = end
        self.matches.append(current)
        if current["source_id"] is None and "withdraw" in self.templates:
            # Align the whole negative utterance across its natural pauses. Never
            # build an affirmative from fragments or cross an already matched input.
            for count in (2, 3):
                parts = self.matches[-count:]
                if len(parts) < count or any(p["source_id"] is not None for p in parts):
                    break
                ids = [p["source_occurrence"] for p in parts]
                start = parts[0]["start_sample"]
                if (any(type(i) is not int for i in ids) or ids != list(range(ids[0], ids[0] + count))
                        or end - start > 10 * INPUT_RATE):
                    break
                combined = self._endpoint_match(start, end, occurrence)
                if combined["source_id"] == "withdraw":
                    self.matches[-count:] = [{**combined, "segments": parts}]
                    return "withdraw"
        return current["source_id"]

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction is FrameDirection.DOWNSTREAM and isinstance(frame, InputAudioRawFrame):
            self.pcm.extend(frame.audio)
            return
        await self.push_frame(frame, direction)
        if direction is not FrameDirection.DOWNSTREAM or not isinstance(frame, VADUserStoppedSpeakingFrame):
            return
        end = len(self.pcm) // 2
        key = self.match_endpoint(end, frame.metadata.get("source_occurrence"))
        if key:
            final = TranscriptionFrame(self.sources[key][1]["text"], "local-template", "", finalized=True)
            final.metadata.update(frame.metadata)
            await self.push_frame(final, direction)


class LocalTTS(FrameProcessor):
    uncertain = False
    connected_once = False
    submitted_characters = 0

    def __init__(self):
        super().__init__()
        self.utterances = []

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        if direction is not FrameDirection.DOWNSTREAM or not isinstance(frame, TTSSpeakFrame):
            await self.push_frame(frame, direction)
            return
        pcm, marks = await asyncio.to_thread(synthesize, frame.text, 1)
        context = frame.reply_context_id
        self.utterances.append({"context_id": context, "text": frame.text, "sample_rate": pcm.rate,
                                "samples": pcm.samples, "pcm_sha256": sha256(pcm.data).hexdigest(),
                                "source_word_marks": marks,
                                "mark_columns": ["text_offset", "text_length", "source_onset_sample"],
                                "engine": "Windows System.Speech", "voice": VOICE, "rate": 1})
        await self.push_frame(TTSStartedFrame(context_id=context), direction)
        for pos in range(0, len(pcm.data), 4800):
            await self.push_frame(TTSAudioRawFrame(pcm.data[pos:pos + 4800], pcm.rate, 1,
                                                  context_id=context), direction)
            await asyncio.sleep(0)
        await self.push_frame(TTSStoppedFrame(context_id=context), direction)
        await self.push_frame(TTSStreamClosedFrame(context), direction)


class JourneyModel(FixtureModel):
    def __init__(self, *, api_key, model_id):
        if api_key is not None:
            raise ValueError("The synthetic model must run without a provider credential")
        self.model_id = model_id  # The normal ledger validates the configured model envelope.
        self.caller_index = None

    def complete(self, messages, tools, *, on_token, on_first_delta, **_limits):
        caller = max(i for i, m in enumerate(messages) if m["role"] == "user")
        if caller != self.caller_index:
            self.caller_index = caller
            key = next(k for k, text in SOURCE_TEXT.items() if text == messages[caller]["content"])
            reads = {json.loads(m["content"])["code"] for m in messages[caller + 1:] if m["role"] == "tool"}
            calls = []
            if key in ("six", "twelve"):
                if "identity_verified" not in reads:
                    calls.append({"name": "verify_identity", "args": {"full_name": "", "date_of_birth": "1991-09-23",
                                                                      "mobile_last4": ""}})
                if "purchases_listed" not in reads:
                    calls.append({"name": "list_purchases", "args": {}})
            if key == "yes":
                calls.append({"name": "commit_action", "args": {"proposal_id": "$pending"}})
            else:
                calls.append({"name": "convert_to_emi", "args": {"transaction_id": TX,
                                                                  "term_months": 6 if key == "six" else 12}})
            self.begin({"control": calls})
        on_first_delta()
        return replace(super().complete(messages, tools, on_token=on_token), usage=TokenUsage(1, 1))
