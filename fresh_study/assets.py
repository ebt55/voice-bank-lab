"""Build the fresh-study caller WAVs locally under the custodian's control."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from battery.audio.cache import FakeCallerSpeech, NUSD_PER_CHARACTER, OpenAICallerSpeech, SpeechCache, SpeechError
from fresh_study.custody import (_cache_key, caller_requests, inspect_audio, inspect_packs, load_receipt, paid_receipt,
                                 private_paths, verify_receipt_packs)
from fresh_study.funding import open_funding
from runner.journal import run_lock
from runner.prepare_audio import CachedOpenAIVoice, JobReservation
from tools.matched_input_speech import secret


ROOT = Path(__file__).resolve().parents[1]
SYNTHESIS = "caller_synthesis"
MEASURED = "conversations"


def _paths(pack_paths, cache_dir, protected, *extra):
    pack_paths = tuple(pack_paths)
    if len(pack_paths) != 4:
        raise ValueError("Supply exactly four explicit pack paths in ordinal order")
    a, b, c, d, cache, *other = private_paths((*pack_paths, cache_dir, *extra), protected=protected)
    if any((parent / ".git").exists() for path in (cache, *other) for parent in (path, *path.parents)):
        raise ValueError("The caller cache and its receipts must be outside Git checkouts")
    if cache.exists() and not cache.is_dir():
        raise ValueError("The caller cache path must be a directory")
    return (a, b, c, d), cache, other


def _check_cache_inventory(directory, keys):
    # SpeechCache locks and reads predictable filenames. Do not follow links out of this cache.
    if directory.exists():
        allowed = {".run.lock"} | {key + suffix for key in keys for suffix in (".zip", ".lock")}
        for path in directory.iterdir():
            if path.is_symlink() or not path.is_file():
                raise ValueError("The caller cache must contain only regular local files")
            if path.name not in allowed:
                raise ValueError("The caller cache contains a file outside the approved roster")


def _summary(mode, snapshot, new_assets):
    characters = sum(count for _, count in snapshot.caller_assets)
    return {"mode": mode, "packs": len(snapshot.packs), "scenarios": sum(map(len, snapshot.packs)),
            "cache_assets": len(snapshot.caller_assets), "new_assets": new_assets,
            "normalized_characters": characters, "caller_tts_quote_nusd": characters * NUSD_PER_CHARACTER}


def prepare_fixture(pack_paths, cache_dir):
    """Exercise four explicit packs and every caller branch using deterministic tones."""
    protected = (ROOT,)
    pack_paths, directory, _ = _paths(pack_paths, cache_dir, protected)
    snapshot = inspect_packs(pack_paths, protected=protected)
    requests = caller_requests(snapshot.packs)
    provider = FakeCallerSpeech()
    _check_cache_inventory(directory, (_cache_key(request.identity(provider)) for request in requests.values()))
    with run_lock(directory):
        cache = SpeechCache(directory, provider)
        missing = [request for request in requests.values() if cache.find(request) is None]
        for request in missing:
            cache.get_or_create(request)
        inspect_audio(snapshot, directory, SYNTHESIS)
    return _summary("fixture", snapshot, len(missing))


class _PrepaidCallerSpeech(CachedOpenAIVoice):
    def __init__(self, key, fund):
        self._key = key
        self._fund = fund

    def synthesize(self, identity):
        # SpeechCache has taken the asset lock and checked that the WAV is missing.
        with self._fund.claim_caller_asset(_cache_key(identity)) as grant:
            prepaid = JobReservation(grant.bound)
            speech = OpenAICallerSpeech(api_key=self._key, ledger=prepaid)
            original, receipt = speech.synthesize(identity)
            if prepaid.spent != grant.bound:
                raise ValueError("Caller synthesis did not match its prepaid bound")
            receipt = {**receipt, "fresh_study_ticket": grant.ticket}
            # The canonical ledger records the provider response before the cache file is written.
            self._fund.record_caller_wav(grant, sha256(original).hexdigest(), receipt)
            return original, receipt


def _check_provider_ids(asset, seen):
    receipt = paid_receipt(asset)
    for field, values in seen.items():
        if receipt[field] in values:
            raise ValueError("Caller WAVs have duplicate OpenAI provider receipts")
        values.add(receipt[field])


def verify_funded_cache(snapshot, directory, fund):
    """Require each current final WAV to match the original settled provider attempt."""
    directory = Path(directory)
    cache = SpeechCache(directory, CachedOpenAIVoice())
    requests = caller_requests(snapshot.packs)
    _check_cache_inventory(directory, requests)
    for request in requests.values():
        asset = cache.find(request)
        if asset is None or fund.verify_caller_asset(asset) != "settled":
            raise ValueError("The final caller cache lacks a settled study proof for every WAV")


def _prepare_paid(snapshot, requests, directory, fund, operator_root):
    cache = SpeechCache(directory, CachedOpenAIVoice())
    missing, recoverable = [], []
    seen = {"request_id": set(), "reservation_ticket": set()}
    for key, request in requests.items():
        asset = cache.find(request)
        if asset is None:
            if fund.caller_asset_state(key) not in {"unreserved", "reserved"}:
                raise ValueError("A prior caller synthesis lacks its verified WAV. Reconcile its reservation before continuing")
            missing.append(request)
        else:
            _check_provider_ids(asset, seen)
            if fund.verify_caller_asset(asset) == "started":
                recoverable.append(asset)

    for asset in recoverable:
        fund.settle_caller_asset(asset)
    if missing:
        fund.reserve_caller_assets()
        api_key = secret(operator_root, "OPENAI_API_KEY")
        if not api_key.strip():
            raise ValueError("The local OpenAI caller credential is empty")
        prepaid_cache = SpeechCache(directory, _PrepaidCallerSpeech(api_key, fund))
        for request in missing:
            asset = prepaid_cache.get_or_create(request)
            _check_provider_ids(asset, seen)
            fund.settle_caller_asset(asset)

    inspect_audio(snapshot, directory, MEASURED)
    return _summary("paid", snapshot, len(missing))


def prepare_paid(pack_paths, cache_dir, receipt_path, *, expect_receipt, operator_root=ROOT):
    """Prepare the final OpenAI cache for this exact, dry-restarted custodian snapshot."""
    operator_root = Path(operator_root).resolve()
    protected = (ROOT, operator_root)
    pack_paths, directory, (receipt_path,) = _paths(pack_paths, cache_dir, protected, receipt_path)
    receipt = load_receipt(receipt_path)
    if receipt.purpose != SYNTHESIS or receipt.receipt_sha256 != expect_receipt:
        raise ValueError("Paid caller synthesis requires the exact caller_synthesis receipt digest")
    snapshot = inspect_packs(pack_paths, protected=protected)
    if (snapshot.pack_sha256, snapshot.caller_assets) != (receipt.pack_sha256, receipt.caller_assets):
        raise ValueError("The four caller packs or synthesis roster differ from the verified receipt")
    verify_receipt_packs(receipt, snapshot)
    requests = caller_requests(snapshot.packs)
    _check_cache_inventory(directory, requests)
    fund = open_funding(receipt, operator_root=operator_root)
    with run_lock(operator_root / ".work/measured-run"), run_lock(directory):
        return _prepare_paid(snapshot, requests, directory, fund, operator_root)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    fixture = commands.add_parser("fixture", help="Validate and synthesize free tone fixtures")
    paid = commands.add_parser("paid", help="Prepare the final cache under an accepted synthesis receipt")
    for command in (fixture, paid):
        command.add_argument("--pack", action="append", type=Path, required=True,
                             help="Explicit custodian pack directory. Supply four times in ordinal order")
        command.add_argument("--cache", type=Path, required=True, help="Dedicated local cache outside the checkout")
    paid.add_argument("--receipt", type=Path, required=True, help="Verified caller_synthesis custody receipt")
    paid.add_argument("--expect-receipt", required=True, help="Exact receipt_sha256 from the custodian's dry restart")
    paid.add_argument("--operator-root", type=Path, default=ROOT, help="Installed canonical credit-only operator checkout")
    args = parser.parse_args(argv)
    if len(args.pack) != 4:
        parser.error("Supply exactly four explicit pack paths in ordinal order")
    try:
        if args.mode == "fixture":
            result = prepare_fixture(args.pack, args.cache)
        else:
            result = prepare_paid(args.pack, args.cache, args.receipt, expect_receipt=args.expect_receipt,
                                  operator_root=args.operator_root)
    except (OSError, sqlite3.Error):
        parser.error("Could not read or write the local caller assets or custody inputs")
    except (ValueError, SpeechError) as error:
        parser.error(str(error))
    except Exception as error:
        parser.error(f"Could not prepare the local caller assets ({type(error).__name__})")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
