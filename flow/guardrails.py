"""Production guardrails: credit breaker, MP4 verify + Lanczos fallback,
16s extend tail-frame dedup (trim=start_frame=1), and 2026-12 `more_vert` bilingual selectors.
"""
from __future__ import annotations

import json
import logging
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from ._exceptions import CreditLimitExceededError, DownloadError

log = logging.getLogger(__name__)

# ── 1. Credit Circuit Breaker ────────────────────────────────────────────────

DEFAULT_MAX_VIDEO_CREDITS = 15
DEFAULT_MAX_UPSCALE_1080P_CREDITS = 0


_NUM_RE = r"\d[\d,]*(?:\.\d+)?"


def _parse_num_ceil(raw: str) -> int:
    return math.ceil(float(raw.replace(",", "")))


def parse_credit_cost(text: str) -> Optional[int]:
    """Extract the quoted credit cost (points to be charged) from CN/EN UI text."""
    if not text:
        return None
    if m := re.search(rf"消耗\s*({_NUM_RE})\s*个?点数", text):
        return _parse_num_ceil(m.group(1))
    cleaned = re.sub(rf"\bbalance\b\s*:?\s*{_NUM_RE}\s*credits?\b", " ", text, flags=re.I)
    m = re.search(rf"\b({_NUM_RE})\s*credits?\s+will\s+be\s+charged\b", cleaned, re.I) or re.search(
        rf"\b(?:use|uses|using|spend|spends|spending|cost|costs|costing|for|requires?)\s*:?\s+({_NUM_RE})\s*credits?\b", cleaned, re.I
    ) or re.search(rf"\b({_NUM_RE})\s*credits?\b", cleaned, re.I)
    return _parse_num_ceil(m.group(1)) if m else None


def has_nonzero_credit_quote(text: str) -> bool:
    """Return True if *text* quotes a non-zero or unparseable credit charge (fail-closed)."""
    if not text:
        return False
    if (cost := parse_credit_cost(text)) is not None:
        return cost > 0
    rest = re.sub(
        r"no\s+credits?\s+(?:will\s+be\s+)?charged|(?:不|无需|无须|不用|不会|不必)(?:消耗|扣除?|使用|花(?:费)?)?\s*(?:点数|积分)|(?<![\d.])0\s*个?\s*(?:点数|积分)",
        " ", text, flags=re.I,
    )
    return bool(re.search(r"消耗|点数|积分|\bcredits?\b", rest, re.I))


def _require_non_neg_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def check_credit_quote(
    quoted_credits: object, *, operation: str = "video",
    max_video_credits: int = DEFAULT_MAX_VIDEO_CREDITS,
    max_upscale_1080p_credits: int = DEFAULT_MAX_UPSCALE_1080P_CREDITS,
) -> int:
    """Validate a credit quote against fail-closed circuit-breaker thresholds."""
    limits = {"video": _require_non_neg_int(max_video_credits, "max_video_credits"), "upscale_1080p": _require_non_neg_int(max_upscale_1080p_credits, "max_upscale_1080p_credits")}
    if operation not in limits:
        raise CreditLimitExceededError(f"Unknown credit operation {operation!r}", operation=str(operation))
    limit = limits[operation]
    if isinstance(quoted_credits, bool) or quoted_credits is None:
        raise CreditLimitExceededError(f"Invalid {operation} quote {quoted_credits!r}", max_credits=limit, operation=operation)
    if isinstance(quoted_credits, int):
        cost = quoted_credits
        if cost < 0:
            raise CreditLimitExceededError(f"Negative {operation} quote {cost}", quoted_credits=cost, max_credits=limit, operation=operation)
    elif isinstance(quoted_credits, str):
        raw = quoted_credits.strip()
        if not raw or any(ord(c) < 32 and c not in "\t\n\r" for c in raw) or re.search(rf"-\s*{_NUM_RE}\s*(?:个?(?:点数|积分)|credits?\b)", raw, re.I):
            raise CreditLimitExceededError(f"Malformed/negative {operation} quote {quoted_credits!r}", max_credits=limit, operation=operation)
        parsed = parse_credit_cost(raw)
        if parsed is not None:
            cost = parsed
        elif operation == "upscale_1080p" and not has_nonzero_credit_quote(raw):
            cost = 0
        else:
            raise CreditLimitExceededError(f"Unparseable {operation} quote {raw!r}", max_credits=limit, operation=operation)
    else:
        raise CreditLimitExceededError(f"Unsupported quote type {type(quoted_credits).__name__}", max_credits=limit, operation=operation)
    if cost > limit:
        raise CreditLimitExceededError(f"Credit circuit breaker tripped for {operation}: {cost}cr > {limit}cr", quoted_credits=cost, max_credits=limit, operation=operation)
    return cost


@dataclass(frozen=True)
class CreditCircuitBreaker:
    """Reusable fail-closed credit guard for video generation and 1080p upscaling."""

    max_video_credits: int = DEFAULT_MAX_VIDEO_CREDITS
    max_upscale_1080p_credits: int = DEFAULT_MAX_UPSCALE_1080P_CREDITS

    def __post_init__(self) -> None:
        _require_non_neg_int(self.max_video_credits, "max_video_credits")
        _require_non_neg_int(self.max_upscale_1080p_credits, "max_upscale_1080p_credits")

    def check_video(self, quoted_credits: object) -> int:
        return check_credit_quote(quoted_credits, operation="video", max_video_credits=self.max_video_credits, max_upscale_1080p_credits=self.max_upscale_1080p_credits)

    def check_upscale_1080p(self, quoted_credits: object) -> int:
        return check_credit_quote(quoted_credits, operation="upscale_1080p", max_video_credits=self.max_video_credits, max_upscale_1080p_credits=self.max_upscale_1080p_credits)


# ── 2. MP4 Header Verification + Local Lanczos 1080p Fallback ───────────────
DEFAULT_MIN_VIDEO_DURATION_S = 0.5


@dataclass(frozen=True)
class MP4VerificationResult:
    valid: bool
    path: Path
    duration_s: float = 0.0
    width: int = 0
    height: int = 0
    nb_frames: int = 0
    reason: str = ""


def _parse_fps(rate: object) -> float:
    if not isinstance(rate, str) or not rate:
        return 0.0
    try:
        n, d = (float(p) for p in rate.split("/", 1)) if "/" in rate else (float(rate), 1.0)
        return n / d if d > 0 and math.isfinite(n / d) and n / d > 0 else 0.0
    except ValueError:
        return 0.0


def verify_full_video_mp4(
    path: str | Path, *, min_duration_s: float = DEFAULT_MIN_VIDEO_DURATION_S,
    min_width: int = 1, min_height: int = 1, min_frames: int = 2,
    ffprobe_bin: str = "ffprobe", timeout_s: float = 30.0,
) -> MP4VerificationResult:
    """Verify an MP4 is playable and full-length (catches Flow 0.04s bad headers)."""
    if min_duration_s <= 0 or not math.isfinite(min_duration_s) or timeout_s <= 0 or not math.isfinite(timeout_s):
        raise ValueError(f"min_duration_s/timeout_s must be positive finite ({min_duration_s!r}, {timeout_s!r})")
    target = Path(path)
    try:
        if not target.is_file():
            return MP4VerificationResult(False, target, reason="file does not exist")
        if target.stat().st_size == 0:
            return MP4VerificationResult(False, target, reason="empty MP4 file")
        with target.open("rb") as fh:
            header = fh.read(32)
    except OSError as exc:
        return MP4VerificationResult(False, target, reason=f"file read error: {exc}")
    if b"ftyp" not in header:
        return MP4VerificationResult(False, target, reason="missing MP4 ftyp box header")
    try:
        proc = subprocess.run([ffprobe_bin, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(target)], capture_output=True, text=True, timeout=timeout_s, check=False)
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()[-1:] or ["non-zero exit"]
            return MP4VerificationResult(False, target, reason=f"ffprobe failed: {err[0]}")
        payload = json.loads(proc.stdout or "{}")
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as exc:
        return MP4VerificationResult(False, target, reason=f"ffprobe error: {exc}")
    video = next((s for s in payload.get("streams", []) if s.get("codec_type") == "video"), None)
    if video is None:
        return MP4VerificationResult(False, target, reason="no video stream found")
    w, h = int(video.get("width") or 0), int(video.get("height") or 0)
    try:
        dur = float(video.get("duration") or payload.get("format", {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        dur = 0.0
    dur = dur if math.isfinite(dur) else 0.0
    raw_f = video.get("nb_frames")
    fps = _parse_fps(video.get("avg_frame_rate")) or _parse_fps(video.get("r_frame_rate"))
    frames = int(raw_f) if isinstance(raw_f, (int, str)) and str(raw_f).isdigit() else (int(round(dur * fps)) if fps > 0 and dur > 0 else 0)
    checks = ((dur < min_duration_s, f"duration {dur:.3f}s < min {min_duration_s:.3f}s"), (w < min_width or h < min_height, f"resolution {w}x{h} < min {min_width}x{min_height}"), (frames < min_frames, f"frame count {frames} < min {min_frames}"))
    for bad, msg in checks:
        if bad:
            return MP4VerificationResult(False, target, dur, w, h, frames, msg)
    return MP4VerificationResult(True, target, dur, w, h, frames)


def _run_ffmpeg(cmd: list[str], timeout_s: float, label: str) -> None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        raise DownloadError(f"{label} failed to run ffmpeg: {exc}") from exc
    if proc.returncode != 0:
        raise DownloadError(f"{label} failed: {(proc.stderr or '')[-300:]}")


def upscale_1080p_lanczos_fallback(
    source_mp4: str | Path, output_mp4: str | Path, *, width: int = 1920, height: int = 1080,
    ffmpeg_bin: str = "ffmpeg", ffprobe_bin: str = "ffprobe", timeout_s: float = 300.0,
    min_duration_s: float = DEFAULT_MIN_VIDEO_DURATION_S,
) -> Path:
    """Upscale *source_mp4* locally to 1080p via ffmpeg Lanczos scaling."""
    src = verify_full_video_mp4(source_mp4, min_duration_s=min_duration_s, ffprobe_bin=ffprobe_bin)
    if not src.valid:
        raise DownloadError(f"Lanczos fallback source invalid ({source_mp4}): {src.reason}")
    dst = Path(output_mp4)
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [ffmpeg_bin, "-y", "-i", str(src.path), "-vf", f"scale={width}:{height}:flags=lanczos", "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(dst)]
    _run_ffmpeg(cmd, timeout_s, "Lanczos 1080p fallback")
    out = verify_full_video_mp4(dst, min_duration_s=min_duration_s, min_width=width, min_height=height, ffprobe_bin=ffprobe_bin)
    if not out.valid:
        raise DownloadError(f"Lanczos fallback output invalid: {out.reason}")
    return dst


def ensure_1080p_or_lanczos_fallback(
    candidate_1080p_mp4: str | Path, source_mp4: str | Path, output_mp4: Optional[str | Path] = None,
    *, min_duration_s: float = DEFAULT_MIN_VIDEO_DURATION_S, width: int = 1920, height: int = 1080,
    ffmpeg_bin: str = "ffmpeg", ffprobe_bin: str = "ffprobe", timeout_s: float = 300.0,
) -> tuple[Path, bool]:
    """Return `(path, used_fallback)`; falls back to Lanczos 1080p if candidate is corrupt."""
    check = verify_full_video_mp4(
        candidate_1080p_mp4, min_duration_s=min_duration_s,
        min_width=width, min_height=height, ffprobe_bin=ffprobe_bin,
    )
    if check.valid:
        return check.path, False
    log.warning("1080p MP4 invalid (%s); falling back to local Lanczos 1080p", check.reason)
    target = Path(output_mp4) if output_mp4 is not None else Path(candidate_1080p_mp4)
    return upscale_1080p_lanczos_fallback(source_mp4, target, width=width, height=height, ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin, timeout_s=timeout_s, min_duration_s=min_duration_s), True


# ── 3. 16s Seamless Extend Tail-Frame Dedup (trim=start_frame=1) ────────────

def build_extend_concat_filter(segment_count: int, *, include_audio: bool = True) -> str:
    """Build ffmpeg filter_complex dropping the overlapping 1st frame of extended segments."""
    if isinstance(segment_count, bool) or not isinstance(segment_count, int) or segment_count < 2:
        raise ValueError(f"segment_count must be an integer >= 2, got {segment_count!r}")
    parts = ["[0:v]setpts=PTS-STARTPTS[v0]"] + (["[0:a]asetpts=PTS-STARTPTS[a0]"] if include_audio else [])
    for i in range(1, segment_count):
        parts.append(f"[{i}:v]trim=start_frame=1,setpts=PTS-STARTPTS[v{i}]")
        if include_audio:
            parts.append(f"[{i}:a]asetpts=PTS-STARTPTS[a{i}]")
    streams = "".join(f"[v{i}][a{i}]" if include_audio else f"[v{i}]" for i in range(segment_count))
    parts.append(f"{streams}concat=n={segment_count}:v=1:a={1 if include_audio else 0}[vout]" + ("[aout]" if include_audio else ""))
    return ";".join(parts)


def _require_segments(segments: Sequence[str | Path]) -> None:
    if len(segments) < 2:
        raise ValueError(f"At least 2 video segments are required, got {len(segments)}")


def build_extend_concat_command(
    segments: Sequence[str | Path], output_mp4: str | Path, *, include_audio: bool = True, ffmpeg_bin: str = "ffmpeg",
) -> list[str]:
    """Build cross-platform ffmpeg command to concat extended segments with tail-frame dedup."""
    _require_segments(segments)
    cmd = [ffmpeg_bin, "-y", *[x for s in segments for x in ("-i", str(s))]]
    cmd.extend(["-filter_complex", build_extend_concat_filter(len(segments), include_audio=include_audio), "-map", "[vout]"])
    if include_audio:
        cmd.extend(["-map", "[aout]", "-c:a", "aac"])
    return cmd + ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output_mp4)]


def concat_extended_videos(
    segments: Sequence[str | Path], output_mp4: str | Path, *, include_audio: bool = True,
    ffmpeg_bin: str = "ffmpeg", ffprobe_bin: str = "ffprobe", timeout_s: float = 300.0, verify_inputs: bool = True,
) -> Path:
    """Concatenate extended Flow video segments, deduplicating overlapping boundary frames."""
    _require_segments(segments)
    if verify_inputs:
        for seg in segments:
            if not (res := verify_full_video_mp4(seg, ffprobe_bin=ffprobe_bin)).valid:
                raise DownloadError(f"Extend segment invalid ({seg}): {res.reason}")
    dst = Path(output_mp4)
    dst.parent.mkdir(parents=True, exist_ok=True)
    _run_ffmpeg(build_extend_concat_command(segments, dst, include_audio=include_audio, ffmpeg_bin=ffmpeg_bin), timeout_s, "ffmpeg extend concat")
    return dst


# ── 4. 2026-12 `more_vert` Bilingual Menu Selector ──────────────────────────

MORE_VERT_ICON_TEXT = "more_vert"
MORE_VERT_ARIA_LABELS = ("更多选项", "更多", "More options", "More actions", "More")
MENU_ACTION_LABELS: dict[str, tuple[str, ...]] = {
    "download": ("下载媒体内容", "下载", "Download media", "Download"),
    "upscale_1080p": ("1080p 高清重塑", "1080p 已高清重塑", "1080p 超分", "1080p Upscaled", "1080p Upscale", "Upscale to 1080p"),
    "upscale_4k": ("4K 高清重塑", "4K 已高清重塑", "4K 超分", "4K Upscaled", "4K Upscale", "Upscale to 4K"),
    "extend": ("延长视频", "延长", "续拍", "Extend video", "Extend"),
    "delete": ("删除", "Delete"),
}


def build_more_vert_trigger_selector() -> str:
    """Build a CSS/Playwright selector matching the 2026-12 `more_vert` menu trigger (CN/EN)."""
    parts = [f"button:has-text('{MORE_VERT_ICON_TEXT}')", f"[role='button']:has-text('{MORE_VERT_ICON_TEXT}')"]
    for label in MORE_VERT_ARIA_LABELS:
        ci = " i" if any(c.isascii() and c.isalpha() for c in label) else ""
        parts.append(f"button[aria-label='{label}'{ci}]")
    return ", ".join(parts)


def get_menu_action_labels(action: str) -> tuple[str, ...]:
    """Return bilingual labels for *action*, or raise ValueError (fail-closed) if unknown."""
    key = action.strip().lower() if isinstance(action, str) else ""
    if key not in MENU_ACTION_LABELS:
        raise ValueError(f"Unknown menu action {action!r}; valid: {sorted(MENU_ACTION_LABELS)}")
    return MENU_ACTION_LABELS[key]


def match_menu_item_text(text: str, action: str) -> bool:
    """Match a bilingual 2026-12 Flow menu item label against *action* (fail-closed)."""
    labels = get_menu_action_labels(action)
    if not isinstance(text, str):
        return False
    norm = re.sub(r"\s+", " ", text).strip()
    if not norm or any(ord(ch) < 32 for ch in norm):
        return False
    low, key = norm.lower(), action.strip().lower()
    if (key == "upscale_1080p" and "4k" in low) or (key == "upscale_4k" and "1080p" in low):
        return False
    if any(lbl.lower() in low for lbl in labels):
        return True
    res_tag = {"upscale_1080p": "1080p", "upscale_4k": "4k"}.get(key)
    return bool(res_tag and res_tag in low and any(k in low for k in ("高清重塑", "超分", "upscal")))


def select_menu_item(items: Sequence[str], action: str) -> Optional[int]:
    """Return the index of the first menu item matching *action*, or None if absent."""
    get_menu_action_labels(action)
    return next((i for i, item in enumerate(items) if match_menu_item_text(item, action)), None)
