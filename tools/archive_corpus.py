"""Archive the backtesting price corpus to Cloudflare R2, as a dated snapshot.

## Why this exists

`finance-monorepo/backtesting/cache/free_price/` holds ~4,635 symbols of
daily adjusted OHLCV. It is gitignored, has never been committed, and
exists on exactly one machine.

It also **cannot be recreated**. An adjusted price series is retroactively
restated every time the company pays a dividend, so refetching the same
dates later returns different numbers. Measured 2026-11-16 against this
corpus (built 2026-07-13) versus a fresh fetch of the same dates:

    CDNS 1.00000 (pays no dividend)   AAPL 1.00162
    KO   1.00597                      PFE  1.03235

So the corpus is a **point-in-time artifact**: the only record of what the
adjusted series looked like on its build date, and therefore the only
thing that can reproduce a backtest run against it. Losing it does not
cost rebuild time, it costs the ability to verify past results.

That is why snapshots are **dated and never overwritten**, and why the
date comes from the *data* rather than from the clock — the archive's
identity is the as-of date of the prices inside it, not the day somebody
got round to uploading.

## What is deliberately NOT archived

`sec_edgar/` (2.8GB) is excluded by default. SEC filings are immutable,
so that directory is a genuine cache: refetching gives identical bytes.
Pass `--include sec_edgar` if you want it anyway.

## Sequencing that matters

**Archive before refreshing the corpus.** A refresh restates every
historical value, so any result produced against the current corpus
becomes unreproducible the moment it is refreshed. The monorepo's own
refresh path is otherwise sound: `free_price_cache.py` refetches the
whole window per symbol and `normalize_ohlcv` keeps `last` on duplicate
dates, so fresh values override cached ones everywhere and no seam is
spliced in.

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

    python3 tools/archive_corpus.py                  # build + manifest, no upload
    python3 tools/archive_corpus.py --upload         # also push to R2
    python3 tools/archive_corpus.py --bucket my-name --upload

Uploading is opt-in on purpose: building an archive is local and
reversible, pushing one to object storage is neither.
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
