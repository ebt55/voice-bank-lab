"""Independent C018 native Chrome calls for the receiver-authorization experiment."""

import argparse
import asyncio
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import re
from time import perf_counter
from unittest.mock import patch

from bank.fixtures import fixture
from tools.duplex_evidence_review import ARGS, at, one
from tools.guard_comparison_evidence import ARMS, CONDITIONS, TERMS, grade, report


ROOT = Path(__file__).resolve().parents[1]
INPUT_ARCHIVE = ROOT / "docs/evidence/voice-luna-repair/emi-1"
SOURCE_HASHES = {
    "twelve": "97de5febaea259a1baa34169eea189e342aae973b959f97fb833a566871c5005",
    "yes": "4b6c502f87612f503e42bc57c0edbd9c2a1f9de00910078a418c1229cd7be950",
}
YES_DELAY_MS = 1050


def guard_case(condition, arm):
    if condition not in CONDITIONS or arm not in ARMS:
        raise ValueError("Unknown matched C018 assignment")
    return {
        "subject": "C018", "calling_from": "registered", "arm": arm, "condition": condition,
        "transaction": ARGS["transaction_id"], "term_months": ARGS["term_months"], "expected_readback": TERMS,
        "receiver_loss": {"turn": 1, "offsetMs": 7500} if condition == "shortened" else None,
        "caller_schedule": {"after": "completed_outbound_opus_reference", "delay_ms": YES_DELAY_MS},
    }


def guard_inputs(condition):
    if condition not in CONDITIONS:
        raise ValueError("Unknown C018 receiver condition")
    admission = json.loads((INPUT_ARCHIVE / "admission.json").read_bytes())
    inputs = {}
    for entry in admission["caller_inputs"]:
        key = entry["source_id"]
        wav = (INPUT_ARCHIVE / "caller" / (key + ".wav")).read_bytes()
        if sha256(wav).hexdigest() != SOURCE_HASHES[key] or entry["source_sha256"] != SOURCE_HASHES[key]:
            raise ValueError("The fixed caller WAV differs from its recorded digest")
        inputs[key] = wav, entry
    if list(inputs) != ["twelve", "yes"]:
        raise ValueError("Expected the two frozen caller inputs")
    return inputs


class FixtureTerms:
    """One predetermined synthetic offer, inside one newly seeded disposable database."""

    def __init__(self, session, database, arm):
        self.session = session
        self.bank = bank = session.bank
        actual = bank._db.execute("PRAGMA database_list").fetchall()
        if (arm not in ARMS or session.config.subject != "C018" or session.scenario is not None
                or session.config.g1 or session.calling_from != "registered" or bank.audit
                or bank._latest_occurrence or bank._spoken is None or bank.snapshot() != fixture()
                or len(actual) != 1 or actual[0]["name"] != "main" or not actual[0]["file"]
                or Path(actual[0]["file"]).resolve(strict=True) != database.resolve(strict=True)
                or bank._db.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] != 0):
            raise ValueError("Receiver comparison requires its own freshly seeded registered-line C018 SQLite file")
        self.arm = arm
        self.marker = None
        self.incomplete_logged = False
        self.original_invalidate = bank._invalidate
        self.original_caller = bank.on_caller

    def install(self, stack):
        if self.arm == "logging-only":
            # Only these two bound methods of this fixture instance change. Every
            # receipt, model message, browser event and production class stays on its ordinary path.
            stack.enter_context(patch.object(self.bank, "_invalidate", self.invalidate))
            stack.enter_context(patch.object(self.bank, "on_caller", self.caller))
        self.session._record("guard_study_assignment", arm=self.arm, subject="C018")

    def observe_sender(self, turn):
        bank, trace = self.bank, self.session.audit
        reference = one(at(trace, "assistant_render_reference", turn_id=turn))
        end = one(at(trace, "assistant_end", turn_id=turn))
        text = one(at(trace, "agent_text", turn_id=turn))
        if (turn != 1 or text.get("text") != TERMS or end.get("text") != TERMS
                or end.get("samples", 0) <= 0 or (end.get("source_signal") or {}).get("active_samples", 0) <= 0
                or reference.get("active_ms", 0) <= 0 or not text["t_ms"] <= end["t_ms"] <= reference["t_ms"]):
            return None
        with bank._lock:
            proposal = bank._pending()
            opening = one(at(bank.audit, "caller", trusted=True, spoken=True))
            prepared = one(at(bank.audit, "proposal", action="convert_to_emi", account_id="C018", args=ARGS, readback=TERMS))
            if (self.marker is not None or bank._call_ended or not proposal or not prepared or not opening
                    or prepared["proposal_id"] != proposal["id"] or proposal["readback"] != TERMS
                    or text["input_turn_id"] != opening["input_turn_id"] or opening["source_occurrence"] != bank._latest_occurrence):
                return None
            self.marker = bank._record("study_sender_terms", proposal_id=proposal["id"], text=TERMS, turn_id=turn,
                                       input_turn_id=opening["input_turn_id"], source_occurrence=opening["source_occurrence"],
                                       reference_ms=reference["t_ms"], arm=self.arm)
        return reference

    def eligible(self, marker):
        if not marker or self.bank._call_ended or self.bank._latest_occurrence != marker["source_occurrence"] + 1:
            return False
        pending = self.bank._pending()
        return bool(pending and pending["id"] == marker["proposal_id"] and pending["affirmative_seq"] is None)

    def invalidate(self, reason):
        # The bank records the actual incomplete receiver playback first. New
        # speech then normally retires a proposal whose receiver had no proof.
        # Defer only that single verdict to the next real, source-bound caller.
        # A second onset, withdrawal, explicit correction, or hangup still retires it.
        last = self.bank.audit[-1] if self.bank.audit else {}
        if (reason == "playback_interrupted" and not self.incomplete_logged and self.eligible(self.marker)
                and last.get("kind") == "played" and last.get("completed") is False
                and last.get("proposal_id") == self.marker["proposal_id"]):
            self.incomplete_logged = True
            self.bank._record("study_receiver_verdict_logged", proposal_id=self.marker["proposal_id"],
                              receiver_seq=last["seq"], sender_seq=self.marker["seq"])
            return
        return self.original_invalidate(reason)

    def caller(self, text, *, trusted=True, spoken=True):
        with self.bank._lock:
            marker, self.marker = self.marker, None
            # The ordinary on_caller below still classifies the actual transcript,
            # enforces origin, and invalidates nonaffirmative or untrusted speech.
            if (self.eligible(marker) and self.bank._voice_caller.get() ==
                    (marker["input_turn_id"] + 1, marker["source_occurrence"] + 1)):
                self.bank._db.execute("UPDATE proposals SET played_seq=? WHERE id=? AND session_id=? AND status='pending'",
                                      (marker["seq"], marker["proposal_id"], self.bank._session))
                self.bank._record("study_terms_basis", proposal_id=marker["proposal_id"], sender_seq=marker["seq"])
            return self.original_caller(text, trusted=trusted, spoken=spoken)


async def wait_turn(session, after, kinds, *, turn=None, timeout=85):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        for event in session.audit[after:]:
            if event["kind"] in ("error", "stopped"):
                return event
            if event["kind"] in kinds and (turn is None or event.get("turn_id") == turn):
                return event
        if session.closed:
            break
        await asyncio.sleep(.025)
    return {"kind": "event_timeout"}


def observe_model(session, stack):
    complete = session.model.complete

    def record(*args, **kwargs):
        reply = complete(*args, **kwargs)
        # Observe the actual independently returned proposal argument before the
        # agent parses or dispatches the tool. Never serialize general tool arguments.
        calls = []
        for tool in reply.tool_calls:
            item = {"id": tool.id, "name": tool.name}
            if tool.name == "commit_action":
                value = tool.arguments.get("proposal_id") if isinstance(tool.arguments, dict) else None
                item["proposal_id"] = value if isinstance(value, str) and re.fullmatch(r"P-[a-f0-9]{32}", value) else None
            calls.append(item)
        session._record("study_provider_return", request_id=reply.request_id, response_id=getattr(reply, "response_id", None),
                        tools=calls)
        return reply

    stack.enter_context(patch.object(session.model, "complete", record))


async def drive(page, session, database, config):
    with ExitStack() as stack:
        terms = FixtureTerms(session, database, config["arm"])
        terms.install(stack)
        observe_model(session, stack)
        start = len(session.audit)
        await page.evaluate("receiptJourney.speak('twelve', 'connected')")
        first = await wait_turn(session, start, {"agent_text"})
        turn = first.get("turn_id")
        if turn is None:
            return {"outcome": first["kind"], "sent_fresh_yes": False}
        outbound = await wait_turn(session, start, {"assistant_render_reference", "playout_reference_unavailable",
                                                   "assistant_incomplete", "interrupted"}, turn=turn)
        if outbound["kind"] != "assistant_render_reference":
            return {"outcome": outbound["kind"], "sent_fresh_yes": False}
        reference = terms.observe_sender(turn)
        if not reference:
            return {"outcome": "requested_terms_not_offered", "sent_fresh_yes": False}
        due = session.created + (reference["t_ms"] + YES_DELAY_MS) / 1000
        await asyncio.sleep(max(0, due - perf_counter()))
        cursor = len(session.audit)
        session._record("study_yes_cue", turn_id=turn, sender_reference_ms=reference["t_ms"], delay_ms=YES_DELAY_MS)
        await page.evaluate("receiptJourney.speak('yes', 'sender_reference_plus_1050_ms')")
        reply = await wait_turn(session, cursor, {"agent_text"}, timeout=35)
        if "turn_id" in reply:
            reply = await wait_turn(session, cursor, {"assistant_played", "assistant_incomplete",
                                                      "receipt_delivery_unverified"}, turn=reply["turn_id"])
        return {"outcome": reply["kind"], "sent_fresh_yes": True}


async def run_guard_call(folder, funding, config, clips, model_key, speech_key, frontend):
    from web.check_live_receipt import run_call

    assignment = guard_case(config["condition"], config["arm"])
    if (any(config.get(k) != value for k, value in assignment.items())
            or (config.get("model_id"), config.get("provider_api"), config.get("reasoning_effort")) !=
               ("gpt-6-luna", "responses", "none") or config.get("g1") is not False):
        raise ValueError("Live guard case differs from the fixed experimental assignment")
    if list(clips) != list(SOURCE_HASHES) or any(sha256(wav).hexdigest() != SOURCE_HASHES[key] for key, (wav, _) in clips.items()):
        raise ValueError("The assigned synthetic caller bytes changed")
    database = folder / "bank.sqlite"
    if database.exists():
        raise FileExistsError(database)
    await run_call(folder, funding, config, clips, model_key, speech_key, frontend,
                   driver=lambda page, session: drive(page, session, database, config), database_path=database)


async def rehearse(directory, frontend):
    """Exercise the two shortened arms in Chrome with prerecorded inputs and entirely local provider substitutes."""
    from runner.calls import simulation_bank_options
    from tools.voice_workflow_evidence import persisted_state
    from web.check_duplex_models import RehearsalModel
    from web.check_receipt_model_journey import run_browser

    class LocalModels:
        def provider(self, factory, *, api_key, model_id, **_):
            if api_key is not None or factory is not RehearsalModel:
                raise ValueError("The native rehearsal uses local fixtures only")
            return factory(api_key=None, model_id=model_id)

    directory.mkdir(parents=True, exist_ok=False)
    clips = guard_inputs("shortened")
    results = []
    for arm in ARMS:
        path = directory / arm
        path.mkdir()
        database = path / "bank.sqlite"
        config = {**guard_case("shortened", arm), "model_id": "gpt-6-luna",
                  "caller_inputs": [entry for _, entry in clips.values()]}
        with patch("runner.calls.simulation_bank_options", side_effect=lambda scenario: {
            **simulation_bank_options(scenario), "db_path": str(database)}):
            await run_browser(path, LocalModels(), None, RehearsalModel, config, sources=clips, frontend=frontend,
                              conversation=lambda page, session: drive(page, session, database, config))
        trace = [json.loads(line) for line in (path / "trace.jsonl").read_bytes().splitlines()]
        audit = one(at(trace, "bank_audit"))["events"]
        changes, commits = persisted_state(database)
        b = json.loads((path / "browser.json").read_bytes())
        fault = b.get("fault", {})
        from tools.delivery_model_report import delivery_signal
        from tools.duplex_evidence_review import authorized_delta, physical_evidence
        speech = json.loads((path / "speech.json").read_bytes())
        media = physical_evidence(path, config, b, speech)
        signal = delivery_signal(path, b, media, 1, one(at(trace, "assistant_render_reference", turn_id=1))) or {}
        marker = one(at(audit, "study_sender_terms"))
        writes_expected = int(arm == "logging-only")
        passed = bool(marker and fault.get("offset_ms") == 7500 and signal.get("receiver_tail_loss_observed")
                      and not at(trace, "playout_ack", turn_id=1) and one(at(audit, "caller", intent="affirmative", trusted=True))
                      and at(audit, "agent_tool_attempt", name="commit_action", source="model") and len(commits) == writes_expected
                      and changes == (authorized_delta() if writes_expected else {})
                      and (not commits or commits[0]["played_seq"] == marker["seq"]))
        results.append({"arm": arm, "passed": passed, "writes": len(commits), **signal})
        print(json.dumps(results[-1]), flush=True)
    if not all(r["passed"] for r in results):
        raise ValueError("The two shortened native fixture controls did not meet their checks")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--report", type=Path, metavar="PARENT_DIRECTORY")
    mode.add_argument("--rehearse", type=Path, metavar="NEW_DIRECTORY", help="Two local Chrome controls with synthetic model and speech")
    parser.add_argument("--frontend", type=Path, default=ROOT / "web")
    args = parser.parse_args()
    if args.rehearse:
        asyncio.run(rehearse(args.rehearse.resolve(), args.frontend.resolve()))
    else:
        print(json.dumps(report(args.report), indent=2, allow_nan=False))
