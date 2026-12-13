"""Shows the model the actual creative. Videos become a contact sheet of the window that really played."""
from __future__ import annotations

import base64
import hashlib
import subprocess
import tempfile
from pathlib import Path

from . import data

CACHE = Path(tempfile.gettempdir()) / "campaign_agent_frames"


def _ffmpeg(args: list[str], out: Path) -> bytes:
    if not out.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f"{out.stem}.{id(args)}{out.suffix}")
        run = subprocess.run(["ffmpeg", "-v", "error", "-y", *args, str(tmp)], capture_output=True, text=True)
        if run.returncode or not tmp.exists():
            raise RuntimeError(f"ffmpeg failed: {run.stderr[-300:]}")
        tmp.replace(out)
    return out.read_bytes()


def duration(path: Path) -> float:
    run = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, check=True)
    return float(run.stdout.strip())


def stamp(seconds: float) -> str:
    return f"{int(seconds // 60):02d}:{seconds % 60:04.1f}"


def render(media_path: str, start: float | None = None, end: float | None = None, frames: int = 8):
    """Returns (caption, jpeg bytes) pairs for one ad's media."""
    files = [p for p in media_path.split("\n") if p.strip()]
    if not files:
        return []
    result = []
    for i, rel in enumerate(files, 1):
        path = data.DATASET / rel
        key = hashlib.sha1(f"{rel}|{start}|{end}|{frames}".encode()).hexdigest()[:16]
        if path.suffix.lower() == ".mp4":
            total = duration(path)
            lo, hi = max(0.0, start or 0.0), min(total, end if end else total)
            if hi <= lo:
                raise ValueError(f"window {lo}-{hi}s is outside the {total:.1f}s video")
            step = (hi - lo) / frames
            times = [lo + step * (k + 0.5) for k in range(frames)]
            inputs, chains = [], []
            for k, t in enumerate(times):  # one exact seek per frame
                inputs += ["-ss", f"{min(t, total - 0.1):.3f}", "-t", "0.5", "-i", str(path)]
                chains.append(f"[{k}:v]trim=end_frame=1,setpts=PTS-STARTPTS,scale=270:-2,setsar=1[f{k}]")
            graph = ";".join(chains) + ";" + "".join(f"[f{k}]" for k in range(frames)) + \
                f"concat=n={frames}:v=1:a=0,tile=4x{-(-frames // 4)}:padding=6"
            image = _ffmpeg([*inputs, "-filter_complex", graph, "-frames:v", "1", "-q:v", "4"], CACHE / f"{key}.jpg")
            result.append((f"{Path(rel).name}: {total:.1f}s video, frames left to right then down at "
                           + ", ".join(stamp(t) for t in times), image))
        else:
            width = 420 if len(files) > 1 else 800
            image = _ffmpeg(["-i", str(path), "-vf", f"scale='min({width},iw)':-2", "-frames:v", "1", "-q:v", "4"],
                            CACHE / f"{key}.jpg")
            label = f"card {i} of {len(files)}" if len(files) > 1 else "still image"
            result.append((f"{Path(rel).name}: {label}", image))
    return result


def b64(blob: bytes) -> str:
    return base64.b64encode(blob).decode("ascii")
