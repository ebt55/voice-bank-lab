"""Verify an existing public Chrome hold when DOB recovery never opened a secondary socket."""

import argparse
from contextlib import closing
from hashlib import file_digest, sha256
import json
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path.cwd()))

from runner.budget import Bound
from runner.journal import run_lock
from runner.speech_lease import project_lock
from tools.chrome_misbehaving_benchmark import read_jsonl, verify_model_receipts
from tools.live_receipt_funding import check, peer_disconnect_samples, plan_sha256, read, speech_charge
from tools.public_release_qualification import PREFIX, ROOT, batch_id, bound_plan, existing_ledger, local_journal, root_commit


RULE = "exact-primary-socket-after-unsubmitted-recovery"
INITIAL = "before-reconciliation-hold.json"
SUPPLEMENT = "reconciliation-supplement.json"


def decoded_primary_samples(folder, trace, meter, ticket):
    speech = meter["speech_billing"]
    recoveries = speech.get("dob_recovery_submissions")
    primary = speech.get("request_meters", {}).get("stt", [])
    if not recoveries or len(primary) != 1:
        return None
    for attempt in recoveries:
        request_id = attempt.get("primary_request_id")
        if (type(attempt.get("submitted_samples")) is not int or attempt["submitted_samples"] != 0
                or type(attempt.get("rounded_seconds")) is not int or attempt["rounded_seconds"] != 0
                or attempt.get("secondary_request_id") is not None or attempt.get("outcome") != "provider_error"
                or not isinstance(request_id, str) or sha256(request_id.encode()).hexdigest() != primary[0].get("fingerprint")
                or attempt.get("model") != speech.get("stt_model") or attempt.get("region") != speech.get("endpoint")):
            return None
    recorded = [row for row in trace if row["kind"] == "exploratory_billing"]
    if len(recorded) != 1 or meter != {k: v for k, v in recorded[0].items() if k not in ("kind", "t_ms")}:
        return None
    # The archived records remain untouched. For this existing primary-socket
    # check alone, ignore local recovery attempts proven to have submitted no audio.
    checked_speech = {**speech, "dob_recovery_submissions": []}
    checked_meter = {**meter, "speech_billing": checked_speech}
    checked_trace = [{**row, "speech_billing": checked_speech} if row is recorded[0] else row for row in trace]
    return peer_disconnect_samples(folder, checked_trace, checked_meter, ticket)


def charge(folder, trace, meter, ticket, opening, closing_read, usage, ended):
    samples = decoded_primary_samples(folder, trace, meter, ticket)
    check(samples is not None, "No exact primary-socket proof for the recorded disconnect and unsubmitted recovery attempts")
    matched = speech_charge(opening, closing_read, usage, meter["speech_billing"], ended, peer_samples=samples)
    check(matched["status"] == "matched" and matched["settlement_basis"] == "peer_disconnect_exact_official_units",
          "The original provider usage and posted debit do not match the decoded uplink exactly")
    return matched


def prove(directory, slot_number, expected_plan):
    plan = read(directory / "browser-plan.json")
    check(plan["plan_sha256"] == expected_plan == plan_sha256({k: v for k, v in plan.items() if k != "plan_sha256"})
          and plan["mode"] == "live_chrome_webrtc" and plan["batch"].startswith(PREFIX), "Incorrect release panel plan")
    slot, = [row for row in plan["slots"] if row["slot"] == slot_number]
    folder = directory / f"slot-{slot_number:02d}"
    admission, ticket_record, meter = (read(folder / name) for name in ("admission.json", "ticket.json", "meter.json"))
    check(all(admission.get(k) == v for k, v in slot.items()) and admission["plan_sha256"] == expected_plan
          and ticket_record["batch"] == slot["batch"], "The held receipt differs from the fixed assignment")
    ticket = ticket_record["ticket"]
    recorded_hold = read(folder / (INITIAL if (folder / INITIAL).is_file() else "settlement.json"))
    check(recorded_hold["status"] == "retained" and recorded_hold.get("reason") == "incomplete_local_speech_meter"
          and recorded_hold["ticket"] == ticket and recorded_hold["batch"] == slot["batch"], "No applicable initial hold was recorded")
    trace = read_jsonl(folder / "trace.jsonl")
    session, = [row for row in trace if row["kind"] == "session_started"]
    identity = plan["candidate"] if slot["agent_version"] == "v2" else plan["baseline"]
    check(session["git_commit"] == plan["source_commit"] and session["agent_code_sha256"] == identity["browser_runtime_sha256"]
          and session["prompt_sha256"] == identity["prompt_sha256"] and session["provider_api"] == plan["model"]["provider_api"]
          and session["model_id"] == plan["model"]["model_id"] and session["reasoning_effort"] == plan["model"]["reasoning_effort"]
          and ticket_record["browser_batch"] == "interactive-voice-" + session["session_id"],
          "The held provider receipts are not from the exact enrolled browser session")
    llm = verify_model_receipts(trace, meter)
    check(llm is not None and llm == recorded_hold["openai_receipt_nusd"], "The original OpenAI receipt is incomplete or differs")
    indexes = sorted(int(p.name.split("-", 1)[0]) for p in folder.glob("[0-9][0-9][0-9]-usage.json"))
    check(bool(indexes) and indexes == list(range(1, len(indexes) + 1)), "The held receipt lacks its original observation sequence")
    index = indexes[-1]
    close_file, usage_file = f"{index:03d}-closing.json", f"{index:03d}-usage.json"
    opening, closing_read, usage, ended = (read(folder / name) for name in ("opening.json", close_file, usage_file, "ended.json"))
    match = charge(folder, trace, meter, ticket, opening, closing_read, usage, ended["utc"])
    check(match["posted_project_delta_nusd"] == recorded_hold["speech"]["posted_project_delta_nusd"],
          "The proposed settlement differs from the original posted debit")
    names = ("admission.json", "ticket.json", "opening.json", close_file, usage_file, "meter.json", "ended.json", "trace.jsonl", "uplink.flac")
    fingerprints = {}
    for name in names:
        with (folder / name).open("rb") as raw:
            fingerprints[name] = file_digest(raw, "sha256").hexdigest()
    decision = {"status": "settled", "ticket": ticket, "batch": slot["batch"], "observation": index,
                "openai_nusd": llm, "deepgram_nusd": match["debit_nusd"], "speech": match,
                "openai_held_nusd": 0, "deepgram_held_nusd": 0, "supplement_rule": RULE}
    evidence = {"rule": RULE, "plan_sha256": expected_plan, "slot": slot_number,
                "initial_hold_sha256": plan_sha256(recorded_hold), "sourced_file_sha256": fingerprints,
                "unsubmitted_recovery_attempts": len(meter["speech_billing"]["dob_recovery_submissions"]),
                "decoded_uplink_samples": match["decoded_uplink_samples"], "aura_submitted_characters": match["official_tts_characters"],
                "official_socket_count": usage["requests"], "openai_nusd": llm, "deepgram_nusd": match["debit_nusd"],
                "original_termination": meter["termination"]}
    return folder, slot, recorded_hold, decision, evidence


def post(ledger, folder, slot, hold, decision, evidence):
    with project_lock(ledger, exclusive=True), closing(ledger._db()) as db:
        row = db.execute("SELECT state,llm,dg,tts,reserved_llm,reserved_dg,reserved_tts,batch FROM spend WHERE ticket=?",
                         (decision["ticket"],)).fetchone()
        held = (hold["openai_held_nusd"], hold["deepgram_held_nusd"], 0)
        expected = (slot["max_openai_nusd"], slot["max_deepgram_nusd"], 0, "calibration/" + slot["batch"])
        actual = (decision["openai_nusd"], decision["deepgram_nusd"], 0)
        check(row and row[4:] == expected and row[:4] in (("reserved", *held), ("settled", *actual)),
              "Canonical ledger does not contain the exact held or previously posted ticket")
        if row[0] == "settled":
            check((folder / SUPPLEMENT).is_file() and read(folder / SUPPLEMENT) == evidence
                  and (folder / "decision.json").is_file() and read(folder / "decision.json") == decision,
                  "The canonical ticket already settled under another accounting decision")
        bound_plan(folder / INITIAL, hold)
        bound_plan(folder / SUPPLEMENT, evidence)
        bound_plan(folder / "decision.json", decision)
        ledger.settle(decision["ticket"], Bound(llm=actual[0], deepgram=actual[1]))
        ledger.export()
        from runner.budget import atomic_lines

        atomic_lines(folder / "settlement.json", [decision])


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--name", required=True)
    cli.add_argument("--slot", type=int, required=True)
    cli.add_argument("--expect-plan", required=True)
    cli.add_argument("--operator-root", type=Path, default=ROOT)
    cli.add_argument("--post-nusd", type=int, nargs=2, metavar=("OPENAI", "DEEPGRAM"))
    args = cli.parse_args(argv)
    root = args.operator_root.resolve(strict=True)
    directory = local_journal(root, batch_id(args.name))
    if args.post_nusd is None:
        _, _, _, _, evidence = prove(directory, args.slot, args.expect_plan)
    else:
        check(ROOT == root and root_commit() == read(directory / "browser-plan.json")["source_commit"], "Post from the exact enrolled operator checkout")
        with run_lock(local_journal(root, PREFIX + "lock")):
            folder, slot, hold, decision, evidence = prove(directory, args.slot, args.expect_plan)
            check(args.post_nusd == [evidence["openai_nusd"], evidence["deepgram_nusd"]], "The exact authorized debit differs from the proven charge")
            post(existing_ledger(root), folder, slot, hold, decision, evidence)
    print(json.dumps({k: v for k, v in evidence.items() if k != "sourced_file_sha256"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
