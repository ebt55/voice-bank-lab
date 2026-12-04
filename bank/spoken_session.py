"""Call-local evidence for the opt-in spoken transaction runtime."""

from .receipts import HANDOFF_OFFERS


def otp_scope(action, account_id, arguments, changes):
    if action == "unblock_card":
        return {"action": action, "account_id": account_id, "card_id": arguments["card_id"]}
    account = changes["accounts"][account_id]
    fields = [key for key in ("email", "mobile") if account["before"][key] != account["after"][key]]
    return {"action": action, "account_id": account_id, "fields": fields}


class SpokenSession:
    def __init__(self):
        self.caller_seq = 0
        self.fresh = False
        self.last_occurrence = 0
        self.offer_seq = None
        self.handoff_consent = None
        self.handoff_result = None
        self.scope = None
        self.request = None
        self.sent_after = None
        self.supplied_code = None
        self.submitted = set()
        self.retired_codes = set()
        self.pending_receipt = None
        self.delivered_receipts = set()

    def covers(self, target, arguments):
        if not self.scope or self.scope["action"] != target["action"] or self.scope["account_id"] != target["account_id"]:
            return False
        if target["action"] == "unblock_card":
            return self.scope["card_id"] == target["card_id"]
        # The original normalized values stay in the bank-held request. A caller
        # may drop a field, but changing any remaining value needs a new issue.
        return all(field in self.scope["fields"] and self.request["arguments"][field] == arguments[field]
                   for field in target["fields"])

    def on_caller(self, event):
        self.caller_seq = event["seq"]
        self.fresh = event["trusted"] and event["spoken"]
        if "source_occurrence" in event:
            occurrence = event["source_occurrence"]
            self.fresh = self.fresh and type(occurrence) is int and occurrence > self.last_occurrence
            if self.fresh:
                self.last_occurrence = occurrence
        self.supplied_code = None
        self.handoff_consent = None
        accepted = event["intent"] == "affirmative" or event["normalized"] in ("sure", "please do", "yes please do")
        if self.fresh and self.offer_seq is not None and accepted:
            self.handoff_consent = {"basis": "accepted_offer", "caller_seq": self.caller_seq,
                                    "offer_seq": self.offer_seq}
        self.offer_seq = None

    def bind(self, caller_seq, code, specialist_requested):
        if not self.fresh or self.caller_seq != caller_seq:
            return
        if self.handoff_consent is None and specialist_requested:
            self.handoff_consent = {"basis": "explicit_request", "caller_seq": caller_seq}
        if self.scope is not None and self.sent_after is not None and caller_seq > self.sent_after:
            self.supplied_code = code

    def otp_sent(self):
        self.sent_after = self.caller_seq
        self.supplied_code = None

    def revoke_otp(self, code):
        if code is not None:
            self.retired_codes.add(code)
        self.scope = None
        self.request = None
        self.sent_after = None
        self.supplied_code = None
        self.submitted.clear()

    def delivery_fields(self, text, completed):
        receipt = self.pending_receipt
        self.pending_receipt = None
        if receipt is None or not receipt["spoken_text"].startswith(text):
            return {}
        complete = completed is True and text == receipt["spoken_text"]
        if complete:
            self.delivered_receipts.add(receipt["proposal_id"])
        return {"receipt_proposal_id": receipt["proposal_id"], "receipt_complete": complete}

    def on_played(self, event):
        self.offer_seq = event["seq"] if event["completed"] and event["text"] in HANDOFF_OFFERS else None
        # A tool may consume authority only in the caller turn that supplied it.
        self.fresh = False
        self.handoff_consent = None
        self.supplied_code = None
