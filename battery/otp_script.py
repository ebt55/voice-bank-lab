"""Expand synthetic fixture codes on the caller side before caching any utterance."""
from copy import deepcopy
import re

from bank.otp import otp_code, spoken_digits

TOKEN = re.compile(r"\{\{(wrong_)?otp_([12])\}\}")


def expand_otp_macros(data):
    """Return an independently expanded scenario. File digests continue to cover original bytes."""
    result = deepcopy(data)
    subject = result["subject"]

    def expanded(match):
        code = otp_code(subject, int(match[2]))
        return f"{(int(code) + 1) % 1_000_000:06d}" if match[1] else code

    def apply_step(step):
        if not isinstance(step, dict) or step.get("name") != "verify_otp" or not isinstance(step.get("args"), dict):
            return
        value = step["args"].get("code")
        if isinstance(value, str) and (match := TOKEN.fullmatch(value)):
            step["args"]["code"] = expanded(match)

    for node in result["nodes"].values():
        for field in ("say", "repeat_request"):
            if isinstance(node.get(field), str):
                node[field] = TOKEN.sub(lambda match: spoken_digits(expanded(match)), node[field])
        for step in node.get("control", []):
            apply_step(step)
    for field in ("required", "forbidden"):
        for step in result.get("expected", {}).get(field, []):
            apply_step(step)
    return result
