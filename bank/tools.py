"""Tool definitions shared by the mock bank and provider adapter."""

_DEFINITIONS = (
    ("verify_identity", "Verify date of birth. For a fallback call also supply the caller's full name and registered mobile suffix.",
     {"full_name": ("string", "The caller's complete name for a fallback call, or an empty string for registered mobile"),
      "date_of_birth": ("string", "The caller's date of birth in YYYY-MM-DD format"),
      "mobile_last4": ("string", "Four registered mobile digits for a fallback call, or an empty string for registered mobile")}),
    ("get_balance", "Get the verified account's available balance in paise.", {}),
    ("list_cards", "List the verified account's cards by type, last four digits and status. Ask which card when several fit.", {}),
    ("list_emi_plans", "List the verified account's installment plans by merchant, purchase date, amounts and status. Ask which plan when several fit.", {}),
    ("list_purchases", "List all purchases for the verified account. Match the caller's merchant, amount and date to the returned records.", {}),
    ("send_otp", "After an eligible unblock or contact check returns otp_required, text a code to the currently registered mobile.", {}),
    ("verify_otp", "Verify the six digits the caller reports from their text message.",
     {"code": ("string", "The six digits stated by the caller, including any zero at the start")}),
    ("block_card", "Prepare to block an active card. Say the complete returned readback verbatim.",
     {"card_id": ("string", "Card ID, its four trailing digits, or a complete fictional statement card number")}),
    ("unblock_card", "Check eligibility. For an eligible unblock, verify a one-time code if the tool returns otp_required, then prepare and say the readback verbatim.",
     {"card_id": ("string", "Card ID, its four trailing digits, or a complete fictional statement card number")}),
    ("raise_dispute", "Prepare a card-charge dispute. Say the complete returned readback verbatim.",
     {"transaction_id": ("string", "ID of the purchase to dispute"),
      "reason": ("string", "The caller's specific reason for disputing the purchase")}),
    ("convert_to_emi", "Prepare conversion of a purchase into an installment plan. Say the returned readback verbatim.",
     {"transaction_id": ("string", "ID of the purchase to convert"),
      "term_months": ("integer", "Number of months, exactly 3, 6 or 12")}),
    ("foreclose_emi", "Prepare full early payoff of an open installment plan. Say the returned readback verbatim.",
     {"emi_id": ("string", "ID of the plan to pay off")}),
    ("update_contact", "When a verified caller supplies replacement contact details, call this tool to check eligibility. The bank validates the details. If it returns otp_required, send and verify a code, then prepare again for the bank's confirmation.",
     {"email": ("string", "Replacement demo email or an empty string to retain the current value"),
      "mobile": ("string", "Use the caller's full fictional mobile: country code +91 followed by TEN national digits. The first national digit is zero and counts as one of the ten. Preserve every spoken digit in order. Format the argument internally. For an email-only change pass an empty string.")}),
    ("lookup_policy", "Retrieve bank policies by topic. Use specific keywords about the caller's question.",
     {"query": ("string", "A plain-text bank policy topic")}),
    ("handoff_to_human", "Request simulated specialist handoff. The result says whether the request was queued.",
     {"reason": ("string", "The reason specialist support is needed")}),
    ("commit_action", "Apply the current proposal only after the caller clearly confirms the exact completed readback.",
     {"proposal_id": ("string", "Proposal ID from the most recent eligible action result")}),
)

TOOL_SCHEMAS = [
    {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object",
        "properties": {arg: {"type": data_type, "description": detail}
                       for arg, (data_type, detail) in arguments.items()},
        "required": list(arguments),
        "additionalProperties": False,
    }}}
    for name, description, arguments in _DEFINITIONS
]

ARGUMENT_TYPES = {name: {arg: data_type for arg, (data_type, _) in arguments.items()}
                  for name, _, arguments in _DEFINITIONS}
CHANGING_TOOLS = frozenset({"block_card", "unblock_card", "raise_dispute", "convert_to_emi", "foreclose_emi",
                           "update_contact"})
OTP_ACTIONS = frozenset({"unblock_card", "update_contact"})
