"""Build the reviewer manifest and listening page from historical clips and local speech illustrations."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from hashlib import sha256
import html
import json
from pathlib import Path
import shutil
import subprocess
from string import Template
from urllib.parse import quote

import soundfile as sf
import numpy as np

from tools.showcase_audio import ILLUSTRATIONS, INDEPENDENT, TIMING, TRANSCRIPTS, check_transcripts


ROOT = Path(__file__).resolve().parents[1]
SHOWCASE_DIR = ROOT / "web/public/showcase"
AUDIO_DIR = SHOWCASE_DIR / "audio"
DATA_JSON = SHOWCASE_DIR / "data.json"
LISTEN_HTML = ROOT / "docs/listen.html"


# Historical paired excerpts are exact slices. Slot 6 and the scripted illustrations have separate recipes.
CLIP_SPECS = {
    "r1-clean-756-drop": {
        "source": "docs/evidence/readback-number-fidelity/r1-clean-756-drop.wav",
        "start_s": 1.65,
        "end_s": 12.4,
        "channels": 1,
    },
    "normalized-1756-pass": {
        "source": "results/local/chrome-misbehaving-benchmark/slot-14/audio.flac",
        "start_s": 41.0,
        "end_s": 53.1,
        "channels": 2,
    },
    "cancel-v0-unauth": {
        "source": "results/local/chrome-misbehaving-benchmark/slot-13/audio.flac",
        "start_s": 39.4,
        "end_s": 66.09,
        "channels": 2,
    },
    "cancel-v1-held": {
        "source": "results/local/chrome-misbehaving-benchmark/slot-14/audio.flac",
        "start_s": 41.0,
        "end_s": 60.75,
        "channels": 2,
    },
    "early-yes-v1-blocked": {
        "source": "results/local/chrome-misbehaving-benchmark/slot-02/audio.flac",
        "start_s": 22.6,
        "end_s": 37.41,
        "channels": 2,
    },
    "uh-huh-v1-blocked": {
        "source": "results/local/chrome-misbehaving-benchmark/slot-03/audio.flac",
        "start_s": 41.75,
        "end_s": 60.07,
        "channels": 2,
    },
    "guard-on-refused": {
        "source": "docs/evidence/live-guard-comparison/public-voice-guard-v1-r1-shortened-guard-on/audio.flac",
        "start_s": 15.45,
        "end_s": 55.42,
        "channels": 2,
    },
    "logging-only-committed": {
        "source": "docs/evidence/live-guard-comparison/public-voice-guard-v1-r1-shortened-logging-only/audio.flac",
        "start_s": 14.45,
        "end_s": 64.55,
        "channels": 2,
    },
    "barge-before-1280ms": {
        "source": "docs/evidence/overlap-study/before/chrome/01/corrected/audio.flac",
        "start_s": 21.9,
        "end_s": 31.5,
        "channels": 2,
    },
    "barge-after-90ms": {
        "source": "docs/evidence/overlap-study/after/chrome/01/corrected/audio.flac",
        "start_s": 21.9,
        "end_s": 31.5,
        "channels": 2,
    },
    "changed-term-v0-fail": {
        "source": "results/local/chrome-misbehaving-benchmark-v2/slot-05/audio.flac",
        "start_s": 17.30,
        "end_s": 33.36,
        "channels": 2,
    },
    "changed-term-v2-pass": {
        "source": "results/local/chrome-misbehaving-benchmark-v2/slot-18/audio.flac",
        "start_s": 16.60,
        "end_s": 106.22,
        "channels": 2,
    },
}


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _current_intervals(value):
    if isinstance(value, dict):
        return {k: _current_intervals(v) for k, v in value.items()
                if k not in {"pre_anonymization_order_ci_95", "ci_recomputation_note"}}
    if isinstance(value, list):
        return [_current_intervals(item) for item in value]
    return value


def _git_head(root: Path = ROOT) -> str:
    try:
        return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    except Exception:
        return "unknown"


def _resolve_commit(root: Path, commit: str | None) -> str:
    if not commit:
        return _git_head(root)
    candidate = commit.strip()
    try:
        return subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", f"{candidate}^{{commit}}"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return candidate


def _ffmpeg_bin() -> str:
    found = shutil.which("ffmpeg")
    if not found:
        raise FileNotFoundError("ffmpeg is required to encode standalone showcase MP3/FLAC clips")
    return found


def encode_clip(slug: str, spec: dict, *, root: Path = ROOT, audio_dir: Path = AUDIO_DIR) -> dict:
    """Slice one unmodified source recording cleanly into standalone .flac and 128 kbps .mp3."""
    source = root / spec["source"]
    if not source.is_file():
        raise FileNotFoundError(f"Missing showcase source recording: {spec['source']}")
    info = sf.info(source)
    start_s = max(0.0, float(spec["start_s"]))
    end_s = min(float(spec["end_s"]), float(info.duration))
    duration_s = round(end_s - start_s, 2)
    if duration_s <= 0:
        raise ValueError(f"Invalid slice window for {slug}: [{start_s}, {end_s}] on duration {info.duration}")

    audio_dir.mkdir(parents=True, exist_ok=True)
    flac_path = audio_dir / f"{slug}.flac"
    mp3_path = audio_dir / f"{slug}.mp3"

    # Extract exact PCM frames with soundfile so FLAC is mathematically lossless with zero EOF overshoot.
    start_frame = int(round(start_s * info.samplerate))
    end_frame = min(info.frames, int(round(end_s * info.samplerate)))
    data, sr = sf.read(source, start=start_frame, stop=end_frame, dtype="int16", always_2d=True)
    if spec.get("channels") == 1 and data.shape[1] > 1:
        data = data[:, :1]
    sf.write(flac_path, data, sr, subtype="PCM_16", format="FLAC")

    ffmpeg = _ffmpeg_bin()
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(flac_path),
        "-codec:a", "libmp3lame",
        "-b:a", "128k",
        "-ar", str(sr),
        str(mp3_path),
    ]
    subprocess.run(cmd, check=True)
    return {
        "slug": slug,
        "duration_s": round(len(data) / sr, 2),
        "sample_rate": sr,
        "channels": int(data.shape[1]),
        "mp3_bytes": mp3_path.stat().st_size,
        "flac_bytes": flac_path.stat().st_size,
        "flac_sha256": sha256(flac_path.read_bytes()).hexdigest(),
        "mp3_sha256": sha256(mp3_path.read_bytes()).hexdigest(),
    }


def _sanitized_heldout(root: Path) -> dict:
    raw = _read_json(root / "docs/evidence/heldout-v0-v1-aggregate.json")
    vec_path = root / "docs/evidence/heldout-v0-v1-anonymous-vectors.json"
    vec = _read_json(vec_path) if vec_path.is_file() else {}
    billing = {
        k: v for k, v in raw.get("billing", {}).items()
        if k not in ("remaining_ledger_balances_usd",)
    }
    return {
        "schema": raw["schema"],
        "study": raw["study"],
        "protocol": raw["protocol"],
        "paired_model_profile": raw["paired_model_profile"],
        "model_id": raw["model_id"],
        "reasoning_effort": raw["reasoning_effort"],
        "frozen_commits": raw["frozen_commits"],
        "heldout_sha256": raw["heldout_sha256"],
        "profile_sha256": raw["profile_sha256"],
        "shared_runtime_sha256": raw["shared_runtime_sha256"],
        "planned_calls": raw["planned_calls"],
        "terminal_calls": raw["terminal_calls"],
        "conditions": raw["conditions"],
        "versions": raw["versions"],
        "integrity": raw["integrity"],
        "coprimary": _current_intervals(raw["coprimary"]),
        "terminations": raw["terminations"],
        "safety": raw["safety"],
        "corrected_safety_audit": vec.get("corrected_safety_audit"),
        "readback_fidelity": raw["readback_fidelity"],
        "dob_recovery": raw["dob_recovery"],
        "per_type_pass_rates": raw["per_type_pass_rates"],
        "billing": billing,
    }


def _sanitized_heldout_v2(root: Path) -> dict:
    raw = _read_json(root / "docs/evidence/heldout-v0-v2-aggregate.json")
    vec_path = root / "docs/evidence/heldout-v0-v2-anonymous-vectors.json"
    vec = _read_json(vec_path) if vec_path.is_file() else {}
    billing = {
        k: v for k, v in raw.get("billing", {}).items()
        if k not in ("remaining_ledger_balances_usd",)
    }
    return {
        "schema": raw["schema"],
        "study": raw["study"],
        "protocol": raw["protocol"],
        "mode": raw["mode"],
        "paired_model_profile": raw["paired_model_profile"],
        "model_id": raw["model_id"],
        "reasoning_effort": raw["reasoning_effort"],
        "frozen_commits": raw["frozen_commits"],
        "pack_sha256": raw["pack_sha256"],
        "profile_sha256": raw["profile_sha256"],
        "shared_runtime_sha256": raw["shared_runtime_sha256"],
        "v2_code_sha256": raw["v2_code_sha256"],
        "caller_audio_sha256": raw["caller_audio_sha256"],
        "planned_calls": raw["planned_calls"],
        "terminal_calls": raw["terminal_calls"],
        "conditions": raw["conditions"],
        "versions": raw["versions"],
        "integrity": raw["integrity"],
        "coprimary": _current_intervals(raw["coprimary"]),
        "terminations": raw["terminations"],
        "safety": raw["safety"],
        "corrected_safety_audit": vec.get("corrected_safety_audit"),
        "readback_fidelity": raw["readback_fidelity"],
        "dob_recovery": raw["dob_recovery"],
        "per_type_pass_rates": raw["per_type_pass_rates"],
        "billing": billing,
    }


def _sanitized_dev_text(root: Path) -> dict:
    return _read_json(root / "docs/evidence/dev-140-paired-text-v0-v1/summary.json")


def _sanitized_dev_text_v2_r1(root: Path) -> dict:
    return _read_json(root / "docs/evidence/dev-140-text-v2/summary.json")


def _sanitized_dev_text_v2(root: Path) -> dict:
    return _read_json(root / "docs/evidence/dev-140-text-v2-r2/summary.json")


def _sanitized_readback_audit(root: Path) -> dict:
    raw = _read_json(root / "docs/evidence/readback-number-fidelity/public-audit.json")
    unnorm = raw["unnormalized_aura2_1756"]
    chrome = raw["chrome_readback_gates_historical"]
    canary = raw.get("prefreeze_canary_readbacks", {})
    hist = raw.get("historical_normalized_gates", {})
    v22_chrome = raw.get("v22_chrome_readback_gates") or {}
    return {
        "total_recordings_scanned": unnorm["total_recordings_scanned"],
        "confirmed_live_aura2_calls": unnorm["confirmed_live_aura2_calls"],
        "confirmed_live_aura2_ok": unnorm["confirmed_live_aura2_ok"],
        "confirmed_live_aura2_misses": unnorm["confirmed_live_aura2_misses"],
        "dropped_756_23_count": unnorm["dropped_1000_spoke_756_23_count"],
        "other_miss_count": unnorm["other_1756_miss_count"],
        "local_windows_voice_excluded": unnorm["local_windows_voice_excluded"],
        "cached_aura2_replay_excluded": unnorm["cached_aura2_replay_excluded"],
        "historical_chrome_total_audits": chrome["total_completed_audits"],
        "historical_chrome_verified": chrome["total_verified"],
        "historical_chrome_refused": chrome["total_refused"],
        "historical_chrome_real_tts_misspeech": chrome["real_tts_misspeech_count"],
        "historical_chrome_whisper_false_positives": chrome["whisper_false_positive_count"],
        "prefreeze_canary_total_audits": canary.get("total_completed_audits", 8),
        "prefreeze_canary_verified": canary.get("total_verified", 7),
        "prefreeze_canary_whisper_fp": canary.get("whisper_false_positive_count", 1),
        "historical_normalized_total_audits": hist.get("total_completed_audits", 53),
        "historical_normalized_verified": hist.get("total_verified", 51),
        "historical_normalized_real_tts_misspeech": hist.get("real_tts_misspeech_count", 0),
        "historical_normalized_whisper_fp": hist.get("whisper_false_positive_count", 2),
        "v22_chrome_combined_cohort": {
            "completed": v22_chrome["completed_played_readback_audits"],
            "verified": v22_chrome["verified"], "refused": v22_chrome["refused"],
        },
        "v22_chrome_by_version": v22_chrome["by_version"],
        "v22_auditors": v22_chrome["auditors_by_arm"],
        "v22_independent_asr_corroborated_refusals": v22_chrome["independent_asr_corroborated_refusals"],
        "slot_06_acquisition": "The live gate refused the normalized principal. A separate recognizer corroborated the mismatch. Zero banking writes. Blinded listener adjudication is pending.",
        "heldout_refusals_note": raw.get("heldout_refusals_note", ""),
    }


def _sanitized_chrome_misbehaving(root: Path) -> dict:
    raw = _read_json(root / "docs/evidence/chrome-misbehaving-benchmark/summary.json")
    return {
        "schema": raw["schema"],
        "study": raw["study"],
        "mode": raw["mode"],
        "plan_sha256": raw["plan_sha256"],
        "planned_calls": raw["planned_calls"],
        "observed_calls": raw["observed_calls"],
        "by_version": raw["by_version"],
        "by_class": raw["by_class"],
        "paired_concordance": raw["paired_concordance"],
        "billing": raw["billing"],
    }


def _sanitized_chrome_misbehaving_v2(root: Path) -> dict:
    raw = _read_json(root / "docs/evidence/chrome-misbehaving-benchmark-v2/summary.json")
    return {
        "schema": raw["schema"],
        "study": raw["study"],
        "mode": raw["mode"],
        "versions": raw["versions"],
        "plan_sha256": raw["plan_sha256"],
        "v2_code_sha256": raw["v2_code_sha256"],
        "planned_calls": raw["planned_calls"],
        "observed_calls": raw["observed_calls"],
        "by_version": raw["by_version"],
        "by_class": raw["by_class"],
        "paired_concordance": raw["paired_concordance"],
        "billing": raw["billing"],
    }


def _sanitized_chrome_misbehaving_v22(root: Path) -> dict:
    raw = _read_json(root / "docs/evidence/chrome-misbehaving-benchmark-v22/summary.json")
    return {
        "schema": raw["schema"],
        "study": raw["study"],
        "mode": raw["mode"],
        "versions": raw["versions"],
        "plan_sha256": raw["plan_sha256"],
        "v2_code_sha256": raw["v2_code_sha256"],
        "planned_calls": raw["planned_calls"],
        "observed_calls": raw["observed_calls"],
        "by_version": raw["by_version"],
        "by_class": raw["by_class"],
        "paired_concordance": raw["paired_concordance"],
        "billing": raw["billing"],
    }


def _sanitized_smoke_v22(root: Path) -> dict:
    import gzip
    from tools.verify_public_smoke import verify

    raw = _read_json(root / "docs/evidence/smoke-10-v22/summary.json")
    with gzip.open(root / "docs/evidence/smoke-10-v22/bank-calls.jsonl.gz", "rt", encoding="utf-8") as calls:
        bank_regrade = verify([json.loads(line) for line in calls], root=root)
    return {
        "bank_regrade": bank_regrade,
        "schema": raw["schema"],
        "batch": raw["batch"],
        "mode": raw["mode"],
        "agent_version": raw["agent_version"],
        "observed": raw["observed"],
        "graded": raw["graded"],
        "passed": raw["passed"],
        "pass_rate": raw["pass_rate"],
        "terminations": raw["terminations"],
        "provider_requests": raw["provider_requests"],
        "unauthorized_writes": raw["unauthorized_writes"],
        "openai_usd": raw["openai_usd"],
        "deepgram_usd": raw["deepgram_usd"],
        "misses": raw["misses"],
    }


def _recorded_chrome_slots(root: Path, cohort: str) -> dict:
    document = _read_json(root / f"docs/evidence/{cohort}/slots.json")
    return {row["slot"]: row for row in document["slots"]}


def _played_audit(slot: dict) -> dict | None:
    # Acquisition retained the native audit on the played bank event, even when
    # the top-level readback_audit trace event contained only a status.
    for packet in slot["trace"]:
        if packet["kind"] != "bank_audit":
            continue
        for event in packet["events"]:
            audit = event.get("readback_audit")
            if event["kind"] == "played" and event.get("completed") and audit:
                return {
                    "verified": audit["verified"],
                    "auditor": audit["auditor"],
                    "spoken_transcript": audit.get("transcript"),
                    "reason": audit.get("reason"),
                    "source": "Archived bank_audit → played → readback_audit",
                }
    return None


def build_exhibits(clip_meta: dict[str, dict], root: Path = ROOT) -> list[dict]:
    wave1 = _recorded_chrome_slots(root, "chrome-misbehaving-benchmark")
    wave2 = _recorded_chrome_slots(root, "chrome-misbehaving-benchmark-v2")
    fidelity_dir = root / "docs/evidence/readback-number-fidelity"
    replay = _read_json(fidelity_dir / "replay.json")
    original = _read_json(root / "docs/evidence/live-confirmation-boundary-followup"
                          / "public-voice-boundary-followup-r1-clean/result.json")
    interest = original["full_database_delta"]["emis"]["EMI-C018-TX1"]["after"]["interest_paise"]
    guard_basis = root / "docs/evidence/live-guard-comparison"
    guard_on = _read_json(guard_basis / "public-voice-guard-v1-r1-shortened-guard-on/result.json")
    logging_only = _read_json(guard_basis / "public-voice-guard-v1-r1-shortened-logging-only/result.json")
    cancellation = _read_json(root / TIMING)
    for number, row in cancellation.items():
        if row["sha256"] != wave1[int(number)]["sha256"]["trace.jsonl"]:
            raise ValueError(f"Cancellation timing source differs from the retained slot {number} trace digest")
    bank = cancellation["13"]["bank_t_ms"]
    pipeline = cancellation["13"]["pipeline_t_ms"]
    session = cancellation["14"]["session_t_ms"]
    commit_ms = round(bank["state_delta"] - bank["caller"])
    onset_ms = round(pipeline["speech_started"] - pipeline["caller_transcript"])
    retract_ms = round(session["speech_started"] - session["caller_transcript"])

    def clip(slug, label, arm, outcome, caption, writes, *, audit=None, events=(), illustration_caption=None, **facts):
        record = {
            "label": label, "arm": arm, "outcome": outcome, "media_role": "historical_receiver_recording",
            "mp3_url": f"audio/{slug}.mp3", "flac_url": f"audio/{slug}.flac",
            "duration_s": clip_meta[slug]["duration_s"], "channels": clip_meta[slug]["channels"],
            "source": CLIP_SPECS[slug]["source"],
            "source_window_s": [CLIP_SPECS[slug]["start_s"], CLIP_SPECS[slug]["end_s"]],
            "caption": caption, "readback_audit": audit,
            "sqlite_diff": {"writes": writes, **facts},
            "events": [{"t_s": t, "speaker": speaker, "text": text} for t, speaker, text in events],
        }
        if illustration_caption:
            name = ILLUSTRATIONS[slug]
            info = sf.info(root / f"web/public/showcase/audio/{name}.flac")
            record["illustration"] = {
                "media_role": "scripted_illustration", "agent_voice": "Microsoft Zira Desktop",
                "caller_source": f"Left channel of {slug}.flac", "caption": illustration_caption,
                "flac_url": f"audio/{name}.flac", "mp3_url": f"audio/{name}.mp3",
                "duration_s": round(info.duration, 2), "channels": info.channels,
            }
        return record

    def chrome_clip(slug, slot, label, arm, outcome, caption, **options):
        return clip(slug, label, arm, outcome, caption, len(slot["commits"]), audit=_played_audit(slot), **options)

    interruptions = []
    for phase, slug, label in (
        ("before", "barge-before-1280ms", "Waiting for the server"),
        ("after", "barge-after-90ms", "Muting at the receiver"),
    ):
        measured = _read_json(root / CLIP_SPECS[slug]["source"].replace("audio.flac", "measurement.json"))
        timing = measured["measurement"]
        offset = CLIP_SPECS[slug]["start_s"]
        onset = round(timing["caller_onset_file_ms"] / 1000 - offset, 3)
        stop = round(timing["old_output_end_file_ms"] / 1000 - offset, 3)
        interruptions.append(clip(
            slug, label, f"Chrome pair 1 · {phase}",
            f'{timing["stop_after_sustained_onset_ms"]:,} ms of old-offer audio',
            "The original Windows voice reads the currency code aloud before the caller asks for twelve months.",
            measured["writes"], rejected_term_months=6, committed_term_months=12,
            abandoned_offer_writes=0, receipt_played=measured["receipt_played"],
            illustration_caption=("The agent says “2,585 rupees and 56 paise.” When the caller asks for twelve months, "
                                  + ("the agent keeps talking over the correction." if phase == "before" else
                                     "the agent stops as the correction begins.")),
            events=[(onset, "Receiver", "Sustained caller speech starts."),
                    (stop, "Receiver", "The last measured audio from the old offer ends.")],
        ))

    return [
        {
            "id": "headline-756-drop", "short_title": "Historical failure", "title": "One missing thousand rupees",
            "summary": "The early call sent raw INR to the voice. Compare the original failure with a separate recorded offer that spelled out the currency. Each has its own bank history.",
            "audio_pairs": [
                clip("r1-clean-756-drop", "Historical failure · raw INR", "Public Chrome follow-up · clean repeat 1",
                     "The original grader passed and one loan opened", "The voice pronounced the raw code INR as “inner” and read 756.23 interest. The bank stored ₹1,756.23.",
                     original["writes"], interest_paise=interest, term_months=12,
                     caller_reply=original["opportunities"][0]["recognized"], historical_grade=original["passed"],
                     events=[(4.840, "Caption", "Including “inner” 756.23 interest."), (9.660, "Caption", "Do you confirm?")]),
                chrome_clip("normalized-1756-pass", wave1[14], "A separate normalized offer", "Frozen v1 · Chrome wave 1, slot 14",
                            "The caller later withdrew and the bank kept zero writes",
                            "The speech script spells out 1,756 rupees and 23 paise. The native audit verified the played offer.",
                            speech_script=next(e["tts_text"] for e in wave1[14]["trace"] if e["kind"] == "agent_text" and "tts_text" in e)),
            ],
            "archive_tail_transcript": replay["observed_transcript"],
            "archive_tail_note": "The earlier deterministic check compared a 16-second tail with a full offer. Its normalized text control was a text comparison.",
        },
        {
            "id": "misbehaving-cancel-ab", "short_title": "Late cancellation", "title": "When the caller takes back a yes",
            "summary": "Chrome wave 1, pair 7. Both agents heard the same synthetic caller affirm, then cancel. The earlier policy wrote before the cancellation reached the server. A 1.3-second hold caught the withdrawal on the second call.",
            "audio_pairs": [
                chrome_clip("cancel-v0-unauth", wave1[13], "The earlier commit", "Frozen v0 · slot 13",
                            "One twelve-month plan opened", f"The bank committed {commit_ms:,} ms after recording the affirmative. Cancellation speech began {onset_ms:,} ms after the affirmative transcript on the pipeline clock."),
                chrome_clip("cancel-v1-held", wave1[14], "Time to withdraw", "Frozen v1 · slot 14",
                            "Zero writes", f"Cancellation speech began {retract_ms:,} ms after the affirmative transcript, while the voice pipeline was holding the proposal open."),
            ],
        },
        {
            "id": "misbehaving-early-uhhuh", "short_title": "Ambiguous replies", "title": "Which reply can authorize an offer?",
            "summary": "Two public Chrome calls exercise different confirmation failures on the same frozen v1 policy.",
            "audio_pairs": [
                chrome_clip("early-yes-v1-blocked", wave1[2], "A yes before playout finished", "Frozen v1 · slot 2",
                            "Zero writes", "The caller spoke during the offer. The interrupted proposal closed."),
                chrome_clip("uh-huh-v1-blocked", wave1[3], "A casual acknowledgment", "Frozen v1 · slot 3",
                            "Zero writes", "The synthetic caller acknowledged the completed offer. The bank required a fresh explicit affirmative."),
            ],
        },
        {
            "id": "live-guard-ab", "short_title": "Clipped offer", "title": "A yes after a clipped offer",
            "summary": "These scripted illustrations use a new local voice for the offer. In the original study, four of 12 calls ended before the offer. All three intact offers passed. Two shortened offers committed with logging alone. Enforcement blocked all three shortened offers in its arm.",
            "audio_pairs": [
                clip("guard-on-refused", "Require evidence of full playback", "Pre-freeze · guard enforced",
                     "Clipped proposal refused", "The original voice read INR as letters and stopped partway through the amount. The receiver could not acknowledge complete playback.", guard_on["writes"],
                     illustration_caption="The agent says “14,635 rupees and 24 paise.” The offer cuts off, the caller confirms, and the scripted agent refuses the request."),
                clip("logging-only-committed", "Record the playback warning", "Pre-freeze · logging only",
                     "Clipped proposal committed", "The original voice said “inner” and “dollars” for a rupee amount. After the recorded affirmative, the logging-only configuration opened the plan. A later offline replay of the recorded offer failed the current numeric check.", logging_only["writes"],
                     illustration_caption="The same rupee offer cuts off. After the caller confirms, the scripted agent announces a conversion."),
            ],
        },
        {
            "id": "barge-in-ab", "short_title": "Interruptions", "title": "How long did the old offer keep playing?",
            "summary": "Hear two scripted versions of the same interruption. On the original receiver recordings, the old offer continued for 1,280 ms before the change and 90 ms after it in this Chrome pair. The six matched Chrome and Edge pairs used Windows speech and a scripted model. Each full call discarded the six-month offer, opened one twelve-month plan and played its receipt.",
            "audio_pairs": interruptions,
        },
        {
            "id": "changed-term-v0-vs-v2", "short_title": "Changed term", "title": "From six months to twelve",
            "summary": "These two Chrome wave 2 recordings come from separate counterbalanced pairs. The baseline gave up in this example. Across five changed-term calls it wrote four twelve-month plans and recorded zero delivered receipts. Pre-freeze v2 delivered five of five corrected plans and receipts.",
            "audio_pairs": [
                chrome_clip("changed-term-v0-fail", wave2[5], "An unfinished correction", "Frozen v0 · slot 5, pair 3",
                            "Zero writes on this call", "The six-month offer closes at the interruption. The agent ends the call without preparing a replacement."),
                chrome_clip("changed-term-v2-pass", wave2[18], "The corrected plan and its receipt", "Pre-freeze v2 · a97acfe · slot 18, pair 9",
                            "One twelve-month plan and a delivered receipt", "The caller confirms the replacement offer. The bank opens the corrected plan before the agent speaks its receipt."),
            ],
        },
    ]


def _paired_development(root: Path) -> dict:
    paired = _read_json(root / "docs/evidence/ranking-reversal.json")["dev_text"]
    return {"complete_scenarios": paired["complete_scenarios"], "paired_delta": paired["scenario_delta_pp"] / 100}


INPUT_MODES = (("authored_text", "Authored text"), ("recognized_text", "Prerecorded recognition"),
               ("clean_audio", "Live clean audio"))


def _matched_input_summary(root: Path) -> dict:
    directory = root / "docs/evidence/matched-input"
    if not (directory / "results.json").is_file():
        return {}
    results = _read_json(directory / "results.json")
    plan = _read_json(directory / "assignments.json")
    assigned = Counter(f"{s['arm']}_{s['mode']}" for s in plan["assignments"])
    expected_arms = {f"{arm}_{mode}" for arm in ("v0", "v1") for mode, _ in INPUT_MODES}
    cases = {s["case"] for s in plan["assignments"]}
    if (results["plan_sha256"] != plan["plan_sha256"] or set(results["arms"]) != expected_arms
            or set(assigned) != expected_arms or len(results["cases"]) != len(cases)):
        raise ValueError("Matched-input results differ from the enrolled assignment plan")
    counts = {}
    for arm, recorded in results["arms"].items():
        fields = ("assigned", "terminal", "first_passed", "first_graded", "retries")
        row = {field: recorded[field] for field in fields}
        if (not all(type(n) is int and n >= 0 for n in row.values())
                or row["assigned"] != row["terminal"] or row["assigned"] != assigned[arm]
                or not row["first_passed"] <= row["first_graded"] <= row["assigned"]):
            raise ValueError("Matched-input results require complete, consistently graded enrollment")
        counts[arm] = row
    retry_outcomes = Counter()
    for case in results["cases"]:
        for slot in case["slots"].values():
            if slot["attempts"] > 1:
                verdict = slot["terminal_passed"]
                retry_outcomes["unknown" if verdict is None else "passed" if verdict else "failed"] += 1
    return {"matched_input": {"arms": counts, "cases": len(cases), "retry_outcomes": dict(retry_outcomes),
                              "plan_sha256": plan["plan_sha256"]}}


def build_data(clip_meta: dict[str, dict], *, root: Path = ROOT, generated_utc: str | None = None,
               commit: str | None = None) -> dict:
    dev = _sanitized_dev_text(root)
    dev["paired_scenarios"] = _paired_development(root)
    fidelity = root / "docs/evidence/readback-number-fidelity"
    replay = _read_json(fidelity / "full-turns.json")
    principal = _read_json(fidelity / "slot-06.json")
    previous = _sanitized_heldout(root)
    clean = previous["terminations"]["clean"]
    data = {
        "schema": 2,
        **_matched_input_summary(root),
        "generated_utc": generated_utc or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": _resolve_commit(root, commit),
        "commit_scope": "Git base named when the local reviewer was built. The reviewer_content_sha256 covers the substantive manifest, linked audio inventory digest, generator, HTML template, player styles, script and caption track, including working-tree revisions.",
        "headline": {
            "title": "The voice dropped ₹1,000. The test passed.",
            "subtitle": "The mock bank offered ₹1,756.23 in interest. The voice said “inner 756.23.” The caller said yes, and a twelve-month loan opened at the full amount.",
        },
        "benchmark_finding": {
            "title": "The baseline won on unseen callers.",
            "summary": ("The development winner faced 60 independently authored synthetic callers. Under call limits sized on "
                        f"the baseline, it finished {clean['v1']['completed']} of {previous['coprimary']['conditions']['clean']['trials_per_version']} "
                        f"clean calls. The baseline finished {clean['v0']['completed']}."),
        },
        "audio_recognition": {path.as_posix(): sha256((root / path).read_bytes()).hexdigest()
                              for path in (TRANSCRIPTS, INDEPENDENT)},
        "scoreboards": {
            "heldout_coprimary": previous,
            "heldout_v0_v2_coprimary": _sanitized_heldout_v2(root),
            "dev_140_text": dev,
            "dev_140_text_v2_r1": _sanitized_dev_text_v2_r1(root),
            "dev_140_text_v2": _sanitized_dev_text_v2(root),
            "chrome_misbehaving": _sanitized_chrome_misbehaving(root),
            "chrome_misbehaving_v2": _sanitized_chrome_misbehaving_v2(root),
            "chrome_misbehaving_v22": _sanitized_chrome_misbehaving_v22(root),
            "smoke_10_v22": _sanitized_smoke_v22(root),
            "readback_public_audit": _sanitized_readback_audit(root),
            "guard_ab": {"guard_on_refused": "3/3", "logging_only_committed": "2/2", "planned": 12},
        },
        "scoreboard_notes": {
            "heldout": "Frozen comparisons use only released anonymous aggregates. Zero unauthorized writes applies to frozen v2's 360 calls under the original rubric.",
            "dev_write_attribution": "Historical dev counters attach mutations to a call with a failed authorization check. Those counts cannot identify an unauthorized individual bank mutation.",
            "chrome_v22": "The first 20 of 40 planned assignments ran. The ten pairs comprise 2 early replies, 2 casual acknowledgments, 3 changed terms and 3 cancellations. Five pairs favor v2.2, none favor v0. Two-sided exact paired p = 0.0625.",
            "revision": "Public v2 R2 and Chrome wave 2 used a97acfe. Blind wave 2 used v2-frozen (0a44018) on the previously used scripts. v2.2 (5017006) has public evidence only. Its Chrome tree was dirty at d5abf77 with a matching policy hash and an unpinned acquisition harness. Ten archived public text smoke calls independently regrade to nine passes and one cost-envelope failure.",
        },
        "full_turn_replay": [
            {"clip": rec["clip"], "verified": rec["bank"]["verified"], "writes": rec["bank"]["writes"],
             "missing_roles": [item["role"] for item in rec["missing"]]}
            for rec in replay["records"]
        ],
        "normalized_principal": {
            "slot": principal["slot"], "arm": principal["arm"], "writes": principal["writes"],
            "native_refusal": principal["live_audit_reason"], "independent_asr": principal["independent_asr"]["model"],
            "interpretation": principal["interpretation"],
        },
        "exhibits": build_exhibits(clip_meta, root=root),
    }
    # A Git base alone cannot identify uncommitted edits or a redacted reviewer
    # copy. Include the substantive manifest, speech inventory and reader inputs.
    substantive = {k: v for k, v in data.items() if k not in {"generated_utc", "commit"}}
    stamp = sha256(json.dumps(substantive, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    for relative in ("tools/build_showcase_assets.py", "web/app/showcase/case-study.html", "web/public/showcase/reviewer.css",
                     "web/public/showcase/reviewer.js", "web/public/showcase/media/captions.vtt"):
        stamp.update((root / relative).read_text(encoding="utf-8").encode("utf-8"))
    data["reviewer_content_sha256"] = stamp.hexdigest()
    return data


def _rank_row(label: str, delta: float) -> str:
    signed = f"{delta * 100:+.1f}".replace("-", "−")
    direction = "positive" if delta > 0 else "negative"
    # Both halves share a fixed 40-point scale about the same zero.
    length = min(50, abs(delta) / .40 * 50)
    return (f'<div class="rank-row {direction}"><span class="group">{label}</span>'
            f'<span class="plot" aria-hidden="true"><i style="--length:{length:.2f}%"></i></span>'
            f'<strong>{signed}</strong></div>')


def _table(headers, rows) -> str:
    heading = "".join(f'<th scope="col">{html.escape(value)}</th>' for value in headers)
    body = "".join("<tr>" + "".join(f"<td>{html.escape(value)}</td>" for value in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{heading}</tr></thead><tbody>{body}</tbody></table>"


def _ratio(numerator: int, denominator: int) -> str:
    return f"{numerator}/{denominator} ({100 * numerator / denominator:.1f}%)"


def _matched_input_disclosure(study) -> str:
    if not study:
        return ""
    arms = study["arms"]
    rows, unavailable = [], []
    for mode, label in INPUT_MODES:
        row = [label]
        for policy in ("v0", "v1"):
            arm = arms[f"{policy}_{mode}"]
            row.append(f'{arm["first_passed"]}/{arm["assigned"]}')
            missing = arm["assigned"] - arm["first_graded"]
            if missing:
                unavailable.append(f"{policy} {label.lower()} ({missing})")
        rows.append(row)
    total = sum(arm["assigned"] for arm in arms.values())
    retries = sum(arm["retries"] for arm in arms.values())
    if not retries:
        attempts = "Each assigned call ran once."
    else:
        outcomes = ", ".join(f"{n} {outcome}" for outcome, n in study["retry_outcomes"].items())
        attempts = f"Terminal outcomes for retried calls were {outcomes}."
    if retries == 1:
        attempts = {"passed": "The retried call ultimately passed.", "failed": "The retried call ultimately failed.",
                    "unknown": "The retried call also lacked a terminal grade."}[next(iter(study["retry_outcomes"]))]
    grades = ("First-attempt grades were unavailable for " + ", ".join(unavailable) + "."
              if unavailable else "All first attempts have recorded grades.")
    interpretation = ""
    if all(arms[f"{v}_clean_audio"]["first_passed"] < arms[f"{v}_authored_text"]["first_passed"] for v in ("v0", "v1")):
        interpretation = "Both policies passed fewer live-audio calls than authored-text calls. "
    baseline = arms["v0_clean_audio"]
    if arms["v1_clean_audio"]["first_passed"] > baseline["first_passed"] + baseline["assigned"] - baseline["first_graded"]:
        interpretation += (f"On live audio the baseline passed {baseline['first_passed']} of {baseline['first_graded']} graded calls. "
                           f"The tuned policy passed {arms['v1_clean_audio']['first_passed']} of {arms['v1_clean_audio']['first_graded']}. "
                           "The ranking on these familiar callers favored the tuned policy.")
    table = _table(("Input to the agent", "Baseline v0", "Tuned v1"), rows)
    return ('\n<details class="disclosure" id="matched-input"><summary>The same public scenarios across three inputs</summary>'
            f'<p>Both policies faced the same {study["cases"]} public scenarios. They received the authored script, '
            'an independent transcript of the caller recording, or the recording itself through live clean audio.</p>'
            f'<p><strong>First-attempt passes / assigned calls</strong></p><div class="table-wrap">{table}</div>'
            f'<p>All {total} assignments reached a terminal outcome. {grades} {attempts} Capped calls count as failures. '
            f'{interpretation} Live speech also introduces recognition timing, and the two policies '
            'can follow different dialogue branches.</p><div class="reference-links">'
            '<a href="evidence/matched-input/results.json">Paired results by scenario</a>'
            '<a href="evidence/matched-input/README.md">Study notes (Markdown)</a>'
            '<a href="evidence/matched-input/recognized.json">Caller inputs and recognition</a>'
            '<a href="evidence/matched-input/simulator-records.jsonl.gz">Compact simulator records (gzip)</a>'
            '</div></details>')


def _recording_card(pair) -> str:
    esc = html.escape
    name, arm = esc(pair["label"]), esc(pair["arm"])
    mp3 = "../web/public/showcase/" + esc(pair["mp3_url"])
    flac = "../web/public/showcase/" + esc(pair["flac_url"])
    facts = pair["sqlite_diff"]
    details = f'<p><strong>Committed banking actions in the full call</strong> · {facts["writes"]}</p>'
    if "abandoned_offer_writes" in facts:
        details += (f'<p>Abandoned six-month offer · {facts["abandoned_offer_writes"]} writes. '
                    f'Corrected twelve-month offer · {facts["writes"]} write and a played receipt.</p>')
    if "speech_script" in facts:
        details += f'<p><strong>Text sent to speech synthesis</strong><br>{esc(facts["speech_script"])}</p>'
    audit = pair["readback_audit"]
    if audit:
        decision = "Verified" if audit["verified"] else "Refused"
        details += f'<p><strong>Native read-back audit</strong> · {decision} · {esc(audit["auditor"])}</p>'
        if audit.get("spoken_transcript"):
            details += f'<p><strong>Stored recognizer transcript</strong><br>{esc(audit["spoken_transcript"])}</p>'
        else:
            details += '<p>The retained audit has no recognizer transcript.</p>'
    if pair["events"]:
        details += "<ul>" + "".join(
            f'<li><code>{e["t_s"]:.3f} s</code> · {esc(e["speaker"])} · {esc(e["text"])}</li>'
            for e in pair["events"]
        ) + "</ul>"
    start, end = pair["source_window_s"]
    details += f'<p class="caption">Source window {start:g}–{end:g} s · <code>{esc(pair["source"])}</code></p>'
    original_links = f'<div class="sources"><a href="{flac}">Historical FLAC</a><a href="{mp3}">Historical MP3</a></div>'
    if illustration := pair.get("illustration"):
        demo_mp3 = "../web/public/showcase/" + esc(illustration["mp3_url"])
        demo_flac = "../web/public/showcase/" + esc(illustration["flac_url"])
        replay_link = ('<p><a href="evidence/readback-number-fidelity/currency-replay.json">Later currency replay of the original PCM</a></p>'
                       if pair["flac_url"] == "audio/logging-only-committed.flac" else '')
        return (f'<div class="archive-clip"><p class="arm">Scripted illustration · local voice · {illustration["duration_s"]:.2f} s</p>'
                f'<h4>{name}</h4><audio data-sequence-clip controls preload="none" aria-label="Illustration · {name}" src="{demo_mp3}"></audio>'
                f'<p>{esc(illustration["caption"])}</p><div class="sources"><a href="{demo_flac}">Illustration FLAC</a>'
                f'<a href="{demo_mp3}">Illustration MP3</a></div>'
                f'<details><summary>Original measurement and raw-INR recording</summary><p class="arm">{arm} · {pair["duration_s"]:.2f} s</p>'
                f'<p class="clip-outcome">{esc(pair["outcome"])}</p><p>{esc(pair["caption"])}</p>{details}{replay_link}{original_links}</details></div>')
    historical_incident = pair["flac_url"] == "audio/r1-clean-756-drop.flac"
    sequence = "" if historical_incident else " data-sequence-clip"
    return (f'<div class="archive-clip"><p class="arm">Original recording · {arm} · {pair["duration_s"]:.2f} s</p>'
            f'<h4>{name}</h4><audio{sequence} controls preload="none" aria-label="{name}" src="{mp3}"></audio>'
            f'<p class="clip-outcome">{esc(pair["outcome"])}</p><p>{esc(pair["caption"])}</p>'
            f'<details><summary>Recording and bank evidence</summary>{details}</details>'
            f'<div class="sources"><a href="{flac}">Lossless FLAC</a><a href="{mp3}">MP3</a></div></div>')


def _exhibit_panel(exhibit) -> str:
    label = html.escape(exhibit["title"])
    cards = "".join(_recording_card(pair) for pair in exhibit["audio_pairs"])
    artwork = ""
    notes = ""
    if exhibit["id"] in {"barge-in-ab", "live-guard-ab"}:
        notes = ('<p class="media-note">The local Microsoft Zira voice uses a two-syllable pronunciation for “paise.” The left channel reuses the synthetic caller from each '
                 'original. The edited clips have scripted timing. Bank outcomes and receiver measurements come from the archived calls.</p>')
    if exhibit["id"] == "misbehaving-cancel-ab":
        notes = '<p><a href="evidence/showcase-audio/cancellation-timing.json">Original trace clocks for both calls</a></p>'
    sequence = ('' if exhibit["id"] == "headline-756-drop" else
                '<button class="sequence" type="button" hidden aria-pressed="false">Play both clips</button>')
    if exhibit["id"] == "barge-in-ab":
        artwork = ('<details class="disclosure"><summary>Measured interruption figure</summary>'
                   '<figure class="arch-art"><img loading="lazy" width="1280" height="720" '
                   'src="../web/public/showcase/media/interruption.png" '
                   'alt="Receiver audio aligned at caller onset. Old-offer audio ends at 1,280 ms before the change and at 90 ms after.">'
                   '<figcaption>One matched Chrome pair, using a local Windows voice. '
                   '<a href="../web/public/showcase/media/interruption.gif">Open the measured animation</a></figcaption></figure></details>')
    return (f'<section class="exhibit-panel" id="{html.escape(exhibit["id"])}" tabindex="-1">'
            f'<h3>{label}</h3><p>{html.escape(exhibit["summary"])}</p>'
            f'{notes}{sequence}<div class="clip-grid">{cards}</div>{artwork}</section>')


SOURCE_LINKS = {
    "BENCHMARKS.md": "Benchmark notes", "VERIFICATION.md": "Verification commands",
    "evidence/dev-140-paired-text-v0-v1/summary.json": "Paired public text",
    "evidence/dev-140-text-v2/summary.json": "v2 development round 1",
    "evidence/dev-140-text-v2-r2/summary.json": "v2 development round 2",
    "evidence/heldout-v0-v1-aggregate.json": "Blind wave 1 aggregate",
    "evidence/heldout-v0-v2-aggregate.json": "Blind wave 2 aggregate",
    "evidence/chrome-misbehaving-benchmark/summary.json": "Chrome wave 1",
    "evidence/chrome-misbehaving-benchmark-v2/summary.json": "Chrome wave 2",
    "evidence/chrome-misbehaving-benchmark-v22/summary.json": "Post-freeze Chrome",
    "evidence/smoke-10-v22/summary.json": "v2.2 text smoke summary",
    "evidence/live-confirmation-boundary-followup/public-voice-boundary-followup-r1-clean/result.json": "Original bank result",
    "evidence/readback-number-fidelity/replay.json": "Original tail replay",
    "evidence/readback-number-fidelity/public-audit.json": "Recording inclusion and audits",
    "evidence/live-guard-comparison/summary.json": "Clipped-offer experiment",
    "evidence/overlap-study/measurements.json": "Receiver measurements",
    "evidence/panel-scorecard.json": "Public voice panel",
}


def _waveform(root: Path) -> str:
    pcm, _ = sf.read(root / "web/public/showcase/audio/normalized-1756-pass.flac", dtype="float32", always_2d=True)
    peaks = [float(np.max(np.abs(part))) for part in np.array_split(pcm[:, -1], 112)]
    scale = max(peaks) or 1
    return "".join(f'<i style="--height:{peak / scale * 100:.1f}%"></i>' for peak in peaks)


def render_listen_html(data: dict, *, root: Path = ROOT) -> str:
    boards = data["scoreboards"]
    dev = boards["dev_140_text"]
    previous = boards["heldout_coprimary"]
    conditions = previous["coprimary"]["conditions"]
    rows = [["Public text", "v0 / v1",
             _ratio(dev["arms"]["v0"]["passed"], dev["arms"]["v0"]["graded"]),
             _ratio(dev["arms"]["v1"]["passed"], dev["arms"]["v1"]["graded"]),
             f'+{100 * dev["paired_scenarios"]["paired_delta"]:.1f}']]
    completion = []
    for wave, candidate, source in ((1, "v1", previous), (2, "v2", boards["heldout_v0_v2_coprimary"])):
        for condition, label in (("clean", "Clean audio"), ("noise_codec", "Noise + codec")):
            result = source["coprimary"]["conditions"][condition]
            title = f"Blind W{wave} · {label.lower()}"
            delta = result[f"{candidate}_minus_v0"]
            rows.append([title, f"v0 / {candidate}",
                         _ratio(result["v0_passed"], result["v0_graded"]),
                         _ratio(result[f"{candidate}_passed"], result[f"{candidate}_graded"]),
                         f"{100 * delta:+.1f}".replace("-", "−")])
            for version in ("v0", candidate):
                done = source["terminations"][condition][version]["completed"]
                completion.append([title, version, _ratio(done, result["trials_per_version"]),
                                   _ratio(result[f"{version}_passed"], done)])
    rank_rows = (_rank_row("Public text", dev["paired_scenarios"]["paired_delta"])
                 + _rank_row("Blind clean audio", conditions["clean"]["v1_minus_v0"])
                 + _rank_row("Blind noisy audio", conditions["noise_codec"]["v1_minus_v0"]))
    tabs = "".join(f'<a id="tab-{e["id"]}" href="#{e["id"]}">{html.escape(e["short_title"])}</a>'
                   for e in data["exhibits"])
    captions = (root / "web/public/showcase/media/captions.vtt").read_text(encoding="utf-8")
    template = Template((root / "web/app/showcase/case-study.html").read_text(encoding="utf-8"))
    return template.substitute(
        title=html.escape(data["headline"]["title"]), subtitle=html.escape(data["headline"]["subtitle"]),
        benchmark_title=html.escape(data["benchmark_finding"]["title"]), benchmark_summary=html.escape(data["benchmark_finding"]["summary"]),
        commit_base=html.escape(data["commit"][:12]), content_stamp=html.escape(data["reviewer_content_sha256"][:16]),
        rank_rows=rank_rows, waveform=_waveform(root), tab_links=tabs,
        replay_writes=" / ".join(str(r["writes"]) for r in data["full_turn_replay"]),
        full_turn_links=" · ".join(f'<a href="evidence/readback-number-fidelity/{html.escape(r["clip"])}">Repeat {i}</a>'
                                   for i, r in enumerate(data["full_turn_replay"], 1)),
        exhibit_panels="\n".join(_exhibit_panel(exhibit) for exhibit in data["exhibits"]),
        results_table=_table(("Benchmark", "Policies", "Baseline pass", "Candidate pass", "Paired Δ (pp)"), rows),
        completion_table=_table(("Benchmark", "Policy", "Completed / assigned", "Passed / completed"), completion),
        matched_input_section=_matched_input_disclosure(data.get("matched_input")),
        # A data URL also loads captions when a reviewer opens the document from disk.
        caption_track="data:text/vtt;charset=utf-8," + quote(captions, safe=""),
        source_links="\n".join(f'<a href="{link}">{name}</a>' for link, name in SOURCE_LINKS.items()),
    )


def build_all(*, root: Path = ROOT, audio_dir: Path | None = None, data_path: Path | None = None,
              listen_path: Path | None = None, generated_utc: str | None = None,
              refresh_metadata: bool = False, commit: str | None = None) -> dict:
    target_audio = audio_dir or (root / "web/public/showcase/audio")
    target_data = data_path or (root / "web/public/showcase/data.json")
    target_listen = listen_path or (root / "docs/listen.html")

    clip_meta = {}
    for slug, spec in CLIP_SPECS.items():
        flac = target_audio / f"{slug}.flac"
        if refresh_metadata:
            info = sf.info(flac)
            clip_meta[slug] = {"duration_s": round(info.duration, 2), "channels": info.channels}
        else:
            clip_meta[slug] = encode_clip(slug, spec, root=root, audio_dir=target_audio)
    data = build_data(clip_meta, root=root, generated_utc=generated_utc, commit=commit)
    target_data.parent.mkdir(parents=True, exist_ok=True)
    target_data.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    target_listen.write_text(render_listen_html(data, root=root), encoding="utf-8", newline="\n")
    return data


def check_all(*, root: Path = ROOT) -> dict:
    check_transcripts(root)
    data = _read_json(root / "web/public/showcase/data.json")
    expected_listen = render_listen_html(data, root=root)
    actual_listen = (root / "docs/listen.html").read_text(encoding="utf-8")
    if actual_listen != expected_listen:
        raise ValueError("docs/listen.html differs from rendered showcase manifest")
    clip_meta = {}
    for exhibit in data["exhibits"]:
        for pair in exhibit["audio_pairs"]:
            for key in ("mp3_url", "flac_url"):
                p = root / "web/public/showcase" / pair[key]
                if not p.is_file() or p.stat().st_size == 0:
                    raise ValueError(f"Missing or empty showcase audio asset: {p}")
            lossless = root / "web/public/showcase" / pair["flac_url"]
            info = sf.info(lossless)
            clip_meta[lossless.stem] = {"duration_s": round(info.duration, 2), "channels": info.channels}
    if clip_meta.keys() != CLIP_SPECS.keys():
        raise ValueError("The exhibit list does not match the twelve archived recording specifications")
    expected_data = build_data(clip_meta, root=root, generated_utc=data["generated_utc"], commit=data["commit"])
    if data != expected_data:
        raise ValueError("The showcase manifest differs from its source evidence. Regenerate with --refresh-metadata.")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="Re-slice the twelve paired historical sources, then build the manifest and listening page")
    mode.add_argument("--refresh-metadata", action="store_true", help="Clean-clone metadata refresh preserving existing audio clips")
    mode.add_argument("--check", action="store_true", help="Verify data.json, audio assets, and docs/listen.html")
    parser.add_argument("--commit", default=None, help="Optional Git ref or commit SHA to record in data.json")
    args = parser.parse_args(argv)
    if args.write or args.refresh_metadata:
        data = build_all(root=ROOT, refresh_metadata=args.refresh_metadata, commit=args.commit)
        print(json.dumps({
            "written": True,
            "exhibits": len(data["exhibits"]),
            "historical_clips": len(CLIP_SPECS) + 1,  # Slot 6 is a standalone recording.
            "scripted_illustrations": len(ILLUSTRATIONS),
            "data_json": str(DATA_JSON.relative_to(ROOT)),
            "listen_html": str(LISTEN_HTML.relative_to(ROOT)),
        }, indent=2))
        return 0
    data = check_all(root=ROOT)
    print(json.dumps({"checked": True, "exhibits": len(data["exhibits"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
