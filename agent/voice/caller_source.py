"""Bind a recognized caller turn to the audio occurrence that supplied it."""

from contextlib import contextmanager
from contextvars import ContextVar

from bank.bank import _AFFIRMATIVES, _normal_reply
from runner.calls import TracedBank


class VoiceSourceBank(TracedBank):
    def __init__(self, **kwargs):
        self._voice_caller = ContextVar("voice_caller", default=(None, None))
        self._latest_occurrence = 0
        self._occurrence_at_readback = 0
        self._heard_affirmatives = set()
        self._repeated_proposal = None
        super().__init__(**kwargs)

    def repeat_unclear_confirmation(self, *, reason, words, occurrence, segments):
        """Clear the old delivery before speaking the same bank-authored terms once more."""
        with self._lock:
            if not self.has_delivered_proposal:
                return None
            proposal = self._pending()
            if self._repeated_proposal == proposal["id"]:
                self._invalidate("confirmation_remained_unclear")
                return None
            self._db.execute("UPDATE proposals SET played_seq = NULL, affirmative_seq = NULL WHERE id = ?",
                             (proposal["id"],))
            self._repeated_proposal = proposal["id"]
            self._record("confirmation_repeat_requested", proposal_id=proposal["id"], previous_played_seq=proposal["played_seq"],
                         reason=reason, recognized_text=words, source_occurrence=occurrence, source_segment_ids=list(segments))
            return proposal["readback"]

    def register_voice_occurrence(self, occurrence):
        with self._lock:
            if type(occurrence) is not int or occurrence != self._latest_occurrence + 1:
                raise ValueError("Caller audio occurrences must increase by one")
            self._latest_occurrence = occurrence

    def _has_current_confirmation(self, proposal):
        # invoke() holds the same bank lock as onset registration through the SQLite commit.
        return (super()._has_current_confirmation(proposal)
                and self.audit[proposal["affirmative_seq"] - 1]["source_occurrence"] == self._latest_occurrence)

    def identity_turn_current(self, caller_seq):
        # Recheck under the same lock as a new acoustic onset and bank invocation.
        with self._lock:
            if not super().identity_turn_current(caller_seq):
                return False
            caller = self.audit[caller_seq - 1]
            return (self._voice_caller.get() == (caller["input_turn_id"], caller["source_occurrence"])
                    and caller["source_occurrence"] == self._latest_occurrence)

    @contextmanager
    def bind_voice_caller(self, input_turn_id, source_occurrence):
        token = self._voice_caller.set((input_turn_id, source_occurrence))
        try:
            yield
        finally:
            self._voice_caller.reset(token)

    def on_played(self, text, *, completed=True, readback_audit=None):
        with self._lock:
            kwargs = {"completed": completed}
            if readback_audit is not None:
                kwargs["readback_audit"] = readback_audit
            event = super().on_played(text, **kwargs)
            if self._spoken and completed and event["proposal_id"] and self.has_delivered_proposal:
                self._occurrence_at_readback = self._latest_occurrence
            return event

    def on_caller(self, text, *, trusted=True, spoken=True):
        with self._lock:
            turn, occurrence = self._voice_caller.get()
            trusted = (trusted is True and type(turn) is int and turn > 0 and type(occurrence) is int
                       and 0 < occurrence <= self._latest_occurrence)
            if trusted and spoken is True and _normal_reply(text) in _AFFIRMATIVES:
                trusted = occurrence == self._latest_occurrence and occurrence not in self._heard_affirmatives
                if occurrence <= self._occurrence_at_readback and self.has_delivered_proposal:
                    trusted = False
                self._heard_affirmatives.add(occurrence)
            return super().on_caller(text, trusted=trusted, spoken=spoken)

    def _record(self, kind, **fields):
        if kind == "caller":
            turn, occurrence = self._voice_caller.get()
            fields.update(input_turn_id=turn, source_occurrence=occurrence)
        return super()._record(kind, **fields)
