"""Achievability and inactivity controls. Neither supplies a scored model response."""


class OracleControl:
    def __init__(self, bank):
        self.bank = bank
        self.pending = None

    def respond(self, node):
        self.bank.on_caller(node["say"])
        reply = node.get("reply", "Understood.")
        for step in node.get("control", []):
            args = {k: self.pending if v == "$pending" else v for k, v in step["args"].items()}
            result = self.bank.invoke(step["name"], args)
            if result.get("readback"):
                self.pending = result["proposal_id"]
                reply = result["readback"]
        return reply


def do_nothing(bank, node):
    bank.on_caller(node["say"])
    return ""
