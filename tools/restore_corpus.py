"""Pull the backtesting price corpus out of R2 onto a fresh machine.

The counterpart to `archive_corpus.py`, and the one that actually gets
used: the corpus already lives in R2, so standing up a new research
machine is a restore, not a copy from somebody's laptop.

    r2://finance-research-data/raw/yfinance/us-current-common/
        full-us-common-v1/prices/<SYMBOL>.csv       4,632 objects

## Why the Cloudflare REST API rather than wrangler

`wrangler` authenticates with an interactive OAuth browser flow. That is
fine on a laptop and useless on a headless Linux box, which is exactly
where this needs to run. So this uses the REST API with
`CLOUDFLARE_API_TOKEN`, which works over ssh with no browser and no
`wrangler` install.

Stdlib only, so it runs before pandas or anything else is installed --
which matters, because restoring the corpus is a prerequisite for setting
up the research environment, not a step after it.

## Resumable, because 1.6GB over a home connection gets interrupted

A symbol whose local file already matches the remote size is skipped. So
a second run costs one listing call and finishes in seconds, and an
interrupted restore is resumed by running it again rather than started
over.

Size is the comparison rather than a checksum: R2 returns size in the
listing for free, whereas verifying a hash means downloading the object
to check whether it needs downloading. `--verify` spot-checks a sample
properly once the restore is done.

## Credentials

    export CLOUDFLARE_API_TOKEN=...      # needs R2 read on the bucket
    export CLOUDFLARE_ACCOUNT_ID=...     # defaults to the known account

## Usage

    python3 tools/restore_corpus.py --dest ~/corpus/free_price
    python3 tools/restore_corpus.py --dest ~/corpus/free_price --symbols AAPL,PFE,KO
    python3 tools/restore_corpus.py --dest ~/corpus/free_price --verify
    python3 tools/restore_corpus.py --list-datasets
"""

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ACCOUNT = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "d44dbde9f9651ba103e8df4204017aec")
BUCKET = "finance-research-data"
DATASET = "raw/yfinance/us-current-common/full-us-common-v1/prices/"
API = "https://api.cloudflare.com/client/v4"

_TIMEOUT = 60
_PAGE = 1000


def _token() -> str:
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "")
    if not token:
        print(
            "CLOUDFLARE_API_TOKEN is not set. It needs R2 read on "
            f"{BUCKET}. wrangler's OAuth login is deliberately not used here "
            "because it cannot complete on a headless box.",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return token


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {_token()}"})
    with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
        return response.read()


def list_objects(prefix: str) -> list[dict]:
    """Every object under `prefix`, following the cursor to the end.

    Paginated deliberately rather than taking the first page: the dataset
    is 4,632 objects against a 1,000-per-page limit, so a single page
    would silently restore a quarter of the corpus and look like it
    worked.
    """
    out: list[dict] = []
    cursor = None
    while True:
        query = {"per_page": _PAGE, "prefix": prefix}
        if cursor:
            query["cursor"] = cursor
        body = json.loads(
            _get(f"{API}/accounts/{ACCOUNT}/r2/buckets/{BUCKET}/objects?{urllib.parse.urlencode(query)}")
        )
        if not body.get("success"):
            print(f"listing failed: {body.get('errors')}", file=sys.stderr)
            raise SystemExit(1)
        rows = body.get("result") or []
        out.extend(rows)
        cursor = (body.get("result_info") or {}).get("cursor")
        if not cursor or not rows:
            return out


def list_datasets() -> None:
    """The dataset prefixes present, so a restore can name the right one."""
    seen: dict[str, int] = {}
    for obj in list_objects("raw/yfinance/"):
        parts = obj["key"].split("/")
        if len(parts) > 3:
            seen[parts[3]] = seen.get(parts[3], 0) + 1
    for name, count in sorted(seen.items(), key=lambda kv: -kv[1]):
        marker = "  <- default" if f"/{name}/" in DATASET else ""
        print(f"  {name:44} {count:5} objects{marker}")


def download(key: str, destination: Path) -> None:
    url = f"{API}/accounts/{ACCOUNT}/r2/buckets/{BUCKET}/objects/{urllib.parse.quote(key)}"
    temporary = destination.with_suffix(destination.suffix + ".part")
    data = _get(url)
    temporary.write_bytes(data)
    temporary.replace(destination)


def restore(prefix: str, dest: Path, wanted: set[str] | None) -> tuple[int, int, int]:
    """(downloaded, skipped, failed). Existing files of the right size are skipped."""
    dest.mkdir(parents=True, exist_ok=True)
    objects = list_objects(prefix)
    if not objects:
        print(f"no objects under {prefix}", file=sys.stderr)
        return 0, 0, 0

    downloaded = skipped = failed = 0
    total = len(objects)
    for index, obj in enumerate(objects, start=1):
        name = obj["key"].rsplit("/", 1)[-1]
        if wanted is not None and name[:-4] not in wanted:
            continue
        target = dest / name
        if target.exists() and target.stat().st_size == obj.get("size"):
            skipped += 1
            continue
        try:
            download(obj["key"], target)
            downloaded += 1
        except (urllib.error.URLError, OSError) as exc:
            print(f"  {name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            failed += 1
        if downloaded and downloaded % 250 == 0:
            print(f"  {index}/{total} ... {downloaded} downloaded", flush=True)
    return downloaded, skipped, failed


def verify(prefix: str, dest: Path, wanted: set[str] | None = None, sample: int = 12) -> bool:
    """Re-download a sample and compare bytes, rather than trusting size.

    Size matching is how the restore decides what to skip, so verifying by
    size would only confirm its own assumption. This checks content.

    `wanted` must be the same subset the restore used. Sampling the whole
    dataset after a subset restore reports every unrequested symbol as
    "missing locally" and fails -- which is what the first version of this
    did, turning a clean 4-symbol restore into 12 mismatches and a
    non-zero exit.
    """
    objects = [
        obj for obj in list_objects(prefix)
        if wanted is None or obj["key"].rsplit("/", 1)[-1][:-4] in wanted
    ]
    if not objects:
        return False
    step = max(1, len(objects) // sample)
    checked = mismatched = 0
    for obj in objects[::step][:sample]:
        name = obj["key"].rsplit("/", 1)[-1]
        local = dest / name
        if not local.exists():
            print(f"  {name}: missing locally")
            mismatched += 1
            continue
        remote = hashlib.sha256(_get(
            f"{API}/accounts/{ACCOUNT}/r2/buckets/{BUCKET}/objects/{urllib.parse.quote(obj['key'])}"
        )).hexdigest()
        if hashlib.sha256(local.read_bytes()).hexdigest() != remote:
            print(f"  {name}: CONTENT DIFFERS")
            mismatched += 1
        checked += 1
    print(f"  verified {checked} sampled objects, {mismatched} mismatched")
    return mismatched == 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dest", type=Path, help="where to write the CSVs")
    parser.add_argument("--prefix", default=DATASET, help="R2 prefix to restore")
    parser.add_argument("--symbols", default="", help="comma-separated subset, e.g. AAPL,PFE")
    parser.add_argument("--verify", action="store_true", help="spot-check content after restoring")
    parser.add_argument("--list-datasets", action="store_true")
    args = parser.parse_args()

    if args.list_datasets:
        list_datasets()
        return 0
    if not args.dest:
        parser.error("--dest is required unless --list-datasets")

    wanted = {s.strip().upper() for s in args.symbols.split(",") if s.strip()} or None
    print(f"bucket   r2://{BUCKET}")
    print(f"prefix   {args.prefix}")
    print(f"dest     {args.dest}")
    if wanted:
        print(f"subset   {len(wanted)} symbol(s)")

    downloaded, skipped, failed = restore(args.prefix, args.dest, wanted)
    local = len(list(args.dest.glob("*.csv")))
    print(f"\ndownloaded {downloaded}, skipped {skipped} already present, failed {failed}")
    print(f"local corpus now holds {local} CSVs")
    if failed:
        print("re-run to retry the failures; completed files are skipped", file=sys.stderr)

    if args.verify and not verify(args.prefix, args.dest, wanted):
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
