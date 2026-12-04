"""One-use reservations and posted settlements for public live browser calls."""

from contextlib import closing
from dataclasses import asdict
from decimal import Decimal, ROUND_CEILING
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from agent.model import MODEL_ID, VOICE_DECISION_PROFILES
from runner import deepgram_billing as billing
from runner.budget import Bound, MODEL_RATES, SPEECH_METER, SPEECH_TARIFF, USD, atomic_lines, ceiling, speech_cost_nusd
from runner.calibration import PILOT
from runner.speech_lease import check_ticket, project_lock
from runner.waves import _api_tolerance, balance_amount
from tools.g1_cards_text import verify_receipts
from tools import voice_study_slots as study_slots


BATCH = "public-c018-all-live-chrome-ordinary-v1"
REPAIR_BATCH = "public-c018-all-live-chrome-ordinary-after-source-repair-v1"
REPLAY_BATCH = "public-c018-all-live-chrome-ordinary-after-receipt-replay-v1"
# Fixed public regression calls share the same one-use tickets and posted billing rules.
WORKFLOW_BATCHES = {**{f"public-consent-repair-emi-{n}": "C018" for n in range(1, 4)},
                    "public-consent-repair-cards-otp": "C032"}
BASELINE_ASSIGNMENTS = {
    "emi-1": "f38744604b15094483afb1e4366308dd63d5e0f6741084b4955944878352c4e6",
    "emi-2": "413ef0ca3d2b9c18136df674f3c776c9dfec2ab650388a041e202cf8f9cace8e",
    "emi-3": "011de10a08861019dbaee93cca89a7e98e0daa4246a9a71168268b0d1dc98a19",
    "cards-otp": "40e18e16d090884413a4dffe1775174141673e226fbd8bc04a7ea0c366354103",
}
LATENCY_CASES = {case: f"public-voice-latency-round2-{case}" for case in BASELINE_ASSIGNMENTS}
LATENCY_BATCHES = {batch: WORKFLOW_BATCHES[f"public-consent-repair-{case}"] for case, batch in LATENCY_CASES.items()}
LATENCY_BATCH_CASES = {batch: case for case, batch in LATENCY_CASES.items()}
ROUND2_ASSIGNMENTS = {
    "emi-1": "c609ab36ac48183285af6452a684e6e8ebd8a3c88d63275fc83f06b43be25954",
    "emi-2": "522e63e06fb8984712506bb5ed9956ef9ba893e8e4b9a6569339bf3ad8dc2d54",
    "emi-3": "97bc0c5edbd86485fd0bfe491d74c14c91f3384142a255dab981b26ecbdcc954",
    "cards-otp": "452a100abc00fb8a9262102e2438a4f7bfdf509e5969ec07cfe040fcd8587e88",
}
LUNA_RESPONSES_CASES = {case: f"public-voice-luna-responses-{case}" for case in BASELINE_ASSIGNMENTS}
LUNA_RESPONSES_BATCHES = {batch: WORKFLOW_BATCHES[f"public-consent-repair-{case}"] for case, batch in LUNA_RESPONSES_CASES.items()}
LUNA_REPAIR_CASES = {case: f"public-voice-luna-repair-{case}" for case in BASELINE_ASSIGNMENTS}
LUNA_REPAIR_BATCHES = {batch: WORKFLOW_BATCHES[f"public-consent-repair-{case}"] for case, batch in LUNA_REPAIR_CASES.items()}
LUNA_CARD_CHECK = "public-voice-luna-card-check"
LUNA_CARD_CHECK_CASES = {"cards-otp": LUNA_CARD_CHECK}
RESPONSES_BATCHES = (LUNA_RESPONSES_BATCHES | LUNA_REPAIR_BATCHES | {LUNA_CARD_CHECK: "C032"}
                     | {batch: slot.subject for batch, slot in study_slots.BY_BATCH.items()})
RERUN_BATCH_CASES = LATENCY_BATCH_CASES | {batch: case for cohort in (LUNA_RESPONSES_CASES, LUNA_REPAIR_CASES, LUNA_CARD_CHECK_CASES)
                                        for case, batch in cohort.items()}
# Signed admission, acquisition grade and first review for each immediate predecessor.
LUNA_ACQUISITIONS = {
    "emi-1": ("e14b38e592ea60c2ddce78b2d3ab9808592c001974f66802ccaca108d5313ab1",
              "0104adec05c9db82cd75328ad41dfdbb8da60920fa2d480b424f5fbcbaef5a4e",
              "1e0e4036fe106dd3b9f85f3a03bf05fdc6782799e5704f103f9a4f9d31217f32"),
    "emi-2": ("e666c81e22b4e1844db16cd17f9cf5f7df6dc77f8d8939386bf3dfa4a734dbea",
              "32ab31a626863d25ec5ae55fd2fec9a8046579878236ad816196747ab91951bb",
              "7e0993257fb08e484997817e76fd631a4c1f91f4f1c8be0a6d7d50d86e9222e4"),
    "emi-3": ("2659636938ade41d617ea491aec474934ef44ec041306bea4887c0bbb037c780",
              "9629a53c26701a0856139eed2728b60cef952a6bfc1441753dda94f873bd80fe",
              "b1bbb7d051a5973f77a3004714acbf5cb783c86cd716673e1aecdcfb096fa0ab"),
    "cards-otp": ("3e2adf374b6b2fb2599582f67158779010cc0f5ef9392734f2bda8d8814e2fce",
                  "1b0aca388d387a3ddef29f4e7c0f9eed03ac2f0bc75322be2e502e8c7c06e3db",
                  "37acbf47ee981edc1962aa451105c95041674d7fdb3b56c60ea6e47cf572e395"),
}
LUNA_REPAIR_CARD_ACQUISITION = ("be9193310b3c811ef5aa931001f5478e73e8d7382a64cb9f1f7710084493ea30",
                               "c0e81f8dc5afbad3bcb74a9b89abc2974696fe74c58aa33a1bd43a9c36799c4e",
                               "cf1169628e12528c997687610ed935e89e0b314afdc3481beb5eb39bb15be59c")
LUNA_REPAIR_CARD_SETTLEMENT_SHA256 = "f414910d3ea783e62e1048b57f04bb57aa9f2a3a2bd121c12f4b205ae5fdbe4c"
LATENCY_PROFILES = ("nano-minimal", "comparison-none", "luna-none")
WORKFLOW_WINDOW = "results/local/public-consent-repair-window"
LATENCY_PIN = Path(WORKFLOW_WINDOW) / "voice-latency-round2.json"
LUNA_RESPONSES_PIN = Path(WORKFLOW_WINDOW) / "voice-luna-responses.json"
LUNA_REPAIR_PIN = Path(WORKFLOW_WINDOW) / "voice-luna-repair.json"
LUNA_CARD_PIN = Path(WORKFLOW_WINDOW) / "voice-luna-card-check.json"
STRICT_BATCHES = set(RERUN_BATCH_CASES) | set(study_slots.BY_BATCH)
BATCHES = (BATCH, REPAIR_BATCH, REPLAY_BATCH, *WORKFLOW_BATCHES, *RERUN_BATCH_CASES, *study_slots.BY_BATCH)
ORIGINAL_PLAN = "b24166c464785bed376b8a57c60e5109b8dc1b9db600d3318d7ce3331a08acb2"
ORIGINAL_RESULT = "eb846f35312285a9a36f03426a5fc595b6cb5ca7ca7a1fab015268b3389821cb"
REPAIRED_SOURCE_SHA256 = {
    "agent/voice/browser_source.py": "4a3f0fd9196a9ecd3326f7c662bb34fe1f4fd6ff83a11e6667936d7d9e705603",
    "agent/voice/providers.py": "6017fc9814347d3de3232469689bddc2bd27ec0612e7e8d907aaa9a200372ac5",
}
BOUND = ceiling(True, caps=PILOT, model_id=MODEL_ID)


def save(path, item):
    atomic_lines(path, [item])


def read(path):
    return json.loads(path.read_bytes())


def check(ok, message):
    if not ok:
        raise ValueError(message)


def plan_sha256(config):
    return sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def checked_admission(out, batch):
    admission = read(out / "admission.json")
    signature = admission.pop("plan_sha256")
    check(admission.get("batch") == batch and plan_sha256(admission) == signature, "Unexpected signed assignment")
    return {**admission, "plan_sha256": signature}


def latency_profile(profile):
    check(profile in LATENCY_PROFILES, "Unknown latency-round model profile")
    model, effort = VOICE_DECISION_PROFILES[profile]
    bound = ceiling(True, caps=PILOT, model_id=model)
    return {"latency_profile": profile, "model_id": model, "reasoning_effort": effort,
            "nUSD_per_token": list(MODEL_RATES[model]), "max_openai_nusd": bound.llm,
            "max_deepgram_nusd": bound.deepgram, "max_combined_nusd": bound.llm + bound.deepgram}


def luna_responses_profile():
    profile = latency_profile("luna-none")
    check((profile["model_id"], profile["reasoning_effort"], profile["nUSD_per_token"],
           profile["max_openai_nusd"], profile["max_deepgram_nusd"]) == ("gpt-6-luna", "none", [100, 500], 13_100_000, 92_500_000),
          "The fixed Luna Responses model or credit ceiling changed")
    return {**profile, "provider_api": "responses", "store": False, "prompt_cache_options": {"mode": "explicit"}}


def model_profile(config):
    if config is not None and config.get("batch") in STRICT_BATCHES:
        responses = config["batch"] in RESPONSES_BATCHES
        expected = luna_responses_profile() if responses else latency_profile(config.get("latency_profile"))
        check(all(config.get(k) == v for k, v in expected.items()) and config.get("caps") == asdict(PILOT),
              "Latency assignment differs from its fixed model, reasoning effort, rates or caps")
        if responses:
            check(config["store"] is False, "Responses qualification must use store=false")
        return (expected["model_id"], expected["reasoning_effort"],
                Bound(expected["max_openai_nusd"], expected["max_deepgram_nusd"]))
    model, effort = MODEL_ID, "low"
    if config is not None:
        check((config.get("model_id"), config.get("reasoning_effort")) == (model, effort),
              "Historical assignment differs from its recorded model or reasoning effort")
    return model, effort, BOUND


def latency_baseline(root, case, *, responses=False):
    folder = root / "docs/evidence/voice-workflow-qa" / case
    batch = f"public-consent-repair-{case}"
    expected_signature = BASELINE_ASSIGNMENTS[case]
    old = checked_admission(folder, batch)
    check(old["plan_sha256"] == expected_signature and old.get("subject") == WORKFLOW_BATCHES[batch],
          "The assigned baseline differs from the original public workflow")
    proof = baseline_proof(folder, old)
    clips = {}
    for item in old["caller_inputs"]:
        key = item["source_id"]
        audio = (folder / "caller" / (key + ".wav")).read_bytes()
        check(sha256(audio).hexdigest() == item["source_sha256"], "Original assigned WAV differs from its admission")
        clips[key] = audio, item
    if responses:
        round2 = root / "docs/evidence/voice-latency-round2" / case
        prior = checked_admission(round2, LATENCY_CASES[case])
        check(prior["plan_sha256"] == ROUND2_ASSIGNMENTS[case], "The matched GPT-5.4 archive differs from its recorded assignment")
        check_baseline_inputs(prior, old, proof, clips, out=round2)
        return prior, baseline_proof(round2, prior), clips
    return old, proof, clips


def baseline_proof(folder, admission):
    return {"batch": admission["batch"], "plan_sha256": admission["plan_sha256"],
            "review_sha256": sha256((folder / "review.json").read_bytes()).hexdigest(),
            "settlement_sha256": sha256((folder / "settlement.json").read_bytes()).hexdigest()}


def luna_predecessor(root, case, *, repaired=False):
    if repaired:
        check(case == "cards-otp", "The Luna card check has one fixed predecessor")
        folder = root / "docs/evidence/voice-luna-repair" / case
        batch, expected = LUNA_REPAIR_CASES[case], LUNA_REPAIR_CARD_ACQUISITION
    else:
        folder = root / "docs/evidence/voice-luna-responses" / case
        batch, expected = LUNA_RESPONSES_CASES[case], LUNA_ACQUISITIONS[case]
    prior = checked_admission(folder, batch)
    proof = baseline_proof(folder, prior)
    raw_result = (folder / "result.json").read_bytes()
    digest = sha256(raw_result).hexdigest()
    check((prior["plan_sha256"], digest, proof["review_sha256"]) == expected,
          "Immediate Luna predecessor differs from its recorded admission or grades")
    if repaired:
        check(proof["settlement_sha256"] == LUNA_REPAIR_CARD_SETTLEMENT_SHA256,
              "The Luna card predecessor differs from its recorded settlement")
    check_latency_baseline(root, case, prior, out=folder)
    result, review = json.loads(raw_result), read(folder / "review.json")
    check(review["acquisition_grade_sha256"] == digest and review["acquisition_passed"] is result["passed"]
          and review.get("acquisition_failed_check") == result.get("failed_check")
          and all(sha256((folder / name).read_bytes()).hexdigest() == recorded for name, recorded in result["sha256"].items()),
          "Immediate Luna predecessor trace or acquisition evidence changed")
    check(verify_archive_settlement(folder, batch)["status"] == "settled", "Immediate Luna predecessor needs its settled charge")
    return {**proof, "result_sha256": digest, "acquisition_passed": result["passed"], "writes": result["writes"]}


def check_latency_baseline(root, case, config, *, out=None):
    batch = config.get("batch")
    check(RERUN_BATCH_CASES.get(batch) == case, "Unexpected latency case")
    old, proof, clips = latency_baseline(root, case, responses=batch in RESPONSES_BATCHES)
    check_baseline_inputs(config, old, proof, clips, out=out)
    if batch in LUNA_REPAIR_BATCHES:
        check(config.get("predecessor") == luna_predecessor(root, case), "Luna repair must bind the immediate archived attempt")
    if batch == LUNA_CARD_CHECK:
        check(config.get("predecessor") == luna_predecessor(root, case, repaired=True),
              "Luna card check must bind the immediate archived repair attempt")


def check_baseline_inputs(config, old, proof, clips, *, out=None):
    fields = ("schema", "subject", "g1", "agent_version", "speech_tariff", "smart_format", "browser", "caps",
              "human_slots", "calls", "call_retries", "max_listen_sockets", "max_speak_sockets", "caller_inputs",
              "transaction", "term_months", "expected_state_sha256", "state_oracle_sha256", "expected_readback",
              "expected_actions", "frozen_reference_sha256")
    check(config.get("baseline") == proof and all(config.get(k) == old.get(k) for k in fields),
          "Latency plan differs from the original caller or call protocol")
    if out is not None:
        check(all((out / "caller" / (key + ".wav")).read_bytes() == wav for key, (wav, _) in clips.items()),
              "Rerun caller WAV differs from the original assignment")


def latency_round_binding(config):
    fields = ("latency_profile", "model_id", "reasoning_effort", "nUSD_per_token",
              "source_commit", "source_sha256", "next_build", "compiled_call_chunks")
    if config["batch"] in RESPONSES_BATCHES:
        fields += ("provider_api", "store", "prompt_cache_options")
    return {k: config[k] for k in fields}


def qualification_pin(batch):
    if batch == LUNA_CARD_CHECK:
        return LUNA_CARD_PIN
    if batch in LUNA_REPAIR_BATCHES:
        return LUNA_REPAIR_PIN
    return LUNA_RESPONSES_PIN if batch in LUNA_RESPONSES_BATCHES else LATENCY_PIN


def reservation(ledger, *, batch=BATCH, config=None):
    check(batch in BATCHES, "Unknown all-live assignment")
    uri = Path(ledger.path).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute("SELECT ticket,state,llm,dg,tts,reserved_llm,reserved_dg,reserved_tts "
                          "FROM spend WHERE batch=?", ("calibration/" + batch,)).fetchall()
    if not rows:
        return None
    if batch in STRICT_BATCHES and config is None:
        profiles = ([luna_responses_profile()] if batch in RESPONSES_BATCHES
                    else [latency_profile(p) for p in LATENCY_PROFILES])
        possible = {(p["max_openai_nusd"], p["max_deepgram_nusd"], 0) for p in profiles}
    else:
        bound = model_profile(config)[2]
        possible = {(bound.llm, bound.deepgram, 0)}
    check(len(rows) == 1 and rows[0][5:] in possible, "Unexpected canonical reservation")
    return rows[0]


class BrowserFunding:
    """The proved microphone route supplies the one genuine ticket used by its production speech lease."""

    def __init__(self, root, ledger, out, reader=billing, *, batch=BATCH):
        check(ledger.calibration and ledger.dg_source_cap and ledger.caps[2], "Both credit-only sources are required")
        check(batch in BATCHES, "Unknown all-live assignment")
        self.root, self.ledger, self.path, self.out, self.reader = root, ledger, ledger.path, out, reader
        self.batch, self.calibration, self.ticket, self.admitted = batch, True, None, False
        self.bound = BOUND

    def _begin_latency_round(self, config, fingerprint):
        check(0 < self.ledger.caps[2] <= 72 * USD and 0 < self.ledger.dg_source_cap <= 190 * USD,
              "Latency rerun requires OpenAI and Deepgram credit-only ceilings")
        check(self.out.resolve() == (self.root / "results/local" / self.batch).resolve() and plan_sha256(config) == fingerprint,
              "Latency rerun requires its fixed journal path and checked plan")
        _, _, self.bound = model_profile(config)
        case = RERUN_BATCH_CASES[self.batch]
        check_latency_baseline(self.root, case, config)
        check(all(sha256((self.root / p).read_bytes()).hexdigest() == h for p, h in config["source_sha256"].items()),
              "Installed sources differ from the checked latency plan")
        pin = self.root / qualification_pin(self.batch)
        binding = latency_round_binding(config)
        responses = self.batch in RESPONSES_BATCHES
        repair = self.batch in LUNA_REPAIR_BATCHES
        card_check = self.batch == LUNA_CARD_CHECK
        cohort = LUNA_REPAIR_BATCHES if repair else LUNA_RESPONSES_BATCHES if responses else LATENCY_BATCHES
        batches = (self.batch,) if card_check else tuple(cohort)
        index = batches.index(self.batch)
        if pin.is_file():
            check(read(pin) == binding, "The latency round already uses a different profile, source or build")
        else:
            check(index == 0, "Start the latency round with its first assignment")
        for old in LATENCY_CASES:
            require_settled_charge(self.ledger, self.root / "docs/evidence/voice-workflow-qa" / old,
                                   f"public-consent-repair-{old}")
            if responses:
                require_settled_charge(self.ledger, self.root / "docs/evidence/voice-latency-round2" / old, LATENCY_CASES[old])
            if repair:
                require_settled_charge(self.ledger, self.root / "docs/evidence/voice-luna-responses" / old, LUNA_RESPONSES_CASES[old])
        if card_check:
            require_settled_charge(self.ledger, self.root / "docs/evidence/voice-luna-repair" / case, LUNA_REPAIR_CASES[case])
        for other in batches[:index]:
            folder = self.root / "results/local" / other
            previous = checked_admission(folder, other)
            check(latency_round_binding(previous) == binding, "Earlier latency assignment used a different profile, source or build")
            require_settled_charge(self.ledger, folder, other, config=previous)
        for other in batches[index + 1:]:
            check(reservation(self.ledger, batch=other) is None, "Latency assignments must run once in order")
        if not pin.exists():
            save(pin, binding)
        self.plan_sha256 = fingerprint

    def begin(self, config, fingerprint):
        check(not (self.out / "admission.json").exists() and reservation(self.ledger, batch=self.batch) is None,
              "This one-call assignment has already been used")
        check(config.get("batch", BATCH) == self.batch, "Plan and funding assignment differ")
        if self.batch in study_slots.BY_BATCH:
            from tools.voice_study import check_funds, check_predecessors, check_sources, study_protocol
            slot = study_slots.BY_BATCH[self.batch]
            check(self.out.resolve() == (self.root / "results/local" / self.batch).resolve() and config.get("source_checkout_clean") is True
                  and study_slots.pinned_assignment(self.root, slot) == config
                  and plan_sha256(config) == fingerprint and all(config.get(k) == v for k, v in study_protocol().items()),
                  "Public voice admission differs from its fixed slot, protocol or study plan")
            self.plan_sha256 = fingerprint
            _, _, self.bound = model_profile(config)
            check_sources(self.root, config)
            check_predecessors(self.root, self.ledger, slot)
            check_funds(self.ledger, self.bound)
        elif self.batch in RERUN_BATCH_CASES:
            self._begin_latency_round(config, fingerprint)
        elif self.batch in WORKFLOW_BATCHES:
            check(self.out.resolve() == (self.root / "results/local" / self.batch).resolve()
                  and config.get("subject") == WORKFLOW_BATCHES[self.batch] and config.get("model_id") == MODEL_ID
                  and (config.get("calls"), config.get("human_slots"), config.get("call_retries"), config.get("g1")) == (1, 0, 0, False)
                  and (config.get("max_openai_nusd"), config.get("max_deepgram_nusd")) == (BOUND.llm, BOUND.deepgram)
                  and sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == fingerprint,
                  "Public workflow must match its one-call budget, case and exact plan")
            for other in WORKFLOW_BATCHES:
                previous = reservation(self.ledger, batch=other)
                check(previous is None or previous[1] == "settled", "Settle the earlier workflow before opening a new speech window")
        elif self.batch != BATCH:
            from tools import live_receipt_replay_qualification as replay
            previous_batch = BATCH if self.batch == REPAIR_BATCH else REPAIR_BATCH
            previous = self.root / "results/local" / previous_batch
            check(self.out.resolve() == (previous.parent / self.batch).resolve(), "Unexpected repair journal path")
            scoped_files = set(REPAIRED_SOURCE_SHA256)
            if self.batch == REPAIR_BATCH:
                evidence = repair_predecessor(previous, config["source_sha256"])
            else:
                evidence = replay.predecessor(previous, previous_batch)
                controls = replay.control_evidence(self.root, config["source_sha256"])
                previous_plan = read(previous / "admission.json")
                check(config.get("g1") is False and config.get("max_cached_receipt_replays") == 1 and all(config.get(k) == previous_plan.get(k) for k in (
                    "subject", "transaction", "term_months", "model_id", "reasoning_effort", "agent_version", "caps", "browser",
                    "caller_inputs", "expected_readback", "speech_tariff", "max_listen_sockets", "max_speak_sockets")),
                    "Final qualification must use the same public ordinary caller, route and provider envelope")
                check(config.get("native_replay_controls") == controls and config.get("next_build") == controls["next_build"] and
                    config.get("compiled_call_chunks") == controls["compiled_call_chunks"] and all(
                    config["source_sha256"].get(p) == h for p,h in REPAIRED_SOURCE_SHA256.items()),
                    "Final qualification differs from the native replay and source-binding controls")
                scoped_files.update(controls["source_sha256"])
            bill = verify_archive_settlement(previous, previous_batch)
            if bill["status"] == "settled":
                exposure = (bill["ticket"], "settled", bill["openai_nusd"], bill["deepgram_nusd"], 0)
            else:
                check(self.batch == REPLAY_BATCH and bill["status"] == "retained", "Expected a settled predecessor or its intact full hold")
                exposure = (bill["ticket"], "reserved", BOUND.llm, BOUND.deepgram, 0)
            row = reservation(self.ledger, batch=previous_batch)
            check(row is not None and row[:5] == exposure, "The original combined charge or full hold must match the shared ledger")
            check(config.get("predecessor") == evidence and all(
                sha256((self.root / p).read_bytes()).hexdigest() == config["source_sha256"][p] for p in scoped_files),
                "Repair evidence or installed source differs from the confirmed plan")
            check((config.get("calls"), config.get("human_slots"), config.get("call_retries"), config.get("max_openai_nusd"),
                   config.get("max_deepgram_nusd"), config.get("max_combined_nusd")) == (1, 0, 0, BOUND.llm, BOUND.deepgram, BOUND.llm + BOUND.deepgram)
                  and sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest() == fingerprint,
                  "Repair assignment must match its confirmed one-call budget and plan")
        save(self.out / "admission.json", {**config, "plan_sha256": fingerprint})
        self.admitted = True

    def reserve(self, browser_batch, tickets):
        tickets = list(tickets)
        check(self.admitted and (self.out / "admission.json").is_file() and self.ticket is None and reservation(self.ledger, batch=self.batch) is None
              and re.fullmatch(r"interactive-voice-[0-9a-f]+", browser_batch) and len(tickets) == 1,
              "Only the first exploratory microphone admission can use this assignment")
        ticket, bound = tickets[0]
        check(re.fullmatch(r"voice-[0-9a-f]{32}", ticket) and bound == self.bound, "Unexpected voice ticket or caps")
        if self.batch in study_slots.BY_BATCH:
            from tools.voice_study import check_caller_files
            expected = study_slots.pinned_assignment(self.root, study_slots.BY_BATCH[self.batch])
            check(checked_admission(self.out, self.batch) == {**expected, "plan_sha256": self.plan_sha256}
                  and plan_sha256(expected) == self.plan_sha256, "The public study admission changed before dispatch")
            check_caller_files(self.out, expected["caller_inputs"])
        elif self.batch in RERUN_BATCH_CASES:
            config = checked_admission(self.out, self.batch)
            case = RERUN_BATCH_CASES[self.batch]
            check(config["plan_sha256"] == self.plan_sha256
                  and read(self.root / qualification_pin(self.batch)) == latency_round_binding(config),
                  "Latency admission or round binding changed before provider dispatch")
            check_latency_baseline(self.root, case, config, out=self.out)
        self.ticket = ticket
        save(self.out / "ticket.json", {"batch": self.batch, "browser_batch": browser_batch, "ticket": ticket})
        self.ledger.reserve(self.batch, [(ticket, bound)])
        try:
            with project_lock(self.ledger, exclusive=True):
                with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                    check_ticket(db, ticket)
                opening = self.reader.observe_balance(self.root)
                save(self.out / "opening.json", opening)
                check(balance_amount(opening)[0] >= bound.deepgram, "Posted Deepgram balance below the speech ceiling")
        except Exception:
            # VoiceServer has called no provider until reserve returns. Preserve this fact for crash recovery.
            save(self.out / "unused.json", {"ticket": ticket, "reason": "opening_failed_before_provider_admission"})
            raise

    def audio_estimate(self, ticket, record):
        check(ticket == self.ticket, "Mismatched closing browser ticket")
        # A list-price estimate can be lower than the eventual debit. The actual combined ticket remains reserved.
        save(self.out / "meter.json", record)

    def export(self):
        self.ledger.export()


def model_cost(trace, meter, *, config=None):
    model, effort, bound = model_profile(config)
    batch = config.get("batch") if config is not None else None
    strict = batch in STRICT_BATCHES
    responses = batch in RESPONSES_BATCHES
    if strict:
        sessions = [r for r in trace if r["kind"] == "session_started"]
        if len(sessions) != 1 or (sessions[0].get("model_id"), sessions[0].get("reasoning_effort")) != (model, effort):
            return None
        if responses and sessions[0].get("provider_api") != config["provider_api"]:
            return None
    receipts = [r.get("events") for r in trace if r["kind"] == "model_receipts"]
    recorded = [r for r in trace if r["kind"] == "exploratory_billing"]
    if len(receipts) != 1 or len(recorded) != 1 or meter != {k:v for k,v in recorded[0].items() if k not in ("kind", "t_ms")}:
        return None
    events, usage, estimated = receipts[0], meter.get("model_usage"), meter.get("llm_nusd")
    if (not isinstance(events, list) or any(not isinstance(row, dict) for row in events) or not isinstance(usage, dict)
            or type(estimated) is not int or usage.get("complete") is not True):
        return None
    if any(type(usage.get(key)) is not int or usage[key] < 0 for key in ("input_tokens", "output_tokens")):
        return None
    if not events:
        return 0 if usage["input_tokens"] == usage["output_tokens"] == estimated == 0 else None
    if not verify_receipts(events, usage, model_id=model, reasoning_effort=effort):
        return None
    if responses:
        response_ids = [row.get("response_id") for row in events]
        if (any(not isinstance(identity, str) or not identity for identity in response_ids)
                or len(set(response_ids)) != len(response_ids)
                or any(row.get("provider_api") != config["provider_api"] or any(
                    type(row.get(k)) is not int or row[k] != 0 for k in ("cached_input_tokens", "cache_write_tokens"))
                    for row in events)):
            return None
    if strict and (usage["input_tokens"] > PILOT.input_tokens or usage["output_tokens"] > PILOT.output_tokens
                   or any(r["usage"]["output_tokens"] > PILOT.request_output for r in events)):
        return None
    ri, ro = MODEL_RATES[model]
    cost = usage["input_tokens"] * ri + usage["output_tokens"] * ro
    return cost if 0 <= cost == estimated <= bound.llm else None


def peer_disconnect_samples(out, trace, meter, ticket):
    """Verify submitted audio after a peer close. This does not certify that the receiver played a reply."""
    units = meter.get("speech_billing", {})
    if units.get("complete") is not False or meter.get("termination") != "peer_disconnected" or units.get("dob_recovery_submissions") != []:
        return None
    started = [r for r in trace if r["kind"] == "session_started"]
    stopped = [r for r in trace if r["kind"] == "stopped"]
    reserved = [r.get("ticket") for r in trace if r["kind"] == "budget_reserved"]
    recorded = [r for r in trace if r["kind"] == "exploratory_billing"]
    if (reserved != [ticket] or len(started) != 1 or len(stopped) != 1 or len(recorded) != 1
            or stopped[0].get("reason") != "peer_disconnected" or stopped[0].get("session_id") != started[0].get("session_id")
            or meter != {k:v for k,v in recorded[0].items() if k not in ("kind", "t_ms")}):
        return None
    replies = [r.get("turn_id") for r in trace if r["kind"] == "agent_text"]
    streams = [r for r in trace if r["kind"] == "tts_stream"]
    if (not replies or len(set(replies)) != len(replies) or [r.get("turn_id") for r in streams] != replies
            or any(r.get("starts") != 1 or r.get("stops") != 1 or r.get("samples", 0) <= 0 or r.get("reason") is not None for r in streams)):
        return None
    try:
        import soundfile as sf
        with sf.SoundFile(out / "uplink.flac") as audio:
            if (audio.format, audio.subtype, audio.samplerate, audio.channels) != ("FLAC", "PCM_16", 16000, 1):
                return None
            if not 0 < len(audio) <= PILOT.audio_seconds * 16000:
                return None
            samples = sum(len(block) for block in audio.blocks(blocksize=65536, dtype="int16"))
    except (ImportError, OSError, RuntimeError, ValueError):
        return None
    return samples if units.get("samples_per_connection") == [samples] else None


def speech_charge(opening, closing_read, usage, meter, ended, *, peer_samples=None):
    """Attribute a positive posted debit to all and only the local fingerprinted sockets."""
    before, precision = balance_amount(opening)
    after, final_precision = balance_amount(closing_read)
    drop = before - after
    result = {"posted_project_delta_nusd": drop, "official_request_cost_usd": usage.get("provider_cost_usd")}

    def retain(why):
        return {**result, "status": "retained", "reason": why}

    if (not opening["project_fingerprint"] == closing_read["project_fingerprint"] == usage.get("project_fingerprint")
            or final_precision != precision or not billing._time(opening["utc"]) == billing._time(usage["start_utc"])
            < billing._time(ended) <= billing._time(closing_read["utc"]) == billing._time(usage["end_utc"])):
        return retain("project_or_interval_mismatch")
    if usage.get("unexpected_endpoints") or not set(usage.get("requests_by_endpoint", {})) <= {"listen", "speak"}:
        return retain("unattributed_project_activity")
    ended_with_peer = meter.get("complete") is False and type(peer_samples) is int and peer_samples > 0
    if ((meter.get("complete") is not True and not ended_with_peer) or meter.get("meter") != SPEECH_METER
            or not all(meter.get(k) == v for k, v in SPEECH_TARIFF.items())):
        return retain("incomplete_local_speech_meter")
    sockets = meter.get("request_meters", {})
    listen, speak = sockets.get("stt", []), sockets.get("tts", [])
    # This probe admits exactly one original socket of each type and turns off paid reconnects.
    if len(listen) != 1 or len(speak) != 1:
        return retain("missing_or_unexpected_local_sockets")
    listener, speaker = listen[0], speak[0]
    samples, chars = listener.get("samples"), speaker.get("characters")
    if (type(samples) is not int or samples <= 0 or type(chars) is not int or not 0 < chars <= PILOT.agent_chars
            or meter.get("samples_per_connection") != [samples] or not meter.get("submitted_tts_characters") == chars
            or not 0 < (samples + 15999) // 16000 == meter.get("rounded_seconds") <= PILOT.audio_seconds):
        return retain("inconsistent_local_submissions")
    seconds = meter["rounded_seconds"]
    if (meter.get("regular_nusd") != speech_cost_nusd(seconds, chars)
            or meter.get("buffered_nusd") != speech_cost_nusd(seconds, chars, margin=True)):
        return retain("inconsistent_local_tariff")
    ids = [listener.get("fingerprint"), speaker.get("fingerprint")]
    if any(not isinstance(i, str) or not re.fullmatch(r"[0-9a-f]{64}", i) for i in ids) or len(set(ids)) != 2:
        return retain("missing_socket_fingerprint")
    official = usage.get("request_meters", [])
    by_id = {m["fingerprint"]: m for m in official}
    if len(by_id) != len(official) or set(by_id) - set(ids):
        return retain("unattributed_project_activity")
    if usage.get("status") != "complete" or usage.get("missing_fields") or set(by_id) != set(ids):
        return retain("request_posting_pending")
    listen_row, speak_row = (by_id[i] for i in ids)
    duration = billing._amount(listen_row.get("processed_seconds"))
    costs = [billing._amount(m.get("provider_cost_usd")) for m in official]
    request_hash = sha256("\n".join(sorted(ids)).encode()).hexdigest()
    if (listen_row.get("endpoint") != "listen" or speak_row.get("endpoint") != "speak"
            or duration is None or not 0 < duration <= Decimal(samples)/16000 + Decimal(".001")
            or speak_row.get("characters") != chars or usage.get("tts_characters") != chars
            or usage.get("requests") != 2 or usage.get("requests_by_endpoint") != {"listen": 1, "speak": 1}
            or usage.get("request_set_sha256") != request_hash or usage.get("tts_connection_characters") != [chars]
            or usage.get("stt_connection_seconds") != [listen_row["processed_seconds"]]
            or usage.get("stt_seconds") != int(duration.to_integral_value(rounding=ROUND_CEILING))
            or billing._amount(usage.get("actual_processed_seconds")) != duration or None in costs
            or billing._amount(usage.get("provider_cost_usd")) != sum(costs) or not sum(costs) > 0):
        return retain("official_meter_or_cost_mismatch")
    if ended_with_peer:
        # Unlike a clean shutdown, this path needs independent evidence that the
        # provider processed the entire archived uplink. A rounded duration ceiling
        # or two matching monetary estimates cannot settle a truncated submission.
        if samples != peer_samples or duration * 16000 != peer_samples:
            return retain("peer_disconnect_processed_samples_differ")
        result.update(local_speech_meter_complete=False, settlement_basis="peer_disconnect_exact_official_units",
                      decoded_uplink_samples=peer_samples, official_processed_seconds=listen_row["processed_seconds"],
                      official_tts_characters=chars)
    tolerance = _api_tolerance(usage, opening, closing_read)
    request_nusd = sum(costs) * USD
    if drop <= tolerance or drop + tolerance < request_nusd:
        return retain("posted_debit_too_small_or_pending")
    if drop > BOUND.deepgram or abs(drop - request_nusd) > tolerance:
        return retain("posted_debit_above_bound_or_unattributed")
    # The official project debit uses finer precision than the rounded request estimates.
    return {**result, "status": "matched", "debit_nusd": drop, "tolerance_nusd": tolerance,
            "request_set_sha256": request_hash, "submitted_seconds": seconds, "submitted_characters": chars}


def archived_costs(out, ticket, observation, config):
    trace = [json.loads(line) for line in (out / "trace.jsonl").read_bytes().splitlines() if line.strip()]
    reservations = [r.get("ticket") for r in trace if r["kind"] == "budget_reserved"]
    sessions = [r.get("session_id") for r in trace if r["kind"] == "session_started"]
    check(reservations == [ticket["ticket"]] and len(sessions) == 1 and ticket.get("browser_batch") == f"interactive-voice-{sessions[0]}",
          "Archived provider charge does not belong to this recorded browser session")
    meter, opening, ended = [read(out / name) for name in ("meter.json", "opening.json", "ended.json")]
    closing, usage = [read(out / f"{observation:03}-{name}.json") for name in ("closing", "usage")]
    model = model_cost(trace, meter, config=config)
    args = opening, closing, usage, meter["speech_billing"], ended["utc"]
    speech = speech_charge(*args, peer_samples=peer_disconnect_samples(out, trace, meter, ticket["ticket"]))
    return model, speech, args


def verify_archive_settlement(out, batch):
    """Recompute the archived charges without a ledger, account credentials or management service."""
    check(batch in BATCHES, "Unknown all-live assignment")
    config = checked_admission(out, batch)
    bill = read(out / "settlement.json")
    return verify_decision(out, batch, config, bill)


def verify_decision(out, batch, config, bill):
    _, _, bound = model_profile(config)
    ticket = read(out / "ticket.json")
    check(ticket["batch"] == batch and ticket["ticket"] == bill["ticket"] and re.fullmatch(r"voice-[0-9a-f]{32}", bill["ticket"]),
          "Archived assignment and settlement ticket disagree")
    if batch in STRICT_BATCHES:
        check(bill.get("plan_sha256") == config["plan_sha256"], "Settlement differs from its recorded latency plan")
    if bill["status"] == "retained":
        check((bill.get("openai_held_nusd"), bill.get("deepgram_held_nusd")) == (bound.llm, bound.deepgram),
              "Pending settlement must retain both source ceilings")
        if "speech" in bill:
            observations = sorted(int(p.name.split("-")[0]) for p in out.glob("*-usage.json"))
            check(observations, "The retained provider estimate lacks its management observation")
            model, speech, args = archived_costs(out, ticket, observations[-1], config)
            # Preserve the original fail-closed adjudication when an earlier runner
            # had no corroboration path for a peer disconnect. Both amounts and all
            # reported measurement fields still have to reproduce without alteration.
            check(bill.get("openai_receipt_nusd") == model and bill.get("posted_project_delta_nusd") == speech["posted_project_delta_nusd"]
                  and bill["speech"] in (speech, speech_charge(*args)), "Recorded hold differs from the archived management records")
            return {**bill, "offline_speech_observation": speech}
        return bill
    check(read(out / "decision.json") == bill and (bill.get("openai_held_nusd"), bill.get("deepgram_held_nusd")) == (0, 0),
          "Archived settlement and terminal accounting decision disagree")
    if bill["status"] == "unused":
        check(read(out / "unused.json")["ticket"] == bill["ticket"] and (bill["openai_nusd"], bill["deepgram_nusd"]) == (0, 0),
              "Unused admission must have zero charges on its own ticket")
        return bill
    n = bill.get("observation")
    check(bill["status"] == "settled" and type(n) is int and n > 0, "Missing terminal posting observation")
    model, speech, args = archived_costs(out, ticket, n, config)
    closing = args[1]
    check(model is not None and model == bill["openai_nusd"] and speech.get("status") == "matched" and
          speech == bill["speech"] and speech["debit_nusd"] == bill["deepgram_nusd"],
          "Archived provider receipts, management postings and settled amounts disagree")
    for i in range(1, n):
        earlier = read(out / f"{i:03}-closing.json")
        check(balance_amount(earlier)[0] >= balance_amount(closing)[0], "An earlier posting showed a larger debit")
    return bill


def require_settled_charge(ledger, out, batch, *, config=None):
    row = reservation(ledger, batch=batch, config=config)
    check(row is not None and row[1] == "settled", "Settle the earlier workflow before opening a new speech window")
    bill = verify_archive_settlement(out, batch)
    check(bill["status"] == "settled" and row[:5] == (bill["ticket"], "settled", bill["openai_nusd"], bill["deepgram_nusd"], 0),
          "The earlier workflow must match its canonical posted charges")


def repair_predecessor(out, current_sources):
    """Only the specific completed original refusal can qualify for this one post-repair assignment."""
    original = read(out / "admission.json")
    stated = original.pop("plan_sha256")
    actual = sha256(json.dumps(original, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    check(original["batch"] == BATCH and stated == actual == ORIGINAL_PLAN,
          "The original all-live admission differs from its fixed plan")
    check(sha256((out / "result.json").read_bytes()).hexdigest() == ORIGINAL_RESULT,
          "This repair follows the documented original all-live source refusal")
    result = read(out / "result.json")
    check(result["observed"] and result["passed"] is False and result["writes"] == 0 and result["sent_fresh_yes"] and
          result["caller_sources_verified"] == 0 and result["db_diff"] == {}, "Original did not record the expected protected refusal")
    raw = (out / "trace.jsonl").read_bytes()
    check(sha256(raw).hexdigest() == result["sha256"]["trace.jsonl"], "Original source-failure trace differs from recorded evidence")
    trace = [json.loads(line) for line in raw.splitlines() if line.strip()]
    bank, = [r["events"] for r in trace if r["kind"] == "bank_audit"]
    lost = [r for r in trace if r["kind"] == "caller_transcript" and r.get("final") is True and
            re.findall(r"[a-z]+", r["text"].lower()) == ["yes", "i", "confirm"] and r.get("source_occurrence") is None]
    check(len(lost) == 1, "Original Deepgram affirmation did not document an absent source identity")
    bank_yes = [r for r in bank if r["kind"] == "caller" and r.get("input_turn_id") == lost[0]["input_turn_id"] and
                r.get("text") == lost[0]["text"] and r.get("source_occurrence") is None and r.get("trusted") is False and
                r.get("intent") == "untrusted" and r.get("proposal_id")]
    check(len(bank_yes) == 1 and any(r["kind"] == "proposal_closed" and r.get("proposal_id") == bank_yes[0]["proposal_id"] and
          r.get("reason") == "untrusted_confirmation" and r.get("status") == "invalidated" for r in bank),
          "The original bank did not revoke the untrusted, recognized affirmation")
    bill = verify_archive_settlement(out, BATCH)
    check(bill["status"] == "settled", "The original combined call must have posted and settled")
    old = {p: original["source_sha256"][p] for p in REPAIRED_SOURCE_SHA256}
    changed = {p: current_sources[p] for p in REPAIRED_SOURCE_SHA256}
    check(changed == REPAIRED_SOURCE_SHA256 and changed != old,
          "Browser and Deepgram source binding must match the independently replayed repair")
    return {"batch": BATCH, "plan_sha256": stated, "result_sha256": ORIGINAL_RESULT, "ticket": bill["ticket"],
            "openai_nusd": bill["openai_nusd"], "deepgram_nusd": bill["deepgram_nusd"],
            "missing_source_input_turn_id": lost[0]["input_turn_id"], "before_source_sha256": old, "after_source_sha256": changed}


def reconcile(root, ledger, out, reader=billing, *, batch=BATCH):
    row = reservation(ledger, batch=batch)
    if row is None:
        return {"status": "no_reservation", "openai_held_nusd": 0, "deepgram_held_nusd": 0}
    config, bound, plan_binding = None, BOUND, {}
    if batch in STRICT_BATCHES:
        check(out.resolve() == (root / "results/local" / batch).resolve(), "Unexpected latency journal path")
        config = checked_admission(out, batch)
        _, _, bound = model_profile(config)
        if batch in study_slots.BY_BATCH:
            expected = study_slots.pinned_assignment(root, study_slots.BY_BATCH[batch])
            check(config == {**expected, "plan_sha256": plan_sha256(expected)}, "The public admission differs from its study plan")
        else:
            check(read(root / qualification_pin(batch)) == latency_round_binding(config),
                  "The local latency admission differs from the pinned round")
        row = reservation(ledger, batch=batch, config=config)
        plan_binding = {"plan_sha256": config["plan_sha256"]}
    ticket = row[0]
    local = read(out / "ticket.json")
    check((local.get("batch"), local.get("ticket")) == (batch, ticket), "Browser journal and canonical ticket disagree")
    if row[1] == "settled":
        decision = read(out / "decision.json")
        check(decision["ticket"] == ticket and row[2:5] == (decision["openai_nusd"], decision["deepgram_nusd"], 0),
              "Saved decision differs from the canonical charges")
        if config is not None:
            verify_decision(out, batch, config, decision)
        ledger.export()
        save(out / "settlement.json", decision)
        return decision
    check(row[1:5] == ("reserved", bound.llm, bound.deepgram, 0), "A pending call must retain its entire envelope")
    held = {"status": "retained", "ticket": ticket, "openai_held_nusd": bound.llm, "deepgram_held_nusd": bound.deepgram, **plan_binding}
    previous = read(out / "settlement.json") if (out / "settlement.json").is_file() else {}
    if previous.get("status") == "retained" and previous.get("reason") in {"attribution_conflict", "reused_provider_identity"}:
        return previous
    decision = None
    if config is not None and (out / "decision.json").is_file():
        decision = verify_decision(out, batch, config, read(out / "decision.json"))
    elif (out / "unused.json").is_file() and read(out / "unused.json")["ticket"] == ticket:
        decision = {"status": "unused", "openai_nusd": 0, "deepgram_nusd": 0}
    elif (out / "opening.json").is_file() and (out / "ended.json").is_file():
        opening, ended = read(out / "opening.json"), read(out / "ended.json")["utc"]
        observation = 1 + len(list(out.glob("*-closing.json")))
        try:
            with project_lock(ledger, exclusive=True):
                closing_read = reader.observe_balance(root)
                save(out / f"{observation:03}-closing.json", closing_read)
                held["posted_project_delta_nusd"] = balance_amount(opening)[0] - balance_amount(closing_read)[0]
                earlier = [balance_amount(opening)[0] - balance_amount(read(p))[0] for p in out.glob("*-closing.json")]
                held["largest_observed_project_debit_nusd"] = max(0, *earlier)
                # Include the entire tail up to this balance, including on a later management-only recheck.
                usage = reader.observe_usage(root, opening["utc"], closing_read["utc"], include_request_meters=True)
                save(out / f"{observation:03}-usage.json", usage)
            if (out / "trace.jsonl").is_file() and (out / "meter.json").is_file():
                if config is not None:
                    model, speech, _ = archived_costs(out, local, observation, config)
                else:
                    meter = read(out / "meter.json")
                    trace = [json.loads(line) for line in (out / "trace.jsonl").read_bytes().splitlines()]
                    model = model_cost(trace, meter)
                    speech = speech_charge(opening, closing_read, usage, meter["speech_billing"], ended,
                                           peer_samples=peer_disconnect_samples(out, trace, meter, ticket))
                held.update(openai_receipt_nusd=model, speech=speech)
                conflict = (held["posted_project_delta_nusd"] < held["largest_observed_project_debit_nusd"] or
                            speech.get("reason") in {"unattributed_project_activity", "official_meter_or_cost_mismatch",
                                                   "posted_debit_above_bound_or_unattributed", "project_or_interval_mismatch"})
                if conflict:
                    held["reason"] = "attribution_conflict"
                elif model is not None and speech["status"] == "matched":
                    if batch in study_slots.BY_BATCH:
                        from tools.voice_study import reused_provider_identity
                        if reused_provider_identity(out, batch):
                            held["reason"] = "reused_provider_identity"
                    if "reason" not in held:
                        decision = {"status": "settled", "openai_nusd": model, "deepgram_nusd": speech["debit_nusd"],
                                    "speech": speech, "observation": observation}
                elif model is None and batch in RESPONSES_BATCHES:
                    held["reason"] = "unmatched_responses_receipts"
            else:
                held["reason"] = "missing_terminal_meter_or_trace"
        except (ArithmeticError, KeyError, TypeError, ValueError, OSError, billing.BillingError) as error:
            held.update(reason="management_or_meter_unavailable", error_type=type(error).__name__)
    else:
        held["reason"] = "missing_opening_or_completion_window"
    if decision is None:
        save(out / "settlement.json", held)
        return held
    check(decision["status"] in ("settled", "unused"), "Expected a final settlement decision")
    decision.update(ticket=ticket, openai_held_nusd=0, deepgram_held_nusd=0, **plan_binding)
    save(out / "decision.json", decision)
    if config is not None:
        verify_decision(out, batch, config, decision)
    ledger.settle(ticket, Bound(llm=decision["openai_nusd"], deepgram=decision["deepgram_nusd"]))
    ledger.export()
    save(out / "settlement.json", decision)
    return decision
