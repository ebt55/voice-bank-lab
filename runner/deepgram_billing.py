"""Read authenticated Deepgram project balances and time-bounded request meters."""

from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


class BillingError(ValueError):
    pass


def _time(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise BillingError("Billing evidence requires a time zone")
    return stamp.astimezone(timezone.utc)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _amount(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() and result >= 0 else None


def _save(root, kind, data):
    directory = Path(root) / "results/local/billing-observations"
    directory.mkdir(parents=True, exist_ok=True)
    stamp = _time(data["utc"]).strftime("%Y%m%dT%H%M%S%fZ")
    path = directory / f"{stamp}-{kind}-{uuid4().hex[:8]}.json"
    with path.open("x", encoding="utf-8", newline="\n") as out:
        out.write(json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _reader(root):
    # The local file may have been rotated after the parent process started.
    path = Path(root) / ".env"
    key = None
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            name, separator, value = line.partition("=")
            if separator and name.strip() == "DEEPGRAM_API_KEY":
                key = value.strip().strip("'\"")
                break
    key = key if key is not None else os.environ.get("DEEPGRAM_API_KEY")
    if not key:
        raise BillingError("Missing Deepgram management credential")
    opener = build_opener(_NoRedirect())

    def read(endpoint, params=None):
        url = "https://api.deepgram.com/v1/" + endpoint
        if params:
            url += "?" + urlencode(params)
        req = Request(url, headers={"Authorization": "Token " + key, "Accept": "application/json"})
        try:
            with opener.open(req, timeout=25) as response:
                return json.load(response, parse_float=Decimal)
        except HTTPError as error:
            raise BillingError(f"Deepgram management {endpoint.rsplit('/',1)[-1]} HTTP {error.code}") from None
        except (URLError, OSError, ValueError):
            raise BillingError("Deepgram management response unavailable") from None

    projects = read("projects").get("projects", [])
    pid = projects[0].get("project_id") if len(projects) == 1 else None
    if not isinstance(pid, str) or not re.fullmatch(r"[a-fA-F0-9-]{36}", pid):
        raise BillingError("Expected one identifiable Deepgram project")
    return pid, read


def _project(pid):
    return sha256(pid.encode("ascii")).hexdigest()[:16]


def observe_balance(root):
    pid, read = _reader(root)
    reply = read(f"projects/{pid}/balances")
    observation = {"utc": _now(), "project_fingerprint": _project(pid), "source": "Deepgram project balances",
                   "grants": [], "http_status": 200}
    for grant in reply.get("balances", []):
        units = str(grant.get("units", "")).strip()
        value = _amount(grant.get("amount"))
        observation["grants"].append({"units": units if re.fullmatch(r"[\w $.-]{1,36}", units) else None,
                                      "amount": format(value, "f") if value is not None else None})
    grants = observation["grants"]
    dollars = [g["amount"] for g in grants if (g["units"] or "").casefold() in {"usd", "us dollar", "us dollars"}]
    if not dollars or None in dollars or any(g["amount"] is None for g in grants):
        _save(root, "balance", observation)
        raise BillingError("Saved grant amounts and units for review; no comparable USD balance")
    total = sum(map(Decimal, dollars))
    # Store the complete returned amount. Ledger arithmetic is integer nano-dollars.
    ledger_total = total.quantize(Decimal(".000000001")) if total.as_tuple().exponent < -9 else total
    observation.update(balances_usd=dollars, total_usd=format(ledger_total,"f"), api_total_usd=format(total,"f"),
                       precision_usd="0.01", balance_resolution_usd="0.00000001",
                       comparison_basis="Eight decimal places observed on this project. Manual opening display uses one cent.")
    _save(root, "balance", observation)
    return observation


def _characters(response):
    segments = response.get("tts_details", {}).get("speech_segments")
    if not isinstance(segments, list) or not segments:
        return None
    counts = [x.get("characters") for x in segments]
    return sum(counts) if all(type(n) is int and n >= 0 for n in counts) else None


def _summarize(rows, pid, start, end, *, include_request_meters=False):
    seconds = characters = rounded = cost = Decimal(0)
    counts = Counter()
    unknown = Counter()
    seen = set()
    fingerprints = []
    stt_connections = []
    tts_connections = []
    request_meters = []
    for item in rows:
        rid = item.get("request_id")
        if not rid or item.get("project_uuid") != pid:
            raise BillingError("Provider request lacks a valid project or request ID")
        created = _time(item["created"])
        if created < start or created >= end:
            continue
        if rid in seen:
            raise BillingError("Provider pages overlap; repeat the usage reading")
        seen.add(rid)
        fingerprint = sha256(rid.encode()).hexdigest()
        fingerprints.append(fingerprint)
        path = urlsplit(item.get("path", "")).path
        kind = {"/v1/listen":"listen", "/v1/speak":"speak"}.get(path, "unexpected_endpoint")
        counts[kind] += 1
        response = item.get("response") or {}
        details = response.get("details") or {}
        if not response.get("completed"):
            unknown["unposted_requests"] += 1
        meter = {"fingerprint":fingerprint, "endpoint":kind}
        if kind == "listen":
            duration = _amount(details.get("total_audio"))
            meter["processed_seconds"] = str(duration) if duration is not None else None
            if duration is None:
                unknown["processed_seconds"] += 1
            else:
                seconds += duration
                rounded += duration.to_integral_value(rounding=ROUND_CEILING)
                stt_connections.append(duration)
        elif kind == "speak":
            n = _characters(response)
            meter["characters"] = n
            if n is None:
                unknown["tts_characters"] += 1
            else:
                characters += n
                tts_connections.append(n)
        usd = _amount(details.get("usd"))
        meter["provider_cost_usd"] = str(usd) if usd is not None else None
        if include_request_meters:
            request_meters.append(meter)
        if usd is None:
            unknown["provider_cost"] += 1
        else:
            cost += usd
    pending = not seen or unknown["unposted_requests"]
    return {"status":"pending" if pending else "complete", "requests":len(seen), "requests_by_endpoint":dict(counts),
            "missing_fields":dict(unknown), "unexpected_endpoints":counts["unexpected_endpoint"],
            "stt_seconds":None if unknown["processed_seconds"] else int(rounded),
            "actual_processed_seconds":None if unknown["processed_seconds"] else str(seconds),
            "tts_characters":None if unknown["tts_characters"] else int(characters),
            "stt_connection_seconds":None if unknown["processed_seconds"] else list(map(str,sorted(stt_connections))),
            "tts_connection_characters":None if unknown["tts_characters"] else sorted(tts_connections),
            "provider_cost_usd":None if unknown["provider_cost"] else str(cost),
            "request_set_sha256":sha256("\n".join(sorted(fingerprints)).encode()).hexdigest(),
            **({"request_meters":sorted(request_meters, key=lambda row:row["fingerprint"])} if include_request_meters else {})}


def observe_usage(root, start_utc, end_utc, *, include_request_meters=False):
    start, end = _time(start_utc), _time(end_utc)
    if end <= start:
        raise BillingError("Expected an increasing billing interval")
    pid, read = _reader(root)
    rows = []
    page = 0
    # Outward rounding supports the management API's whole-second query format.
    # Retain only the original half-open timestamp window in the local aggregation.
    query = {"start":start.replace(microsecond=0).isoformat(),
             "end":(end.replace(microsecond=0) + timedelta(seconds=1)).isoformat(), "limit":100}
    while True:
        result = read(f"projects/{pid}/requests", {**query, "page":page})
        part = result.get("requests")
        limit = result.get("limit")
        if result.get("page") != page or type(limit) is not int or not 1 <= limit <= 1000 or not isinstance(part,list):
            raise BillingError("Incomplete management pagination")
        rows.extend(part)
        if len(part) < limit:
            break
        page += 1
    data = _summarize(rows, pid, start, end, include_request_meters=include_request_meters)
    data.update(utc=_now(), start_utc=start_utc, end_utc=end_utc, project_fingerprint=_project(pid),
                provider_cost_resolution_usd="0.00001",
                cost_resolution_basis="Observed per-request dollar rounding increment for this project",
                source="Deepgram request logs, filtered by UTC request creation time")
    _save(root, "usage", data)
    if data["unexpected_endpoints"]:
        raise BillingError("Billing window includes unexpected project activity; observations saved")
    return data
