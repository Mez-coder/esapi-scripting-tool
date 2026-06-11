"""
Populate cache/<version>/raw/*.html with Varian's ESAPI documentation pages.

There are two sources:

  online (default) -- crawl docs.developer.varian.com:
    1. Fetch the two namespace index pages (Common.Model.API + Common.Model.Types)
    2. Extract every type URL from those indices
    3. Fetch each type page, polite rate limiting, skip anything already cached
    4. Write raw HTML to cache/<version>/raw/<filename>.html

  local -- ingest pre-downloaded HTML from a local directory:
    Copy every *.html file from --local-dir into cache/<version>/raw/.
    Use this for versions that aren't published online yet (e.g. 18.1) but
    for which you already have the documentation HTML on disk.

Either way the output is identical -- cache/<version>/raw/*.html -- so the
downstream scripts (2_parse.py, 3_embed.py) don't care which source was used.

We don't parse anything here. Parsing is a separate script that runs over the
cache, so we can iterate on parser logic without re-fetching.

Usage:
    # Online (unchanged):
    python extraction/1_crawl.py --version 16.1
    python extraction/1_crawl.py --version 16.1 --refresh   # force re-fetch

    # Local files (e.g. 18.1 not online yet):
    python extraction/1_crawl.py --version 18.1 --source local --local-dir temp/18_html
    python extraction/1_crawl.py --version 18.1 --source local --local-dir temp/18_html --refresh

Requires:
    pip install requests beautifulsoup4
"""

import argparse
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

REPO_ROOT = Path(__file__).resolve().parent.parent
CACHE_ROOT = REPO_ROOT / "cache"

BASE_URL = "https://docs.developer.varian.com/api/{version}/"
NAMESPACES = [
    "VMS.TPS.Common.Model.API",
    "VMS.TPS.Common.Model.Types",
]

USER_AGENT = (
    "esapi-scripting-tool/0.1 "
    "(documentation indexer; contact: local development)"
)
#REQUEST_DELAY_SEC = 1.0  # polite default; one request per second
#global REQUEST_DELAY_SEC
REQUEST_DELAY_SEC = 2.0

def fetch(session: requests.Session, url: str) -> str:
    """Fetch a URL and return the response text. Raises on HTTP errors."""
    response = session.get(url, timeout=30)
    response.raise_for_status()
    return response.text


def extract_type_urls(html: str, base_url: str) -> list[str]:
    """Pull every type-page URL out of a namespace index page.

    The namespace index has sections (Classes, Structs, Interfaces, Enums)
    each containing <h4><a href="..."> links pointing to type pages.
    """
    soup = BeautifulSoup(html, "html.parser")
    urls = set()

    # Type pages always end in .html and live under the same /api/<version>/ path.
    # Filter against the namespace index page itself to avoid self-links.
    for a in soup.find_all("a", href=True):
        href = a["href"]
        # Skip empty hrefs, anchors, external links, and image links.
        if not href or href.startswith("#") or href.startswith("http"):
            continue
        # Type pages have a dotted name pattern: VMS.TPS.X.Y.html
        if not href.endswith(".html"):
            continue
        if not href.startswith("VMS.TPS."):
            continue
        # The namespace index page itself is also VMS.TPS.X.html — skip.
        # Type pages have one more dotted segment than the namespace.
        full = urljoin(base_url, href)
        urls.add(full)

    return sorted(urls)


def filename_from_url(url: str) -> str:
    """Extract the trailing filename from a type-page URL."""
    return url.rsplit("/", 1)[-1]


def crawl_online(version: str, refresh: bool = False, delay: float = REQUEST_DELAY_SEC) -> None:
    """Crawl a single ESAPI documentation version from the web into the cache."""
    base_url = BASE_URL.format(version=version)
    cache_dir = CACHE_ROOT / version / "raw"
    cache_dir.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    # ------------------------------------------------------------------
    # Step 1: fetch the namespace index pages.
    # ------------------------------------------------------------------
    type_urls: set[str] = set()
    for namespace in NAMESPACES:
        index_filename = f"{namespace}.html"
        index_url = urljoin(base_url, index_filename)
        index_path = cache_dir / index_filename

        if index_path.exists() and not refresh:
            print(f"[index] cached: {index_filename}")
            html = index_path.read_text(encoding="utf-8")
        else:
            print(f"[index] fetching: {index_url}")
            try:
                html = fetch(session, index_url)
            except requests.HTTPError as e:
                print(f"[index] FAILED {index_url}: {e}", file=sys.stderr)
                continue
            index_path.write_text(html, encoding="utf-8")
            time.sleep(delay)

        urls = extract_type_urls(html, base_url)
        # Drop any URL that's actually a namespace index itself.
        urls = [u for u in urls if filename_from_url(u) not in {f"{ns}.html" for ns in NAMESPACES}]
        print(f"[index] {namespace}: {len(urls)} type URLs found")
        type_urls.update(urls)

    if not type_urls:
        sys.exit("No type URLs found. Aborting.")

    print(f"\n[crawl] {len(type_urls)} unique type pages to fetch")

    # ------------------------------------------------------------------
    # Step 2: fetch every type page, skipping anything already cached.
    # ------------------------------------------------------------------
    fetched = 0
    skipped = 0
    failed: list[tuple[str, str]] = []

    for i, url in enumerate(sorted(type_urls), start=1):
        filename = filename_from_url(url)
        target = cache_dir / filename

        if target.exists() and not refresh:
            skipped += 1
            continue

        try:
            html = fetch(session, url)
        except requests.HTTPError as e:
            print(f"[crawl] FAILED ({i}/{len(type_urls)}) {filename}: {e}", file=sys.stderr)
            failed.append((url, str(e)))
            time.sleep(delay)
            continue
        except requests.RequestException as e:
            print(f"[crawl] ERROR ({i}/{len(type_urls)}) {filename}: {e}", file=sys.stderr)
            failed.append((url, str(e)))
            time.sleep(delay)
            continue

        target.write_text(html, encoding="utf-8")
        fetched += 1
        if fetched % 25 == 0:
            print(f"[crawl] fetched {fetched} pages so far...")
        time.sleep(delay)

    # ------------------------------------------------------------------
    # Summary.
    # ------------------------------------------------------------------
    print("\n--- Summary ---")
    print(f"Cached at:    {cache_dir}")
    print(f"Total URLs:   {len(type_urls)}")
    print(f"Newly fetched: {fetched}")
    print(f"Already cached: {skipped}")
    print(f"Failed:        {len(failed)}")
    if failed:
        print("\nFailures:")
        for url, err in failed[:20]:
            print(f"  {filename_from_url(url)}: {err}")
        if len(failed) > 20:
            print(f"  ...and {len(failed) - 20} more")


def ingest_local(version: str, local_dir: str, refresh: bool = False) -> None:
    """Populate the cache from a local directory of pre-downloaded HTML pages.

    This mirrors what crawl_online() produces -- cache/<version>/raw/*.html --
    but instead of fetching from the web it copies every *.html file out of
    `local_dir`. Use it for versions that aren't published online yet but for
    which you already have the documentation HTML on disk.

    Files are copied byte-for-byte (no re-encoding) so the parser sees exactly
    what the documentation tool emitted. Non-type pages (toc.html, index.html,
    etc.) are harmless: 2_parse.py simply produces no entries for any page that
    lacks an <article id="_content"> with a data-uid.
    """
    src = Path(local_dir).expanduser()
    if not src.exists() or not src.is_dir():
        sys.exit(f"Local source directory not found (or not a directory): {src}")

    cache_dir = CACHE_ROOT / version / "raw"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Match both .htm and .html (some doc dumps use the short extension).
    html_files = sorted(
        p for p in src.iterdir()
        if p.is_file() and p.suffix.lower() in {".htm", ".html"}
    )
    if not html_files:
        sys.exit(f"No .htm/.html files found in {src}")

    print(f"[local] ingesting {len(html_files)} HTML file(s) from {src}")

    copied = 0
    skipped = 0
    failed: list[tuple[str, str]] = []
    for path in html_files:
        # Normalise the cache filename to .html so the rest of the pipeline
        # (which globs *.html) sees it regardless of the source extension.
        target = cache_dir / (path.stem + ".html")
        if target.exists() and not refresh:
            skipped += 1
            continue
        try:
            shutil.copyfile(path, target)
        except OSError as e:
            print(f"[local] FAILED {path.name}: {e}", file=sys.stderr)
            failed.append((path.name, str(e)))
            continue
        copied += 1
        if copied % 50 == 0:
            print(f"[local] copied {copied} files so far...")

    print("\n--- Summary ---")
    print(f"Cached at:      {cache_dir}")
    print(f"Source files:   {len(html_files)}")
    print(f"Newly copied:   {copied}")
    print(f"Already cached: {skipped}  (use --refresh to overwrite)")
    print(f"Failed:         {len(failed)}")
    if failed:
        print("\nFailures:")
        for name, err in failed[:20]:
            print(f"  {name}: {err}")
        if len(failed) > 20:
            print(f"  ...and {len(failed) - 20} more")


def main():
    parser = argparse.ArgumentParser(
        description="Crawl Varian ESAPI documentation into a local cache."
    )
    parser.add_argument(
        "--version", required=True,
        help="ESAPI documentation version, e.g. 16.1 or 18.0"
    )
    parser.add_argument(
        "--source", choices=["online", "local"], default="online",
        help="Where to get the HTML from: 'online' crawls the Varian docs site "
             "(default); 'local' copies pre-downloaded HTML from --local-dir."
    )
    parser.add_argument(
        "--local-dir", default=None,
        help="Directory of pre-downloaded *.html pages. Required when "
             "--source local (e.g. temp/18_html)."
    )
    parser.add_argument(
        "--refresh", action="store_true",
        help="Re-fetch/re-copy pages even if they are already cached"
    )
    parser.add_argument(
        "--delay", type=float, default=REQUEST_DELAY_SEC,
        help=f"Seconds to wait between requests, online mode only "
             f"(default: {REQUEST_DELAY_SEC})"
    )
    args = parser.parse_args()

    if args.source == "local":
        if not args.local_dir:
            parser.error("--local-dir is required when --source local")
        ingest_local(args.version, args.local_dir, refresh=args.refresh)
    else:
        crawl_online(args.version, refresh=args.refresh, delay=args.delay)


if __name__ == "__main__":
    main()
