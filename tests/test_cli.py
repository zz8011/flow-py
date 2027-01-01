"""Offline CLI & public export compatibility tests."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

import flow
from flow.cli.main import cli


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def isolated_storage(tmp_path: Path):
    storage_root = tmp_path / ".flow-py"
    profile_dir = storage_root / "browser-profile"
    config_file = storage_root / "config.json"
    projects_file = storage_root / "projects.json"

    with patch("flow._storage.STORAGE_ROOT", storage_root), \
         patch("flow._storage.PROFILE_DIR", profile_dir), \
         patch("flow._storage.CONFIG_FILE", config_file), \
         patch("flow._storage.PROJECTS_FILE", projects_file):
        yield storage_root


# ── Public export compatibility ─────────────────────────────────────────────


EXPECTED_PUBLIC_SYMBOLS = {
    "FlowClient", "FlowMusicClient", "FlowAPI", "UIInterceptor", "CapturedCall",
    "GeneratedImage", "VideoJob", "VideoStatus", "Credits", "Workflow",
    "MusicCredits", "SongClip", "StemClip", "ProducerTurn",
    "FlowError", "AuthError", "NotLoggedInError", "GenerationError",
    "CreditLimitExceededError",
    "GenerationTimeout", "PolicyError", "DownloadError", "NoProjectError",
    "UIError", "InvalidArgumentError", "NotFoundError", "FeatureUnavailableError",
    "FlowConfig", "GenerationMode", "GenerationResult", "GenerationStatus",
    "BatchResult", "AspectRatio", "ParsedPrompt", "parse_prompt_file",
    "CAMERA_MOTIONS", "CAMERA_POSITIONS",
    "IMAGE_MODEL_NARWHAL", "IMAGE_MODEL_IMAGEN3",
    "IMAGE_AR_PORTRAIT", "IMAGE_AR_LANDSCAPE", "IMAGE_AR_SQUARE",
    "IMAGE_ROLE_START", "IMAGE_ROLE_END", "IMAGE_ROLE_REFERENCE",
    "VIDEO_MODEL_VEO31_FAST", "VIDEO_MODEL_VEO31_FAST_P",
    "VIDEO_MODEL_VEO31_STD", "VIDEO_MODEL_VEO31_STD_P",
    "VIDEO_MODEL_VEO21_T2V", "VIDEO_MODEL_VEO20_STD",
    "VIDEO_MODEL_VEO31_I2V", "VIDEO_MODEL_VEO31_I2V_P",
    "VIDEO_MODEL_VEO31_I2V_STD", "VIDEO_MODEL_VEO31_I2V_STD_P",
    "VIDEO_MODEL_VEO21_I2V", "VIDEO_MODEL_VEO20_I2V_STD",
    "VIDEO_MODEL_VEO31_SE", "VIDEO_MODEL_VEO31_SE_P",
    "VIDEO_MODEL_VEO31_SE_STD", "VIDEO_MODEL_VEO31_SE_STD_P",
    "VIDEO_MODEL_VEO21_SE",
    "VIDEO_MODEL_VEO31_R2V", "VIDEO_MODEL_VEO31_R2V_P",
    "VIDEO_MODEL_EXTEND_L", "VIDEO_MODEL_EXTEND_P",
    "VIDEO_MODEL_EXTEND_L_STD", "VIDEO_MODEL_EXTEND_P_STD",
    "VIDEO_MODEL_VEO21_EXTEND",
    "VIDEO_MODEL_RESHOOT_L", "VIDEO_MODEL_RESHOOT_P",
    "VIDEO_MODEL_INSERT", "VIDEO_MODEL_INSERT_L", "VIDEO_MODEL_INSERT_P",
    "VIDEO_MODEL_REMOVE", "VIDEO_MODEL_REMOVE_L", "VIDEO_MODEL_REMOVE_P",
    "VIDEO_MODEL_UPSCALER_1080P",
    "VIDEO_AR_LANDSCAPE", "VIDEO_AR_PORTRAIT",
    "VIDEO_RES_1080P", "VIDEO_RES_720P",
    "RESHOOT_FORWARD", "RESHOOT_BACKWARD", "RESHOOT_LEFT", "RESHOOT_RIGHT",
    "RESHOOT_UP", "RESHOOT_DOWN", "RESHOOT_DOLLY_ZOOM_IN", "RESHOOT_DOLLY_ZOOM_OUT",
    "RESHOOT_POS_CENTER", "RESHOOT_POS_LEFT", "RESHOOT_POS_RIGHT",
    "RESHOOT_POS_HIGH", "RESHOOT_POS_LOW", "RESHOOT_POS_CLOSER", "RESHOOT_POS_FURTHER",
    "CAMERA_PRESETS", "MASK_USAGE_TYPE", "create_removal_mask", "encode_mask_b64",
    "DEFAULT_MAX_VIDEO_CREDITS", "DEFAULT_MAX_UPSCALE_1080P_CREDITS",
    "DEFAULT_MIN_VIDEO_DURATION_S", "CreditCircuitBreaker", "check_credit_quote",
    "parse_credit_cost", "has_nonzero_credit_quote", "MP4VerificationResult",
    "verify_full_video_mp4", "upscale_1080p_lanczos_fallback",
    "ensure_1080p_or_lanczos_fallback", "build_extend_concat_filter",
    "build_extend_concat_command", "concat_extended_videos",
    "MORE_VERT_ICON_TEXT", "MORE_VERT_ARIA_LABELS", "MENU_ACTION_LABELS",
    "build_more_vert_trigger_selector", "get_menu_action_labels",
    "match_menu_item_text", "select_menu_item",
    "MODEL_REGISTRY", "__version__",
}


def test_public_exports_complete_and_deduplicated():
    assert len(flow.__all__) == len(set(flow.__all__))
    assert set(flow.__all__) == EXPECTED_PUBLIC_SYMBOLS
    for sym in EXPECTED_PUBLIC_SYMBOLS:
        assert hasattr(flow, sym), f"Missing public symbol: {sym}"

    mask = flow.create_removal_mask(64, 64, [(8, 8, 16, 16)])
    assert len(mask) > 0
    assert isinstance(flow.encode_mask_b64(mask), str)
    assert "veo_3_1_t2v_fast" in flow.MODEL_REGISTRY


def test_flowapi_retired_methods_point_to_flowclient():
    """Retired v0.1.0 direct-generation calls must raise a GenerationError pointing at
    FlowClient instead of a bare AttributeError."""
    api = flow.FlowAPI(browser_manager=None)
    with pytest.raises(flow.GenerationError, match="FlowClient.generate_video"):
        api.generate_video("golden lotus at dawn")
    with pytest.raises(flow.GenerationError, match="FlowClient.generate_image"):
        api.generate_image("golden lotus")
    with pytest.raises(flow.GenerationError, match="FlowClient"):
        api.extend_loop("media-1")
    # Unknown names stay a plain AttributeError; read-only queries and downloads still work
    assert not hasattr(api, "no_such_method")
    assert callable(api.get_credits) and callable(api.download)


# ── Root docs ────────────────────────────────────────────────────────────────


def test_root_docs_only_reference_existing_markdown_files():
    """Removing a root doc (e.g. a duplicate) must not leave dangling references behind."""
    root = Path(__file__).resolve().parents[1]
    docs = sorted(root.glob("*.md"))
    assert {"PATCH.md", "PORTING-BRIEF.md"} <= {d.name for d in docs}  # docs are where we look
    for doc in docs:
        for ref in re.findall(r"\b[A-Z][A-Z0-9-]*\.md\b", doc.read_text(encoding="utf-8")):
            assert (root / ref).is_file(), f"{doc.name} references missing {ref}"


# ── CLI --help & offline validation ─────────────────────────────────────────


def test_root_and_subcommands_help(runner: CliRunner):
    res = runner.invoke(cli, ["--help"])
    assert res.exit_code == 0
    for cmd in (
        "login", "logout", "status", "config", "projects", "use", "workflows",
        "credits", "models", "video", "image", "frames", "extend", "extend-loop",
        "camera", "camera-pos", "insert", "remove", "upscale", "poll",
        "download", "download-all", "batch-images", "batch-videos", "music",
    ):
        assert cmd in res.output

    ver = runner.invoke(cli, ["--version"])
    assert ver.exit_code == 0
    assert "0.1.0" in ver.output

    for sub in ("video", "image", "frames", "extend", "camera", "camera-pos", "insert", "remove", "upscale", "status", "config"):
        sub_res = runner.invoke(cli, [sub, "--help"])
        assert sub_res.exit_code == 0, f"{sub} --help failed: {sub_res.output}"


def test_music_group_and_subcommands_help(runner: CliRunner):
    res = runner.invoke(cli, ["music", "--help"])
    assert res.exit_code == 0
    for sub in (
        "status", "credits", "models", "songs", "sessions",
        "generate", "score", "chat", "lyrics",
        "extend", "cover", "replace", "trim", "stems", "download",
    ):
        assert sub in res.output
        sub_res = runner.invoke(cli, ["music", sub, "--help"])
        assert sub_res.exit_code == 0, f"music {sub} --help failed: {sub_res.output}"


def test_cli_offline_parameter_validation(runner: CliRunner):
    assert runner.invoke(cli, ["video", "test", "--aspect", "square"]).exit_code != 0
    assert runner.invoke(cli, ["video", "test", "--count", "9"]).exit_code != 0
    assert runner.invoke(cli, ["camera", "mid-1", "--motion", "invalid_move"]).exit_code != 0
    assert runner.invoke(cli, ["camera-pos", "mid-1", "--position", "diagonal"]).exit_code != 0
    assert runner.invoke(cli, ["upscale", "mid-1", "-r", "8k"]).exit_code != 0
    assert runner.invoke(cli, ["music", "generate", "jazz", "-f", "ogg"]).exit_code != 0
    assert runner.invoke(cli, ["music", "score", "/nonexistent/video.mp4"]).exit_code != 0
    assert runner.invoke(cli, ["music", "replace", "clip-1", "--start", "10"]).exit_code != 0


def test_cli_offline_config_use_and_status_no_project(runner: CliRunner, isolated_storage: Path):
    status_res = runner.invoke(cli, ["status", "--json"])
    assert status_res.exit_code == 0
    assert '"auth": "no_project"' in status_res.output

    use_res = runner.invoke(cli, ["use", "proj-offline-123"])
    assert use_res.exit_code == 0
    assert "proj-offline-123" in use_res.output

    cfg_res = runner.invoke(cli, ["config"])
    assert cfg_res.exit_code == 0
    assert "proj-offline-123" in cfg_res.output
    assert "https://flow.google.com/project/proj-offline-123" in cfg_res.output


# ── CDP propagation tests ───────────────────────────────────────────────────


def _make_fake_playwright():
    cdp_browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[])], close=AsyncMock())
    ctx = SimpleNamespace(
        pages=[],
        add_init_script=AsyncMock(),
        close=AsyncMock(),
    )
    chromium = SimpleNamespace(
        connect_over_cdp=AsyncMock(return_value=cdp_browser),
        launch_persistent_context=AsyncMock(return_value=ctx),
    )
    pw = SimpleNamespace(chromium=chromium, stop=AsyncMock())
    pw_cm = SimpleNamespace(start=AsyncMock(return_value=pw))
    return pw_cm, chromium, cdp_browser, ctx


def test_projects_cdp_connects_over_cdp_without_launching_browser(
    runner: CliRunner, isolated_storage: Path
):
    """`flow projects --cdp` must connect via CDP and never call launch_persistent_context."""
    profile_dir = isolated_storage / "browser-profile"
    pw_cm, chromium, cdp_browser, _ = _make_fake_playwright()

    with patch("flow._browser.ensure_dirs"), \
         patch("flow._browser.PROFILE_DIR", profile_dir), \
         patch("flow._browser.async_playwright", return_value=pw_cm), \
         patch("flow._rpc.FlowRPC.list_projects", new=AsyncMock(
             return_value=[{"id": "proj-cdp-1", "name": "CDP Project"}]
         )):
        res = runner.invoke(cli, ["projects", "--cdp"])

    assert res.exit_code == 0, res.output
    assert "live project fetch failed" not in res.output
    assert "proj-cdp-1" in res.output
    assert "CDP Project" in res.output
    chromium.connect_over_cdp.assert_awaited_once_with("http://127.0.0.1:9222")
    chromium.launch_persistent_context.assert_not_called()
    cdp_browser.close.assert_awaited_once()


def test_projects_without_cdp_uses_persistent_context(
    runner: CliRunner, isolated_storage: Path
):
    """`flow projects` without `--cdp` keeps launching the persistent profile."""
    profile_dir = isolated_storage / "browser-profile"
    pw_cm, chromium, _, ctx = _make_fake_playwright()

    with patch("flow._browser.ensure_dirs"), \
         patch("flow._browser.PROFILE_DIR", profile_dir), \
         patch("flow._browser.async_playwright", return_value=pw_cm), \
         patch("flow._rpc.FlowRPC.list_projects", new=AsyncMock(
             return_value=[{"id": "proj-local-1", "name": "Local Project"}]
         )):
        res = runner.invoke(cli, ["projects"])

    assert res.exit_code == 0, res.output
    assert "live project fetch failed" not in res.output
    assert "proj-local-1" in res.output
    assert "Local Project" in res.output
    chromium.connect_over_cdp.assert_not_called()
    chromium.launch_persistent_context.assert_awaited_once()
    ctx.close.assert_awaited_once()


def test_p1_4_cost_verifier_default_15cr_blocks_30cr_and_override_allows():
    """P1-4: Default 15cr blocks 30cr Omni edit fail-closed; max_video_credits=30 allows it."""
    from flow._client import _make_cost_verifier

    cfg = {
        "videoModels": [
            {"displayName": "Omni 1.2 Flash", "durationS": 3, "creditCost": 3},
            {"displayName": "Omni 1.2 Flash", "durationS": 10, "creditCost": 30},
        ]
    }
    card_30 = {"cost": 30, "duration_s": 10, "raw": "Omni 1.2 Flash 10s 30 credits"}
    card_3 = {"cost": 3, "duration_s": 3, "raw": "Omni 1.2 Flash 3s 3 credits"}

    default_verifier = _make_cost_verifier(cfg, default_family="Omni 1.2 Flash")
    assert default_verifier(card_3) is True
    assert default_verifier(card_30) is False

    override_verifier = _make_cost_verifier(cfg, default_family="Omni 1.2 Flash", max_video_credits=30)
    assert override_verifier(card_30) is True


@pytest.mark.parametrize(
    "args_builder,client_method",
    [
        (lambda _tp: ["camera", "m1", "--motion", "dolly_in", "--no-wait"], "camera_motion"),
        (lambda _tp: ["camera-pos", "m1", "--position", "closer", "--no-wait"], "camera_position"),
        (lambda _tp: ["insert", "m1", "-t", "lotus", "--no-wait"], "insert_object"),
        (lambda _tp: ["remove", "m1", "-t", "logo", "--no-wait"], "remove_object"),
        (lambda tp: ["batch-videos", str(tp / "prompts.txt")], "generate_video"),
        (lambda tp: ["frames", str(tp / "frame.png"), "--no-wait"], "generate_video"),
    ],
)
def test_p1_4_edit_cli_forwards_max_video_credits(
    runner: CliRunner, tmp_path: Path, args_builder, client_method
):
    """P1-4: Edit/video CLI commands default to 15cr and forward --max-video-credits 30."""
    (tmp_path / "prompts.txt").write_text("lotus blooming\n", encoding="utf-8")
    (tmp_path / "frame.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    fake_job = SimpleNamespace(media_name="media_new_123", status="COMPLETE", fife_url="")
    captured_caps: list[int] = []

    async def _fake_make_client(*_args, **kwargs):
        captured_caps.append(kwargs.get("max_video_credits", flow.DEFAULT_MAX_VIDEO_CREDITS))
        return SimpleNamespace(
            camera_motion=AsyncMock(return_value=fake_job),
            camera_position=AsyncMock(return_value=fake_job),
            insert_object=AsyncMock(return_value=fake_job),
            remove_object=AsyncMock(return_value=fake_job),
            generate_video=AsyncMock(return_value=[fake_job]),
            wait_for_video=AsyncMock(return_value=fake_job),
            close=AsyncMock(),
        )

    base_args = args_builder(tmp_path)
    with patch("flow.cli.main._make_client", side_effect=_fake_make_client):
        res_default = runner.invoke(cli, base_args)
        assert res_default.exit_code == 0, res_default.output

        res_override = runner.invoke(cli, [*base_args, "--max-video-credits", "30"])
        assert res_override.exit_code == 0, res_override.output

    assert captured_caps == [15, 30]


def test_upscale_cli_4k_omits_free_and_1080p_keeps_free(runner: CliRunner):
    """4K upscale CLI output must not claim (FREE); 1080p keeps (FREE)."""
    calls: list[tuple[str, str | None, str]] = []

    async def _fake_upscale(media_id: str, workflow: str | None = None, resolution: str = "1080p"):
        calls.append((media_id, workflow, resolution))
        suffix = "_4k_upsampled" if resolution == "4k" else "_upsampled"
        return SimpleNamespace(media_name=f"{media_id}{suffix}", status="COMPLETE", fife_url="")

    async def _fake_make_client(*_args, **_kwargs):
        return SimpleNamespace(
            upscale_video=AsyncMock(side_effect=_fake_upscale),
            close=AsyncMock(),
        )

    with patch("flow.cli.main._make_client", side_effect=_fake_make_client):
        res_4k = runner.invoke(cli, ["upscale", "14e80295-7fc0-4f70", "-r", "4k", "--no-wait"])
        assert res_4k.exit_code == 0, res_4k.output
        assert "(free)" not in res_4k.output.lower()
        assert "4k" in res_4k.output.lower()

        res_1080 = runner.invoke(cli, ["upscale", "14e80295-7fc0-4f70", "-r", "1080p", "--no-wait"])
        assert res_1080.exit_code == 0, res_1080.output
        assert "(FREE)" in res_1080.output

    assert calls == [
        ("14e80295-7fc0-4f70", None, "4k"),
        ("14e80295-7fc0-4f70", None, "1080p"),
    ]
