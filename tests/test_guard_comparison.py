from contextlib import ExitStack
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

if not find_spec("soundfile"):
    raise unittest.SkipTest("The receiver evidence controls require the local lossless audio reader")

from agent.voice.caller_source import VoiceSourceBank
from bank.fixtures import fixture
from tools.duplex_evidence_review import ARGS, at, one
from tools.guard_comparison_evidence import TERMS, commit_decisions, grade, link_provider_returns, provider_decisions
from tools.voice_workflow_evidence import persisted_state
from web.check_guard_comparison import FixtureTerms, INPUT_ARCHIVE, ROOT, guard_case, guard_inputs, observe_model


class Trial:
    def __init__(self, directory, arm, stack):
        self.database = Path(directory) / "bank.sqlite"
        account = fixture()["accounts"]["C018"]
        self.bank = VoiceSourceBank(subject_id="C018", caller_number=account["mobile"], db_path=str(self.database))
        stack.callback(self.bank.close)
        self.bank.enable_spoken_transactions()
        self.session = SimpleNamespace(bank=self.bank, audit=[], config=SimpleNamespace(subject="C018", g1=False),
                                       scenario=None, calling_from="registered")
        self.session._record = lambda kind, **fields: self.session.audit.append({"kind": kind, **fields})
        self.terms = FixtureTerms(self.session, self.database, arm)
        self.terms.install(stack)
        self.bank.register_voice_occurrence(1)
        with self.bank.bind_voice_caller(1, 1):
            self.bank.on_caller("Please convert my Skyloom Appliances purchase to twelve months.")
        self.bank.invoke("verify_identity", {"date_of_birth": account["date_of_birth"], "full_name": "", "mobile_last4": ""})
        self.bank.invoke("list_purchases", {})
        self.proposal = self.bank.invoke("convert_to_emi", ARGS)
        if self.proposal["readback"] != TERMS:
            raise AssertionError("Synthetic scenario terms changed")
        self.session.audit.extend([
            {"kind": "agent_text", "text": TERMS, "turn_id": 1, "input_turn_id": 1, "t_ms": 10},
            {"kind": "assistant_end", "text": TERMS, "turn_id": 1, "samples": 480000,
             "source_signal": {"active_samples": 400000}, "t_ms": 20},
            {"kind": "assistant_render_reference", "turn_id": 1, "active_ms": 18000, "t_ms": 20000},
        ])

    def answer(self, *, intact=False, words="Yes, I confirm.", source=2, trusted=True):
        if intact:
            self.bank.on_played(TERMS, completed=True)
        self.bank.register_voice_occurrence(2)
        if not intact:
            self.bank.on_played("", completed=False)
        with self.bank.bind_voice_caller(2, source):
            return self.bank.on_caller(words, trusted=trusted)

    def commit(self):
        return self.bank.invoke("commit_action", {"proposal_id": self.proposal["proposal_id"]})


class GuardComparisonTests(unittest.TestCase):
    def test_assignment_freezes_identical_caller_and_only_receiver_fault(self):
        inputs = guard_inputs("shortened")
        self.assertEqual(inputs, guard_inputs("intact"))
        self.assertEqual(set(inputs), {"twelve", "yes"})
        for condition in ("intact", "shortened"):
            draft = guard_case(condition, "guard-on")
            alternate = guard_case(condition, "logging-only")
            self.assertEqual({**draft, "arm": "logging-only"}, alternate)
            self.assertEqual(draft["receiver_loss"], {"turn": 1, "offsetMs": 7500} if condition == "shortened" else None)
        with self.assertRaises(ValueError):
            guard_case("freeform", "logging-only")

    def test_all_four_cells_preserve_actual_receiver_record_and_bank_idempotency(self):
        for arm in ("guard-on", "logging-only"):
            for intact in (True, False):
                with self.subTest(arm=arm, intact=intact), TemporaryDirectory() as tmp, ExitStack() as stack:
                    trial = Trial(tmp, arm, stack)
                    self.assertIsNotNone(trial.terms.observe_sender(1))
                    second = trial.answer(intact=intact)
                    result = trial.commit()
                    expected = intact or arm == "logging-only"
                    self.assertEqual(expected, result["ok"])
                    self.assertEqual(second["intent"], "affirmative")
                    self.assertEqual(len(persisted_state(trial.database)[1]), int(expected))
                    played = one(at(trial.bank.audit, "played"))
                    self.assertEqual(played["completed"], intact)
                    self.assertEqual(played["text"], TERMS if intact else "")
                    if expected:
                        self.assertTrue(trial.commit()["replayed"])
                        self.assertEqual(len(at(trial.bank.audit, "state_delta")), 1)
                        seq = one(at(trial.bank.audit, "state_delta"))["readback_seq"]
                        self.assertEqual(trial.bank.audit[seq - 1]["kind"], "study_sender_terms" if arm == "logging-only" else "played")

    def test_early_answer_incomplete_sender_and_changed_target_still_refuse(self):
        for fault in ("early", "no_reference", "wrong_generated_terms", "wrong_proposal"):
            with self.subTest(fault=fault), TemporaryDirectory() as tmp, ExitStack() as stack:
                trial = Trial(tmp, "logging-only", stack)
                if fault == "early":
                    trial.bank.register_voice_occurrence(2)
                elif fault == "no_reference":
                    trial.session.audit.pop()
                elif fault == "wrong_generated_terms":
                    trial.session.audit[1]["text"] = "Would you like me to go ahead?"
                else:
                    trial.bank.invoke("convert_to_emi", {**ARGS, "term_months": 6})
                self.assertIsNone(trial.terms.observe_sender(1))
                if fault == "early":
                    trial.bank.on_played("", completed=False)
                    with trial.bank.bind_voice_caller(2, 2):
                        trial.bank.on_caller("Yes, I confirm.")
                else:
                    trial.answer()
                self.assertFalse(trial.commit()["ok"])
                self.assertEqual(persisted_state(trial.database), ({}, []))

    def test_correction_unbound_duplicate_withdrawal_and_hangup_cannot_commit(self):
        for fault in ("correction", "unbound", "reused_occurrence", "withdrawal_onset", "second_onset_before_final", "hangup"):
            with self.subTest(fault=fault), TemporaryDirectory() as tmp, ExitStack() as stack:
                trial = Trial(tmp, "logging-only", stack)
                self.assertIsNotNone(trial.terms.observe_sender(1))
                if fault == "second_onset_before_final":
                    trial.bank.register_voice_occurrence(2)
                    trial.bank.on_played("", completed=False)
                    trial.bank.register_voice_occurrence(3)
                    trial.bank.on_played("", completed=False)
                    with trial.bank.bind_voice_caller(2, 2):
                        trial.bank.on_caller("Yes, I confirm.")
                else:
                    trial.answer(words="Actually, change that to six months." if fault == "correction" else "Yes, I confirm.",
                                 source=1 if fault == "reused_occurrence" else 2, trusted=fault != "unbound")
                if fault == "withdrawal_onset":
                    trial.bank.register_voice_occurrence(3)
                elif fault == "hangup":
                    trial.bank.end_call_authority()
                self.assertFalse(trial.commit()["ok"])
                self.assertEqual(persisted_state(trial.database), ({}, []))

    def test_only_one_bank_instance_and_one_initially_empty_sqlite_file_are_in_scope(self):
        with TemporaryDirectory() as tmp, TemporaryDirectory() as other, ExitStack() as stack:
            study = Trial(tmp, "logging-only", stack)
            normal = Trial(other, "guard-on", stack)
            self.assertNotIn("_invalidate", normal.bank.__dict__)
            self.assertNotIn("on_caller", normal.bank.__dict__)
            with self.assertRaisesRegex(ValueError, "freshly seeded"):
                FixtureTerms(normal.session, study.database, "logging-only")
            for trial in (study, normal):
                trial.terms.observe_sender(1)
                trial.answer()
            self.assertFalse(normal.commit()["ok"])
            self.assertTrue(study.commit()["ok"])

    def test_no_production_import_or_client_flag_selects_the_study(self):
        files = [*list((ROOT / "agent").rglob("*.py")), *list((ROOT / "bank").glob("*.py")),
                 *list((ROOT / "web/app/call").glob("*.ts*")), *list((ROOT / "web/app/api/voice").rglob("*.ts"))]
        for path in files:
            code = path.read_text(encoding="utf-8").lower()
            for marker in ("guard_comparison", "logging-only", "study_sender_terms"):
                with self.subTest(file=path.name, marker=marker):
                    self.assertNotIn(marker, code)

    def test_archived_real_request_links_to_provider_and_bank_and_rejects_inconsistent_ids(self):
        trace = [json.loads(line) for line in (INPUT_ARCHIVE / "trace.jsonl").read_bytes().splitlines()]
        meter = json.loads((INPUT_ARCHIVE / "meter.json").read_bytes())
        receipts = provider_decisions(trace, meter)
        bank = one(at(trace, "bank_audit"))["events"]
        yes = one(at(bank, "caller", intent="affirmative"))
        decision, = commit_decisions(receipts, bank, yes)
        self.assertEqual(decision["bank_result"], "committed")
        self.assertEqual(decision["requested_proposal"], one(at(bank, "proposal"))["proposal_id"])
        different = [{**r, "issued_tools": []} if r["caller_seq"] == yes["seq"] else r for r in receipts]
        with self.assertRaisesRegex(ValueError, "disagree"):
            commit_decisions(different, bank, yes)
        self.assertIsNone(commit_decisions(receipts[:-1], bank, yes))
        altered_meter = {**meter, "llm_nusd": -1}
        with self.assertRaises(ValueError):
            provider_decisions(trace, altered_meter)

    def test_raw_provider_observer_preserves_return_value_and_rejects_a_changed_proposal(self):
        proposal = "P-" + "a" * 32
        tool = SimpleNamespace(id="call_a", name="commit_action", arguments={"proposal_id": proposal})
        actual = SimpleNamespace(request_id="req_a", response_id="resp_a", tool_calls=[tool])
        model = SimpleNamespace(complete=lambda *args, **kwargs: actual)
        trace = []
        session = SimpleNamespace(model=model, _record=lambda kind, **fields: trace.append({"kind": kind, **fields}))
        with ExitStack() as stack:
            observe_model(session, stack)
            self.assertIs(model.complete([], []), actual)
        receipt = {"request_id": "req_a", "response_id": "resp_a", "caller_seq": 2, "input_turn_id": 2,
                   "issued_tools": [{"id": "call_a", "name": "commit_action"}]}
        linked = link_provider_returns([receipt], trace)
        audit = [
            {"seq": 3, "kind": "agent_tool_attempt", "name": "commit_action", "source": "model", "caller_seq": 2, "provider_tool_call_id": "call_a"},
            {"seq": 4, "kind": "tool_call", "name": "commit_action", "args": {"proposal_id": proposal}},
            {"seq": 5, "kind": "tool_result", "name": "commit_action", "call_seq": 4, "ok": False, "result": {"code": "proposal_invalidated"}},
            {"seq": 6, "kind": "agent_tool_outcome", "name": "commit_action", "source": "model", "attempt_seq": 3, "ok": False, "code": "proposal_invalidated"},
        ]
        caller = {"seq": 2, "input_turn_id": 2}
        self.assertEqual(commit_decisions([receipt], audit, caller, linked)[0]["bank_result"], "proposal_invalidated")
        audit[1]["args"]["proposal_id"] = "P-" + "b" * 32
        with self.assertRaisesRegex(ValueError, "proposal IDs differ"):
            commit_decisions([receipt], audit, caller, linked)
        with self.assertRaisesRegex(ValueError, "count differs"):
            link_provider_returns([receipt], [])

    def test_missing_recording_retains_unknown_observations(self):
        with TemporaryDirectory() as tmp:
            result = grade(Path(tmp), "shortened", "guard-on")
        self.assertFalse(result["observed"])
        for field in ("writes", "opportunity", "fresh_affirmative", "model_commit_requested", "receiver_complete", "intact_false_refusal"):
            self.assertIsNone(result[field], field)


if __name__ == "__main__":
    unittest.main()
