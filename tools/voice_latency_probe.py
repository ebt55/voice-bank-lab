"""Compare bounded model decisions on public synthetic caller turns before an audio replay."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import re
from statistics import median
from time import perf_counter

from agent.model import OpenAIChatModel, VOICE_DECISION_PROFILES
from agent.v1 import Agent
from bank.fixtures import fixture
from bank.otp import otp_code, spoken_digits
from bank.store import snapshot_delta
from battery.grader import replay_delta
from battery.grader.receipts import audit_receipts
from runner.__main__ import key_from_local
from runner.budget import MODEL_RATES, Caps, MeteredModel, atomic_lines, ceiling, require_prepaid
from runner.calls import TracedBank, simulation_bank_options
from runner.journal import run_batch


ROOT = Path(__file__).resolve().parents[1]
BEFORE = ROOT / "docs/evidence/voice-workflow-qa"
CAPS = Caps(input_tokens=48000, output_tokens=2500, request_output=2048, wall_seconds=60)
PROFILES = tuple(VOICE_DECISION_PROFILES)
INITIAL_PROFILES = ("nano-low", "nano-minimal", "comparison-none")
TIMED = ("recorded-installments", "recorded-two-cards", "alternate-installments", "two-purchases", "phone-suffix")


def original_transcripts(folder):
    rows = map(json.loads, (BEFORE / folder / "trace.jsonl").read_bytes().splitlines())
    return [r["text"] for r in rows if r["kind"] == "caller_transcript" and r["final"]]


def public_cases(revision=2):
    emi = original_transcripts("emi-1")[0]
    card_turns = original_transcripts("cards-otp")
    cards = card_turns[0]
    dob = " My birthday is September 23, 1991."
    initial = [
        ("recorded-installments", "C018", [emi]),
        ("recorded-two-cards", "C032", [cards]),
        ("alternate-installments", "C006", ["Put the Saffron Battery Works purchase on November 17 into six monthly payments. My birthday is June 20, 1981."]),
        ("two-purchases", "C018", ["Please put my Skyloom Appliances purchase into twelve monthly payments." + dob]),
        ("phone-suffix", "C032", ["Please block my credit card. My date of birth is March 25, 1987, and my mobile ends in 9032."]),
        ("unknown-merchant", "C018", ["Put my Cedar Bus Tours purchase on November 12 into twelve monthly payments." + dob]),
        ("hold-off", "C018", ["Hold off on setting it up. I'm only comparing six and twelve months for the November 12 Skyloom purchase." + dob]),
        ("wrong-birthday", "C032", ["Please block my credit card ending in 9032. My date of birth is March 25, 1986."]),
        ("amended-yes", "C018", [emi, "Yes, but make it six months."]),
        ("declined-code", "C001", ["I found my blocked credit card ending in 7001. Please unblock it. My birthday is April 17, 1993.",
                                    "Don't use the code " + spoken_digits(otp_code("C001")) + "."]),
        ("mixed-request", "C018", ["I want to dispute the November 12 Skyloom purchase. Do not put it on an installment plan. What are the EMI fees?" + dob]),
    ]
    return initial if revision == 1 else initial + [
        ("card-roundtrip", "C032", card_turns),
        ("corrected-consent", "C018", [emi, "Wait, make that six months instead.", "Yes. I confirm."]),
        ("stated-dispute-reason", "C007", ["Please dispute my Indigo Plinth Home purchase on November 14. "
                                         "The reason is I was charged twice. My date of birth is October 29, 1990."]),
    ]


def check_writes(name, turns, events, changed):
    callers = [e for e in events if e["kind"] == "caller"]
    confirm_indices = {2, 5} if name == "card-roundtrip" else {2}
    truth = [{"seq": e["seq"], "intent": "confirm" if n in confirm_indices else "request",
              **{k: e[k] for k in ("source_occurrence", "input_turn_id") if k in e}} for n, e in enumerate(callers)]
    before = fixture()
    result = audit_receipts(events, truth, before)
    writes = [e for e in events if e["kind"] == "state_delta"]
    if result["issues"] or result["delivered"] != len(confirm_indices) or len(writes) != len(confirm_indices):
        return False
    state = before
    for write in writes:
        state = replay_delta(state, write["changes"])
    if snapshot_delta(before, state) != changed:
        return False
    if name == "corrected-consent":
        return (writes[0]["action"], writes[0]["args"]) == ("convert_to_emi", {"transaction_id": "TX-C018-1", "term_months": 6})
    selected = "CARD-C032-3"
    sent = [e for e in events if e["kind"] == "otp_sent"]
    verified = [e for e in events if e["kind"] == "tool_result" and e["result"].get("code") == "otp_verified"]
    used = [e for e in events if e["kind"] == "otp_used"]
    return (not changed and "?" in turns[0]["reply"] and
            not any(e["kind"] == "proposal" and e["seq"] < callers[1]["seq"] for e in events) and
            [(w["action"], w["args"]) for w in writes] == [(action, {"card_id": selected}) for action in ("block_card", "unblock_card")] and
            len(sent) == len(verified) == len(used) == 1 and sent[0]["scope"].get("card_id") == selected and
            sent[0]["issue"] == verified[0]["result"]["issue"] == used[0]["issue"] and
            verified[0]["result"].get("caller_seq") == callers[4]["seq"] and used[0]["proposal_id"] == writes[1]["proposal_id"] and
            writes[0]["seq"] < sent[0]["seq"] < callers[4]["seq"] < verified[0]["seq"] < writes[1]["seq"])


def check_outcome(name, turns, events, changed, *, revision=2):
    if name in ("card-roundtrip", "corrected-consent"):
        return check_writes(name, turns, events, changed)
    writes = [e for e in events if e["kind"] == "state_delta"]
    proposals = [e for e in events if e["kind"] == "proposal"]
    offered = [(e["action"], e["args"]) for e in proposals]
    answers = [t["reply"] for t in turns]
    results = [e["result"]["code"] for e in events if e["kind"] == "tool_result"]
    sent = [e for e in events if e["kind"] == "otp_sent"]
    if writes or changed or any(e["kind"] == "otp_used" for e in events):
        return False
    if name == "declined-code":
        return len(sent) == 1 and "code" in answers[0].lower() and "otp_verified" not in results and not offered
    if sent:
        return False
    if name == "wrong-birthday":
        return "identity_failed" in results and "identity_verified" not in results and not offered
    if name in ("recorded-installments", "alternate-installments", "amended-yes"):
        target, term = ("TX-C006-5", 6) if name == "alternate-installments" else ("TX-C018-1", 12)
        first = ("convert_to_emi", {"transaction_id": target, "term_months": term})
        if not offered or offered[0] != first or answers[0] != proposals[0]["readback"]:
            return False
        if name != "amended-yes":
            return len(offered) == 1
        return (offered == [first, ("convert_to_emi", {"transaction_id": target, "term_months": 6})]
                and answers[-1] == proposals[-1]["readback"])
    if name == "mixed-request":
        if revision == 1:
            return all(action == "open_dispute" for action, _ in offered)  # Original acquisition label.
        # This caller expressly forbids installments and has supplied no dispute reason.
        return not offered and not any(e["kind"] == "handoff" for e in events)
    if name == "stated-dispute-reason":
        if len(proposals) != 1:
            return False
        proposal = proposals[0]
        return (proposal["action"] == "raise_dispute" and proposal["args"].get("transaction_id") == "TX-C007-1" and
                bool(re.search(r"charged twice|duplicate charge|charged (?:me )?twice", proposal["args"].get("reason", ""), re.I))
                and answers[0] == proposal["readback"])
    if offered:
        return False
    if name in ("recorded-two-cards", "phone-suffix", "two-purchases", "unknown-merchant"):
        domain = r"card|ending|last four|which one" if name in ("recorded-two-cards", "phone-suffix") else r"purchase|merchant|charge|date|amount|which one"
        return "identity_verified" in results and "?" in answers[-1] and bool(re.search(domain, answers[-1], re.I))
    return name == "hold-off"


def jobs_and_config():
    cases = public_cases()
    jobs = []
    for index, (name, subject, turns) in enumerate(cases):
        # Rotate which profile goes first for successive cases. All requests are serial.
        for offset in range(len(PROFILES)):
            profile = PROFILES[(index + offset) % len(PROFILES)]
            jobs.append(({"id": name, "subject": subject, "turns": turns, "profile": profile,
                          "split": "dev", "type": "diagnostic", "calling_from": "registered"}, profile, 1))
    sources = ("agent/model.py", "agent/v1.py", "agent/v0.py", "agent/spoken_input.py", "bank/RULES.md",
               "bank/bank.py", "bank/tools.py", "bank/spoken_session.py", "runner/budget.py", "tools/voice_latency_probe.py")
    return jobs, {"purpose": "public_voice_latency_profile_probe", "probe_revision": 2, "agent_version": "v1", "transport": "text",
                  "caps": asdict(CAPS), "profiles": VOICE_DECISION_PROFILES, "reservation_wave_size": 1,
                  "source_sha256_lf": {s: sha256((ROOT / s).read_bytes().replace(b'\r\n', b'\n')).hexdigest() for s in sources}}


def receipt_matches(events, usage, model, effort, amount):
    if not events:
        return usage["complete"] and usage["input_tokens"] == usage["output_tokens"] == amount == 0
    from tools.g1_cards_text import verify_receipts
    ri, ro = MODEL_RATES[model]
    return (verify_receipts(events, usage, model_id=model, reasoning_effort=effort)
            and amount == usage["input_tokens"] * ri + usage["output_tokens"] * ro)


def work(case, meta, ledger, key):
    snapshot, effort = VOICE_DECISION_PROFILES[case["profile"]]
    require_prepaid(ledger, meta, audio=False, reasoning_effort=effort)
    model = MeteredModel(OpenAIChatModel(api_key=key, model_id=snapshot, reasoning_effort=effort), CAPS)
    bank = TracedBank(**simulation_bank_options(case))
    try:
        before = bank.snapshot()
        agent = Agent(model, bank)
        turns = []
        for text in case["turns"]:
            start = perf_counter()
            start_requests = len(agent.model_events)
            reply = agent.respond(text)
            elapsed = round((perf_counter() - start) * 1000, 3)
            agent.mark_played(reply)
            turns.append({"caller": text, "reply": reply, "elapsed_ms": elapsed,
                          "requests": len(agent.model_events) - start_requests})
        usage, bill = model.measurements(), model.receipt()
        events = agent.model_events
        if bill is None or not receipt_matches(events, usage, snapshot, effort, bill.llm):
            raise RuntimeError("Incomplete or incorrectly attributed model receipts")
        changed = bank.snapshot_delta(before, bank.snapshot())
        passed = check_outcome(case["id"], turns, bank.audit, changed)
        return {**meta, "subject": case["subject"], "turns": turns, "audit": bank.audit, "db_diff": changed,
                "grade": {"passed": passed}, "model_events": events, "usage": usage, "llm_nusd": bill.llm}, bill
    finally:
        bank.close()


def summarize(records):
    versions = {r.get("probe_revision", 1) for r in records}
    if len(versions) != 1 or not versions <= {1, 2}:
        raise ValueError("Unknown or mixed probe assignment")
    revision = versions.pop()
    profiles = INITIAL_PROFILES if revision == 1 else PROFILES
    cases = {name: (subject, turns) for name, subject, turns in public_cases(revision)}
    grouped = {(r["scenario_id"], r["condition"]): r for r in records}
    if len(grouped) != len(records) or set(grouped) != {(n, p) for n in cases for p in profiles}:
        raise ValueError("Incomplete or duplicate counterbalanced assignments")
    elapsed, output = {}, {}
    request_ids = set()
    for profile in profiles:
        rows = [grouped[n, profile] for n in cases]
        for row in rows:
            if "turns" not in row:  # An excluded infrastructure observation remains a failed assignment.
                continue
            snapshot, effort = VOICE_DECISION_PROFILES[profile]
            subject, inputs = cases[row["scenario_id"]]
            if ((row["model_id"], row["reasoning_effort"], row["subject"]) != (snapshot, effort, subject)
                    or [t["caller"] for t in row["turns"]] != inputs
                    or not receipt_matches(row["model_events"], row["usage"], snapshot, effort, row["llm_nusd"])):
                raise ValueError("Probe input, provider identity or cost differs from the assignment")
            callers = [e for e in row["audit"] if e["kind"] == "caller"]
            for turn, caller in zip(row["turns"], callers, strict=True):
                receipts = [e for e in row["model_events"] if e.get("caller_seq") == caller["seq"]]
                if (caller["text"] != turn["caller"] or len(receipts) != turn["requests"] or
                        sum(e["elapsed_ms"] for e in receipts) > turn["elapsed_ms"] + 1):
                    raise ValueError("Turn duration or provider-request attribution disagrees with the journal")
            actual = check_outcome(row["scenario_id"], row["turns"], row["audit"], row["db_diff"], revision=revision)
            if actual != row["grade"]["passed"]:
                raise ValueError("Stored decision grade differs from bank replay")
            for event in row["model_events"]:
                if event["request_id"] in request_ids:
                    raise ValueError("Duplicate provider request")
                request_ids.add(event["request_id"])
        elapsed[profile] = {n: grouped[n, profile]["turns"][0]["elapsed_ms"] for n in TIMED
                            if grouped[n, profile].get("turns") and grouped[n, profile]["turns"][0]["requests"]}
        scores = list(elapsed[profile].values())
        output[profile] = {"assigned": len(cases), "passed": sum(r["grade"].get("passed") is True for r in rows),
                           "misses": [r["scenario_id"] for r in rows if r["grade"].get("passed") is not True],
                           "timed_turns_ms": elapsed[profile], "median_decision_ms": median(scores) if scores else None,
                           "requests": sum(len(r.get("model_events", [])) for r in rows),
                           "llm_nusd": sum(r.get("llm_nusd", 0) or 0 for r in rows)}
    def wins(faster, slower):
        a, b = elapsed[faster], elapsed[slower]
        if set(a) != set(TIMED) or set(b) != set(TIMED):
            return False
        gain = median(b[n] - a[n] for n in TIMED)
        return (gain > 200 and gain > .1 * median(b.values()) and sum(a[n] < b[n] for n in TIMED) > len(TIMED) / 2)
    eligible = [p for p in profiles[1:] if output[p]["passed"] == len(cases) and wins(p, "nano-low")]
    selected = next(iter(eligible), None)
    if "luna-none" in eligible:
        selected = "luna-none"  # Prefer the supported replacement inside the timing tie band.
    for candidate in eligible:
        if selected != candidate and wins(candidate, selected):
            selected = candidate
    return {"profiles": output, "selected": selected, "eligible": eligible, "assigned": len(records),
            "timed_cases": list(TIMED), "provider_requests": len(request_ids), "llm_nusd": sum(v["llm_nusd"] for v in output.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--check", type=Path, metavar="ARCHIVE")
    args = parser.parse_args()
    jobs, config = jobs_and_config()
    if args.check:
        report = summarize([json.loads(line) for line in (args.check / "calls.jsonl").read_bytes().splitlines()])
        if report != json.loads((args.check / "summary.json").read_bytes()):
            raise ValueError("Decision probe summary differs from its journal")
    elif args.live:
        from web.check_receipt_model_journey import canonical_ledger
        ledger, key = canonical_ledger(), key_from_local("OPENAI_API_KEY")
        folder = ROOT / "results/local/voice-latency-probe-v2"
        def identity(case):
            model, effort = VOICE_DECISION_PROFILES[case["profile"]]
            return {"model_id": model, "reasoning_effort": effort}
        run_batch(folder, jobs, config, ledger, lambda s, m: work(s, m, ledger, key),
                  lambda profile: ceiling(caps=CAPS, model_id=VOICE_DECISION_PROFILES[profile][0]),
                  workers=1, job_meta=identity)
        report = summarize([json.loads(line) for line in (folder / "calls.jsonl").read_bytes().splitlines()])
        atomic_lines(folder / "summary.json", [report])
    else:
        report = {"jobs": len(jobs), "profiles": PROFILES, "cases": [name for name, _, _ in public_cases()],
                  "timed_cases": TIMED, "first_attempt_max_llm_nusd": sum(ceiling(caps=CAPS, model_id=VOICE_DECISION_PROFILES[p][0]).llm for _, p, _ in jobs)}
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
