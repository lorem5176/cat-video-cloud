#!/usr/bin/env python3
"""
Cloud-friendly port of AutoCompoBuilder.jsx (After Effects) using FFmpeg.

Expected folder layout (next to this script, or pass --root):
    Audio/            -> random audio track (sets the video length)
    Assets/Hooks/     -> 1 random clip (always first)
    Assets/Cats/      -> N random clips (right after Hook)
    Assets/Eye/       -> 1 random clip (right after Cats)
    Assets/Sad/       -> fills the remaining time until the audio ends

Same rules as the AE script:
  - Clips in Cats/Sad longer than MAX_CLIP_DURATION are split at the midpoint,
    second half mirrored. Hook and Eye are never split.
  - 1-2 random whole clips (not the auto-mirrored halves) are mirrored.
  - Output is cut to the audio length.
  - Frame 0 is replaced by a random frame from a random Cats clip (thumbnail).

Usage:
    python cat_video_maker.py --count 10
    python cat_video_maker.py --count 50 --workers 4 --out Compo
"""
import argparse
import json
import os
import random
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# ================= CONFIGURABLE VARIABLES =================
MIN_CATS_CLIPS = 3
MAX_CATS_CLIPS = 6
MIN_MIRRORED_CLIPS = 1
MAX_MIRRORED_CLIPS = 2
MAX_CLIP_DURATION = 3        # seconds - split clips longer than this
COMP_WIDTH = 1080
COMP_HEIGHT = 1920
COMP_FRAMERATE = 30
MAX_SAD_ITERATIONS = 200     # safety cap
CRF = 20                     # lower = better quality / bigger file
PRESET = "veryfast"          # slower presets = smaller files, more CPU
# After Effects keeps each clip's own sound and mixes it with the music track.
# 1 = do the same (default), 0 = music only.  Set via env var CLIP_AUDIO.
CLIP_AUDIO = os.environ.get("CLIP_AUDIO", "1") != "0"
# ==========================================================

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".m4v", ".webm", ".avi"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}

_dur_cache = {}


def list_files(folder, exts):
    files = sorted(p for p in Path(folder).iterdir() if p.suffix.lower() in exts)
    if not files:
        raise SystemExit(f"No usable files found in '{folder}'")
    return files


def duration(path):
    if path not in _dur_cache:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, check=True).stdout
        _dur_cache[path] = float(json.loads(out)["format"]["duration"])
    return _dur_cache[path]


_audio_cache = {}
_audio_lock = threading.Lock()
_print_lock = threading.Lock()
_rng_lock = threading.Lock()


def has_audio(path):
    with _audio_lock:
        if path in _audio_cache:
            return _audio_cache[path]
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True).stdout.strip()
    val = bool(out)
    with _audio_lock:
        _audio_cache[path] = val
    return val


def _fmt_duration(seconds):
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def format_progress(label, done, total, start_time, detail=""):
    """Format a single-line ASCII/Unicode progress bar suitable for CI logs."""
    width = 25
    ratio = done / total if total else 1.0
    filled = int(round(width * ratio))
    bar = "\u2588" * filled + "\u2591" * (width - filled)
    pct = ratio * 100.0
    elapsed = time.monotonic() - start_time
    eta = (elapsed / done) * (total - done) if done > 0 else 0.0
    msg = (f"[{label}] [{bar}] {pct:5.1f}% ({done}/{total}) "
           f"| elapsed {_fmt_duration(elapsed)} | ETA {_fmt_duration(eta)}")
    if detail:
        msg += f" | {detail}"
    return msg


def describe(plan, name):
    lines = [f"[{name}] music={plan['audio'].name} ({plan['target']:.2f}s)  "
             f"thumbnail=frame of {plan['thumb_clip'].name} @ {plan['thumb_time']:.2f}s"]
    t = 0.0
    for s in plan["segments"]:
        flag = "MIRRORED" + (" (auto, 2nd half)" if s["auto"] else " (random)") if s["mirror"] else ""
        lines.append(f"   {t:6.2f}-{t + s['length']:6.2f}  {s['kind']:<5} {s['path'].name}"
                     f"  src {s['start']:.2f}-{s['start'] + s['length']:.2f}  {flag}")
        t += s["length"]
    return "\n".join(lines)


def add_clip(segments, path, kind, allow_split):
    """Append a clip as one segment, or two if it needs the split+mirror."""
    d = duration(path)
    if allow_split and d > MAX_CLIP_DURATION:
        half = d / 2
        segments.append(dict(path=path, start=0.0, length=half,
                             mirror=False, auto=False, kind=kind))
        segments.append(dict(path=path, start=half, length=d - half,
                             mirror=True, auto=True, kind=kind))
    else:
        segments.append(dict(path=path, start=0.0, length=d,
                             mirror=False, auto=False, kind=kind))
    return d


def plan_video(rng, audio_files, hooks, cats, eyes, sads):
    audio = rng.choice(audio_files)
    target = duration(audio)
    segments, t = [], 0.0

    t += add_clip(segments, rng.choice(hooks), "hook", allow_split=False)

    for _ in range(rng.randint(MIN_CATS_CLIPS, MAX_CATS_CLIPS)):
        t += add_clip(segments, rng.choice(cats), "cats", allow_split=True)

    t += add_clip(segments, rng.choice(eyes), "eye", allow_split=False)

    i = 0
    while t < target and i < MAX_SAD_ITERATIONS:
        t += add_clip(segments, rng.choice(sads), "sad", allow_split=True)
        i += 1

    # Random mirror of 1-2 whole clips (never the auto-mirrored halves)
    pool = [s for s in segments if not s["auto"]]
    n = min(rng.randint(MIN_MIRRORED_CLIPS, MAX_MIRRORED_CLIPS), len(pool))
    for s in rng.sample(pool, n):
        s["mirror"] = True

    # Thumbnail: one random frame from a random Cats clip (stay clear of EOF)
    thumb_clip = rng.choice(cats)
    max_t = max(duration(thumb_clip) - 0.5, 0)
    thumb_time = rng.random() * max_t

    return dict(audio=audio, target=target, segments=segments,
                thumb_clip=thumb_clip, thumb_time=thumb_time)


COVER = (f"fps={COMP_FRAMERATE},"
         f"scale={COMP_WIDTH}:{COMP_HEIGHT}:force_original_aspect_ratio=increase,"
         f"crop={COMP_WIDTH}:{COMP_HEIGHT},setsar=1")


def render(plan, out_path, ffmpeg_threads=None):
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    if ffmpeg_threads:
        cmd += ["-filter_threads", str(ffmpeg_threads),
                "-filter_complex_threads", str(ffmpeg_threads)]
    segs = plan["segments"]

    for s in segs:
        cmd += ["-ss", f"{s['start']:.4f}", "-t", f"{s['length']:.4f}",
                "-i", str(s["path"])]
    n = len(segs)
    cmd += ["-ss", f"{plan['thumb_time']:.4f}", "-t", "1.0",
            "-i", str(plan["thumb_clip"])]
    cmd += ["-i", str(plan["audio"])]
    thumb_idx, audio_idx = n, n + 1

    use_clip_audio = CLIP_AUDIO and any(has_audio(s["path"]) for s in segs)

    parts = []
    for i, s in enumerate(segs):
        flip = ",hflip" if s["mirror"] else ""
        parts.append(f"[{i}:v]{COVER}{flip},setpts=PTS-STARTPTS[v{i}]")
        if use_clip_audio:
            L = f"{s['length']:.4f}"
            if has_audio(s["path"]):
                parts.append(
                    f"[{i}:a:0]aresample=48000,"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"asetpts=PTS-STARTPTS,apad=whole_dur={L},atrim=end={L}[a{i}]")
            else:
                parts.append(f"anullsrc=r=48000:cl=stereo:d={L}[a{i}]")

    if use_clip_audio:
        concat_in = "".join(f"[v{i}][a{i}]" for i in range(n))
        parts.append(f"{concat_in}concat=n={n}:v=1:a=1[base][clipaudio]")
        parts.append(f"[{audio_idx}:a]aresample=48000,"
                     f"aformat=sample_fmts=fltp:channel_layouts=stereo[music]")
        parts.append("[clipaudio][music]amix=inputs=2:duration=longest:normalize=0[aout]")
        audio_map = "[aout]"
    else:
        concat_in = "".join(f"[v{i}]" for i in range(n))
        parts.append(f"{concat_in}concat=n={n}:v=1:a=0[base]")
        audio_map = f"{audio_idx}:a"

    parts.append(f"[{thumb_idx}:v]{COVER},trim=end_frame=1,setpts=PTS-STARTPTS[thumb]")
    parts.append(
        f"[base][thumb]overlay=enable='lt(t,{0.5 / COMP_FRAMERATE:.5f})':eof_action=pass[vout]"
    )

    cmd += ["-filter_complex", ";".join(parts),
            "-map", "[vout]", "-map", audio_map,
            "-t", f"{plan['target']:.4f}", "-shortest",
            "-max_muxing_queue_size", "1024",
            "-c:v", "libx264", "-preset", PRESET, "-crf", str(CRF),
            "-pix_fmt", "yuv420p", "-r", str(COMP_FRAMERATE),
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"]
    if ffmpeg_threads:
        cmd += ["-threads", str(ffmpeg_threads)]
    cmd.append(str(out_path))
    subprocess.run(cmd, check=True, timeout=240)


def next_number(out_dir):
    nums = [int(p.stem) for p in out_dir.glob("*.mp4") if p.stem.isdigit()]
    return max(nums, default=0) + 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".", help="folder containing Audio/ and Assets/")
    ap.add_argument("--out", default="Compo", help="output folder")
    ap.add_argument("--count", type=int, default=1, help="how many videos to make")
    ap.add_argument("--start-num", type=int, default=None, help="starting output video number")
    ap.add_argument("--nums-file", default=None, help="JSON file of exact video numbers to render")
    ap.add_argument("--workers", type=int, default=1, help="videos rendered in parallel")
    ap.add_argument("--seed", type=int, default=None)
    args = ap.parse_args()

    root = Path(args.root)
    audio = list_files(root / "Audio", AUDIO_EXT)
    hooks = list_files(root / "Assets" / "Hooks", VIDEO_EXT)
    cats = list_files(root / "Assets" / "Cats", VIDEO_EXT)
    eyes = list_files(root / "Assets" / "Eye", VIDEO_EXT)
    sads = list_files(root / "Assets" / "Sad", VIDEO_EXT)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)

    # Plan everything up front (cheap), then render in parallel (heavy)
    if args.nums_file:
        nums = json.loads(Path(args.nums_file).read_text(encoding="utf-8"))
    else:
        start = args.start_num if args.start_num is not None else next_number(out_dir)
        nums = [start + k for k in range(args.count)]

    jobs = []
    for num in nums:
        plan = plan_video(rng, audio, hooks, cats, eyes, sads)
        jobs.append((plan, out_dir / f"{num}.mp4"))

    if CLIP_AUDIO:
        for p in {s["path"] for plan, _ in jobs for s in plan["segments"]}:
            has_audio(p)

    # Cap per-process FFmpeg threads when running many parallel workers so CPU/RAM stay bounded
    ffmpeg_threads = 1 if args.workers > 4 else None
    total = len(jobs)
    done_count = 0
    failures = []
    render_start = time.monotonic()

    print(format_progress("Render", 0, total, render_start, f"starting {args.workers} workers"),
          flush=True)

    def run(job):
        nonlocal done_count
        current_plan, path = job
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                render(current_plan, path, ffmpeg_threads=ffmpeg_threads)
                break
            except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
                path.unlink(missing_ok=True)
                if attempt == max_attempts:
                    with _print_lock:
                        failures.append((path.name, str(exc)))
                        print(f"FAILED {path.name} after {max_attempts} attempts: {exc}",
                              flush=True)
                    return
                with _print_lock:
                    print(
                        f"Retrying {path.name} ({attempt}/{max_attempts - 1}) with fresh clips "
                        f"after error: {type(exc).__name__}",
                        flush=True,
                    )
                with _rng_lock:
                    current_plan = plan_video(rng, audio, hooks, cats, eyes, sads)
                if CLIP_AUDIO:
                    for s in current_plan["segments"]:
                        has_audio(s["path"])

        with _print_lock:
            done_count += 1
            print(describe(current_plan, path.name), flush=True)
            print(f"done: {path}", flush=True)
            print(format_progress("Render", done_count, total, render_start, path.name),
                  flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        list(ex.map(run, jobs))
    print(f"Created {done_count}/{total} video(s) in {out_dir}/", flush=True)
    if failures:
        failed_names = ", ".join(name for name, _ in failures)
        raise SystemExit(f"Failed to render {len(failures)} video(s): {failed_names}")


if __name__ == "__main__":
    main()
