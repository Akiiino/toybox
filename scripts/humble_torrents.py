#! /usr/bin/env nix-shell
#! nix-shell -i python3 -p 'python3.withPackages(p: with p; [requests])'
"""
humble_torrent_grab.py

Harvest the BitTorrent (.torrent) files for every DRM-free item in your
Humble Bundle library, instead of pulling the big files over HTTP.

It talks to the same private API the official-ish `humblebundle-downloader`
tool uses, but grabs each file's `url.bittorrent` link (a few-KB .torrent
metadata file) rather than `url.web` (the full direct download). You then
load the resulting folder of .torrent files into qBittorrent / Transmission
and let BitTorrent do the heavy transfer.

NOTE: Only DRM-free content (ebooks, comics, audio, software, asset packs,
soundtracks, Trove, older DRM-free games) has torrents. Steam-key game
bundles have no downloadable file at all and will simply be skipped.

--------------------------------------------------------------------------
SETUP
--------------------------------------------------------------------------
1. pip install requests
2. Get your account cookies in Netscape format. Log into humblebundle.com,
   then use a browser extension to export cookies, e.g.:
     - Firefox: "Export Cookies" (export-cookies-txt)
     - Chrome:  "Get cookies.txt LOCALLY"
   Save them as  cookies.txt  next to this script.
   (Alternatively, just grab the value of the `_simpleauth_sess` cookie and
    pass it with  --session-cookie "THEVALUE".)

--------------------------------------------------------------------------
USAGE
--------------------------------------------------------------------------
  python humble_torrent_grab.py --cookie-file cookies.txt
  python humble_torrent_grab.py --session-cookie "eyJ..." --out Torrents
  python humble_torrent_grab.py --cookie-file cookies.txt --platform ebook audio
  python humble_torrent_grab.py --cookie-file cookies.txt --list-only > urls.txt

Then in qBittorrent: File > Add Torrent File... > multi-select the whole
folder. Or point a watched folder at it. Transmission users can loop:
  for t in Torrents/**/*.torrent; do transmission-remote -a "$t"; done
"""

import os
import sys
import time
import json
import argparse
import http.cookiejar

import requests

LIBRARY_URL = "https://www.humblebundle.com/home/library"
ORDER_URL = "https://www.humblebundle.com/api/v1/order/{key}?all_tpkds=true"


def clean_name(s):
    allowed = (" ", "_", ".", "-", "[", "]")
    out = []
    for c in s.replace("+", "_").replace(":", " -"):
        if c.isalnum() or c in allowed:
            out.append(c)
    return "".join(out).strip().rstrip(".") or "untitled"


def build_session(cookie_file, session_cookie):
    s = requests.Session()
    s.headers.update({"User-Agent": "Mozilla/5.0 humble-torrent-grab"})
    if cookie_file:
        try:
            jar = http.cookiejar.MozillaCookieJar(cookie_file)
            jar.load(ignore_discard=True, ignore_expires=True)
            s.cookies = jar
        except http.cookiejar.LoadError:
            # Fall back to treating the file as a raw "k=v; k=v" cookie header
            with open(cookie_file) as f:
                s.headers.update({"cookie": f.read().strip()})
    elif session_cookie:
        s.headers.update({"cookie": "_simpleauth_sess={}".format(session_cookie)})
    else:
        sys.exit("Provide --cookie-file or --session-cookie. See --help.")
    return s


def get_gamekeys(session):
    r = session.get(LIBRARY_URL)
    r.raise_for_status()
    text = r.text
    # The library page embeds JSON in an element with id user-home-json-data.
    marker = 'id="user-home-json-data"'
    i = text.find(marker)
    if i == -1:
        sys.exit("Could not find library data. Are your cookies valid / logged in?")
    start = text.find(">", i) + 1
    end = text.find("</script>", start)
    data = json.loads(text[start:end].strip())
    keys = data.get("gamekeys", [])
    if not keys:
        sys.exit("No purchases found for this account.")
    return keys


def iter_torrents(session, key):
    """Yield (bundle, item, platform, filename, torrent_url) for one order."""
    r = session.get(
        ORDER_URL.format(key=key),
        headers={"content-type": "application/json"},
    )
    if r.status_code != 200:
        print(
            "  ! order {} returned HTTP {}".format(key, r.status_code), file=sys.stderr
        )
        return
    order = r.json()
    bundle = clean_name(order.get("product", {}).get("human_name", key))
    for product in order.get("subproducts", []):
        item = clean_name(product.get("human_name", "item"))
        for dl in product.get("downloads", []):
            platform = (dl.get("platform") or "unknown").lower()
            for struct in dl.get("download_struct", []):
                url = struct.get("url", {})
                torrent = url.get("bittorrent")
                if not torrent:
                    continue  # Steam keys / HTTP-only entries have no torrent
                web = url.get("web", "")
                fname = (web.split("?")[0].split("/")[-1]) or "file"
                fmt = (struct.get("name") or "").strip()  # e.g. "EPUB", "PDF"
                yield bundle, item, platform, fmt, fname, torrent


def main():
    ap = argparse.ArgumentParser(description="Harvest Humble Bundle .torrent files.")
    ap.add_argument("--cookie-file", help="Netscape-format cookies.txt")
    ap.add_argument("--session-cookie", help="Value of the _simpleauth_sess cookie")
    ap.add_argument("--out", default="HumbleTorrents", help="Output directory")
    ap.add_argument(
        "--platform",
        nargs="*",
        default=None,
        help="Only these platforms (e.g. ebook audio video windows mac linux)",
    )
    ap.add_argument(
        "--format",
        nargs="*",
        default=None,
        dest="formats",
        help="Only these formats, by label or extension (e.g. epub pdf mobi)",
    )
    ap.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="Seconds to wait between requests (be polite)",
    )
    ap.add_argument(
        "--list-only",
        action="store_true",
        help="Print torrent URLs to stdout instead of downloading",
    )
    args = ap.parse_args()

    plats = set(p.lower() for p in args.platform) if args.platform else None
    fmts = set(f.lower().lstrip(".") for f in args.formats) if args.formats else None
    session = build_session(args.cookie_file, args.session_cookie)

    print("Fetching library...", file=sys.stderr)
    keys = get_gamekeys(session)
    print("Found {} orders.".format(len(keys)), file=sys.stderr)

    grabbed = skipped = failed = 0
    for n, key in enumerate(keys, 1):
        print("[{}/{}] order {}".format(n, len(keys), key), file=sys.stderr)
        for bundle, item, platform, fmt, fname, torrent in iter_torrents(session, key):
            if plats and platform not in plats:
                continue
            ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
            if fmts and fmt.lower() not in fmts and ext not in fmts:
                continue

            if args.list_only:
                print(torrent)
                grabbed += 1
                continue

            # Keep the real filename (including its format extension) and put
            # each platform in its own subfolder. This way the multiple formats
            # of one item (EPUB + PDF, both platform "ebook") stay separate by
            # extension, and the multiple OS builds of one game (often the same
            # "game.zip" for windows/mac/linux) stay separate by subfolder.
            folder = os.path.join(args.out, bundle, item, platform)
            os.makedirs(folder, exist_ok=True)
            dest = os.path.join(folder, fname + ".torrent")
            if os.path.exists(dest):
                skipped += 1
                continue
            try:
                tr = session.get(torrent, timeout=60)
                if tr.status_code != 200 or not tr.content:
                    failed += 1
                    print(
                        "    ! HTTP {} for {}".format(tr.status_code, fname),
                        file=sys.stderr,
                    )
                    continue
                with open(dest, "wb") as fh:
                    fh.write(tr.content)
                grabbed += 1
                print(
                    "    + {}".format(os.path.relpath(dest, args.out)), file=sys.stderr
                )
            except Exception as e:
                failed += 1
                print("    ! {}: {}".format(fname, e), file=sys.stderr)
            time.sleep(args.delay)
        time.sleep(args.delay)

    print(
        "\nDone. {} torrents, {} skipped (already had), {} failed.".format(
            grabbed, skipped, failed
        ),
        file=sys.stderr,
    )
    if not args.list_only:
        print(
            "Load '{}' into qBittorrent/Transmission to start the transfers.".format(
                args.out
            ),
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
