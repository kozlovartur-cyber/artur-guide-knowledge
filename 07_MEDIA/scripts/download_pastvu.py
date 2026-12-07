#!/usr/bin/env python3
"""
Download the PastVu records listed in 07_MEDIA/PASTVU_CATALOG.md.
Personal, non-commercial archive only. Keeps source attribution and original
PastVu record IDs. Does not remove watermarks or alter image pixels.
"""
from __future__ import annotations
import argparse, json, re, sys, time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

API = "https://api.pastvu.com/api2"
IMG = "https://img.pastvu.com"
CATALOG = Path("07_MEDIA/PASTVU_CATALOG.md")
OUT = Path("07_MEDIA/images/pastvu")
USER_AGENT = "ArturGuideKnowledge-PersonalArchive/1.0 (non-commercial; PastVu API client)"

def request_json(url: str):
    req = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urlopen(req, timeout=45) as r:
        return json.loads(r.read().decode("utf-8"))

def download(url: str, dest: Path):
    req = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=90) as r:
        data = r.read()
    if not data or len(data) < 1000:
        raise ValueError("Downloaded file is empty or unexpectedly small")
    if not data.startswith(b"\xff\xd8") and not data.startswith(b"\x89PNG") and not data.startswith(b"RIFF"):
        raise ValueError("Response does not look like a JPEG/PNG/WebP image")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return len(data)

def main():
    ap = argparse.ArgumentParser(description="Download PastVu photos listed in the project catalog.")
    ap.add_argument("--original", action="store_true", help="Try original size first; fallback to standard size.")
    ap.add_argument("--delay", type=float, default=1.5, help="Delay between API/image requests in seconds.")
    ap.add_argument("--limit", type=int, default=0, help="Download at most N records (0 = all).")
    args = ap.parse_args()

    if not CATALOG.exists():
        sys.exit(f"Catalog not found: {CATALOG}")
    text = CATALOG.read_text(encoding="utf-8")
    section = "misc"
    records = []
    for line in text.splitlines():
        m = re.match(r"^##\s+\d+\.\s+(.+)$", line)
        if m:
            section = re.sub(r"[^a-zA-Z0-9а-яА-Я_-]+", "_", m.group(1).strip()).strip("_").lower()
        m = re.search(r"PastVu\s*№(\d+)", line)
        if m:
            records.append((int(m.group(1)), section))
    # Preserve order, remove duplicate CIDs.
    seen, unique = set(), []
    for cid, section in records:
        if cid not in seen:
            seen.add(cid); unique.append((cid, section))
    if args.limit:
        unique = unique[:args.limit]

    manifest_path = OUT / "manifest.json"
    manifest = {"source": "PastVu", "purpose": "private personal non-commercial archive",
                "catalog": str(CATALOG), "records": []}
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    existing = {x.get("cid"): x for x in manifest.get("records", [])}

    ok = skipped = failed = 0
    for i, (cid, section) in enumerate(unique, 1):
        try:
            meta = request_json(API + "?" + urlencode({
                "method": "photo.giveForPage",
                "params": json.dumps({"cid": cid}, separators=(",", ":"))
            }))
            if meta.get("code"):
                raise RuntimeError(f"PastVu API: {meta.get('code')}")
            photo = meta.get("result", {}).get("photo")
            if not photo or not photo.get("file"):
                raise RuntimeError("No photo/file field in API response")
            ext = Path(photo["file"]).suffix or ".jpg"
            dest = OUT / section / f"{cid}{ext}"
            if dest.exists():
                skipped += 1
                print(f"[{i}/{len(unique)}] exists {cid}")
                continue
            sizes = ["a", "d"] if args.original else ["d"]
            last_error = None
            size_used = None
            byte_count = 0
            for size in sizes:
                try:
                    byte_count = download(f"{IMG}/{size}/{photo['file']}", dest)
                    size_used = size
                    break
                except Exception as e:
                    last_error = e
                    if dest.exists():
                        dest.unlink()
            if size_used is None:
                raise RuntimeError(str(last_error))
            rec = {
                "cid": cid, "title": photo.get("title"), "date": photo.get("y"),
                "year": photo.get("year"), "year2": photo.get("year2"),
                "author": photo.get("author"), "source": photo.get("source"),
                "pastvu_url": f"https://pastvu.com/p/{cid}",
                "image_file": str(dest).replace("\\", "/"),
                "size": size_used, "bytes": byte_count,
                "location": photo.get("geo") or photo.get("location"),
                "rights_note": "Personal non-commercial use only under PastVu Rules §1.15; verify rights before any other use."
            }
            existing[cid] = rec
            ok += 1
            print(f"[{i}/{len(unique)}] saved {cid} ({byte_count:,} bytes) {photo.get('title','')}")
            time.sleep(max(0.5, args.delay))
        except (HTTPError, URLError, TimeoutError, ValueError, RuntimeError, KeyError) as e:
            failed += 1
            print(f"[{i}/{len(unique)}] FAILED {cid}: {e}", file=sys.stderr)
            time.sleep(max(1.0, args.delay))
    manifest["records"] = sorted(existing.values(), key=lambda x: int(x.get("cid", 0)))
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Finished. saved={ok}, already_present={skipped}, failed={failed}, total_catalog_records={len(unique)}")
    print(f"Images and metadata: {OUT.resolve()}")
    if failed:
        sys.exit(2)

if __name__ == "__main__":
    main()
