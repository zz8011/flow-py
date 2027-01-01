"""Tests for the 4 public production guardrails in flow-py (zero private flow._* imports)."""
from __future__ import annotations

import ast
import math
import subprocess
from pathlib import Path

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

import flow
from flow import (
    CreditCircuitBreaker,
    CreditLimitExceededError,
    DEFAULT_MAX_UPSCALE_1080P_CREDITS,
    DEFAULT_MAX_VIDEO_CREDITS,
    DownloadError,
    GenerationError,
    MORE_VERT_ICON_TEXT,
    build_extend_concat_command,
    build_extend_concat_filter,
    build_more_vert_trigger_selector,
    check_credit_quote,
    concat_extended_videos,
    ensure_1080p_or_lanczos_fallback,
    get_menu_action_labels,
    match_menu_item_text,
    parse_credit_cost,
    select_menu_item,
    upscale_1080p_lanczos_fallback,
    verify_full_video_mp4,
)
from flow.cli.main import cli


def _make_mp4(path: Path, *, duration_s: float = 1.0, width: int = 320, height: int = 180, fps: int = 25) -> Path:
    """Create a real minimal MP4 test clip via ffmpeg."""
    cmd = [
        "ffmpeg", "-y", "-f", "lavfi",
        "-i", f"color=c=blue:s={width}x{height}:r={fps}:d={duration_s}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    assert proc.returncode == 0, proc.stderr
    return path


# ── 1. Credit Circuit Breaker ────────────────────────────────────────────────

def test_credit_breaker_defaults_and_pass_cases():
    assert DEFAULT_MAX_VIDEO_CREDITS == 15
    assert DEFAULT_MAX_UPSCALE_1080P_CREDITS == 0
    breaker = CreditCircuitBreaker()

    assert breaker.check_video(0) == 0
    assert breaker.check_video(5) == 5
    assert breaker.check_video(15) == 15
    assert breaker.check_video("消耗 15 个点数") == 15
    assert breaker.check_video("15 credits will be charged") == 15

    assert breaker.check_upscale_1080p(0) == 0
    assert breaker.check_upscale_1080p("1080p 已高清重塑") == 0
    assert breaker.check_upscale_1080p("1080p Upscaled") == 0
    assert breaker.check_upscale_1080p("1080p 免费（不消耗点数）") == 0
    assert breaker.check_upscale_1080p("1080p Upscaled (no credits will be charged)") == 0

    # Zero cap must not fall back as falsy
    zero_video = CreditCircuitBreaker(max_video_credits=0)
    assert zero_video.check_video(0) == 0
    with pytest.raises(CreditLimitExceededError):
        zero_video.check_video(1)


@pytest.mark.parametrize(
    "bad_quote",
    [
        16, 30, -1, True, False, None, 15.0, float("nan"), float("inf"),
        "", "   ", "\x0015 credits", "消耗 20 个点数", "25 credits will be charged",
        "-5 credits", "消耗 -3 个点数", "no number here",
    ],
)
def test_credit_breaker_video_fail_closed(bad_quote):
    breaker = CreditCircuitBreaker()
    with pytest.raises(CreditLimitExceededError) as exc_info:
        breaker.check_video(bad_quote)
    assert isinstance(exc_info.value, GenerationError)


@pytest.mark.parametrize(
    "bad_quote",
    [
        1, 10, -1, True, False, None, 0.5, float("nan"),
        "", "   ", "1080p 已高清重塑（消耗 10 个点数）", "1080p Upscaled (5 credits)",
        "Try free! Additional credits apply", "消耗 -1 个点数",
    ],
)
def test_credit_breaker_upscale_1080p_fail_closed(bad_quote):
    breaker = CreditCircuitBreaker()
    with pytest.raises(CreditLimitExceededError):
        breaker.check_upscale_1080p(bad_quote)


def test_credit_breaker_invalid_operation_and_config():
    with pytest.raises(CreditLimitExceededError):
        check_credit_quote(5, operation="unknown_op")
    for bad_cap in (-1, True, False, "15", None):
        with pytest.raises(ValueError):
            CreditCircuitBreaker(max_video_credits=bad_cap)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            CreditCircuitBreaker(max_upscale_1080p_credits=bad_cap)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "text,expected_cost,video_ok,upscale_ok",
    [
        ("1,000 credits", 1000, False, False),
        ("1080p Upscaled (1,000 credits)", 1000, False, False),
        ("100.0 credits", 100, False, False),
        ("0.5 credits", 1, True, False),
        ("1,005 credits will be charged", 1005, False, False),
        ("15.5 credits", 16, False, False),
        ("0 credits", 0, True, True),
        ("Free", None, False, True),
    ],
)
def test_credit_breaker_thousands_and_decimal_quotes(text, expected_cost, video_ok, upscale_ok):
    """P1-1: Thousands separators and decimals must never truncate or bypass credit caps."""
    assert parse_credit_cost(text) == expected_cost
    breaker = CreditCircuitBreaker()
    if video_ok:
        assert breaker.check_video(text) == expected_cost
    else:
        with pytest.raises(CreditLimitExceededError):
            breaker.check_video(text)
    if upscale_ok:
        assert breaker.check_upscale_1080p(text) == (expected_cost or 0)
    else:
        with pytest.raises(CreditLimitExceededError):
            breaker.check_upscale_1080p(text)


# ── 2. MP4 Header Verification + Local Lanczos 1080p Fallback ───────────────

def test_verify_full_video_mp4_catches_bad_header_empty_and_truncated(tmp_path: Path):
    # Missing file
    res_missing = verify_full_video_mp4(tmp_path / "missing.mp4")
    assert not res_missing.valid

    # Empty file
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    assert not verify_full_video_mp4(empty).valid

    # HTML / garbage non-MP4
    html = tmp_path / "error.mp4"
    html.write_text("<html>502 Bad Gateway</html>", encoding="utf-8")
    assert not verify_full_video_mp4(html).valid

    # Flow 0.04s bad-header MP4 (1 frame at 25fps)
    bad_004 = _make_mp4(tmp_path / "bad_004s.mp4", duration_s=0.04, fps=25)
    res_004 = verify_full_video_mp4(bad_004)
    assert not res_004.valid
    assert res_004.duration_s < 0.5
    assert "duration" in res_004.reason

    # Valid 1.0s clip
    good = _make_mp4(tmp_path / "good.mp4", duration_s=1.0, width=320, height=180, fps=25)
    res_good = verify_full_video_mp4(good)
    assert res_good.valid
    assert res_good.width == 320 and res_good.height == 180
    assert res_good.duration_s >= 0.9
    assert res_good.nb_frames >= 20

    # Truncated MP4 (header present, payload cut off)
    truncated = tmp_path / "truncated.mp4"
    truncated.write_bytes(good.read_bytes()[:128])
    assert not verify_full_video_mp4(truncated).valid

    # Invalid arguments fail-closed
    with pytest.raises(ValueError):
        verify_full_video_mp4(good, min_duration_s=0)
    with pytest.raises(ValueError):
        verify_full_video_mp4(good, min_duration_s=math.nan)
    with pytest.raises(ValueError):
        verify_full_video_mp4(good, timeout_s=-1)


def test_lanczos_1080p_fallback_on_004s_bad_header(tmp_path: Path):
    src = _make_mp4(tmp_path / "source_720.mp4", duration_s=1.0, width=320, height=180, fps=25)
    bad_1080p = _make_mp4(tmp_path / "flow_bad_004s.mp4", duration_s=0.04, width=1920, height=1080, fps=25)
    recovered = tmp_path / "recovered_1080p.mp4"

    out_path, used_fallback = ensure_1080p_or_lanczos_fallback(bad_1080p, src, recovered)
    assert used_fallback is True
    assert out_path == recovered
    verified = verify_full_video_mp4(recovered, min_width=1920, min_height=1080)
    assert verified.valid
    assert verified.width == 1920 and verified.height == 1080
    assert verified.duration_s >= 0.9

    # Valid candidate does not trigger fallback
    out2, used_fb2 = ensure_1080p_or_lanczos_fallback(recovered, src)
    assert used_fb2 is False
    assert out2 == recovered

    # Corrupt source fails closed
    with pytest.raises(DownloadError):
        upscale_1080p_lanczos_fallback(bad_1080p, tmp_path / "nope.mp4")


def test_ensure_1080p_or_lanczos_fallback_triggers_on_low_res_candidate(tmp_path: Path):
    """P1-2: Valid 1.0s 320x180 candidate must fail 1080p width/height check and trigger Lanczos."""
    low_res = _make_mp4(tmp_path / "low_res_320x180.mp4", duration_s=1.0, width=320, height=180, fps=25)
    out_1080p = tmp_path / "upscaled_1080p.mp4"

    out_path, used_fallback = ensure_1080p_or_lanczos_fallback(low_res, low_res, out_1080p)
    assert used_fallback is True
    assert out_path == out_1080p
    verified = verify_full_video_mp4(out_1080p, min_width=1920, min_height=1080)
    assert verified.valid
    assert verified.width == 1920 and verified.height == 1080


def test_verify_full_video_mp4_reads_only_32_bytes_and_handles_oserror(tmp_path: Path, monkeypatch):
    """P1-3: Header check must read only 32 bytes and fail-closed on OSError/PermissionError."""
    clip = _make_mp4(tmp_path / "clip.mp4", duration_s=1.0, width=160, height=90, fps=25)
    read_sizes: list[int] = []
    real_open = Path.open

    def _forbid_read_bytes(self):
        raise AssertionError("verify_full_video_mp4 must not call Path.read_bytes()")

    def _spy_open(self, mode="r", *args, **kwargs):
        fh = real_open(self, mode, *args, **kwargs)
        if "b" in mode and self == clip:
            real_read = fh.read

            class _LimitedReader:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    fh.close()

                def read(self, size=-1):
                    read_sizes.append(size)
                    return real_read(size)

            return _LimitedReader()
        return fh

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)
    monkeypatch.setattr(Path, "open", _spy_open)
    assert verify_full_video_mp4(clip).valid
    assert read_sizes == [32]

    def _deny_open(self, *args, **kwargs):
        raise PermissionError("permission denied")

    monkeypatch.setattr(Path, "open", _deny_open)
    res = verify_full_video_mp4(clip)
    assert not res.valid
    assert "file read error" in res.reason


# ── 3. 16s Seamless Extend Tail-Frame Dedup (trim=start_frame=1) ────────────

def test_extend_concat_filter_and_command_boundaries():
    flt2 = build_extend_concat_filter(2, include_audio=True)
    assert "[0:v]setpts=PTS-STARTPTS[v0]" in flt2
    assert "[1:v]trim=start_frame=1,setpts=PTS-STARTPTS[v1]" in flt2
    assert "concat=n=2:v=1:a=1[vout][aout]" in flt2

    flt3 = build_extend_concat_filter(3, include_audio=False)
    assert "[1:v]trim=start_frame=1,setpts=PTS-STARTPTS[v1]" in flt3
    assert "[2:v]trim=start_frame=1,setpts=PTS-STARTPTS[v2]" in flt3
    assert "concat=n=3:v=1:a=0[vout]" in flt3

    cmd = build_extend_concat_command(["seg1.mp4", "seg2.mp4"], "out16s.mp4", include_audio=False)
    assert cmd[0] == "ffmpeg"
    assert "-filter_complex" in cmd
    assert "trim=start_frame=1,setpts=PTS-STARTPTS" in cmd[cmd.index("-filter_complex") + 1]

    for bad_n in (0, 1, -2, True, False):
        with pytest.raises(ValueError):
            build_extend_concat_filter(bad_n)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        build_extend_concat_command(["only_one.mp4"], "out.mp4")


def test_concat_extended_videos_dedups_boundary_frame(tmp_path: Path):
    seg1 = _make_mp4(tmp_path / "seg1.mp4", duration_s=1.0, width=160, height=90, fps=25)
    seg2 = _make_mp4(tmp_path / "seg2.mp4", duration_s=1.0, width=160, height=90, fps=25)
    out = tmp_path / "stitched.mp4"

    result = concat_extended_videos([seg1, seg2], out, include_audio=False)
    assert result == out
    v = verify_full_video_mp4(out)
    assert v.valid
    # 25 + 25 - 1 overlapping boundary frame = 49 frames
    assert v.nb_frames == 49

    # Bad 0.04s segment fails closed
    bad = _make_mp4(tmp_path / "bad.mp4", duration_s=0.04, width=160, height=90, fps=25)
    with pytest.raises(DownloadError):
        concat_extended_videos([seg1, bad], tmp_path / "fail.mp4", include_audio=False)


# ── 4. 2026-12 `more_vert` Bilingual Menu Selector ──────────────────────────

def test_more_vert_bilingual_selector_and_matcher():
    sel = build_more_vert_trigger_selector()
    assert MORE_VERT_ICON_TEXT in sel
    assert "更多选项" in sel
    assert "More options" in sel

    assert match_menu_item_text("下载媒体内容", "download")
    assert match_menu_item_text("Download media", "download")
    assert match_menu_item_text("1080p 已高清重塑", "upscale_1080p")
    assert match_menu_item_text("1080p Upscaled", "upscale_1080p")
    assert match_menu_item_text("1080p 超分", "upscale_1080p")
    assert match_menu_item_text("4K 高清重塑（消耗 50 个点数）", "upscale_4k")
    assert match_menu_item_text("4K Upscaled (50 credits)", "upscale_4k")
    assert match_menu_item_text("延长视频", "extend")
    assert match_menu_item_text("续拍", "extend")
    assert match_menu_item_text("Extend video", "extend")

    # Cross-resolution isolation & malformed text fail-closed
    assert not match_menu_item_text("4K Upscaled", "upscale_1080p")
    assert not match_menu_item_text("1080p Upscaled", "upscale_4k")
    assert not match_menu_item_text("", "download")
    assert not match_menu_item_text("   ", "download")
    assert not match_menu_item_text("Download\x00", "download")

    items = ["分享 / Share", "1080p 已高清重塑", "4K Upscaled", "延长视频"]
    assert select_menu_item(items, "upscale_1080p") == 1
    assert select_menu_item(items, "upscale_4k") == 2
    assert select_menu_item(items, "extend") == 3
    assert select_menu_item(items, "delete") is None

    # Unknown action fails closed
    for unknown in ("", "   ", "export_gif", "download\x00"):
        with pytest.raises(ValueError):
            get_menu_action_labels(unknown)
        with pytest.raises(ValueError):
            match_menu_item_text("Download", unknown)
        with pytest.raises(ValueError):
            select_menu_item(items, unknown)


# ── 5. CLI Wiring ────────────────────────────────────────────────────────────

def test_cli_guardrails_commands_and_options(tmp_path: Path):
    runner = CliRunner()
    for subcmd in ("video", "extend", "extend-loop", "camera", "camera-pos", "insert", "remove", "batch-videos", "frames"):
        assert "--max-video-credits" in runner.invoke(cli, [subcmd, "--help"]).output, subcmd
    up_help = runner.invoke(cli, ["upscale", "--help"]).output
    assert "--max-upscale-1080p-credits" in up_help
    assert "--fallback-source" in up_help

    src = _make_mp4(tmp_path / "cli_src.mp4", duration_s=1.0, width=160, height=90, fps=25)
    bad = _make_mp4(tmp_path / "cli_bad.mp4", duration_s=0.04, width=160, height=90, fps=25)
    out_fb = tmp_path / "cli_fb_1080p.mp4"

    assert runner.invoke(cli, ["verify-mp4", str(src)]).exit_code == 0
    assert runner.invoke(cli, ["verify-mp4", str(bad)]).exit_code != 0

    fb_res = runner.invoke(cli, ["verify-mp4", str(bad), "--fallback-source", str(src), "-o", str(out_fb)])
    assert fb_res.exit_code == 0, fb_res.output
    assert verify_full_video_mp4(out_fb, min_width=1920, min_height=1080).valid

    seg2 = _make_mp4(tmp_path / "cli_seg2.mp4", duration_s=1.0, width=160, height=90, fps=25)
    stitched = tmp_path / "cli_stitched.mp4"
    cat_res = runner.invoke(cli, ["concat-extend", str(src), str(seg2), "-o", str(stitched), "--no-audio"])
    assert cat_res.exit_code == 0, cat_res.output
    assert verify_full_video_mp4(stitched).nb_frames == 49


# ── 6. Static Architecture & Hygiene Guard ───────────────────────────────────

def test_static_no_private_flow_imports_no_powershell_and_subprocess_timeouts():
    root = Path(__file__).resolve().parent.parent
    checked_files = [root / "tests" / "test_guardrails.py", root / "flow" / "guardrails.py"]
    for path in checked_files:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("flow._"), f"Private import {alias.name} in {path}"
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                assert not node.module.startswith("flow._"), f"Private import {node.module} in {path}"

    guardrails_src = (root / "flow" / "guardrails.py").read_text(encoding="utf-8")
    assert "powershell" not in guardrails_src.lower()
    assert "win32_process" not in guardrails_src.lower()

    # Every subprocess.run call in flow/guardrails.py must pass timeout=
    g_tree = ast.parse(guardrails_src)
    run_calls = [
        n for n in ast.walk(g_tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "run"
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "subprocess"
    ]
    assert len(run_calls) >= 2
    for call in run_calls:
        kw_names = {kw.arg for kw in call.keywords}
        assert "timeout" in kw_names, "subprocess.run without timeout="

    # All public guardrail exports in flow.__all__ have no leading underscore
    for sym in flow.__all__:
        if sym != "__version__":
            assert not sym.startswith("_"), f"Private symbol leaked in flow.__all__: {sym}"


# ── 7. 4K Upscale Contract (_4k_upsampled) & 360p Menu Diagnostics ──────────


class _FakeMenuItemNode:
    def __init__(self, text: str):
        self.text = text
        self.clicks = 0

    async def inner_text(self) -> str:
        return self.text

    async def click(self, **_kwargs) -> None:
        self.clicks += 1


class _FakeMenuLocator:
    def __init__(self, items: list[_FakeMenuItemNode]):
        self._items = items

    def filter(self, *, has_text: str = "") -> "_FakeMenuLocator":
        needle = has_text.lower()
        return _FakeMenuLocator([it for it in self._items if needle in it.text.lower()])

    async def count(self) -> int:
        return len(self._items)

    @property
    def first(self) -> "_FakeMenuLocator":
        return _FakeMenuLocator(self._items[:1])

    def nth(self, idx: int) -> "_FakeMenuLocator":
        return _FakeMenuLocator([self._items[idx]])

    async def inner_text(self) -> str:
        return self._items[0].text

    async def click(self, **kwargs) -> None:
        await self._items[0].click(**kwargs)


class _FakeUpscaleEditPage:
    def __init__(self, menu_texts: list[str]):
        self.dl_clicks = 0
        self.menu_items = [_FakeMenuItemNode(t) for t in menu_texts]
        self.listeners: dict[str, list] = {}

    async def goto(self, _url: str, **_kwargs) -> None:
        return None

    def on(self, event: str, fn) -> None:
        self.listeners.setdefault(event, []).append(fn)

    def remove_listener(self, event: str, fn) -> None:
        if event in self.listeners and fn in self.listeners[event]:
            self.listeners[event].remove(fn)

    def locator(self, selector: str):
        if "下载媒体内容" in selector or "Download" in selector:
            dl_node = _FakeMenuItemNode("下载媒体内容")

            async def _click(**_kw):
                self.dl_clicks += 1

            dl_node.click = _click  # type: ignore[method-assign]
            return _FakeMenuLocator([dl_node])
        if selector == ".cdk-overlay-container [role=menuitem]":
            return _FakeMenuLocator(self.menu_items)
        return _FakeMenuLocator([])


def _make_upscale_test_client(
    *,
    media_id: str,
    model_key: str,
    menu_texts: list[str],
    official_4k_cost: int | None,
    url_map: dict[str, str] | None = None,
):
    polled_ids: list[str] = []
    video_models = (
        [{"key": "veo_3_1_upsampler_4k", "creditCost": official_4k_cost}]
        if official_4k_cost is not None
        else []
    )

    async def _get_media_url(mid: str) -> str:
        polled_ids.append(mid)
        if url_map is not None:
            return url_map.get(mid, "")
        return f"https://flow-content.google/video/{mid}.mp4"

    rpc = SimpleNamespace(
        list_project_media=AsyncMock(
            return_value={
                "medias": [
                    {"media_id": media_id, "workflow_id": "wf-1", "model_key": model_key}
                ]
            }
        ),
        get_model_config=AsyncMock(return_value={"videoModels": video_models}),
        get_media_url=AsyncMock(side_effect=_get_media_url),
    )
    page = _FakeUpscaleEditPage(menu_texts)
    bm = SimpleNamespace(page=AsyncMock(return_value=page))
    client = flow.FlowClient(SimpleNamespace(_rpc_client=lambda: rpc), bm, "proj-1")
    return client, page, rpc, polled_ids


@pytest.mark.asyncio
async def test_upscale_video_4k_polls_4k_upsampled_and_never_accepts_1080p_suffix(monkeypatch):
    import asyncio

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    media_id = "14e80295-7fc0-4f70-9b48-188700c4602e"
    client, page, _rpc, polled_ids = _make_upscale_test_client(
        media_id=media_id,
        model_key="macaron_cookie_i2v_8s",
        menu_texts=[
            "270p\nGIF 动画",
            "720p\n原始尺寸",
            "1080p\n已高清重塑",
            "4K\n已高清重塑 · 消耗 50 个点数",
        ],
        official_4k_cost=50,
        url_map={
            f"{media_id}_upsampled": "https://flow-content.google/video/wrong_1080p.mp4",
            f"{media_id}_4k_upsampled": f"https://flow-content.google/video/{media_id}_4k_upsampled.mp4",
        },
    )

    job = await client.upscale_video(media_id, resolution="4k")

    assert job.media_name == f"{media_id}_4k_upsampled"
    assert job.fife_url == f"https://flow-content.google/video/{media_id}_4k_upsampled.mp4"
    assert polled_ids == [f"{media_id}_4k_upsampled"]
    assert f"{media_id}_upsampled" not in polled_ids
    assert [it.clicks for it in page.menu_items] == [0, 0, 0, 1]


@pytest.mark.asyncio
async def test_upscale_video_1080p_keeps_upsampled_suffix(monkeypatch):
    import asyncio

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    media_id = "14e80295-7fc0-4f70-9b48-188700c4602e"
    client, page, rpc, polled_ids = _make_upscale_test_client(
        media_id=media_id,
        model_key="macaron_cookie_i2v_8s",
        menu_texts=[
            "270p\nGIF 动画",
            "720p\n原始尺寸",
            "1080p\n已高清重塑",
            "4K\n已高清重塑 · 消耗 50 个点数",
        ],
        official_4k_cost=50,
    )

    job = await client.upscale_video(media_id, resolution="1080p")

    assert job.media_name == f"{media_id}_upsampled"
    assert polled_ids == [f"{media_id}_upsampled"]
    rpc.get_model_config.assert_not_awaited()
    assert [it.clicks for it in page.menu_items] == [0, 0, 1, 0]


@pytest.mark.asyncio
async def test_upscale_video_4k_cn_quote_verified_and_drift_or_missing_fails_closed(monkeypatch):
    import asyncio

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    media_id = "db80928c-0000-0000-0000-000000000001"

    # Price drift: menu quotes 60 credits vs official 50 -> fail-closed, 0 clicks, 0 polls
    client_drift, page_drift, _rpc_d, polled_d = _make_upscale_test_client(
        media_id=media_id,
        model_key="veo_3_1_t2v_lite_4s",
        menu_texts=["720p\n原始尺寸", "4K\n已高清重塑 · 消耗 60 个点数"],
        official_4k_cost=50,
    )
    with pytest.raises(flow.GenerationError, match="does not match official"):
        await client_drift.upscale_video(media_id, resolution="4k")
    assert all(it.clicks == 0 for it in page_drift.menu_items)
    assert polled_d == []

    # Missing official 4K quote -> fail-closed, 0 clicks, 0 polls
    client_none, page_none, _rpc_n, polled_n = _make_upscale_test_client(
        media_id=media_id,
        model_key="veo_3_1_t2v_lite_4s",
        menu_texts=["720p\n原始尺寸", "4K\n已高清重塑 · 消耗 50 个点数"],
        official_4k_cost=None,
    )
    with pytest.raises(flow.GenerationError, match="does not match official"):
        await client_none.upscale_video(media_id, resolution="4k")
    assert all(it.clicks == 0 for it in page_none.menu_items)
    assert polled_n == []


@pytest.mark.asyncio
async def test_upscale_video_360p_menu_fail_closed_reports_model_key_and_available_items(monkeypatch):
    import asyncio

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    media_id = "76ac62f4-5999-45e9-830d-381565e98241"
    client, page, _rpc, polled_ids = _make_upscale_test_client(
        media_id=media_id,
        model_key="macaron_cookie_i2v_5s_360p",
        menu_texts=[
            "270p\nGIF 动画",
            "360p\n原始尺寸",
            "720p\n已高清重塑",
        ],
        official_4k_cost=50,
    )

    with pytest.raises(flow.GenerationError) as exc_info:
        await client.upscale_video(media_id, resolution="4k")

    msg = str(exc_info.value)
    assert "macaron_cookie_i2v_5s_360p" in msg
    assert "270p GIF 动画" in msg
    assert "360p 原始尺寸" in msg
    assert "720p 已高清重塑" in msg
    assert all(it.clicks == 0 for it in page.menu_items)
    assert polled_ids == []
