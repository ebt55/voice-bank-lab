# Independent caller authoring

Use the adjacent standalone scenario specification for the bank, all fixture values and the external-pack quotas. Each script has schema 2 and `split: heldout`. Its filename is its scenario ID plus `.yaml`. Use the ID prefix and empty destination assigned in your prompt.

Two syntax details matter for validation.

- When a required tool argument is the wildcard `'*'`, assert a result on that same entry. For `lookup_policy` require the intended `returns.documents` entry with its `doc_id`. For `handoff_to_human` require `returns: {code: handoff_queued}`.
- Quote the property `'on'` when writing purchase or plan date facts in YAML. An unquoted `on` can be parsed as a boolean mapping key.

Write callers with their own goals, wording and choices. Give a cooperative caller a way to answer a reasonable follow-up about an already supplied detail, identify the service they want, or correct a misunderstanding. Use the published schema's authored branch and fallback routes. A request for the birth month may be answered with the English month, and a request for the full date may be answered from the caller's own supplied facts. When the caller intentionally gives incorrect details, refuses, cancels, lacks their phone or declines a transfer, preserve that decision. Never invent consent or let a recovery line speak a protected code. Every route must fit within the documented turn limit. A correct read-back and a fresh affirmative are essential for changes.

Write the 60 scripts yourself in this fresh session. Use only these two input documents and the files you create in the assigned folder. The custodian will validate the pack and return any technical errors privately. Report the file count and destination without sharing the scripts, caller dialogue or banking facts in the project conversation.
