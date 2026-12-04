"""Count confidential release metadata and de-identify review artifacts without logging values."""

from __future__ import annotations

from collections import Counter
import gzip
from hashlib import sha256
import io
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import zipfile


WORKSTATION = re.compile(
    r"""(?i)(?:\b[a-z]:(?:\\+|/)users(?:\\+|/)|/(?:users|home)/)[\w.-]+(?:[\\/]+[^\s"',;:<>()[\]{}]+)*"""
)
WORK_FOLDER = "codex" + "-ground"
# This immutable shared-runtime source uses the relative folder label once after Path.home().
# It has no username or absolute machine path. A changed byte invalidates this exception.
FROZEN_RELATIVE_PATH_FILE = "b57c4a01ea4c44598be6b2340a12b5800cbd65569a29e97c709d7e394fe270c0"
FROZEN_RELATIVE_PATH = "web/check_receipt_model_journey.py"
PROVIDER_ID = re.compile(r"\b(req_|resp_|call_|fc_|msg_|rs_|proj_|chatcmpl-)([A-Za-z0-9-]{12,})\b")
UUID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.I)
EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
CREDENTIALS = re.compile(
    r"""-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{24,}"""
    r"""|\b(?:gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{20,})"""
    r"""|^[ \t]*(?:OPENAI_API_KEY|DEEPGRAM_API_KEY|ANTHROPIC_API_KEY)[ \t]*=[ \t]*["']?[A-Za-z0-9_-]{16,}"""
    r"""|\bBearer\s+[A-Za-z0-9._~+/-]{24,}""", re.M,
)
BALANCE_NAME = (
    r"(?:\w*project_fingerprint\w*|(?:\w*_)?project_id|remaining_ledger_balances\w*"
    r"|(?:\w*_)?(?:opening|closing|remaining|balance_before|balance_after)(?:_\w+)?_n?usd"
    r"|(?:\w*_)?(?:balance|balances|credit)_n?usd|api_total_usd|opening_credit_ledger)"
)
PRIVATE_FIELD = re.compile(BALANCE_NAME + r"\Z", re.I)
LITERAL = re.compile(
    rf"""(?i)(?P<prefix>["']?(?P<key>{BALANCE_NAME})["']?(?P<compare>\s*\]\s*==|\s*[:=])\s*)"""
    r"""(?:(?P<q>["'])(?P<value>[\w.+-]+)(?P=q)|(?P<number>-?\d+(?:\.\d+)?))"""
)
_NUMBER = r"\d+(?:,\d+)*(?:\.\d+)?"
_CURRENCY_PREFIX = r"(?<!\w)(?:\$\s*|USD\s+)"
_CURRENCY = _CURRENCY_PREFIX + _NUMBER
CURRENCY = re.compile(_CURRENCY, re.I)
BALANCE_WITHHELD = "[balance withheld]"
_LEGACY_MARKER = _CURRENCY_PREFIX + r"withheld\b"
_BALANCE_MARKER = rf"(?:{_LEGACY_MARKER}|{re.escape(BALANCE_WITHHELD)})"
LEGACY_MARKER = re.compile(_LEGACY_MARKER, re.I)
_AMOUNT = rf"\**(?:{_CURRENCY}|{_BALANCE_MARKER})\**"
_PROVIDER = r"(?:OpenAI|Deepgram)"
_READINGS = rf"{_AMOUNT}(?:(?:\s+{_PROVIDER})?\s*(?:to|and|/)\s*{_AMOUNT})*"
# A previously withheld endpoint identifies a possible balance pair even if the sentence
# uses a funding phrase the prose transformer does not recognize.
_READING_JOIN = rf"\**(?:\s+{_PROVIDER})?\s*(?:\b(?:to|and)\b|/)\s*\**"
MIXED_READING = re.compile(
    rf"{_BALANCE_MARKER}{_READING_JOIN}{_CURRENCY}|{_CURRENCY}{_READING_JOIN}{_BALANCE_MARKER}", re.I,
)
# Restrict substitution to the amounts attached to a funding measurement.
# A sentence may also report an actual debit, a reservation, or a public cap.
BALANCE_READING = re.compile(
    rf"\b(?:balances?(?:\s+(?:was|were|is|are|of|at|from|stood at|(?:fell|moved|went|rose) from))?"
    rf"|(?:account|credit|grant)s?\s+(?:stood at|moved from|went from|fell from|rose from|read|from|showed|was|were)"
    rf"|(?:api|console|dashboard|ledger)\s+(?:returned|showed|read)|(?:account|project)\s+(?:opened|closed)\s+(?:at|with)"
    rf"|(?:debit|reading)\s+from|remaining\s+(?:(?:gross|source|calibration)\s+)*(?:allowances?|credits?)\s+(?:was|were|is|are)"
    rf"|left\s+(?:available|on|in))\s+{_READINGS}"
    rf"|{_READINGS}\s+(?:opening\b|starting credit\b|(?:available|remaining)\b"
    rf"|(?:(?:of|in|calibration|source|credit|{_PROVIDER})\s+)+remaining\b)"
    rf"|\bremaining\s+{_AMOUNT}(?=\s+fell\b)", re.I,
)
CREDIT_HOLDINGS = re.compile(
    r"\b(?:confirmed|contained|had|has|started with|was granted)\b.*?\b(?:OpenAI|Deepgram|promotional)\s+credits?\b"
    r"|\b(?:OpenAI|Deepgram)\s+credits?\s+support\b", re.I,
)
_PROVIDER_CREDIT = rf"{_AMOUNT}\s+(?:(?:of|in)\s+)?(?:OpenAI|Deepgram|promotional)"
HOLDING_AMOUNTS = re.compile(rf"{_PROVIDER_CREDIT}(?:\s+credits?)?(?:\s+and\s+{_PROVIDER_CREDIT})?\s+credits?\b", re.I)
BARE_BALANCE = re.compile(
    r"(?i)(\b(?:provider |project |account |opening |closing )?balances?\s+(?:(?:was|were|is|of|at|"
    r"stood at|fell from|went from)\s+)?)(\d[\d,]*\.\d+)(?:\s+to\s+\d[\d,]*\.\d+)?"
)
MONEY_SENTENCES = re.compile(r"(?<=[.!?;])(?=\s)|(?<=\n)")
PRIVATE_BULK_SUFFIXES = frozenset({".sqlite", ".sqlite3", ".db"})
MEDIA = frozenset({".wav", ".flac", ".png", ".gif", ".jpg", ".jpeg", ".ogg", ".mp3", ".mp4",
                   ".webm", ".woff", ".woff2", ".ico", ".pcm"})
SQLITE_MAGIC = b"SQLite format 3\x00"
MAX_DEPTH = 12


class PrivacyError(ValueError):
    """A payload cannot be inspected, or needs exclusion or an explicit source correction."""


def pseudonym(kind: str, value: str) -> str:
    # Frozen receipt verification authenticates the response type via startswith("resp_").
    # The second separator makes the invented identifier structurally distinct from a provider ID.
    prefix = "resp_anon_" if kind == "resp" else "anon_" + kind + "_"
    return prefix + sha256(value.encode()).hexdigest()[:16]


def frozen_relative_label(raw: bytes) -> bool:
    return sha256(raw.replace(b"\r\n", b"\n")).hexdigest() == FROZEN_RELATIVE_PATH_FILE


def private_field(key: str, record: dict) -> bool:
    if PRIVATE_FIELD.fullmatch(key):
        return True
    return key in {"total_usd", "grants"} and (
        any(k in record for k in ("project_fingerprint", "api_total_usd", "balances_usd", "grants"))
        or "balance" in str(record.get("source", "")).lower()
    )


def source_values(payloads) -> re.Pattern | None:
    """Discover actual project fingerprints and high-precision readings without publishing a dictionary."""
    values = set()
    for name, raw in payloads:
        suffix = Path(name).suffix.lower()
        if suffix not in {".json", ".jsonl", ".gz"}:
            continue
        if suffix == ".gz":
            raw = gzip.decompress(raw)
        for m in LITERAL.finditer(raw.decode("utf-8")):
            value = m["value"] or m["number"]
            if "fingerprint" in m["key"].lower() and re.fullmatch(r"[0-9a-f]{12,64}", value, re.I):
                values.add(value)
            elif re.fullmatch(r"[1-9]\d*\.\d{3,}|[1-9]\d{2,}\.\d{2}", value) and not value.endswith(".00"):
                values.add(value)
    if not values:
        return None
    return re.compile(r"(?<![\w.])(?:" + "|".join(re.escape(v) for v in sorted(values, key=lambda s: (-len(s), s))) + r")(?![\w.]|\.\d)")


def clean_string(value: str, counts: Counter, known=None, *, frozen=False) -> str:
    def anonymize(m):
        kind = m[1].rstrip("_-")
        if kind in {"call", "fc", "rs", "msg"} and m[2].islower() and not any(c.isdigit() for c in m[2]):
            return m[0]
        counts[kind + "_ids_anonymized"] += 1
        return pseudonym(kind, m[0])
    if "_" in value or "chatcmpl-" in value:
        value = PROVIDER_ID.sub(anonymize, value)
    if "-" in value:
        value, n = UUID.subn(lambda m: pseudonym("dg", m[0].lower()), value)
        counts["uuid_ids_anonymized"] += n
    if "/" in value or "\\" in value:
        value, n = WORKSTATION.subn("<redacted-path>", value)
        counts["paths_redacted"] += n
    if WORK_FOLDER in value.lower() and not frozen:
        value, n = re.subn(re.escape(WORK_FOLDER), "workspace", value, flags=re.I)
        counts["paths_redacted"] += n
    if known:
        value, n = known.subn("withheld", value)
        counts["source_values_removed"] += n
    if "@" in value:
        def email(m):
            domain = m[0].split("@")[1].lower()
            if m[0].lower() == "git" + "@github.com" and value[m.end():].startswith(":"):
                return m[0]
            if domain in {"example.org", "example.com", "example.net"} or domain.endswith((".invalid", ".test")):
                return m[0]
            counts["email_addresses_removed"] += 1
            return "reviewer@example.invalid"
        value = EMAIL.sub(email, value)
    return value


def clean_prose(value, counts):
    if "balance" in value.lower():
        value, n = BARE_BALANCE.subn(r"\1" + BALANCE_WITHHELD, value)
        counts["prose_balance_readings_removed"] += n
    if "$" not in value and "usd" not in value.casefold() and not (
        "|" in value and ("balance" in value.casefold() or "planning input" in value.casefold())
    ):
        return value

    def mask_amounts(text):
        result, n = CURRENCY.subn(BALANCE_WITHHELD, text)
        counts["prose_balance_readings_removed"] += n
        result, n = LEGACY_MARKER.subn(BALANCE_WITHHELD, result)
        counts["prose_balance_markers_normalized"] += n
        return result

    def prose(part):
        if not (CURRENCY.search(part) or LEGACY_MARKER.search(part)):
            return part
        if CREDIT_HOLDINGS.search(part):
            part = HOLDING_AMOUNTS.sub(lambda m: mask_amounts(m[0]), part)
        if re.search(r"\b(?:ledger|balance|credit)\s+snapshot\b", part, re.I):
            part = re.sub(rf"\b(?:that )?leaves\s+{_AMOUNT}", lambda m: mask_amounts(m[0]), part, flags=re.I)
        part = BALANCE_READING.sub(lambda m: mask_amounts(m[0]), part)
        counts["unresolved_mixed_balance_readings"] += sum(1 for _ in MIXED_READING.finditer(part))
        return part

    lines = value.splitlines(keepends=True)
    private_columns = None
    for i, line in enumerate(lines):
        if not line.lstrip().startswith("|"):
            private_columns = None
            lines[i] = "".join(prose(part) for part in MONEY_SENTENCES.split(line))
            continue
        cells = re.split(r"(?<!\\)\|", line)
        if private_columns is None:
            private_columns = set()
            for index, header in enumerate(cells):
                title = header.strip().casefold().replace("’", "'")
                if title == "owner's planning input" or (
                    re.search(r"\bbalances?\b", title) and not re.search(r"\b(?:drop|debit|delta|difference)\b", title)
                ):
                    private_columns.add(index)
        else:
            for index in private_columns:
                if index < len(cells):
                    contents = cells[index].strip()
                    if contents and contents != BALANCE_WITHHELD and not re.fullmatch(r":?-+:?", contents):
                        cells[index] = cells[index].replace(contents, BALANCE_WITHHELD, 1)
                        counts["prose_balance_readings_removed"] += 1
        lines[i] = "|".join("".join(prose(p) for p in MONEY_SENTENCES.split(cell)) for cell in cells)
    return "".join(lines)


def clean_text(text: str, suffix: str, counts: Counter, known=None, *, frozen=False) -> str:
    def clean_obj(obj):
        if isinstance(obj, dict):
            out = {}
            for key, value in obj.items():
                if private_field(key, obj):
                    counts["balance_or_fingerprint_fields_removed"] += 1
                    continue
                clean_key = clean_string(key, counts, known)
                # These fields carry the mock bank's caller/agent speech. Real
                # provider identifiers and source-discovered values still pass
                # through the same de-identification as every other string.
                if (key in {"text", "played_text"} and isinstance(value, str)
                        and (obj.get("role") in ("caller", "user", "agent", "assistant")
                             or obj.get("kind") in ("caller", "played"))):
                    out[clean_key] = clean_string(value, counts, known)
                else:
                    out[clean_key] = clean_obj(value)
            return out
        if isinstance(obj, list):
            return [clean_obj(v) for v in obj]
        if isinstance(obj, str):
            return clean_prose(clean_string(obj, counts, known), counts)
        return obj

    if suffix == ".json":
        try:
            before = +counts
            cleaned = clean_obj(json.loads(text))
        except (ValueError, RecursionError):
            raise PrivacyError("unreadable_json") from None
        if before == +counts:
            return text
        kwargs = {"indent": 2} if "\n" in text.strip() else {"separators": (",", ":")}
        return json.dumps(cleaned, ensure_ascii=False, **kwargs) + ("\n" if text.endswith("\n") else "")
    if suffix == ".jsonl":
        return "".join(clean_text(row, ".json", counts, known) if row.strip() else row
                       for row in text.splitlines(keepends=True))
    text = clean_string(text, counts, known, frozen=frozen)
    def literal(m):
        val = m["value"] or m["number"]
        if val == "withheld":
            return m[0]
        # Source includes field definitions and intentionally small round synthetic quantities.
        # Match concrete project identifiers or monetary readings written at provider precision.
        if suffix in {".py", ".ts", ".js", ".mjs", ".tsx"}:
            is_record_comparison = "]" in m["compare"] and re.fullmatch(r"\d+(?:\.\d+)?", val)
            if not is_record_comparison and not re.fullmatch(r"(?:[0-9a-f]{12,64}|[1-9]\d*\.\d{4,})", val, re.I):
                return m[0]
        counts["balance_or_fingerprint_fields_removed"] += 1
        if suffix not in {".py", ".ts", ".js", ".mjs", ".tsx"}:
            return "[private field withheld]"
        return m["prefix"] + (m["q"] + "withheld" + m["q"] if m["q"] else "0")
    text = LITERAL.sub(literal, text)
    return clean_prose(text, counts)


def inspect_sqlite(raw: bytes, counts: Counter, known):
    """Read tables without executing stored code. Include raw bytes for retired rows and metadata."""
    connection = sqlite3.connect(":memory:")
    try:
        connection.deserialize(raw)
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA query_only=ON")
        for name, sql in connection.execute("SELECT name, sql FROM sqlite_schema WHERE type='table'"):
            if sql is None or sql.lstrip().upper().startswith("CREATE VIRTUAL TABLE"):
                raise PrivacyError("unsupported_database")
            quoted = '"' + name.replace('"', '""') + '"'
            cur = connection.execute("SELECT * FROM " + quoted)
            keys = [desc[0] for desc in cur.description]
            for row in cur:
                record = dict(zip(keys, row))
                if any(private_field(k, record) and record[k] is not None for k in keys):
                    counts["private_database_fields"] += 1
                for cell in row:
                    if isinstance(cell, bytes):
                        clean_payload("", cell, counts, known, depth=1)
                    elif isinstance(cell, str):
                        clean_payload("", cell.encode(), counts, known, depth=1)
        # Includes free pages, potential historical content and the schema.
        inspect_binary(raw, counts, known)
    except (sqlite3.Error, AttributeError):
        raise PrivacyError("unreadable_database") from None
    finally:
        connection.close()


def inspect_binary(raw, counts, known):
    text = raw.decode("latin-1")
    clean_string(text, counts, known)
    if CREDENTIALS.search(text):
        counts["credential_material"] += 1
    for m in LITERAL.finditer(text):
        counts["binary_private_fields"] += 1


def clean_payload(name: str, raw: bytes, counts: Counter, known=None, *, depth=0) -> bytes:
    if depth > MAX_DEPTH:
        raise PrivacyError("archive_depth_exceeded")
    suffix = Path(name).suffix.lower()
    if raw.startswith(SQLITE_MAGIC) or suffix in PRIVATE_BULK_SUFFIXES:
        inspect_sqlite(raw, counts, known)
        return raw
    if raw.startswith(b"\x1f\x8b") or suffix == ".gz":
        try:
            unpacked = gzip.decompress(raw)
        except (EOFError, OSError):
            raise PrivacyError("unreadable_gzip") from None
        if len(unpacked) >= 262 and unpacked[257:262] == b"ustar":
            raise PrivacyError("unreviewed_tar_archive")
        updated = clean_payload(Path(name).stem, unpacked, counts, known, depth=depth+1)
        # Strip optional gzip filename/comments/extra fields regardless of their character encoding.
        if updated != unpacked or raw[3] & 0x1e:
            if raw[3] & 0x1e:
                counts["gzip_metadata_removed"] += 1
            with io.BytesIO() as buffer:
                with gzip.GzipFile(fileobj=buffer, mode="wb", filename="", mtime=0) as stream:
                    stream.write(updated)
                return buffer.getvalue()
        return raw
    if raw.startswith((b"PK\x03\x04", b"PK\x05\x06")) or suffix == ".zip":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                members = []
                seen = set()
                changed = False
                if archive.comment:
                    counts["archive_comments_removed"] += 1
                    changed = True
                for entry in archive.infolist():
                    member = PurePosixPath(entry.filename)
                    if (member.is_absolute() or ".." in member.parts or "\\" in entry.filename
                            or entry.filename in seen or ":" in entry.filename):
                        raise PrivacyError("unsupported_archive_member")
                    seen.add(entry.filename)
                    if clean_string(entry.filename, counts, known) != entry.filename:
                        raise PrivacyError("confidential_archive_member_name")
                    if entry.comment:
                        counts["archive_comments_removed"] += 1
                        changed = True
                    if entry.extra:
                        inspect_binary(entry.extra, counts, known)
                    data = archive.read(entry)
                    cleaned = clean_payload(entry.filename, data, counts, known, depth=depth+1)
                    if cleaned != data:
                        counts["zip_members_scrubbed"] += 1
                        changed = True
                    members.append((entry, cleaned))
                if not changed:
                    return raw
                with io.BytesIO() as buffer:
                    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as output:
                        for entry, data in members:
                            info = zipfile.ZipInfo(entry.filename, date_time=(1980, 1, 1, 0, 0, 0))
                            info.compress_type = zipfile.ZIP_STORED if entry.is_dir() else zipfile.ZIP_DEFLATED
                            info.external_attr = entry.external_attr
                            output.writestr(info, data)
                    return buffer.getvalue()
        except (zipfile.BadZipFile, RuntimeError, OSError):
            raise PrivacyError("unreadable_zip") from None
    if suffix in MEDIA or b"\x00" in raw[:1024]:
        inspect_binary(raw, counts, known)
        return raw
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        inspect_binary(raw, counts, known)
        if name and suffix not in MEDIA:
            raise PrivacyError("unclassified_binary")
        return raw
    if CREDENTIALS.search(text):
        counts["credential_material"] += 1
    if not suffix and text.lstrip().startswith(("{", "[")):
        try:
            json.loads(text)
        except (ValueError, RecursionError):
            if all(s.lstrip().startswith("{") for s in text.splitlines() if s.strip()):
                suffix = ".jsonl"
        else:
            suffix = ".json"
    frozen = name == FROZEN_RELATIVE_PATH and WORK_FOLDER in text and frozen_relative_label(raw)
    return clean_text(text, suffix, counts, known, frozen=frozen).encode("utf-8")


def findings(name, raw, known=None) -> Counter:
    counts = Counter()
    if (Path(name).name.startswith(".env.") and Path(name).name != ".env.example") or Path(name).name == ".env":
        counts["environment_file"] += 1
    clean_string(name, counts, known)
    try:
        clean_payload(name, raw, counts, known)
    except PrivacyError as error:
        counts[str(error)] += 1
    return +counts
