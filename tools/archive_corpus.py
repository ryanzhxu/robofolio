"""Take a local, verified, dated snapshot of the backtesting price corpus.

## This is NOT the primary backup. Read this before using it.

The corpus at `finance-monorepo/backtesting/cache/free_price/` (~4,635
symbols of daily adjusted OHLCV) **is already backed up**, and in a better
layout than this script produces:

    r2://finance-research-data/raw/yfinance/us-current-common/
        full-us-common-v1/prices/<SYMBOL>.csv          4,632 objects
    r2://finance-research-data/manifests/yfinance/us-current-common/
        full-us-common-v1/manifest.json

Verified 2026-11-16, not merely observed to exist: AAPL, PFE and CDNS were
downloaded and are **byte-identical** to the local files by SHA-256, with
matching row counts (9,198 / 9,199 / 9,199) and matching final dates.

An earlier version of this docstring claimed the corpus "exists on exactly
one machine." That was wrong, and the mistake was not checking the bucket
before building a tool. The per-symbol R2 layout is strictly better than a
monolithic tarball: it supports partial restore and incremental refresh,
where this does not.

**So reach for R2 first.** This script earns its place in exactly one
situation, described under "Sequencing" below.

## The one risk the R2 copy does not cover

That dataset is named by **version** (`full-us-common-v1`), not by date. An
adjusted price series is retroactively restated every time the company pays
a dividend, so refetching the same dates later returns different numbers.
Measured 2026-11-16 against this corpus (built 2026-07-13) versus a fresh
fetch of the same dates:

    CDNS 1.00000 (pays no dividend)   AAPL 1.00162
    KO   1.00597                      PFE  1.03235

The corpus is therefore a **point-in-time artifact**: the only record of
what the adjusted series looked like on its build date, and so the only
thing that can reproduce a backtest run against it.

Which means a refresh that writes back to `full-us-common-v1` would
**silently destroy reproducibility** of every result produced against it.
A refresh must write `full-us-common-v2`. The convention already half
exists in that bucket -- `full-us-common-smoke-2026-07-13` carries a date
suffix -- but whether the upload path bumps the version or overwrites it
has **not** been established, and the failure is silent and irreversible.
Confirm that before the first refresh.

That is also why snapshots here are dated and never overwritten, and why
the date is read from the *data* rather than the clock: the archive's
identity is the as-of date of the prices inside it, not the day somebody
got round to running this.

## What is deliberately NOT archived

`sec_edgar/` (2.8GB) is excluded by default. SEC filings are immutable,
so that directory is a genuine cache: refetching gives identical bytes.
Pass `--include sec_edgar` if you want it anyway.

## Sequencing: the situation this script is actually for

**Run it locally immediately before refreshing the corpus**, as a
belt-and-braces snapshot of a state that a refresh makes unrecoverable.
That is its whole remaining purpose. For everything else, the R2 dataset
above is the backup.

The monorepo's own refresh path is otherwise sound, and worth recording
because it is where a splice bug would live: `free_price_cache.py`
refetches the whole window per symbol (`fetch_start` is the *minimum* of
the request and the earliest cached date, not the tail), and
`normalize_ohlcv` ends with `duplicated(keep="last")`, so freshly fetched
values override cached ones across the entire range. No seam is spliced
in. Checked 2026-11-16.

## Why this lives in robofolio

It is monorepo data, so this script arguably belongs there. It is here
because the monorepo working tree currently sits on
`archive/prod-cutover-wip-2026-10-11` and committing into that is adding
to a mess that is being untangled separately. Move it once the branch
convergence described in
`docs/superpowers/specs/2026-11-15-near-support-buy-zone-screen-design.md`
is resolved.

Stdlib only, matching the rest of the project. Upload goes through
`wrangler`, which is already authenticated, rather than reimplementing
SigV4 request signing for one upload.

## Usage

    python3 tools/archive_corpus.py                  # build + manifest locally
    python3 tools/archive_corpus.py --upload         # also push a tarball to R2
    python3 tools/archive_corpus.py --bucket my-name --upload

Local build is the default and the expected mode. Uploading is opt-in
because building an archive is local and reversible while pushing one to
object storage is neither -- and because the canonical copy is already in
`finance-research-data`. The upload here deliberately targets a
*different* bucket (`robofolio-corpus`), so a monolithic tarball cannot
pollute the per-symbol layout that bucket uses.
"""

import argparse
import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CORPUS = (
    Path.home() / "Developer" / "finance-monorepo" / "backtesting" / "cache"
)
DEFAULT_BUCKET = "robofolio-corpus"
# Only the irreplaceable part. See the docstring.
DEFAULT_INCLUDE = ("free_price",)

_READ_CHUNK = 1024 * 1024
# Enough to contain the final CSV row of any corpus file.
_TAIL_BYTES = 4096


def last_date(path: Path) -> str:
    """The date on the final row, by seeking to the end rather than reading through.

    Each file is a few hundred KB and there are thousands of them, so
    reading every row would be wasteful; seeking the tail is exact and
    costs one read per file.
    """
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - _TAIL_BYTES))
            lines = [line for line in handle.read().splitlines() if line.strip()]
    except OSError:
        return ""
    if not lines:
        return ""
    field = lines[-1].split(b",", 1)[0].decode("utf-8", "replace").strip()
    # A date, not the header of a single-line file.
    return field if field[:4].isdigit() else ""


def corpus_as_of(directory: Path) -> str:
    """The latest date anywhere in the corpus, read from the data itself.

    Exhaustive, not sampled. An earlier version sampled the first 400
    files alphabetically and returned 2026-07-10 for a corpus whose true
    latest date was 2026-07-13 -- the A-names simply stopped earlier.
    Since the date is the snapshot's identity, a three-day error
    mislabels the archive, so the cost of reading every tail is worth it.
    """
    latest = ""
    for path in directory.glob("*.csv"):
        found = last_date(path)
        if found > latest:
            latest = found
    return latest or datetime.now(timezone.utc).date().isoformat()


def describe(directory: Path) -> dict:
    """Symbol count and byte size for one corpus subdirectory."""
    files = list(directory.rglob("*"))
    return {
        "files": sum(1 for f in files if f.is_file()),
        "bytes": sum(f.stat().st_size for f in files if f.is_file()),
    }


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_READ_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def build_archive(corpus: Path, include: tuple[str, ...], out_dir: Path, as_of: str) -> Path:
    """One .tar.gz containing the requested subdirectories."""
    out = out_dir / f"corpus-{as_of}.tar.gz"
    with tarfile.open(out, "w:gz") as archive:
        for name in include:
            source = corpus / name
            if not source.exists():
                print(f"  skipping {name}: not present", file=sys.stderr)
                continue
            print(f"  adding {name} ...", flush=True)
            archive.add(source, arcname=name)
    return out


def verify(archive: Path) -> int:
    """Member count, read back out of the finished archive.

    Checked rather than assumed: a truncated tarball still has a valid
    header, and a snapshot that cannot be restored is not a backup.
    """
    with tarfile.open(archive, "r:gz") as handle:
        return sum(1 for member in handle if member.isfile())


def upload(archive: Path, manifest: Path, bucket: str) -> bool:
    """Push both files to R2 via wrangler. True if both succeeded."""
    ok = True
    for path in (archive, manifest):
        key = f"{bucket}/{path.name}"
        print(f"  uploading {key} ...", flush=True)
        result = subprocess.run(
            ["wrangler", "r2", "object", "put", key, f"--file={path}", "--remote"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            print(f"  FAILED: {result.stderr.strip()[:400]}", file=sys.stderr)
            ok = False
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.epilog = (
        "NOTE: the canonical backup is already at "
        "r2://finance-research-data/raw/yfinance/us-current-common/"
        "full-us-common-v1/prices/ (4,632 objects, verified byte-identical "
        "2026-11-16). This tool is for a local pre-refresh snapshot."
    )
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS)
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument(
        "--include", nargs="*", default=list(DEFAULT_INCLUDE),
        help="corpus subdirectories to archive (default: the irreplaceable one)",
    )
    parser.add_argument("--out", type=Path, default=None, help="where to write (default: a temp dir)")
    parser.add_argument("--upload", action="store_true", help="push to R2 after building")
    args = parser.parse_args()

    if not args.corpus.exists():
        print(f"corpus not found at {args.corpus}", file=sys.stderr)
        return 1

    prices = args.corpus / "free_price"
    as_of = corpus_as_of(prices) if prices.exists() else datetime.now(timezone.utc).date().isoformat()
    out_dir = args.out or Path(tempfile.mkdtemp(prefix="corpus-archive-"))
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"corpus   {args.corpus}")
    print(f"as-of    {as_of}   (read from the data, not the clock)")
    print(f"include  {', '.join(args.include)}")
    contents = {name: describe(args.corpus / name) for name in args.include if (args.corpus / name).exists()}
    for name, info in contents.items():
        print(f"  {name:16} {info['files']:6} files  {info['bytes'] / 1e9:.2f} GB")

    print("building archive ...")
    archive = build_archive(args.corpus, tuple(args.include), out_dir, as_of)
    members = verify(archive)
    size = archive.stat().st_size
    raw = sum(info["bytes"] for info in contents.values()) or 1

    manifest_body = {
        "as_of": as_of,
        "archived_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "included": args.include,
        "contents": contents,
        "archive": archive.name,
        "archive_bytes": size,
        "archive_sha256": sha256(archive),
        "members_verified": members,
        "note": (
            "Adjusted prices are retroactively restated on every dividend, so this "
            "snapshot cannot be regenerated. Dated by the data's as-of date. Do not "
            "overwrite; add a new snapshot instead."
        ),
    }
    manifest = out_dir / f"corpus-{as_of}.manifest.json"
    manifest.write_text(json.dumps(manifest_body, indent=2) + "\n")

    print(f"archive  {archive}")
    print(f"         {size / 1e6:.0f} MB  ({raw / size:.1f}x smaller)  {members} files verified")
    print(f"manifest {manifest}")
    print(f"sha256   {manifest_body['archive_sha256'][:16]}...")

    if not args.upload:
        print("\nnot uploaded (pass --upload). To restore:")
        print(f"  wrangler r2 object get {args.bucket}/{archive.name} --file=./{archive.name} --remote")
        print(f"  tar xzf {archive.name} -C <corpus parent>")
        return 0

    print(f"\nuploading to r2://{args.bucket} ...")
    if not upload(archive, manifest, args.bucket):
        print("upload failed; the local archive is still valid", file=sys.stderr)
        return 1
    print("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
