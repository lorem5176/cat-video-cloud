#!/usr/bin/env python3
"""
Cloud job: fetch source files -> render videos -> upload results.

SOURCE_FROM (where clips come from):
    r2      -> Cloudflare R2 bucket
    gdrive  -> Google Drive folder SOURCE_FOLDER (default "CatVideoSources")

Folder layout (same in R2 or Drive):
    Audio/                 audio tracks
    Assets/Hooks/          hook clips
    Assets/Cats/           cats clips
    Assets/Eye/            eye clips
    Assets/Sad/            sad clips

UPLOAD_TO (where finished videos go):
    r2      -> R2 bucket/prefix under R2_DEST_FOLDER (default "new-to-monitize"),
               equally distributed in sorted order across all leaf subfolders
    gdrive  -> Drive folder GDRIVE_FOLDER/<timestamp>/      (default "CatVideos")
    both    -> both of the above

Environment variables:
    GDRIVE_TOKEN                                  (needed if Drive is used for anything)
    R2_ACCOUNT_ID, R2_ACCESS_KEY_ID,
    R2_SECRET_ACCESS_KEY                          (needed if R2 is used)
    R2_BUCKET                                     (optional; defaults to R2_DEST_FOLDER)
    R2_DEST_FOLDER                                (default "new-to-monitize")
    R2_PUBLIC_URL                                 (public base URL for CSV links)
"""
import argparse
import csv
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

from cat_video_maker import format_progress

PREFIXES = ["Audio", "Assets/Hooks", "Assets/Cats", "Assets/Eye", "Assets/Sad"]

_tls = threading.local()
_print_lock = threading.Lock()


def natural_key(text):
    """Sort key ordering embedded numbers numerically and text alphabetically."""
    return [
        (0, int(part), "", "") if part.isdigit() else (1, 0, part.lower(), part)
        for part in re.split(r"(\d+)", text)
        if part
    ]


# ---------------------------------------------------------------- R2 ----
def r2():
    """Return a thread-local R2 S3 client."""
    client = getattr(_tls, "client", None)
    if client is None:
        import boto3
        from botocore.config import Config
        endpoint = os.environ.get("R2_ENDPOINT") or \
            f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com"
        client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
            region_name="auto",
            config=Config(
                retries={"max_attempts": 5, "mode": "standard"},
                max_pool_connections=32,
            ),
        )
        _tls.client = client
    return client


def _has_objects(bucket, prefix=""):
    from botocore.exceptions import ClientError
    try:
        resp = r2().list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1)
        return bool(resp.get("Contents"))
    except ClientError:
        return False


def _detect_prefix_in_bucket(bucket, dest_folder):
    """Check whether dest_folder is nested inside bucket or IS the bucket root."""
    resp = r2().list_objects_v2(Bucket=bucket, Delimiter="/")
    prefixes = [p["Prefix"] for p in resp.get("CommonPrefixes", [])]
    top_files = [
        o["Key"] for o in resp.get("Contents", [])
        if o["Key"] != f"{dest_folder}/"
    ]
    if prefixes == [f"{dest_folder}/"] and not top_files:
        return f"{dest_folder}/"
    return ""


def resolve_r2_destination():
    """Determine (bucket, base_prefix) for R2_DEST_FOLDER (bucket or nested prefix)."""
    dest_folder = os.environ.get("R2_DEST_FOLDER", "new-to-monitize").strip("/")
    env_bucket = os.environ.get("R2_BUCKET", "").strip()

    if env_bucket and env_bucket != dest_folder:
        if _has_objects(env_bucket, dest_folder + "/"):
            return env_bucket, dest_folder + "/"
        if _has_objects(dest_folder, ""):
            return dest_folder, _detect_prefix_in_bucket(dest_folder, dest_folder)
        sys.exit(
            f"Could not find '{dest_folder}' in bucket '{env_bucket}' "
            f"or as bucket '{dest_folder}'."
        )

    bucket = env_bucket or dest_folder
    if not _has_objects(bucket, ""):
        sys.exit(f"R2 bucket '{bucket}' is empty or inaccessible.")
    return bucket, _detect_prefix_in_bucket(bucket, dest_folder)


def find_r2_leaf_folders(bucket, base_prefix):
    """Return natural-sorted relative paths of all deepest (leaf) folders."""
    all_dirs = set()
    paginator = r2().get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=base_prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            rel = key[len(base_prefix):] if base_prefix and key.startswith(base_prefix) else key
            rel = rel.lstrip("/")
            if not rel:
                continue
            if rel.endswith("/"):
                folder = rel.rstrip("/")
            elif "/" in rel:
                folder = rel.rsplit("/", 1)[0]
            else:
                continue
            if not folder:
                continue
            parts = folder.split("/")
            for i in range(1, len(parts) + 1):
                all_dirs.add("/".join(parts[:i]))

    leaf_folders = [
        d for d in all_dirs
        if not any(other.startswith(d + "/") for other in all_dirs)
    ]
    return sorted(leaf_folders, key=natural_key)


def build_distribution_plan(files, leaf_folders, base_prefix):
    """Assign sorted video files equally across sorted leaf folders in contiguous blocks."""
    total_files = len(files)
    num_folders = len(leaf_folders)
    base, rem = divmod(total_files, num_folders)

    uploads = []
    summary = []
    idx = 0
    for i, folder in enumerate(leaf_folders):
        count = base + (1 if i < rem else 0)
        chunk = files[idx:idx + count]
        idx += count
        summary.append((folder, chunk))
        for f in chunk:
            uploads.append((f, f"{base_prefix}{folder}/{f.name}"))
    return uploads, summary


def r2_download_prefix(prefix, workers=20):
    bucket = os.environ["R2_BUCKET"]
    keys = []
    for page in r2().get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=prefix + "/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if not key.endswith("/"):
                keys.append(key)

    def fetch_one(key):
        dest = Path(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        r2().download_file(bucket, key, str(dest))

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(fetch_one, keys))
    print(f"downloaded {len(keys)} file(s) from R2:{prefix}/", flush=True)
    return len(keys)


def upload_to_r2(workers=20):
    files = sorted(Path("Compo").glob("*.mp4"), key=lambda p: natural_key(p.name))
    if not files:
        sys.exit("No rendered .mp4 files found in Compo/")

    bucket, base_prefix = resolve_r2_destination()
    leaf_folders = find_r2_leaf_folders(bucket, base_prefix)
    if not leaf_folders:
        location = f"{bucket}/{base_prefix}" if base_prefix else bucket
        sys.exit(f"No destination subfolders found in R2 at '{location}'")

    uploads, summary = build_distribution_plan(files, leaf_folders, base_prefix)
    location = f"{bucket}/{base_prefix}" if base_prefix else f"{bucket}/"
    print(f"Found {len(leaf_folders)} destination leaf folder(s) in R2 '{location}':", flush=True)
    for folder, chunk in summary:
        if chunk:
            print(f"  {folder}/ <- {len(chunk)} video(s): {chunk[0].name} .. {chunk[-1].name}",
                  flush=True)
        else:
            print(f"  {folder}/ <- 0 video(s)", flush=True)

    total = len(uploads)
    done_count = 0
    upload_start = time.monotonic()
    print(format_progress("Upload", 0, total, upload_start, f"starting {workers} workers"),
          flush=True)

    def upload_one(item):
        nonlocal done_count
        local_path, key = item
        r2().upload_file(str(local_path), bucket, key, ExtraArgs={"ContentType": "video/mp4"})
        with _print_lock:
            done_count += 1
            print(format_progress("Upload", done_count, total, upload_start, key),
                  flush=True)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(upload_one, uploads))
    print(f"Uploaded {total} video(s) across {len(leaf_folders)} R2 folder(s).", flush=True)
    upload_links_csv(bucket, base_prefix, summary)


def upload_links_csv(bucket, base_prefix, summary):
    """Generate and upload a CSV of public video URLs grouped by folder."""
    public_base = os.environ.get(
        "R2_PUBLIC_URL", "https://pub-738257d7040346709a59e9bfe650c89d.r2.dev"
    ).rstrip("/")
    csv_name = os.environ.get("R2_CSV_NAME") or f"videos_{time.strftime('%Y%m%d-%H%M%S')}.csv"
    csv_path = Path("Compo") / csv_name

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["Link", "Folder"])
        wrote_group = False
        for folder, chunk in summary:
            if not chunk:
                continue
            if wrote_group:
                writer.writerow([])
            for f in chunk:
                key = f"{base_prefix}{folder}/{f.name}"
                url = f"{public_base}/{quote(key, safe='/')}"
                writer.writerow([url, folder])
            wrote_group = True

    csv_key = f"{base_prefix}{csv_name}"
    r2().upload_file(
        str(csv_path), bucket, csv_key,
        ExtraArgs={"ContentType": "text/csv; charset=utf-8"},
    )
    csv_url = f"{public_base}/{quote(csv_key, safe='/')}"
    print(f"Uploaded CSV manifest to R2: {csv_key} ({csv_url})", flush=True)


# ------------------------------------------------------- Google Drive ----
def rclone_env():
    if not shutil.which("rclone"):
        sys.exit("rclone is not installed on this machine")
    token = os.environ.get("GDRIVE_TOKEN")
    if not token:
        sys.exit("GDRIVE_TOKEN secret is missing")
    env = dict(os.environ)
    env.setdefault("RCLONE_CONFIG_GDRIVE_TYPE", "drive")
    env["RCLONE_CONFIG_GDRIVE_TOKEN"] = token
    return env


def gdrive_download_prefix(prefix):
    root = os.environ.get("SOURCE_FOLDER", "CatVideoSources").strip("/")
    Path(prefix).mkdir(parents=True, exist_ok=True)
    subprocess.run(["rclone", "copy", f"gdrive:{root}/{prefix}", prefix,
                    "--drive-skip-gdocs", "--transfers", "4", "-v"],
                   check=True, env=rclone_env(), stdin=subprocess.DEVNULL)
    n = sum(1 for p in Path(prefix).iterdir() if p.is_file())
    print(f"downloaded {n} file(s) from Drive:{root}/{prefix}", flush=True)
    return n


def upload_to_gdrive(stamp):
    folder = os.environ.get("GDRIVE_FOLDER", "CatVideos").strip("/")
    files = list(Path("Compo").glob("*.mp4"))
    print(f"Uploading {len(files)} video(s) to Google Drive ({folder}/{stamp}) ...", flush=True)
    subprocess.run([
        "rclone", "copy", "Compo", f"gdrive:{folder}/{stamp}",
        "--include", "*.mp4",
        "--transfers", "4",
        "--drive-chunk-size", "64M",
        "--drive-upload-cutoff", "64M",
        "--stats", "10s",
        "--stats-one-line",
        "-v",
    ], check=True, env=rclone_env(), stdin=subprocess.DEVNULL)
    print(f"uploaded {len(files)} video(s) to Google Drive: {folder}/{stamp}", flush=True)


# --------------------------------------------------------------- main ----
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=1)
    ap.add_argument("--workers", type=int, default=20)
    args = ap.parse_args()

    source = os.environ.get("SOURCE_FROM", "r2").lower()
    target = os.environ.get("UPLOAD_TO", "r2").lower()
    if source not in ("r2", "gdrive"):
        sys.exit("SOURCE_FROM must be r2 or gdrive")
    if target not in ("r2", "gdrive", "both"):
        sys.exit("UPLOAD_TO must be r2, gdrive or both")

    if source == "r2":
        fetch = lambda p: r2_download_prefix(p, workers=args.workers)
    else:
        fetch = gdrive_download_prefix
    for p in PREFIXES:
        if fetch(p) == 0:
            sys.exit(f"No files found for '{p}' in {source}")

    print(f"Starting rendering for {args.count} videos ({args.workers} workers)...", flush=True)
    subprocess.run([sys.executable, "-u", "cat_video_maker.py",
                    "--count", str(args.count),
                    "--workers", str(args.workers),
                    "--out", "Compo"], check=True)

    print("All videos rendered successfully. Starting upload...", flush=True)
    if target in ("r2", "both"):
        upload_to_r2(workers=args.workers)
    if target in ("gdrive", "both"):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        upload_to_gdrive(stamp)
    print(f"Job completed successfully at {time.strftime('%Y-%m-%d %H:%M:%S')}!", flush=True)


if __name__ == "__main__":
    main()
