# Public release and verification

This single-commit review copy was generated from the source revision in the [release manifest](docs/evidence/public-export-manifest.json). The [results](docs/BENCHMARKS.md) and [verification guide](docs/VERIFICATION.md) describe the runnable checks and the evidence available here.

The private provenance archive retains Git history, original acquisition journals, billing readings and historical bulk recordings.

## Compare the frozen source independently

The [frozen file manifest](docs/evidence/frozen-source-manifest.json) identifies the files behind the held-out results. The [historical v2 source](docs/evidence/frozen-v2-policy-source.zip) contains the original policy and runner. Run `python -B -m tools.verify_frozen_archive` to hash them and the common runtime. Verify a separate local tag archive with `python -B -m tools.verify_frozen_archive --tag v2-frozen --archive PATH_TO_LOCAL_TAR`. The [project overview](README.md) links the listening room and public development evidence.
