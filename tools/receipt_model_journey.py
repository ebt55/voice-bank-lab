"""Run the historical receipt pilot using this checkout's installed credit ledger."""

import os
from pathlib import Path

from web import check_receipt_model_journey as journey


def main():
    # This driver is also distributed byte-for-byte in the frozen 100-file runtime.
    # Set its installation directory for this invocation and keep its ledger checks.
    historical_root = journey.CANONICAL_ROOT
    try:
        journey.CANONICAL_ROOT = Path(os.environ.get("VOICE_BATTERY_BILLING_ROOT", journey.ROOT)).resolve()
        return journey.main()
    finally:
        journey.CANONICAL_ROOT = historical_root


if __name__ == "__main__":
    raise SystemExit(main())
