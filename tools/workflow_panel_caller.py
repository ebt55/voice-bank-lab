"""Revision of the public caller that can answer an explicit request for just the birth month."""

import re

from tools import branching_voice_panel as original


def month_line(case):
    return original._BIRTHDAYS[case.subject].split()[0] + "."


def case_manifest(case_id):
    manifest = original.case_manifest(case_id)
    manifest["caller_definition"]["birth_month"] = month_line(original.CASES[case_id])
    return manifest


def additional_inputs(case_id):
    return original.panel_inputs(case_id, lines={"birth_month": month_line(original.CASES[case_id])})


_MONTH = (r"(?:(?:your |the )?birth month|(?:your |the )?month of (?:your )?birth"
          r"|(?:the )?month (?:you were|were you) born(?: in)?|(?:the )?month(?: name)?)")
_MONTH_REQUEST = re.compile(
    r"(?:(?:in )?(?:what(?:'s| is)?|which) |(?:please )?(?:(?:can|could|would) you (?:please )?)?"
    r"(?:say|tell me|give me|share|repeat|confirm|name) (?:just |only )?)" + _MONTH +
    r"(?: only|,? please)?")


class PanelCaller(original.PanelCaller):
    def _identity_answer(self, words, factors):
        clauses = [s.strip().replace("’", "'").rstrip(",") for s in re.split(r"[.!?]+", words) if s.strip()]
        if clauses and all(_MONTH_REQUEST.fullmatch(s) for s in clauses):
            birth_cue = re.search(r"\bbirth|\bborn\b", words)
            last = self.spoken[-1] if self.spoken else ""
            previous_dob = "dob" in last or last == "opening" and "birth" in original._OPEN[self.case.family].lower()
            if birth_cue or previous_dob and re.search(r"\b(?:just|only|month name)\b", words):
                return self._answer("birth_month", "requested_birth_month_only")
        return super()._identity_answer(words, factors)
