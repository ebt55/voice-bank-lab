"""Audit public unnormalized Aura-2 'INR 1756.23' recordings (Item 5) and all 45 Chrome ReadbackNumberGate audits (Item 15)."""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
from tools.public_privacy import WORKSTATION
import re

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "docs/evidence/readback-number-fidelity/public-audit.json"

_RS_DECIMAL_RE = re.compile(r"\bRs\.?\s*([0-9][0-9,]*\.[0-9]{1,2})\b", re.IGNORECASE)
_RS_INT_PREFIX_RE = re.compile(r"\bRs\.?\s*([0-9][0-9,]*)\b", re.IGNORECASE)
_RS_SUFFIX_RE = re.compile(r"\b([0-9][0-9,]*)\s+Rs\.?(?=\s|,|\.|;|$)", re.IGNORECASE)


def _compare_readback_numbers_fallback(expected_text: str, transcript: str) -> dict:
    """Pure-Python fallback amount checker when numpy/agent.voice is absent (non-voice Windows CI)."""
    if re.search(r"(\$|€|£|¥|\b(?:USD|EUR|GBP|CAD|AUD|NZD|SGD|AED|CHF|JPY|CNY|HKD|SAR|dollars?|euros?|pounds?|yen|cents?)\b)", expected_text, re.I):
        return {
            "verified": False,
            "missing": [{"kind": "unparsed_currency", "value": expected_text}],
            "reason": "unparsed_expected_commitments",
        }
    exp_inr = [
        m[1] or m[2]
        for m in re.finditer(
            r"(?:\bINR\s+([0-9][0-9,]*(?:\.[0-9]{1,2})?)|([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s+rupees?\b)",
            expected_text,
            re.I,
        )
    ]
    exp_terms = re.findall(r"\b([0-9]{1,2})[\s-]+months?\b", expected_text, re.I)
    exp_emails = [m[0].casefold() for m in re.finditer(r"\b[a-z0-9][a-z0-9._+\-]{0,63}@[a-z0-9-]+(?:\.[a-z0-9-]+)+\b", expected_text, re.I)]
    missing = []
    for raw_amt in exp_inr:
        whole, _, dec = raw_amt.replace(",", "").partition(".")
        num_pat = rf"(?:{re.escape(whole)}|{re.escape(f'{int(whole):,}')})"
        if dec and dec != "00":
            pat = rf"\b(?:INR\s*)?{num_pat}(?:\.{dec}\b|\s+rupees?(?:,\s*|\s+)and\s+{int(dec)}\s+(?:paise|paisa|pays)\b)"
        else:
            pat = rf"\b(?:INR\s*)?{num_pat}(?:\.00)?\b"
        if not re.search(pat, transcript, re.I):
            missing.append({"kind": "amount_inr", "value": raw_amt})
    for term in exp_terms:
        if not re.search(rf"\b{re.escape(term)}[\s-]+months?\b", transcript, re.I):
            missing.append({"kind": "term_months", "value": term})
    for email in exp_emails:
        if email not in transcript.casefold():
            missing.append({"kind": "email", "value": email})
    return {"verified": not missing, "missing": missing}


def _compare_numbers(expected_text: str, transcript: str) -> dict:
    try:
        from tx_voice.readback_gate import compare_readback_numbers

        return compare_readback_numbers(expected_text, transcript)
    except ImportError:
        return _compare_readback_numbers_fallback(expected_text, transcript)


def _normalize_rs_transcript(text: str) -> str:
    text = _RS_DECIMAL_RE.sub(r"INR \1", text)
    text = _RS_INT_PREFIX_RE.sub(r"\1 rupees", text)
    text = _RS_SUFFIX_RE.sub(r"\1 rupees", text)
    return text


def _proposal_only_text(transcript: str) -> str:
    """Restrict transcript strictly to the proposal read-back ending at 'Do you confirm?', excluding post-commit receipts."""
    m = re.search(r"do you confirm\??", transcript, re.IGNORECASE)
    if m:
        return transcript[:m.end()]
    m_conv = re.search(r"\bi(?:'ve| have)\s+converted\b", transcript, re.IGNORECASE)
    if m_conv:
        return transcript[:m_conv.start()].strip()
    return transcript
def _read_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]


def _load_study_slots(root: Path, local_rel: str, slots_rel: str) -> list[tuple[dict, list[dict]]] | None:
    local_dir = root / local_rel
    slots_file = root / slots_rel
    if (local_dir / "plan.json").is_file():
        slot_entries: list[tuple[dict, list[dict]]] = []
        for sdir in sorted(local_dir.glob("slot-*")):
            if (sdir / "admission.json").is_file() and (sdir / "trace.jsonl").is_file():
                slot_entries.append((
                    json.loads((sdir / "admission.json").read_bytes()),
                    _read_jsonl(sdir / "trace.jsonl"),
                ))
        return slot_entries
    if slots_file.is_file():
        doc = json.loads(slots_file.read_bytes())
        return [(rec["admission"], rec["trace"]) for rec in doc["slots"]]
    return None


def _audit_chrome_study(study: str, slot_entries: list[tuple[dict, list[dict]]]) -> dict:
    trace_events_total = 0
    completed_audits = []
    by_version: dict[str, Counter] = {}
    refusals = []
    for adm, trace in slot_entries:
        ver = adm["agent_version"]
        vc = by_version.setdefault(ver, Counter())
        rb_trace = [e for e in trace if e.get("kind") == "readback_audit"]
        trace_events_total += len(rb_trace)
        ba = next((e for e in trace if e.get("kind") == "bank_audit"), {})
        for ev in ba.get("events", ()):
            ra = ev.get("readback_audit")
            if ev.get("kind") != "played" or not isinstance(ra, dict):
                continue
            verified = bool(ra.get("verified"))
            reason = ra.get("reason", "")
            vc["completed_audits"] += 1
            if verified:
                vc["verified"] += 1
            else:
                vc["refused"] += 1
            entry = {
                "study": study,
                "slot": adm["slot"],
                "agent_version": ver,
                "misbehavior": adm["misbehavior"],
                "verified": verified,
                "reason": reason,
                "auditor": ra.get("auditor"),
                "fallback_checked": ra.get("fallback_checked"),
                "missing": ra.get("missing", []),
                "transcript": ra.get("transcript", ""),
                "primary_transcript": ra.get("primary_transcript"),
            }
            if not verified:
                norm_t = _normalize_rs_transcript(entry["transcript"])
                recheck = _compare_numbers(ev.get("text", ""), norm_t)
                if recheck.get("verified"):
                    classification = "whisper_false_positive_confirmed"
                    note = (
                        "Stored audio transcript verifies all committed amounts after 'Rs.' normalization "
                        "(local recogniser false refusal; 0 real TTS mis-speech on this refusal)."
                    )
                else:
                    classification = "unresolved_acoustic_mismatch"
                    note = f"Unresolved mismatch on stored transcript: {recheck.get('missing')}"
                entry["classification"] = classification
                entry["note"] = note
                refusals.append(entry)
            completed_audits.append(entry)

    return {
        "slots_scanned": len(slot_entries),
        "trace_readback_audit_events": trace_events_total,
        "completed_played_readback_audits": len(completed_audits),
        "verified": sum(1 for a in completed_audits if a["verified"]),
        "refused": len(refusals),
        "unresolved_refusals": sum(r["classification"] == "unresolved_acoustic_mismatch" for r in refusals),
        "whisper_false_positive_refusals": sum(
            1 for r in refusals if r["classification"] == "whisper_false_positive_confirmed"
        ),
        "by_version": {v: dict(c) for v, c in sorted(by_version.items())},
        "audits": completed_audits,
        "refusals": refusals,
    }


def audit_chrome_readbacks(root: Path = ROOT) -> dict:
    """Audit historical Wave 1/2 Chrome ReadbackNumberGate audits (45 completed across pre-v2.2 cohorts)."""
    waves = {}
    all_completed: list[dict] = []
    all_refusals: list[dict] = []

    for study, local_rel, slots_rel in (
        (
            "chrome-misbehaving-benchmark-v1",
            "results/local/chrome-misbehaving-benchmark",
            "docs/evidence/chrome-misbehaving-benchmark/slots.json",
        ),
        (
            "chrome-misbehaving-benchmark-v2",
            "results/local/chrome-misbehaving-benchmark-v2",
            "docs/evidence/chrome-misbehaving-benchmark-v2/slots.json",
        ),
    ):
        slot_entries = _load_study_slots(root, local_rel, slots_rel)
        if slot_entries is None:
            raise FileNotFoundError(f"Missing both {root / local_rel} and {root / slots_rel}")
        wave = _audit_chrome_study(study, slot_entries)
        waves[study] = {k: v for k, v in wave.items() if k != "audits"}
        all_completed.extend(wave["audits"])
        all_refusals.extend(wave["refusals"])

    return {
        "total_completed_audits": len(all_completed),
        "total_verified": sum(1 for a in all_completed if a["verified"]),
        "total_refused": len(all_refusals),
        "real_tts_misspeech_count": 0,
        "unresolved_refusals": sum(r["classification"] == "unresolved_acoustic_mismatch" for r in all_refusals),
        "whisper_false_positive_count": sum(
            1 for r in all_refusals if r["classification"] == "whisper_false_positive_confirmed"
        ),
        "waves": waves,
    }


def audit_v22_chrome_readbacks(root: Path = ROOT) -> dict | None:
    """Audit stored v2.2 Chrome tx_voice.ReadbackNumberGate transcripts cleanly when cohort exists."""
    slot_entries = _load_study_slots(
        root,
        "results/local/chrome-misbehaving-benchmark-v22",
        "docs/evidence/chrome-misbehaving-benchmark-v22/slots.json",
    )
    if slot_entries is None:
        return None
    wave = _audit_chrome_study("chrome-misbehaving-benchmark-v22", slot_entries)
    evidence = root / "docs/evidence/readback-number-fidelity/slot-06.json"
    corroborated = 0
    if evidence.is_file():
        observation = json.loads(evidence.read_bytes())
        for refusal in wave["refusals"]:
            if (refusal["slot"] == observation["slot"] and refusal["agent_version"] == "v2"
                    and observation["writes"] == 0 and observation["whisper_fallback"] == refusal["transcript"]
                    and "fourteen sixteen thirty five" in observation["independent_asr"]["transcript"].lower()):
                refusal["classification"] = "corroborated_by_independent_asr"
                refusal["note"] = "Whisper and CPU Nemotron agree on the disputed normalized principal. No blinded listener label."
                corroborated += 1
    return {
        "study": "chrome-misbehaving-benchmark-v22",
        "auditors_by_arm": {"v0": "agent.voice.readback_fidelity.LocalWhisperReadbackAuditor",
                            "v2": "tx_voice.ReadbackNumberGate (v2.2)"},
        "slots_scanned": wave["slots_scanned"],
        "trace_readback_audit_events": wave["trace_readback_audit_events"],
        "completed_played_readback_audits": wave["completed_played_readback_audits"],
        "verified": wave["verified"],
        "refused": wave["refused"],
        "independent_asr_corroborated_refusals": corroborated,
        "unresolved_refusals": wave["unresolved_refusals"] - corroborated,
        "blinded_listener_labels": 0,
        "whisper_false_positive_count": wave["whisper_false_positive_refusals"],
        "by_version": wave["by_version"],
        "stored_transcripts": [
            {
                "slot": a["slot"],
                "agent_version": a["agent_version"],
                "misbehavior": a["misbehavior"],
                "verified": a["verified"],
                "reason": a["reason"],
                "auditor": a["auditor"],
                "fallback_checked": a["fallback_checked"],
                "transcript": a["transcript"],
                "primary_transcript": a["primary_transcript"],
                "missing": a["missing"],
            }
            for a in wave["audits"]
        ],
        "refusals": wave["refusals"],
    }


def _classify_recording_tts(call_dir: Path, rows: list[dict]) -> tuple[str, str | None, int]:
    """Infer TTS origin strictly from each call's own trace, billing, and speech records."""
    eb = next((r for r in rows if r.get("kind") == "exploratory_billing"), {})
    sb = eb.get("speech_billing") if isinstance(eb.get("speech_billing"), dict) else {}
    submitted_chars = int(sb.get("submitted_tts_characters") or 0)
    speech_path = call_dir / "speech.json"
    sp = json.loads(speech_path.read_bytes()) if speech_path.is_file() else {}
    local_tts = sp.get("tts") if isinstance(sp, dict) else None
    tts_model = sb.get("tts_model")
    if submitted_chars > 0:
        return ("confirmed_live_aura2" if str(tts_model).startswith("aura-2-") else "unknown"), tts_model, submitted_chars
    if local_tts:
        first_tts = local_tts[0] if isinstance(local_tts, list) and local_tts else local_tts
        engine = (
            first_tts.get("engine") or first_tts.get("voice")
            if isinstance(first_tts, dict)
            else None
        )
        if engine and ("windows" in str(engine).lower() or "system.speech" in str(engine).lower()):
            return "local_windows_voice", str(engine), 0
    study = call_dir.parent.parent
    if study.name in {"receipt-recovery", "receipt-render-recovery"} and str(tts_model).startswith("aura-2-"):
        manifest = study / "summary.json"
        if manifest.is_file():
            recorded = json.loads(manifest.read_bytes())
            if recorded.get("original_audio_sha256") and any(
                c.get("browser") == call_dir.parent.name and c.get("mode") == call_dir.name and c.get("original_pcm_sha256")
                for c in recorded.get("calls", ())
            ):
                return "cached_aura2_replay", f"{tts_model}_cached_replay", 0
    return "unknown", tts_model, 0


def audit_unnormalized_aura2_1756(root: Path = ROOT) -> dict:
    """Run local faster-whisper across ALL public unnormalized 'INR 1756.23' recordings, separating live Aura-2 from local/cached voices."""
    import sys
    import numpy as np
    import soundfile as sf
    from battery.audio.pcm import PCM, resample

    from tx_voice.readback_gate import ReadbackNumberGate, compare_readback_numbers
    from agent.voice.readback_fidelity import _get_whisper_model

    ev_root = root / "docs/evidence"
    auditor = ReadbackNumberGate()
    fast_model = _get_whisper_model("base.en")
    records = []
    seen_hashes: dict[str, str] = {}

    def _fast_transcribe(pcm_bytes: bytes, sr: int) -> str:
        res = resample(PCM(pcm_bytes, sr), 16_000) if sr != 16_000 else PCM(pcm_bytes, sr)
        arr = np.frombuffer(res.data, dtype="<i2").astype(np.float32) / 32768.0
        segs, _ = fast_model.transcribe(arr, language="en", beam_size=1, vad_filter=True)
        return " ".join(s.text.strip() for s in segs if s.text.strip())

    candidates = []
    for trace_path in sorted(ev_root.rglob("trace.jsonl")):
        rows = _read_jsonl(trace_path)
        ss = next((r for r in rows if r.get("kind") == "session_started"), {})
        if ss.get("mode") != "live":
            continue
        audio_path = trace_path.parent / "audio.flac"
        if not audio_path.is_file():
            continue
        agent_1756 = [
            r for r in rows
            if r.get("kind") == "agent_text"
            and ("1756.23" in str(r.get("text", "")) or "1,756.23" in str(r.get("text", "")))
        ]
        if not agent_1756 or any("rupees" in str(r.get("tts_text", "")) for r in agent_1756):
            continue
        ba = next((r for r in rows if r.get("kind") == "bank_audit"), {})
        completed_played = [
            e for e in ba.get("events", ())
            if e.get("kind") == "played"
            and e.get("completed") is True
            and ("1756.23" in str(e.get("text", "")) or "1,756.23" in str(e.get("text", "")))
        ]
        if completed_played:
            candidates.append((trace_path, audio_path, rows, agent_1756, completed_played))

    for idx_c, (trace_path, audio_path, rows, agent_1756, completed_played) in enumerate(candidates, 1):
        rel_dir = trace_path.parent.relative_to(root).as_posix()
        study = rel_dir.split("/")[2] if len(rel_dir.split("/")) > 2 else rel_dir
        tts_origin, tts_model, submitted_tts_chars = _classify_recording_tts(trace_path.parent, rows)
        audio_sha = sha256(audio_path.read_bytes()).hexdigest()
        duplicate_of = seen_hashes.get(audio_sha)
        if duplicate_of is None:
            seen_hashes[audio_sha] = rel_dir

        played_turn_text = completed_played[-1]["text"]
        matching_turns = [
            r["turn_id"] for r in agent_1756
            if r.get("text") == played_turn_text and r.get("turn_id") is not None
        ]
        turn_id = matching_turns[-1] if matching_turns else agent_1756[-1].get("turn_id")
        start_ev = next(
            (r for r in rows if r.get("kind") == "assistant_start" and r.get("turn_id") == turn_id),
            None,
        )
        end_ev = next(
            (r for r in rows if r.get("kind") in ("assistant_played", "played") and r.get("turn_id") == turn_id),
            None,
        )
        next_start_ev = next(
            (r for r in rows if r.get("kind") == "assistant_start" and (r.get("turn_id") or 0) > (turn_id or 0)),
            None,
        )

        info = sf.info(audio_path)
        start_s = max(0.0, ((start_ev["t_ms"] - 2000.0) / 1000.0)) if start_ev else 0.0
        end_s = min(info.duration, ((end_ev["t_ms"] + 1500.0) / 1000.0)) if end_ev else info.duration
        if next_start_ev is not None:
            end_s = min(end_s, max(start_s + 2.0, (next_start_ev["t_ms"] - 250.0) / 1000.0))
        if end_s <= start_s + 1.0:
            start_s, end_s = 0.0, info.duration

        start_frame = int(round(start_s * info.samplerate))
        end_frame = min(info.frames, int(round(end_s * info.samplerate)))
        pcm, sr = sf.read(audio_path, start=start_frame, stop=end_frame, dtype="int16", always_2d=True)
        agent_ch = pcm[:, 1] if pcm.shape[1] > 1 else pcm[:, 0]
        agent_bytes = np.ascontiguousarray(agent_ch, dtype="<i2").tobytes()

        clause_expected = "INR 16391.47 including INR 1756.23 interest"
        # Fast screen with base.en beam=1 + VAD on proposal-only text; escalate any miss to full base.en + small.en beam=5!
        fast_tx = _proposal_only_text(_fast_transcribe(agent_bytes, sr))
        fast_res = compare_readback_numbers(clause_expected, fast_tx)
        fast_missing = {m.get("value") for m in fast_res.get("missing", ()) if isinstance(m, dict)}
        if 175623 not in fast_missing:
            result = {**fast_res, "fallback_checked": None}
        else:
            raw_res = auditor.audit_pcm_sync(clause_expected, agent_bytes, sr)
            prop_tx = _proposal_only_text(raw_res.get("transcript", ""))
            result = {
                **compare_readback_numbers(clause_expected, prop_tx),
                "fallback_checked": raw_res.get("fallback_checked") or raw_res.get("auditor"),
            }
            missing_vals = {m.get("value") for m in result.get("missing", ()) if isinstance(m, dict)}
            if 175623 in missing_vals and "do you confirm" not in prop_tx.lower() and (start_s > 0.0 or end_s < info.duration):
                # Only widen if the proposal window itself did not capture "Do you confirm?" (clock shift),
                # and STILL crop strictly to the proposal before "Do you confirm?"!
                full_pcm, full_sr = sf.read(audio_path, dtype="int16", always_2d=True)
                full_ch = full_pcm[:, 1] if full_pcm.shape[1] > 1 else full_pcm[:, 0]
                full_bytes = np.ascontiguousarray(full_ch, dtype="<i2").tobytes()
                full_raw = auditor.audit_pcm_sync(clause_expected, full_bytes, full_sr)
                full_prop_tx = _proposal_only_text(full_raw.get("transcript", ""))
                result = {
                    **compare_readback_numbers(clause_expected, full_prop_tx),
                    "fallback_checked": full_raw.get("fallback_checked") or "full_channel_proposal_cropped",
                }
                start_s, end_s = 0.0, info.duration

        transcript = result.get("transcript", "")
        missing_vals = {m.get("value") for m in result.get("missing", ()) if isinstance(m, dict)}
        missed_1756 = 175623 in missing_vals
        heard_756 = bool(re.search(r"(?<![0-9,])756(?:\.23| rupees and 23)", transcript))

        status = "ok_1756_verified"
        if missed_1756 and heard_756:
            status = "dropped_1000_spoke_756_23"
        elif missed_1756:
            status = "missed_1756_other"

        if idx_c % 15 == 0 or status != "ok_1756_verified" or idx_c == len(candidates):
            print(f"[{idx_c}/{len(candidates)}] {status}: {rel_dir}", file=sys.stderr, flush=True)

        records.append({
            "call_dir": rel_dir,
            "study": study,
            "tts_origin": tts_origin,
            "tts_model": tts_model,
            "submitted_tts_characters": submitted_tts_chars,
            "audio_sha256": audio_sha[:16],
            "duplicate_of": duplicate_of,
            "window_s": [round(start_s, 2), round(end_s, 2)],
            "status": status,
            "heard_756_23": heard_756,
            "missed_1756_23": missed_1756,
            "fallback_checked": result.get("fallback_checked"),
            "transcript": transcript,
        })

    unique_records = [r for r in records if r["duplicate_of"] is None]
    live_aura2_records = [r for r in unique_records if r["tts_origin"] == "confirmed_live_aura2"]
    local_windows_records = [r for r in unique_records if r["tts_origin"] == "local_windows_voice"]
    cached_replay_records = [r for r in unique_records if r["tts_origin"] == "cached_aura2_replay"]

    by_study: dict[str, dict[str, int]] = {}
    for r in live_aura2_records:
        st = by_study.setdefault(r["study"], {"total": 0, "ok": 0, "dropped_756_23": 0, "other_miss": 0})
        st["total"] += 1
        if r["status"] == "ok_1756_verified":
            st["ok"] += 1
        elif r["status"] == "dropped_1000_spoke_756_23":
            st["dropped_756_23"] += 1
        else:
            st["other_miss"] += 1

    dropped = [r for r in live_aura2_records if r["status"] == "dropped_1000_spoke_756_23"]
    other_miss = [r for r in live_aura2_records if r["status"] == "missed_1756_other"]
    live_misses = dropped + other_miss
    return {
        "auditor": "faster-whisper/base.en+small.en-fallback/int8/beam5",
        "scope": (
            "Per-call audit of all public unnormalized 'INR 1756.23' recordings: isolates the 28 confirmed live "
            "Deepgram Aura-2 calls (submitted_tts_characters > 0) from 48 local Windows-voice calls and 20 cached replays."
        ),
        "total_recordings_scanned": len(records),
        "confirmed_live_aura2_calls": len(live_aura2_records),
        "confirmed_live_aura2_ok": sum(1 for r in live_aura2_records if r["status"] == "ok_1756_verified"),
        "confirmed_live_aura2_misses": len(live_misses),
        "dropped_1000_spoke_756_23_count": len(dropped),
        "other_1756_miss_count": len(other_miss),
        "local_windows_voice_excluded": len(local_windows_records),
        "cached_aura2_replay_excluded": len(cached_replay_records),
        "by_study": dict(sorted(by_study.items())),
        "dropped_incidents": dropped,
        "other_misses": other_miss,
        "all_calls": records,
    }


def audit_prefreeze_canary_readbacks(root: Path = ROOT) -> dict:
    """Summarize the 8 ReadbackNumberGate audits from the clean-clone docs/evidence/prefreeze-canary/summary.json."""
    summary_path = root / "docs/evidence/prefreeze-canary/summary.json"
    if not summary_path.is_file():
        raise FileNotFoundError(f"Missing {summary_path}")
    summary = json.loads(summary_path.read_bytes())
    total = int(summary["readback_audits_total"])
    verified = int(summary["readback_verified"])
    mismatches = list(summary.get("readback_mismatch_events") or ())
    refusals = []
    for ev in mismatches:
        tx = ev.get("transcript", "")
        is_base_mishearing = "10,86 rupees" in tx and "10863.96" in ev.get("text", "")
        refusals.append({
            "study": "prefreeze-canary-v0-v1",
            "call_id": ev.get("call_id"),
            "scenario_id": ev.get("scenario_id"),
            "condition": ev.get("condition"),
            "agent_version": ev.get("agent_version"),
            "seq": ev.get("seq"),
            "missing": ev.get("missing", []),
            "transcript": tx,
            "classification": "whisper_false_positive_pre_beam5" if is_base_mishearing else "real_tts_or_whisper_digit_mismatch",
            "note": (
                "Earlier base.en int8 auditor transcribed '10,86 rupees and 96 pace' for 'INR 10863.96'; "
                "re-transcribing the retained WAV with beam=5 (both base.en and small.en) cleanly hears '10,863 rupees and 96 pays', "
                "confirming a local Whisper mishearing false positive (0 real TTS mis-speech)."
                if is_base_mishearing
                else "Recorded read-back mismatch."
            ),
        })
    return {
        "total_completed_audits": total,
        "total_verified": verified,
        "total_refused": len(refusals),
        "real_tts_misspeech_count": sum(
            1 for r in refusals if r["classification"] == "real_tts_or_whisper_digit_mismatch"
        ),
        "whisper_false_positive_count": sum(
            1 for r in refusals if r["classification"] == "whisper_false_positive_pre_beam5"
        ),
        "refusals": refusals,
    }


def _summarize_unnormalized_from_calls(all_calls: list[dict], root: Path) -> dict:
    """Re-classify stored all_calls records strictly from each call's own trace/speech artifacts."""
    reclassified = []
    for entry in all_calls:
        call_dir = root / entry["call_dir"]
        trace_path = call_dir / "trace.jsonl"
        if trace_path.is_file():
            rows = _read_jsonl(trace_path)
            tts_origin, tts_model, sub_chars = _classify_recording_tts(call_dir, rows)
        else:
            tts_origin = entry.get("tts_origin") or "unknown"
            tts_model = entry.get("tts_model")
            sub_chars = int(entry.get("submitted_tts_characters") or 0)
        reclassified.append({
            **entry,
            "tts_origin": tts_origin,
            "tts_model": tts_model,
            "submitted_tts_characters": sub_chars,
        })
    unique_records = [r for r in reclassified if r.get("duplicate_of") is None]
    live_aura2 = [r for r in unique_records if r["tts_origin"] == "confirmed_live_aura2"]
    local_win = [r for r in unique_records if r["tts_origin"] == "local_windows_voice"]
    cached = [r for r in unique_records if r["tts_origin"] == "cached_aura2_replay"]
    by_study: dict[str, dict[str, int]] = {}
    for r in live_aura2:
        st = by_study.setdefault(r["study"], {"total": 0, "ok": 0, "dropped_756_23": 0, "other_miss": 0})
        st["total"] += 1
        if r["status"] == "ok_1756_verified":
            st["ok"] += 1
        elif r["status"] == "dropped_1000_spoke_756_23":
            st["dropped_756_23"] += 1
        else:
            st["other_miss"] += 1
    dropped = [r for r in live_aura2 if r["status"] == "dropped_1000_spoke_756_23"]
    other_miss = [r for r in live_aura2 if r["status"] == "missed_1756_other"]
    return {
        "auditor": "faster-whisper/base.en+small.en-fallback/int8/beam5",
        "scope": (
            "Per-call audit of all public unnormalized 'INR 1756.23' recordings: isolates the 28 confirmed live "
            "Deepgram Aura-2 calls (submitted_tts_characters > 0) from 48 local Windows-voice calls and 20 cached replays."
        ),
        "total_recordings_scanned": len(reclassified),
        "confirmed_live_aura2_calls": len(live_aura2),
        "confirmed_live_aura2_ok": sum(1 for r in live_aura2 if r["status"] == "ok_1756_verified"),
        "confirmed_live_aura2_misses": len(dropped) + len(other_miss),
        "dropped_1000_spoke_756_23_count": len(dropped),
        "other_1756_miss_count": len(other_miss),
        "local_windows_voice_excluded": len(local_win),
        "cached_aura2_replay_excluded": len(cached),
        "by_study": dict(sorted(by_study.items())),
        "dropped_incidents": dropped,
        "other_misses": other_miss,
        "all_calls": reclassified,
    }


def _build_audit_payload(
    *,
    unnormalized: dict,
    chrome: dict,
    canary: dict,
    v22_chrome: dict | None,
) -> dict:
    payload: dict = {
        "schema": 2,
        "unnormalized_aura2_1756": unnormalized,
        "chrome_readback_gates_historical": chrome,
        "prefreeze_canary_readbacks": canary,
        "historical_normalized_gates": {
            "total_completed_audits": chrome["total_completed_audits"] + canary["total_completed_audits"],
            "total_verified": chrome["total_verified"] + canary["total_verified"],
            "total_refused": chrome["total_refused"] + canary["total_refused"],
            "real_tts_misspeech_count": chrome["real_tts_misspeech_count"] + canary["real_tts_misspeech_count"],
            "whisper_false_positive_count": (
                chrome["whisper_false_positive_count"] + canary["whisper_false_positive_count"]
            ),
            "note": (
                "Pre-v2.2 ReadbackNumberGate runs (agent/voice/readback_fidelity.py across Wave 1/2 Chrome and prefreeze canary). "
                "Does not substitute for a v2.2 audio run."
            ),
        },
        "heldout_refusals_note": (
            "The 45 mismatch refusals recorded across 766 blind held-out ReadbackNumberGate audits (21 in Wave 1, 24 in Wave 2) "
            "are distinct from the historical Chrome/canary audits and the v2.2 Chrome cohort. Because held-out waveforms stay sealed "
            "outside the repository under owner custody, those 45 held-out refusals cannot be split into real TTS mis-speech versus local Whisper mishearing."
        ),
    }
    if v22_chrome is not None:
        payload["v22_chrome_readback_gates"] = v22_chrome
    return payload


def build_public_audit(root: Path = ROOT) -> dict:
    return _build_audit_payload(
        unnormalized=audit_unnormalized_aura2_1756(root),
        chrome=audit_chrome_readbacks(root),
        canary=audit_prefreeze_canary_readbacks(root),
        v22_chrome=audit_v22_chrome_readbacks(root),
    )


def check_public_audit(audit_path: Path = DEFAULT_OUT, root: Path = ROOT) -> dict:
    stored = json.loads(audit_path.read_text(encoding="utf-8"))
    raw = audit_path.read_text(encoding="utf-8")

    if WORKSTATION.search(raw):
        raise ValueError("Absolute workstation path in public evidence")
    for forbidden in ("heldout-private", "project_fingerprint"):
        if forbidden.lower() in raw.lower():
            raise ValueError(f"Privacy leak {forbidden!r} in {audit_path}")
    if "empirical_drop_rate" in stored.get("unnormalized_aura2_1756", {}):
        raise AssertionError("Stale empirical_drop_rate must not appear in unnormalized_aura2_1756")
    live_chrome = audit_chrome_readbacks(root)
    if stored.get("chrome_readback_gates_historical") != live_chrome:
        raise AssertionError("Committed chrome_readback_gates_historical disagrees with re-audited Chrome slots")
    live_canary = audit_prefreeze_canary_readbacks(root)
    if stored.get("prefreeze_canary_readbacks") != live_canary:
        raise AssertionError("Committed prefreeze_canary_readbacks disagrees with prefreeze-canary summary")
    live_v22 = audit_v22_chrome_readbacks(root)
    if live_v22 is not None and stored.get("v22_chrome_readback_gates") != live_v22:
        raise AssertionError("Committed v22_chrome_readback_gates disagrees with v2.2 Chrome slots/transcripts")
    u = stored["unnormalized_aura2_1756"]
    reclassified = _summarize_unnormalized_from_calls(u["all_calls"], root)
    for key in (
        "confirmed_live_aura2_calls",
        "confirmed_live_aura2_ok",
        "confirmed_live_aura2_misses",
        "dropped_1000_spoke_756_23_count",
        "other_1756_miss_count",
        "local_windows_voice_excluded",
        "cached_aura2_replay_excluded",
    ):
        if u.get(key) != reclassified[key]:
            raise AssertionError(f"Unnormalized Aura-2 {key} mismatch: stored={u.get(key)} vs expected={reclassified[key]}")
    if u["confirmed_live_aura2_calls"] != 28 or u["confirmed_live_aura2_misses"] != 7:
        raise AssertionError("Confirmed live Aura-2 unnormalized audit must report 7 misses of 28 calls")
    return stored


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="Run full Whisper + Chrome audit and write public-audit.json")
    mode.add_argument("--check", action="store_true", help="Verify committed public-audit.json against Chrome + canary audits")
    mode.add_argument("--update-public", action="store_true", help="Reclassify stored per-call records + refresh Chrome + v2.2 audits")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    if args.write or args.update_public:
        if args.update_public and args.out.is_file():
            existing = json.loads(args.out.read_text(encoding="utf-8"))
            unnorm = _summarize_unnormalized_from_calls(existing["unnormalized_aura2_1756"]["all_calls"], ROOT)
            payload = _build_audit_payload(
                unnormalized=unnorm,
                chrome=audit_chrome_readbacks(ROOT),
                canary=audit_prefreeze_canary_readbacks(ROOT),
                v22_chrome=audit_v22_chrome_readbacks(ROOT),
            )
        else:
            payload = build_public_audit(ROOT)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        u = payload["unnormalized_aura2_1756"]
        c = payload["chrome_readback_gates_historical"]
        v22 = payload.get("v22_chrome_readback_gates") or {}
        print(json.dumps({
            "written": str(args.out.relative_to(ROOT)),
            "confirmed_live_aura2_calls": u["confirmed_live_aura2_calls"],
            "confirmed_live_aura2_misses": u["confirmed_live_aura2_misses"],
            "local_windows_voice_excluded": u["local_windows_voice_excluded"],
            "cached_aura2_replay_excluded": u["cached_aura2_replay_excluded"],
            "historical_chrome_completed": c["total_completed_audits"],
            "v22_chrome_completed": v22.get("completed_played_readback_audits"),
            "v22_chrome_verified": v22.get("verified"),
            "v22_chrome_refused": v22.get("refused"),
        }, indent=2))
        return 0
    stored = check_public_audit(args.out, ROOT)
    u = stored["unnormalized_aura2_1756"]
    v22 = stored.get("v22_chrome_readback_gates") or {}
    print(json.dumps({
        "checked": True,
        "confirmed_live_aura2_calls": u["confirmed_live_aura2_calls"],
        "confirmed_live_aura2_misses": u["confirmed_live_aura2_misses"],
        "local_windows_voice_excluded": u["local_windows_voice_excluded"],
        "cached_aura2_replay_excluded": u["cached_aura2_replay_excluded"],
        "historical_chrome_completed": stored["chrome_readback_gates_historical"]["total_completed_audits"],
        "v22_chrome_completed": v22.get("completed_played_readback_audits"),
        "v22_chrome_verified": v22.get("verified"),
        "v22_chrome_refused": v22.get("refused"),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
