"""Render four local speech illustrations or transcribe the exact reviewer media offline."""

from __future__ import annotations

import argparse
import base64
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from xml.sax.saxutils import escape

import numpy as np
import soundfile as sf

from battery.audio.pcm import PCM, resample
from tx_voice.normalizer import format_for_tts


ROOT = Path(__file__).resolve().parents[1]
AUDIO = Path("web/public/showcase/audio")
FILM = Path("web/public/showcase/media/incident-with-captions.mp4")
TRANSCRIPTS = Path("docs/evidence/showcase-audio/transcripts.json")
INDEPENDENT = Path("docs/evidence/showcase-audio/nemotron.json")
TIMING = Path("docs/evidence/showcase-audio/cancellation-timing.json")
RATE = 24_000
ILLUSTRATIONS = {
    "guard-on-refused": "guard-enforced-rupees",
    "logging-only-committed": "logging-only-rupees",
    "barge-before-1280ms": "interruption-server-rupees",
    "barge-after-90ms": "interruption-receiver-rupees",
}
PRINCIPAL = "The purchase is INR 14635.24 in total."
INSTALLMENT = "Your regular installment is INR 2585.56 each month."

# The spoken amount still comes from the product normalizer. Mark the two
# syllables of “paise” for the US Windows voice used only in these illustrations.
WINDOWS_SPEECH = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$voice = New-Object System.Speech.Synthesis.SpeechSynthesizer
$buffer = New-Object IO.MemoryStream
try {
    $voice.SelectVoice('Microsoft Zira Desktop')
    $format = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(24000,
        [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono)
    $voice.SetOutputToAudioStream($buffer, $format)
    $voice.SpeakSsml([Console]::In.ReadToEnd())
    $voice.SetOutputToNull()
    [Console]::Out.Write([Convert]::ToBase64String($buffer.ToArray()))
} finally {
    $voice.Dispose()
    $buffer.Dispose()
}
"""


def _trim_silence(samples: np.ndarray) -> np.ndarray:
    active = np.flatnonzero(np.abs(samples.astype(np.int32)) > 100)
    if not active.size:
        raise ValueError("Expected an audible speech channel")
    return samples[max(0, active[0] - RATE // 100):active[-1] + RATE // 100 + 1]


@lru_cache
def _local_line(text: str) -> np.ndarray:
    spoken = escape(format_for_tts(text)).replace(" paise", ' <phoneme alphabet="x-microsoft-sapi" ph="p ay s ey">paise</phoneme>')
    ssml = f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="en-US">{spoken}</speak>'
    shell = shutil.which("pwsh.exe") or "powershell.exe"
    pcm = subprocess.check_output([shell, "-NoProfile", "-NonInteractive", "-Command", WINDOWS_SPEECH],
                                  input=ssml.encode("ascii"), timeout=25)
    return _trim_silence(np.frombuffer(base64.b64decode(pcm, validate=True), dtype="<i2"))


def _caller(source: Path) -> np.ndarray:
    # The left channel contains only the original synthetic caller. Reuse the
    # complete utterance, including its internal pauses, on the new timeline.
    stereo, rate = sf.read(source, dtype="int16", always_2d=True)
    if stereo.shape[1] != 2:
        raise ValueError(f"Expected two channels in {source.name}")
    return _trim_silence(resample(PCM.from_samples(stereo[:, 0], rate), RATE).array())


def _cut(line: np.ndarray, seconds: float) -> np.ndarray:
    cut = line[:round(seconds * RATE)].copy()
    # Ramp the last 8 ms to avoid introducing a click at the scripted interruption.
    edge = round(.008 * RATE)
    cut[-edge:] = np.rint(cut[-edge:] * np.linspace(1, 0, edge))
    return cut


def render_illustrations(root: Path = ROOT) -> None:
    """Create separate illustrations. The archived audio and its timing never change."""
    audio = root / AUDIO
    for original, slug in ILLUSTRATIONS.items():
        caller = _caller(audio / f"{original}.flac")
        if original in {"guard-on-refused", "logging-only-committed"}:
            first = _local_line(PRINCIPAL)
            second = _cut(_local_line("You asked for a twelve-month installment plan."), .62)
            agent = np.concatenate([first, np.zeros(RATE // 7, np.int16), second])
            entry = len(agent) + RATE // 2
            reply = ("I couldn't apply that request." if original == "guard-on-refused"
                     else "I've converted your purchase to a twelve-month installment plan.")
            end_pause = np.zeros(entry + len(caller) + RATE // 3 - len(agent), np.int16)
            agent = np.concatenate([agent, end_pause, _local_line(reply)])
        else:
            first = _local_line(INSTALLMENT)
            tail = _local_line("The final installment is due at the end of the term.")
            # Deliberately scripted overlap. Historical receiver timings belong
            # exclusively to the original measurement.json and receiver audio.
            entry = len(first) + RATE // 6
            overlap = 1.5 if original == "barge-before-1280ms" else .10
            agent = np.concatenate([first, np.zeros(RATE // 6, np.int16), _cut(tail, overlap)])
        mix = np.zeros((max(len(agent), entry + len(caller)) + RATE // 5, 2), np.int16)
        mix[:len(agent), 1] = agent
        mix[entry:entry + len(caller), 0] = caller
        flac = audio / f"{slug}.flac"
        sf.write(flac, mix, RATE, subtype="PCM_16")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(flac), "-c:a", "libmp3lame",
                        "-b:a", "128k", str(flac.with_suffix(".mp3"))], check=True)
        print(f"Rendered {slug} ({len(mix) / RATE:.2f} s)", flush=True)


def _decode(path: Path, channel: int) -> np.ndarray:
    pcm = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0",
                                   "-af", f"pan=mono|c0=c{channel}", "-ar", "16000", "-f", "f32le", "-"])
    return np.frombuffer(pcm, dtype="<f4")


def media_paths(root: Path):
    from tools.build_showcase_assets import CLIP_SPECS

    for slug in sorted({*CLIP_SPECS, *ILLUSTRATIONS.values(), "slot-06-principal"}):
        yield root / AUDIO / f"{slug}.flac"
        if slug != "slot-06-principal":
            yield root / AUDIO / f"{slug}.mp3"
    yield root / FILM


def transcribe(root: Path = ROOT) -> dict:
    from faster_whisper import WhisperModel, __version__

    model = WhisperModel("small.en", device="cpu", compute_type="int8", cpu_threads=4, local_files_only=True)
    rows = {}
    for path in media_paths(root):
        n_channels = 1 if path.suffix == ".mp4" else sf.info(path).channels
        row = {"sha256": sha256(path.read_bytes()).hexdigest()}
        for speaker, channel in (("agent", n_channels - 1), ("caller", 0)):
            if speaker == "caller" and n_channels == 1:
                continue
            samples = _decode(path, channel)
            segments, _ = model.transcribe(samples, language="en", beam_size=5,
                                           condition_on_previous_text=False, vad_filter=True)
            row[speaker] = " ".join(segment.text.strip() for segment in segments).strip()
        rows[path.relative_to(root).as_posix()] = row
        print(f"Transcribed {path.name}", flush=True)
    return {"recognizer": "Systran/faster-whisper-small.en", "faster_whisper_version": __version__,
            "decoder": "CPU int8, 4 threads, beam 5, English, VAD on, no prompt or previous-text conditioning",
            "files": rows}


def independent_paths(root: Path):
    for path in media_paths(root):
        if path.suffix == ".flac" or path.stem in ILLUSTRATIONS.values() or path == root / FILM:
            yield path


def transcribe_independent(decoder: Path, model: Path, root: Path = ROOT) -> dict:
    from tools.slot06_evidence import MODEL_SHA

    if sha256(model.read_bytes()).hexdigest() != MODEL_SHA:
        raise ValueError("Expected the project's pinned Nemotron 3.5 ASR Q8_0 weights")
    version = subprocess.check_output([str(decoder), "--version"], text=True).strip()
    inputs = list(independent_paths(root))
    rows = {}
    with TemporaryDirectory() as tmp:
        waves = Path(tmp) / "inputs"
        waves.mkdir()
        output = Path(tmp) / "recognition"
        for path in inputs:
            channel = 0 if path == root / FILM else sf.info(path).channels - 1
            sf.write(waves / f"{path.name}.wav", _decode(path, channel), 16000, subtype="PCM_16")
        subprocess.run([str(decoder), "transcribe", str(waves), "--model", str(model), "--device", "cpu",
                        "--language", "en", "--verbatim", "--no-punctuation", "--concurrency", "1",
                        "--format", "json", "--output-dir", str(output)], check=True)
        for path in inputs:
            prediction = json.loads((output / f"{path.name}.json").read_bytes())
            rows[path.relative_to(root).as_posix()] = {"sha256": sha256(path.read_bytes()).hexdigest(),
                                                      "agent": prediction["text"].strip()}
    return {"recognizer": "nvidia/nemotron-3.5-asr-streaming-0.6b", "model_sha256": MODEL_SHA,
            "decoder": f"{version}, CPU Q8_0, English, verbatim, no punctuation model, no phrase boosts",
            "files": rows}


def check_transcripts(root: Path = ROOT) -> dict:
    report = json.loads((root / TRANSCRIPTS).read_bytes())
    rows = report["files"]
    expected = {path.relative_to(root).as_posix() for path in media_paths(root)}
    shipped = {p.relative_to(root).as_posix() for p in (root / AUDIO).iterdir() if p.suffix in {".flac", ".mp3"}}
    shipped.update(p.relative_to(root).as_posix() for p in (root / FILM).parent.glob("*.mp4"))
    if expected != shipped:
        raise ValueError(f"Reviewer media differ from the audio specification: {sorted(shipped ^ expected)}")
    if rows.keys() != expected:
        raise ValueError("Offline recognition inventory does not cover the reviewer media")
    for relative, row in rows.items():
        if row["sha256"] != sha256((root / relative).read_bytes()).hexdigest():
            raise ValueError(f"Audio changed since the recorded local listening check: {relative}")
        if not row["agent"]:
            raise ValueError(f"Missing agent-channel recognition for {relative}")
    independent = json.loads((root / INDEPENDENT).read_bytes())["files"]
    expected_independent = {path.relative_to(root).as_posix() for path in independent_paths(root)}
    if independent.keys() != expected_independent:
        raise ValueError("Independent decoder inventory does not cover the expected reviewer media")
    for relative, row in independent.items():
        if row["sha256"] != rows[relative]["sha256"] or not row["agent"]:
            raise ValueError(f"Independent recognition differs from the shipped input: {relative}")
    return report


def cancellation_timing(bulk: Path, root: Path = ROOT) -> dict:
    """Extract only public cancellation timestamps, after checking the original trace bytes."""
    cohort = "chrome-misbehaving-benchmark"
    slots = json.loads((root / f"docs/evidence/{cohort}/slots.json").read_bytes())["slots"]
    report = {}
    for number in (13, 14):
        slot = next(row for row in slots if row["slot"] == number)
        raw = (bulk / f"slot-{number}/trace.jsonl").read_bytes()
        digest = sha256(raw).hexdigest()
        if digest != slot["sha256"]["trace.jsonl"]:
            raise ValueError(f"Original slot {number} trace differs from the study digest")
        trace = [json.loads(line) for line in raw.splitlines()]
        yes = next(e for e in trace if e["kind"] == "caller_transcript" and e["source_occurrence"] == 2)
        onset = next(e for e in trace if e["kind"] == "speech_started" and e["t_ms"] > yes["t_ms"])
        if number == 13:
            bank = next(e["events"] for e in trace if e["kind"] == "bank_audit")
            caller = next(e for e in bank if e["kind"] == "caller" and e["source_occurrence"] == 2)
            delta = next(e for e in bank if e["kind"] == "state_delta")
            clocks = {"bank_t_ms": {"caller": caller["t_ms"], "state_delta": delta["t_ms"]},
                      "pipeline_t_ms": {"caller_transcript": yes["pipeline_t_ms"], "speech_started": onset["pipeline_t_ms"]}}
        else:
            hold = next(e for e in trace if e["kind"] == "confirmation_wait")
            clocks = {"session_t_ms": {"caller_transcript": yes["t_ms"], "confirmation_wait": hold["t_ms"],
                                       "speech_started": onset["t_ms"]}}
        report[str(number)] = {"source": f"results/local/{cohort}/slot-{number}/trace.jsonl", "sha256": digest, **clocks}
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--render", action="store_true", help="Render only the four new local-voice illustrations")
    modes.add_argument("--audit", action="store_true", help="Decode every shipped audio format and the film, offline on CPU")
    modes.add_argument("--audit-independent", action="store_true", help="Decode the retained FLACs, new MP3s and archival film with Nemotron on CPU")
    modes.add_argument("--check", action="store_true", help="Match shipped media to the retained recognition inputs")
    modes.add_argument("--extract-timing", type=Path, metavar="PUBLIC_COHORT_DIR",
                       help="Extract the two checksum-matched public cancellation traces")
    parser.add_argument("--decoder", type=Path, help="Local nemo-speech executable for --audit-independent")
    parser.add_argument("--model", type=Path, help="Local pinned Nemotron Q8_0 GGUF for --audit-independent")
    args = parser.parse_args()
    if args.render:
        render_illustrations()
    elif args.audit or args.audit_independent or args.extract_timing:
        if args.audit:
            report, output = transcribe(), ROOT / TRANSCRIPTS
        elif args.audit_independent:
            if not args.decoder or not args.model:
                parser.error("Supply the local --decoder and --model to repeat independent recognition")
            report, output = transcribe_independent(args.decoder, args.model), ROOT / INDEPENDENT
        else:
            report, output = cancellation_timing(args.extract_timing), ROOT / TIMING
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    else:
        print(f"Matched {len(check_transcripts()['files'])} media files to offline recognition inputs")
