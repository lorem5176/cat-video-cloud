#!/usr/bin/env python3
"""
Delete uploaded video files from Cloudflare R2 destination folders while keeping
all folders (e.g. Oppo/Acc_1/, Redmi/Acc_1/) intact for the next run.

Environment variables:
    R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY
    R2_BUCKET       (optional; defaults to R2_DEST_FOLDER)
    R2_DEST_FOLDER  (default "new-to-monitize")
    DELETE_CSV      ("true"/"1" to also delete *.csv manifests at root)
    DRY_RUN         ("true"/"1" to preview deletions without removing anything)
"""
import argparse
import os
import sys
import time
from collections import defaultdict

from cat_video_maker import VIDEO_EXT, format_progress
from r2_job import find_r2_leaf_folders, natural_key, r2, resolve_r2_destination

BATCH_SIZE = 1000


def _is_truthy(val):
    return str(val).strip().lower() in ("1", "true", "yes", "y")


def collect_targets(bucket, base_prefix, leaf_folders, delete_csv):
    """Return (video_keys, csv_keys, existing_keys, folder_counts)."""
    existing_keys = set()
    video_keys = []
    csv_keys = []
    folder_counts = defaultdict(int)
    leaf_set = set(leaf_folders)

    for page in r2().get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=base_prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            existing_keys.add(key)
            if key.endswith("/"):
                continue

            rel = key[len(base_prefix):] if base_prefix and key.startswith(base_prefix) else key
            rel = rel.lstrip("/")
            if "/" not in rel:
                if delete_csv and rel.lower().endswith(".csv"):
                    csv_keys.append(key)
                continue

            folder = rel.rsplit("/", 1)[0]
            ext = os.path.splitext(rel)[1].lower()
            if folder in leaf_set and ext in VIDEO_EXT:
                video_keys.append(key)
                folder_counts[folder] += 1

    video_keys.sort(key=natural_key)
    csv_keys.sort(key=natural_key)
    return video_keys, csv_keys, existing_keys, folder_counts


def ensure_folder_markers(bucket, base_prefix, leaf_folders, existing_keys):
    """Create 0-byte folder marker keys so empty leaf folders remain in R2."""
    created = 0
    for folder in leaf_folders:
        marker = f"{base_prefix}{folder}/"
        if marker not in existing_keys:
            r2().put_object(Bucket=bucket, Key=marker, Body=b"")
            created += 1
    if created:
        print(f"Preserved {created} folder marker(s) so empty folders stay intact.", flush=True)


def delete_keys(bucket, keys):
    """Delete keys from R2 in batches of up to 1000 with progress output."""
    total = len(keys)
    deleted = 0
    start = time.monotonic()
    print(format_progress("Clear", 0, total, start, "starting"), flush=True)

    for i in range(0, total, BATCH_SIZE):
        batch = keys[i:i + BATCH_SIZE]
        resp = r2().delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": k} for k in batch], "Quiet": False},
        )
        errors = resp.get("Errors", [])
        if errors:
            sample = ", ".join(f"{e['Key']} ({e.get('Message', 'error')})" for e in errors[:5])
            sys.exit(f"Failed to delete {len(errors)} object(s): {sample}")
        deleted += len(batch)
        print(format_progress("Clear", deleted, total, start, batch[-1]), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--delete-csv", action="store_true",
                    help="also delete *.csv manifest files at destination root")
    ap.add_argument("--dry-run", action="store_true",
                    help="list what would be deleted without deleting anything")
    args = ap.parse_args()

    delete_csv = args.delete_csv or _is_truthy(os.environ.get("DELETE_CSV", ""))
    dry_run = args.dry_run or _is_truthy(os.environ.get("DRY_RUN", ""))

    bucket, base_prefix = resolve_r2_destination()
    leaf_folders = find_r2_leaf_folders(bucket, base_prefix)
    if not leaf_folders:
        location = f"{bucket}/{base_prefix}" if base_prefix else bucket
        sys.exit(f"No destination subfolders found in R2 at '{location}'")

    video_keys, csv_keys, existing_keys, folder_counts = collect_targets(
        bucket, base_prefix, leaf_folders, delete_csv
    )

    location = f"{bucket}/{base_prefix}" if base_prefix else f"{bucket}/"
    print(f"Scanned {len(leaf_folders)} leaf folder(s) in R2 '{location}':", flush=True)
    for folder in leaf_folders:
        print(f"  {folder}/ : {folder_counts[folder]} video(s)", flush=True)
    if delete_csv:
        print(f"CSV manifest(s) matched: {len(csv_keys)}", flush=True)

    targets = video_keys + csv_keys
    if not targets:
        print("Nothing to delete. All folders are already clear.", flush=True)
        return

    if dry_run:
        print(f"[DRY RUN] Would delete {len(video_keys)} video(s) and {len(csv_keys)} CSV file(s).",
              flush=True)
        return

    ensure_folder_markers(bucket, base_prefix, leaf_folders, existing_keys)
    delete_keys(bucket, targets)
    print(f"Cleared {len(video_keys)} video(s) and {len(csv_keys)} CSV file(s). Folders kept intact.",
          flush=True)


if __name__ == "__main__":
    main()
