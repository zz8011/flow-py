"""Offline unit tests for bilingual AgentUI selectors, price verification, and safety gates."""
from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from flow._client import FlowClient, _make_cost_verifier, verify_upscale_menu_cost
from flow._exceptions import GenerationError
from flow._flow_ui import (
    _CARD_TEXT,
    _EXTRACT_CONTROL_LABEL_JS,
    _FIND_LIVE_APPROVE,
    _HAS_ERROR,
    _LIVE_APPROVE_COLLECT_JS,
    ADD_MEDIA_ARIA_LABELS,
    ADD_TO_PROMPT_LABELS,
    APPROVE_LABELS,
    CONFIRM_ALWAYS_LABELS,
    DOWNLOAD_MEDIA_ARIA_LABELS,
    PROMPT_BOX_SUBMIT_SELECTOR,
    UPSCALE_LABELS,
    UPLOAD_MEDIA_LABELS,
    AgentUI,
    build_add_media_trigger_selector,
    build_aria_selector,
    has_nonzero_credit_quote,
    matches_any_label,
    parse_credit_cost,
    parse_duration_s,
)


# ── Bilingual selector & label helpers ──────────────────────────────────────


def test_bilingual_label_constants_and_aria_selector():
    assert APPROVE_LABELS[0] == "批准" and "Approve" in APPROVE_LABELS
    assert "在提示框中添加素材" in ADD_MEDIA_ARIA_LABELS
    assert any("Add media" in lbl for lbl in ADD_MEDIA_ARIA_LABELS)
    assert "下载媒体内容" in DOWNLOAD_MEDIA_ARIA_LABELS
    assert any("Download" in lbl for lbl in DOWNLOAD_MEDIA_ARIA_LABELS)
    assert "添加到提示" in ADD_TO_PROMPT_LABELS and "Add to prompt" in ADD_TO_PROMPT_LABELS
    assert "高清重塑" in UPSCALE_LABELS and "Upscaled" in UPSCALE_LABELS
    assert "始终" in CONFIRM_ALWAYS_LABELS and "Always" in CONFIRM_ALWAYS_LABELS
    assert "上传媒体" in UPLOAD_MEDIA_LABELS and "Upload media" in UPLOAD_MEDIA_LABELS

    sel = build_aria_selector("button", ADD_MEDIA_ARIA_LABELS)
    assert "button[aria-label='在提示框中添加素材']" in sel
    assert "button[aria-label='Add media to prompt' i]" in sel

    prefixed = build_aria_selector("input", ("搜索资源", "Search assets"), prefix=".cdk-overlay-container ")
    assert ".cdk-overlay-container input[aria-label='搜索资源']" in prefixed
    assert ".cdk-overlay-container input[aria-label='Search assets' i]" in prefixed

    assert matches_any_label("  批准 ", APPROVE_LABELS) is True
    assert matches_any_label("APPROVE", APPROVE_LABELS) is True
    assert matches_any_label("Approved", APPROVE_LABELS, exact=True) is False
    assert matches_any_label("1080p Upscaled", UPSCALE_LABELS, exact=False) is True


# ── Bilingual card & cost parsing ───────────────────────────────────────────


def test_parse_credit_cost_and_duration_bilingual():
    # Chinese confirmation card
    cn = "我将使用 Veo 3.1 - Lite 生成 4 秒视频。\n要消耗 5 个点数，开始生成这 1 个视频吗？"
    assert parse_credit_cost(cn) == 5
    assert parse_duration_s(cn) == 4
    assert AgentUI.parse_card(cn) == {"cost": 5, "duration_s": 4, "raw": cn}

    # English confirmation card
    en = "I'll generate an 8-second video using Veo 3.1 - Fast.\nUse 10 credits to start generating?"
    assert parse_credit_cost(en) == 10
    assert parse_duration_s(en) == 8
    assert AgentUI.parse_card(en) == {"cost": 10, "duration_s": 8, "raw": en}

    # Balance mention before action-qualified cost must pick the action cost
    en_bal = "Balance: 24860 credits. Spend 3 credits to generate a 3s clip?"
    assert parse_credit_cost(en_bal) == 3
    assert parse_duration_s(en_bal) == 3

    # Decade like 1980s must not be mistaken for a video duration
    assert parse_duration_s("1980s retro neon city") is None
    assert parse_duration_s("10 seconds") == 10
    assert parse_duration_s("5 sec") == 5


def test_has_nonzero_credit_quote_fail_closed():
    assert has_nonzero_credit_quote("1080p 已高清重塑") is False
    assert has_nonzero_credit_quote("1080p Upscaled (Free)") is False
    assert has_nonzero_credit_quote("1080p Upscaled (0 credits)") is False
    assert has_nonzero_credit_quote("1080p 消耗 20 个点数") is True
    assert has_nonzero_credit_quote("1080p (20 credits)") is True
    assert has_nonzero_credit_quote("1080p (uses credits)") is True
    assert has_nonzero_credit_quote("1080p 消耗 点数") is True


def test_parse_credit_cost_quotes_charge_not_balance():
    """The quote is the points that will be charged; a balance figure is never the quote."""
    assert parse_credit_cost("Balance: 0 credits. 50 credits will be charged") == 50
    assert parse_credit_cost("Balance 24860 credits. Cost: 20 credits") == 20
    # Balance only, no quote -> None; bare numbers still parse once the balance is dropped
    assert parse_credit_cost("Balance: 24860 credits") is None
    assert parse_credit_cost("Balance: 0 credits\n20 credits") == 20
    assert has_nonzero_credit_quote("Balance: 0 credits. 50 credits will be charged") is True
    # A 4K menu item that shows the balance is verified against the 50-credit quote
    verify_upscale_menu_cost(
        "4K Upscaled\nBalance 24860 credits. Cost: 50 credits", is_4k=True, official_4k_cost=50
    )


def test_has_nonzero_credit_quote_explicit_free():
    for free in (
        "1080p Upscaled — no credits charged",
        "1080p Upscaled — no credits will be charged",
        "1080p Upscaled — No Credits Will Be Charged",
        "1080p 免费高清重塑",
        "1080p 高清重塑（免费，不消耗点数）",
        "1080p 高清重塑（免费，不会消耗点数）",
        "1080p 高清重塑（无需消耗积分）",
        # 点数 / 积分 are charge words too, so their negated and zero forms must stay free
        "1080p 高清重塑（免费，不消耗积分）",
        "1080p 高清重塑（免费，无需点数）",
        "1080p 高清重塑（免费，不扣积分）",
        "1080p 高清重塑（消耗 0 个点数）",
        "1080p 高清重塑（0 点数）",
        "1080p Upscaled (0 credits)",
        # "credits" keeps its word boundary: accredited / discredits are not a charge
        "1080p Upscaled (accredited partner)",
        "1080p Upscaled (discredits ads)",
        "1080p Upscaled (Free)",
    ):
        assert has_nonzero_credit_quote(free) is False, free
    # A free word never overrides an explicit positive quote (fail-closed)
    assert has_nonzero_credit_quote("1080p Upscaled (Free) — 20 credits") is True


@pytest.mark.parametrize(
    "text",
    [
        # The review report's five bypass samples, verbatim: no quoted number, a free
        # word, and a charge word
        "Hands-free mode — credits required",
        "Error-free 4K upscale — costs credits",
        "Try free! Additional credits apply",
        "1080p 免费试用（超出消耗点数）",
        "1080p Upscaled — credits will be charged (free trial)",
        # The same shape in both languages
        "1080p Upscaled (Free trial) — credits apply",
        "1080p Upscaled — FREE preview, credits used for the final render",
        "1080p Upscaled 免费 — credits apply",
        "1080p 免费版（消耗积分）",
        "1080p 高清重塑（免费试用，消耗点数）",
        # A negation clears only the charge word inside it
        "1080p Upscaled — no credits charged for 1080p; credits apply to 4K",
        "1080p 高清重塑（不消耗点数）；4K 需消耗点数",
    ],
)
def test_has_nonzero_credit_quote_free_word_does_not_clear_charge_word(text):
    """免费 / free beside a charge word is an unparseable quote: the 1080p gate must abort."""
    assert has_nonzero_credit_quote(text) is True
    with pytest.raises(GenerationError, match="unexpectedly quotes"):
        verify_upscale_menu_cost(text, is_4k=False)


@pytest.mark.parametrize(
    "text",
    [
        "1080p 高清重塑（20 点数）",
        "1080p 高清重塑（20 积分）",
        "1080p 免费试用（超出 20 点数）",
        "1080p 高清重塑（点数）",
        "1080p 高清重塑（消耗 20）",
        "1080p 高清重塑（10.0 点数）",
        "1080p Upscaled — 积分 20",
        # English quotes keep failing closed the same way
        "1080p Upscaled (20 credits)",
        "1080p Upscaled (uses credits)",
        "1080p Upscaled — credit required",
    ],
)
def test_has_nonzero_credit_quote_bare_points_quote_fails_closed(text):
    """A quote written in 点数 / 积分 without 消耗 is a charge too: the 1080p gate must abort."""
    assert has_nonzero_credit_quote(text) is True
    with pytest.raises(GenerationError, match="unexpectedly quotes"):
        verify_upscale_menu_cost(text, is_4k=False)


def test_parse_duration_s_two_digit_short_form():
    assert parse_duration_s("90s synthwave video") == 90
    assert parse_duration_s("15s clip") == 15
    # Integral seconds keep parsing, with or without a space and next to CJK text
    assert parse_duration_s("城市天际线，3 秒") == 3
    assert parse_duration_s("生成3秒视频") == 3


@pytest.mark.parametrize(
    "text", ["0.3s", "0.13秒", "3.5s", "10.5 秒", "2.5 seconds", "0.5s fade-out"]
)
def test_parse_duration_s_fractional_seconds_fail_closed(text):
    """A decimal second is a timing cue ("0.5s fade-out"), never a video duration."""
    assert parse_duration_s(text) is None


def test_bilingual_cost_verifier_and_upscale_gate():
    cfg = {
        "videoModels": [
            {"displayName": "Veo 3.1 - Lite", "durationS": 4, "creditCost": 5},
            {"displayName": "Omni 1.2 Flash", "durationS": 3, "creditCost": 3},
            {"displayName": "Omni 1.2 Flash", "durationS": 10, "creditCost": 30},
        ]
    }
    verifier = _make_cost_verifier(cfg)

    en_card = AgentUI.parse_card("Generating 4 seconds with Veo 3.1 - Lite. Costs 5 credits.")
    assert verifier(en_card) is True

    bad_en_card = AgentUI.parse_card("Generating 4 seconds with Veo 3.1 - Lite. Costs 50 credits.")
    assert verifier(bad_en_card) is False

    # Upscale 1080p free vs unexpected charge (CN & EN)
    verify_upscale_menu_cost("1080p 已高清重塑", is_4k=False)
    verify_upscale_menu_cost("1080p Upscaled", is_4k=False)
    with pytest.raises(GenerationError):
        verify_upscale_menu_cost("1080p 已高清重塑（消耗 10 个点数）", is_4k=False)
    with pytest.raises(GenerationError):
        verify_upscale_menu_cost("1080p Upscaled (10 credits)", is_4k=False)

    # Upscale 4K must match official cost (including real newline-separated CN menu copy)
    verify_upscale_menu_cost("4K 已高清重塑（消耗 50 个点数）", is_4k=True, official_4k_cost=50)
    verify_upscale_menu_cost("4K\n已高清重塑 · 消耗 50 个点数", is_4k=True, official_4k_cost=50)
    verify_upscale_menu_cost("4K Upscaled (50 credits)", is_4k=True, official_4k_cost=50)
    with pytest.raises(GenerationError):
        verify_upscale_menu_cost("4K\n已高清重塑 · 消耗 60 个点数", is_4k=True, official_4k_cost=50)
    with pytest.raises(GenerationError):
        verify_upscale_menu_cost("4K\n已高清重塑 · 消耗 50 个点数", is_4k=True, official_4k_cost=None)
    with pytest.raises(GenerationError):
        verify_upscale_menu_cost("4K Upscaled (99 credits)", is_4k=True, official_4k_cost=50)
    with pytest.raises(GenerationError):
        verify_upscale_menu_cost("4K Upscaled", is_4k=True, official_4k_cost=50)


# ── generate_video prompt assembly (aspect directive / Omni routing) ────────


def _client_capturing_turns(monkeypatch, *, medias=(), cfg=None) -> tuple[FlowClient, AsyncMock]:
    """Offline FlowClient: every agent turn is captured instead of submitted."""
    rpc = SimpleNamespace(
        get_model_config=AsyncMock(return_value=cfg or {}),
        list_project_media=AsyncMock(return_value={"medias": list(medias)}),
        get_media_url=AsyncMock(return_value="https://lh3.googleusercontent.com/x"),
    )
    bm = SimpleNamespace(page=AsyncMock(return_value=object()))
    client = FlowClient(SimpleNamespace(_rpc_client=lambda: rpc), bm, "proj-1")
    monkeypatch.setattr(
        client,
        "_wait_new_media",
        AsyncMock(return_value={"media_id": "media-1", "workflow_id": ""}),
    )
    run_turn = AsyncMock()
    monkeypatch.setattr(
        "flow._client.AgentUI",
        lambda bm, project_id: SimpleNamespace(
            open_session=AsyncMock(),
            attach_media=AsyncMock(),
            attach_or_upload=AsyncMock(),
            run_turn=run_turn,
        ),
    )
    return client, run_turn


_OMNI_PRICES = {
    "videoModels": [
        {"displayName": "Omni 1.2 Flash", "durationS": 3, "creditCost": 3},
        {"displayName": "Omni 1.2 Flash", "durationS": 10, "creditCost": 30},
    ]
}


@pytest.mark.asyncio
async def test_generate_video_aspect_word_in_prompt_keeps_explicit_aspect(monkeypatch):
    client, run_turn = _client_capturing_turns(monkeypatch)

    await client.generate_video("A sweeping mountain landscape at dawn", aspect="portrait")
    sent = run_turn.await_args.args[1]
    assert "9:16 竖屏" in sent and "16:9" not in sent

    # And the other way round: "portrait" in the prompt must not eat an explicit landscape
    await client.generate_video("portrait painting of a merchant", aspect="landscape")
    assert "16:9 横屏" in run_turn.await_args.args[1]


@pytest.mark.asyncio
async def test_generate_video_decimal_seconds_do_not_route_to_omni(monkeypatch):
    client, run_turn = _client_capturing_turns(monkeypatch)

    for prompt in ("0.3s fade-in from black, city skyline", "0.3秒 淡入，城市天际线"):
        await client.generate_video(prompt)
        sent = run_turn.await_args.args[1]
        assert "Veo 3.1 - Fast" in sent and "Omni" not in sent, prompt

    # An integral 3s (either unit) still routes to Omni 1.2 Flash
    for prompt in ("city skyline in 3s", "城市天际线，3 秒"):
        await client.generate_video(prompt)
        assert "Omni 1.2 Flash" in run_turn.await_args.args[1], prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["0.13秒", "13秒", "23 秒", "13s clip", "23 seconds"])
async def test_generate_video_only_exactly_three_seconds_routes_to_omni(monkeypatch, prompt):
    """Neither branch may read the trailing 3 of a longer or fractional number as 3s."""
    client, run_turn = _client_capturing_turns(monkeypatch)
    await client.generate_video(prompt)
    sent = run_turn.await_args.args[1]
    assert "Omni" not in sent and "Veo 3.1 - Fast" in sent


@pytest.mark.asyncio
async def test_generate_video_fractional_seconds_keep_default_duration_clause(monkeypatch):
    client, run_turn = _client_capturing_turns(monkeypatch)

    # Default I2V (Omni): "0.3s fade-in" is a cue, so the 3s directive must still be written
    await client.generate_video("0.3s fade-in from black, city skyline", start_image="media-img")
    sent = run_turn.await_args.args[1]
    assert "Omni 1.2 Flash" in sent and "时长 3 秒" in sent

    # Veo 3.1 - Lite likewise pins its 4s default when the prompt carries "10.5 秒"
    await client.generate_video("10.5 秒 的长镜头", model="Veo 3.1 - Lite")
    assert "时长 4 秒" in run_turn.await_args.args[1]


@pytest.mark.asyncio
async def test_extend_video_fractional_seconds_fall_back_to_default_3s(monkeypatch):
    """A "0.5s fade-out" cue used to parse as 5s, so the turn was requested at the 5s tier."""
    client, run_turn = _client_capturing_turns(
        monkeypatch, medias=({"media_id": "media-src", "workflow_id": ""},), cfg=_OMNI_PRICES
    )
    await client.extend_video("media-src", prompt="0.5s fade-out")
    args, kwargs = run_turn.await_args
    assert "延长 3 秒" in args[1] and "5 秒" not in args[1]
    # A card that states no duration is pinned to the 3s tier
    assert kwargs["verify_cost"]({"cost": 3, "duration_s": None}) is True
    assert kwargs["verify_cost"]({"cost": 30, "duration_s": None}) is False


# ── JS probes & AgentUI gating ──────────────────────────────────────────────


def test_js_probes_include_bilingual_tokens_and_card_boundaries():
    assert "批准" in _FIND_LIVE_APPROVE and "approve" in _FIND_LIVE_APPROVE
    assert "dimmed" in _FIND_LIVE_APPROVE
    assert "messages-list" in _CARD_TEXT
    assert "点数" in _CARD_TEXT and "credits?" in _CARD_TEXT
    assert "出了点问题" in _HAS_ERROR and "something went wrong" in _HAS_ERROR


class _FakeElement:
    def __init__(self, text: str, cls: str = "", visible: bool = True):
        self.text = text
        self.cls = cls
        self.visible = visible
        self.clicked = False

    async def evaluate(self, _script: str):
        return self.cls

    async def is_visible(self) -> bool:
        return self.visible

    async def click(self, timeout: int = 8000):
        self.clicked = True


class _FakeLocator:
    def __init__(self, items: list[_FakeElement]):
        self._items = items

    async def count(self) -> int:
        return len(self._items)

    def nth(self, i: int) -> _FakeElement:
        return self._items[i]


class _FakePage:
    def __init__(self, by_text: dict[str, list[_FakeElement]]):
        self._by_text = by_text

    def get_by_text(self, text: str, exact: bool = True):
        return _FakeLocator(self._by_text.get(text, []))


@pytest.mark.asyncio
async def test_approve_skips_dimmed_and_supports_english_fallback():
    dimmed_cn = _FakeElement("批准", cls="btn dimmed")
    live_en = _FakeElement("Approve", cls="btn primary")
    page = _FakePage({"批准": [dimmed_cn], "Approve": [live_en]})

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    ok = await ui._approve(page)
    assert ok is True
    assert dimmed_cn.clicked is False
    assert live_en.clicked is True


@pytest.mark.asyncio
async def test_run_turn_refuses_unverified_card_and_approves_verified():
    ui = AgentUI(browser_manager=None, project_id="proj-1")
    ui._find_box = AsyncMock(return_value=object())
    ui._submit = AsyncMock()
    ui._approve = AsyncMock(return_value=True)

    # 1. Unverified quote must NOT call _approve
    ui._wait_card = AsyncMock(return_value="Use 999 credits to generate 8s video?")
    with pytest.raises(GenerationError, match="NOT approving"):
        await ui.run_turn(object(), "gen video", verify_cost=lambda p: p["cost"] == 10, require_card=True)
    ui._approve.assert_not_awaited()

    # 2. Missing card raises when require_card=True, succeeds when require_card=False
    ui._wait_card = AsyncMock(return_value=None)
    with pytest.raises(GenerationError, match="without presenting a confirmation card"):
        await ui.run_turn(object(), "gen video", require_card=True)
    no_card_res = await ui.run_turn(object(), "gen image", require_card=False)
    assert no_card_res["no_card"] is True
    ui._approve.assert_not_awaited()

    # 3. Verified English card approves
    ui._wait_card = AsyncMock(return_value="Use 5 credits to generate 4 seconds video?")
    ok_res = await ui.run_turn(
        object(),
        "gen video",
        verify_cost=lambda p: p["cost"] == 5 and p["duration_s"] == 4,
        require_card=True,
    )
    assert ok_res["cost"] == 5
    assert ok_res["duration_s"] == 4
    assert ok_res["no_card"] is False
    ui._approve.assert_awaited_once()


# ── Asset picker & upload_media state machine (2027-01 Flow Agent UI) ───────


class _FakeFileChooser:
    def __init__(self, state: dict):
        self._state = state

    async def set_files(self, path: str):
        self._state["uploaded_files"].append(path)
        on_upload = self._state.get("on_upload")
        if on_upload:
            on_upload(path)


class _FakeFileChooserCtx:
    def __init__(self, state: dict):
        self._state = state
        self.value = asyncio.Future()
        self.value.set_result(_FakeFileChooser(state))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class _PickerNode:
    def __init__(
        self,
        *,
        visible: bool = True,
        attrs: dict[str, str] | None = None,
        text: str = "",
        on_click=None,
    ):
        self.visible = visible
        self.attrs = dict(attrs or {})
        self.text = text
        self.on_click = on_click
        self.clicks = 0

    async def is_visible(self) -> bool:
        return self.visible

    async def get_attribute(self, name: str):
        return self.attrs.get(name)

    async def inner_text(self) -> str:
        return self.text

    async def click(self, **kwargs):
        self.clicks += 1
        if self.on_click is not None:
            res = self.on_click(**kwargs)
            if hasattr(res, "__await__"):
                await res


class _DynamicLocator:
    def __init__(self, resolver):
        self._resolver = resolver

    def _items(self) -> list[_PickerNode]:
        return list(self._resolver())

    async def count(self) -> int:
        return len(self._items())

    def nth(self, i: int) -> _PickerNode:
        return self._items()[i]

    def _single(self) -> _PickerNode:
        items = self._items()
        if not items:
            raise AssertionError("Locator matched 0 elements")
        return items[0]

    @property
    def first(self) -> "_DynamicLocator":
        return _DynamicLocator(lambda: self._items()[:1])

    @property
    def last(self) -> "_DynamicLocator":
        return _DynamicLocator(lambda: self._items()[-1:])

    async def is_visible(self) -> bool:
        return await self._single().is_visible()

    async def get_attribute(self, name: str):
        return await self._single().get_attribute(name)

    async def inner_text(self) -> str:
        return await self._single().inner_text()

    async def click(self, **kwargs):
        await self._single().click(**kwargs)


class _FakeKeyboard:
    def __init__(self, on_press):
        self._on_press = on_press

    async def press(self, key: str):
        self._on_press(key)


class _FakeFlowPickerPage:
    """Stateful fake modeling the 2027-01 Google Flow Agent UI asset picker DOM."""

    def __init__(
        self,
        *,
        initial_tab: str = "全部",
        backdrop_click_closes: bool = True,
        cookie_bar_open: bool = False,
        unrelated_textarea_visible: bool = False,
        tab_labels: tuple[str, ...] = ("全部", "样式", "图片", "角色", "上传的内容"),
        asset_items: tuple[dict[str, str], ...] = (
            {"src": "mid-default", "text": "ref_default.jpg", "cls": "asset-item asset-item-active"},
        ),
    ):
        self.url = "https://flow.google.com/project/proj-1"
        self.overlay_pane_open = False
        self.backdrop_open = False
        self.add_expanded = False
        self.cookie_bar_open = cookie_bar_open
        self.cookie_bar_dismissals = 0
        self.unrelated_textarea_visible = unrelated_textarea_visible
        self.tab_labels = tab_labels
        self.asset_items = list(asset_items)
        self.active_tab = initial_tab
        self.backdrop_click_closes = backdrop_click_closes
        self.picker_renders_after_click = True
        self.hydrate_after_sleeps = 0
        self.sleep_ticks = 0
        self.rows_after_sleeps = 0
        self.picker_sleep_ticks = 0
        self.chips: list[str] = []
        self.escape_presses = 0
        self.backdrop_clicks = 0
        self.add_trigger_clicks = 0
        self.uploaded_files: list[str] = []
        self.on_upload = None
        self.on_add_to_prompt = None
        self.keyboard = _FakeKeyboard(self._on_key)

    async def advance_sleep(self, _delay: float = 0.0):
        self.sleep_ticks += 1
        if self.overlay_pane_open:
            self.picker_sleep_ticks += 1

    def _on_key(self, key: str):
        if key == "Escape":
            self.escape_presses += 1
            self.overlay_pane_open = False
            self.backdrop_open = False
            self.add_expanded = False
            # Escape intentionally does NOT dismiss #glue-cookie-notification-bar-1.

    def _on_cookie_accept(self, **_kwargs):
        self.cookie_bar_dismissals += 1
        self.cookie_bar_open = False

    def _on_backdrop_click(self, **_kwargs):
        self.backdrop_clicks += 1
        if self.backdrop_click_closes:
            self.overlay_pane_open = False
            self.backdrop_open = False
            self.add_expanded = False

    def _on_add_click(self, **_kwargs):
        if self.cookie_bar_open:
            raise TimeoutError(
                "Locator.click: Timeout 8000ms exceeded — intercepted by #glue-cookie-notification-bar-1"
            )
        if self.backdrop_open:
            raise TimeoutError("Locator.click: Timeout 8000ms exceeded — intercepted by .cdk-overlay-backdrop")
        self.add_trigger_clicks += 1
        # Angular flow-add-menu.C8(): var a = !this.zc()
        self.add_expanded = not self.add_expanded
        if self.add_expanded and self.picker_renders_after_click:
            self.overlay_pane_open = True
            self.backdrop_open = True
            self.picker_sleep_ticks = 0
        else:
            self.overlay_pane_open = False
            self.backdrop_open = False

    def _upload_button_present(self) -> bool:
        return self.overlay_pane_open and self.active_tab in ("全部", "图片", "视频", "上传的内容", "All", "Uploads")

    def _asset_rows_ready(self) -> bool:
        return self.overlay_pane_open and self.picker_sleep_ticks >= self.rows_after_sleeps

    def _overlay_buttons(self) -> list[dict]:
        """Return realistic button descriptors inside `.cdk-overlay-container` when picker is open."""
        if not self.overlay_pane_open:
            return []
        buttons: list[dict] = []
        for name in self.tab_labels:
            def _mk_tab(tab_name):
                def _click(**_kw):
                    self.active_tab = tab_name
                return _click

            buttons.append({
                "classes": {"side-nav-list-item"},
                "role": "tab",
                "icon": None,
                "text": name,
                "child_texts": [name],
                "node": _PickerNode(
                    text=name,
                    attrs={"role": "tab", "aria-selected": "true" if self.active_tab == name else "false"},
                    on_click=_mk_tab(name),
                ),
            })
        if self._asset_rows_ready():
            for item in self.asset_items:
                txt = item.get("text", "")
                cls_str = item.get("cls", "asset-item asset-item-active")
                buttons.append({
                    "classes": set(cls_str.split()),
                    "role": None,
                    "icon": None,
                    "text": txt,
                    "child_texts": [txt] if txt else [],
                    "src": item.get("src", ""),
                    "node": _PickerNode(text=txt, attrs={"class": cls_str}),
                })
        if self._upload_button_present():
            buttons.append({
                "classes": {"sidebar-upload-btn"},
                "role": None,
                "icon": "upload",
                "text": "upload\n上传媒体",
                "child_texts": ["upload", "上传媒体"],
                "node": _PickerNode(text="upload\n上传媒体", attrs={"class": "sidebar-upload-btn"}),
            })
        return buttons

    def _match_overlay_button_selector(self, selector: str) -> list[_PickerNode]:
        """Evaluate CSS button selector clauses (:not, :has(mat-icon), :has-text, :text-is, :has(:text-is))."""
        if not selector.startswith(".cdk-overlay-container button"):
            return []
        candidates = self._overlay_buttons()
        matched: list[_PickerNode] = []
        m_icon = re.search(r":has\(mat-icon:text-is\('([^']+)'\)\)", selector)
        m_has_text = re.search(r":has-text\('([^']+)'\)", selector)
        m_has_text_is = re.search(r":has\(:text-is\('([^']+)'\)\)", selector)
        m_text_is = re.search(r"(?<!mat-icon)(?<!\():text-is\('([^']+)'\)", selector)
        req_class = "sidebar-upload-btn" if "button.sidebar-upload-btn" in selector else None
        for btn in candidates:
            if req_class and req_class not in btn["classes"]:
                continue
            if ":not([role='tab'])" in selector and btn["role"] == "tab":
                continue
            if ":not(.side-nav-list-item)" in selector and "side-nav-list-item" in btn["classes"]:
                continue
            if ":not(.asset-item)" in selector and "asset-item" in btn["classes"]:
                continue
            if m_icon and btn["icon"] != m_icon.group(1):
                continue
            if m_has_text and m_has_text.group(1).lower() not in btn["text"].lower():
                continue
            if m_has_text_is and not any(t == m_has_text_is.group(1) for t in btn["child_texts"]):
                continue
            if m_text_is and btn["text"].strip() != m_text_is.group(1):
                continue
            matched.append(btn["node"])
        return matched

    async def goto(self, url: str, **_kwargs):
        self.url = url
        self.sleep_ticks = 0

    def expect_file_chooser(self, timeout: int = 15_000):
        return _FakeFileChooserCtx({"uploaded_files": self.uploaded_files, "on_upload": self.on_upload})

    def get_by_text(self, text: str, exact: bool = True):
        def resolve():
            if text in ("添加到提示", "Add to prompt") and self.overlay_pane_open:
                return [_PickerNode(text=text, on_click=self.on_add_to_prompt)]
            return []

        return _DynamicLocator(resolve)

    def locator(self, selector: str):
        def resolve():
            if "glue-cookie-notification-bar__accept" in selector:
                if self.cookie_bar_open:
                    return [_PickerNode(text="OK, got it", on_click=self._on_cookie_accept)]
                return []
            if selector == ".cdk-overlay-backdrop":
                if self.backdrop_open:
                    return [_PickerNode(on_click=self._on_backdrop_click)]
                return []
            if selector == ".cdk-overlay-container button.asset-item":
                if not self._asset_rows_ready():
                    return []
                return [
                    _PickerNode(text=item.get("text", ""), attrs={"class": item.get("cls", "asset-item asset-item-active")})
                    for item in self.asset_items
                ]
            if selector.startswith(".cdk-overlay-container button.asset-item:has([src*="):
                if not self._asset_rows_ready():
                    return []
                token = selector.split("'", 2)[1]
                return [
                    _PickerNode(text=item.get("text", ""), attrs={"class": item.get("cls", "asset-item asset-item-active")})
                    for item in self.asset_items
                    if token in item.get("src", "")
                ]
            if ".empty-state" in selector or ".no-results" in selector:
                return []
            if "flow-add-menu-popover-content" in selector:
                if self.overlay_pane_open:
                    return [_PickerNode(text="picker-surface")]
                return []
            if selector.startswith((".cdk-overlay-container button", ".mobile-overlay button", "[role='dialog'] button")) and (
                "sidebar-upload-btn" in selector
                or "mat-icon:text-is(" in selector
                or ":has-text(" in selector
                or ":text-is(" in selector
            ):
                return self._match_overlay_button_selector(selector)
            if (".side-nav-list-item" in selector or "[role='tab']" in selector) and ":not(" not in selector:
                if not self.overlay_pane_open:
                    return []
                return [b["node"] for b in self._overlay_buttons() if b["role"] == "tab"]
            if "在提示框中添加素材" in selector or "add-menu-trigger" in selector:
                if "[aria-expanded='true']" in selector:
                    if self.add_expanded:
                        return [_PickerNode(attrs={"aria-expanded": "true"})]
                    return []
                return [
                    _PickerNode(
                        attrs={
                            "aria-label": "在提示框中添加素材",
                            "aria-expanded": "true" if self.add_expanded else "false",
                        },
                        text="close" if self.add_expanded else "add",
                        on_click=self._on_add_click,
                    )
                ]
            if selector == "textarea":
                return [_PickerNode(visible=self.unrelated_textarea_visible, text="unrelated-textarea")]
            if (
                "flow-creative-agent-prompt-box" in selector
                or "flow-base-prompt-box" in selector
                or "flow-rich-text-editor" in selector
                or "flow-prompt-box" in selector
                or selector in ("[contenteditable='true']", "[role='textbox']")
            ):
                if self.sleep_ticks >= self.hydrate_after_sleeps:
                    return [_PickerNode(visible=True, text="prompt-box-prosemirror")]
                return []
            if "edit_square" in selector:
                return []
            if selector == "flow-ingredient-chip":
                return [_PickerNode() for _ in self.chips]
            if selector.startswith("flow-ingredient-chip img[src*="):
                token = selector.split("'", 2)[1]
                return [_PickerNode() for c in self.chips if token in c]
            if "detail-add-to-prompt-btn" in selector:
                if self.overlay_pane_open:
                    return [_PickerNode(text="添加到提示", on_click=self.on_add_to_prompt)]
                return []
            if "cdk-overlay-pane" in selector:
                return [_PickerNode()] if self.overlay_pane_open else []
            return []

        return _DynamicLocator(resolve)


@pytest.mark.asyncio
async def test_close_overlays_clears_backdropless_pane_and_prevents_toggle_close():
    """Negative test: stale overlay without backdrop + aria-expanded=true must close via Escape."""
    page = _FakeFlowPickerPage()
    # Stale connected overlay pane left open with NO backdrop (old _close_overlays skipped it!)
    page.overlay_pane_open = True
    page.backdrop_open = False
    page.add_expanded = True

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    await ui._open_asset_picker(page)

    assert page.escape_presses >= 1
    assert page.overlay_pane_open is True
    assert page.add_expanded is True


@pytest.mark.asyncio
async def test_open_asset_picker_recovers_when_backdrop_click_does_not_dismiss():
    """Negative test: backdrop intercepting add-menu-trigger must be dismissed via Escape before click."""
    page = _FakeFlowPickerPage(backdrop_click_closes=False)
    page.overlay_pane_open = True
    page.backdrop_open = True
    page.add_expanded = True

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    await ui._open_asset_picker(page)

    assert page.escape_presses >= 1
    assert page.overlay_pane_open is True
    assert page.add_trigger_clicks == 1


@pytest.mark.asyncio
async def test_open_asset_picker_fails_closed_when_surface_never_mounts():
    """Negative test: if clicking add-media trigger never opens a picker surface, fail closed."""
    page = _FakeFlowPickerPage()
    page.picker_renders_after_click = False

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    with pytest.raises(GenerationError, match="Asset picker did not open"):
        await ui._open_asset_picker(page)


@pytest.mark.asyncio
async def test_upload_media_locates_sidebar_upload_btn_and_switches_non_upload_tab(tmp_path, monkeypatch):
    """Negative test: picker opened on non-uploadable tab ('角色') must switch to '全部' and find sidebar-upload-btn."""
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", AsyncMock())
    f1 = tmp_path / "ref_c01a_blue.jpg"
    f1.write_bytes(b"jpg-bytes")

    page = _FakeFlowPickerPage(initial_tab="角色")
    medias: list[dict] = []

    def on_upload(_path: str):
        medias.append({"media_id": "mid-new-1", "workflow_id": "wf-1", "poster_url": "https://flow.google.com/asb/tok1"})
        page.chips.append("mid-new-1")

    page.on_upload = on_upload
    rpc = SimpleNamespace(list_project_media=AsyncMock(side_effect=lambda _pid: {"medias": list(medias)}))

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    attached = await ui.upload_media(page, rpc, str(f1))

    assert attached["media_id"] == "mid-new-1"
    assert page.active_tab == "全部"
    assert len(page.uploaded_files) == 1
    assert page.overlay_pane_open is False
    assert page.backdrop_open is False


@pytest.mark.asyncio
async def test_upload_media_three_consecutive_refs_clean_state_machine(tmp_path, monkeypatch):
    """Regression test: 3 consecutive -r uploads succeed without overlay residue or picker timeout."""
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", AsyncMock())
    files = []
    for idx in range(1, 4):
        fp = tmp_path / f"ref_{idx}.jpg"
        fp.write_bytes(f"img-{idx}".encode())
        files.append(fp)

    page = _FakeFlowPickerPage(initial_tab="全部")
    medias: list[dict] = []
    seq = {"n": 0}

    def on_upload(_path: str):
        seq["n"] += 1
        mid = f"mid-{seq['n']}"
        medias.append({"media_id": mid, "workflow_id": f"wf-{seq['n']}", "poster_url": f"https://flow.google.com/asb/tok-{seq['n']}"})
        page.chips.append(mid)
        # Simulate upload #1 leaving a stale backdrop-less overlay pane behind
        if seq["n"] == 1:
            page.overlay_pane_open = True
            page.backdrop_open = False
            page.add_expanded = True
        # Simulate upload #2 switching category tab to non-uploadable '样式'
        if seq["n"] == 2:
            page.active_tab = "样式"

    page.on_upload = on_upload
    rpc = SimpleNamespace(list_project_media=AsyncMock(side_effect=lambda _pid: {"medias": list(medias)}))

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    results = []
    for fp in files:
        results.append(await ui.upload_media(page, rpc, str(fp)))

    assert [r["media_id"] for r in results] == ["mid-1", "mid-2", "mid-3"]
    assert len(page.uploaded_files) == 3
    assert page.overlay_pane_open is False
    assert page.backdrop_open is False


@pytest.mark.asyncio
async def test_open_session_waits_for_async_spa_hydration_without_edit_square(monkeypatch):
    """Negative test: new Flow Agent UI hydrates only after real sleep polls (kills single-_find_box mutant)."""
    page = _FakeFlowPickerPage()
    page.hydrate_after_sleeps = 3  # Editor stays absent until 3 polling sleeps elapse
    sleep_mock = AsyncMock(side_effect=page.advance_sleep)
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", sleep_mock)

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    ui._ensure_confirm_always = AsyncMock()
    # Prove a single _find_box() with 0 sleeps cannot observe the editor yet
    await page.goto(ui.project_url)
    assert await ui._find_box(page) is None

    box = await ui.open_session(page)

    assert box is not None
    assert page.sleep_ticks >= 3
    assert sleep_mock.await_count >= 3


@pytest.mark.asyncio
async def test_upload_media_missing_trigger_closes_overlay_fail_closed(tmp_path, monkeypatch):
    """Negative test: if upload button truly does not exist, raise GenerationError and clean overlays."""
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", AsyncMock())
    f1 = tmp_path / "ref_missing.jpg"
    f1.write_bytes(b"jpg-bytes")

    page = _FakeFlowPickerPage(initial_tab="全部")
    # Force upload button absent even on '全部' tab
    page._upload_button_present = lambda: False
    rpc = SimpleNamespace(list_project_media=AsyncMock(return_value={"medias": []}))

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    with pytest.raises(GenerationError, match="Upload media trigger not found in asset picker"):
        await ui.upload_media(page, rpc, str(f1))

    assert page.overlay_pane_open is False
    assert page.backdrop_open is False
    assert page.add_expanded is False


def test_build_add_media_trigger_selector_includes_bilingual_and_class():
    sel = build_add_media_trigger_selector()
    assert "button[aria-label='在提示框中添加素材']" in sel
    assert "button[aria-label='Add media to prompt' i]" in sel
    assert "button.add-menu-trigger" in sel
    exp = build_add_media_trigger_selector(suffix="[aria-expanded='true']")
    assert "button[aria-label='在提示框中添加素材'][aria-expanded='true']" in exp
    assert "button.add-menu-trigger[aria-expanded='true']" in exp


@pytest.mark.asyncio
async def test_find_box_prefers_prompt_box_editor_over_unrelated_visible_textarea():
    """Negative test: an unrelated visible <textarea> must not hijack _find_box over the prompt box."""
    page = _FakeFlowPickerPage(unrelated_textarea_visible=True)
    ui = AgentUI(browser_manager=None, project_id="proj-1")
    box = await ui._find_box(page)

    assert box is not None
    assert await box.inner_text() == "prompt-box-prosemirror"


@pytest.mark.asyncio
async def test_cookie_notification_bar_dismissed_before_open_session_and_asset_picker(monkeypatch):
    """Negative test: #glue-cookie-notification-bar-1 (immune to Escape) must be dismissed before picker click."""
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", AsyncMock())
    page = _FakeFlowPickerPage(cookie_bar_open=True)
    ui = AgentUI(browser_manager=None, project_id="proj-1")
    ui._ensure_confirm_always = AsyncMock()

    box = await ui.open_session(page)
    assert box is not None
    assert page.cookie_bar_open is False
    assert page.cookie_bar_dismissals >= 1

    # Cookie bar re-appearing before _open_asset_picker must also be dismissed so click never times out
    page.cookie_bar_open = True
    await ui._open_asset_picker(page)
    assert page.cookie_bar_open is False
    assert page.overlay_pane_open is True
    assert page.add_trigger_clicks == 1


@pytest.mark.asyncio
async def test_video_start_and_frames_path_hydrates_dismisses_cookie_and_uploads(tmp_path, monkeypatch):
    """Regression test: flow video --start / flow frames (generate_video start_image) passes open_session + upload_media."""
    start_frame = tmp_path / "start_frame.png"
    start_frame.write_bytes(b"png-bytes")

    page = _FakeFlowPickerPage(initial_tab="角色", cookie_bar_open=True)
    page.hydrate_after_sleeps = 2
    sleep_mock = AsyncMock(side_effect=page.advance_sleep)
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", sleep_mock)
    medias: list[dict] = []

    def on_upload(_path: str):
        medias.append({
            "media_id": "mid-start-1",
            "workflow_id": "wf-start",
            "poster_url": "https://flow.google.com/asb/tok-start",
        })
        page.chips.append("mid-start-1")

    page.on_upload = on_upload
    rpc = SimpleNamespace(
        get_model_config=AsyncMock(return_value=_OMNI_PRICES),
        list_project_media=AsyncMock(side_effect=lambda _pid: {"medias": list(medias)}),
        get_media_url=AsyncMock(return_value="https://lh3.googleusercontent.com/vid"),
    )
    bm = SimpleNamespace(page=AsyncMock(return_value=page))
    client = FlowClient(SimpleNamespace(_rpc_client=lambda: rpc), bm, "proj-1")
    monkeypatch.setattr(
        client,
        "_wait_new_media",
        AsyncMock(return_value={"media_id": "vid-1", "workflow_id": "wf-vid"}),
    )
    run_turn_mock = AsyncMock(return_value={"cost": 3, "duration_s": 3, "no_card": False, "raw": ""})
    monkeypatch.setattr(AgentUI, "_ensure_confirm_always", AsyncMock())
    monkeypatch.setattr(AgentUI, "run_turn", run_turn_mock)

    jobs = await client.generate_video("gentle camera movement", start_image=str(start_frame))

    assert len(jobs) == 1
    assert jobs[0].media_name == "vid-1"
    assert len(page.uploaded_files) == 1
    assert sleep_mock.await_count >= 2
    assert page.cookie_bar_open is False
    assert page.active_tab == "全部"
    assert page.overlay_pane_open is False
    assert page.backdrop_open is False
    run_turn_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_locate_upload_button_ignores_uploads_tab_and_upload_titled_asset_item(monkeypatch):
    """P1-1 negative test: on non-uploadable tab, never misfire on '上传的内容'/'Uploads' tab or 'Upload' asset-item."""
    page = _FakeFlowPickerPage(
        initial_tab="角色",
        tab_labels=("All", "Style", "Character", "Uploads", "上传的内容"),
        asset_items=(
            {"src": "mid-up-1", "text": "Upload_frame_01.png", "cls": "asset-item"},
            {"src": "mid-up-2", "text": "上传测试素材", "cls": "asset-item"},
        ),
    )
    sleep_mock = AsyncMock(side_effect=page.advance_sleep)
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", sleep_mock)

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    await ui._open_asset_picker(page)

    # On non-uploadable tab ('角色'), _locate_upload_button_once must return None rather than matching tab/asset-item
    assert await ui._locate_upload_button_once(page) is None

    # _find_upload_trigger must switch to an uploadable tab and return the real upload button
    btn = await ui._find_upload_trigger(page)
    assert btn is not None
    assert await btn.get_attribute("class") == "sidebar-upload-btn"
    assert page.active_tab in ("All", "Uploads", "上传的内容")


@pytest.mark.asyncio
async def test_attach_media_waits_for_async_asset_rows_after_picker_mounts(monkeypatch):
    """P1-3 regression test: attach_media waits for async asset rows that populate after picker shell mounts."""
    page = _FakeFlowPickerPage(
        asset_items=(
            {"src": "https://flow.google.com/asb/tok-async-99", "text": "scene_01", "cls": "asset-item asset-item-active"},
        ),
    )
    page.rows_after_sleeps = 3

    def _on_add(**_kwargs):
        page.chips.append("tok-async-99")

    page.on_add_to_prompt = _on_add
    sleep_mock = AsyncMock(side_effect=page.advance_sleep)
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", sleep_mock)

    pm = {
        "medias": [
            {
                "media_id": "mid-async-99",
                "workflow_id": "wf-async-99",
                "display_name": "scene_01",
                "poster_url": "https://flow.google.com/asb/tok-async-99",
            }
        ]
    }
    ui = AgentUI(browser_manager=None, project_id="proj-1")
    attached = await ui.attach_media(page, pm, "mid-async-99")

    assert attached["media_id"] == "mid-async-99"
    assert page.picker_sleep_ticks >= 3
    assert sleep_mock.await_count >= 3
    assert page.overlay_pane_open is False


# ── _submit (ProseMirror / CJK / chip busy / scoped submit button) ──────────


class _SubmitNode:
    def __init__(
        self,
        *,
        visible: bool = True,
        enabled: bool = True,
        attrs: dict[str, str] | None = None,
        text: str = "",
        on_click=None,
        get_text=None,
        evaluate_label=None,
        in_permission_container: bool = False,
    ):
        self.visible = visible
        self.enabled = enabled
        self.attrs = dict(attrs or {})
        self.text = text
        self.on_click = on_click
        self._get_text = get_text
        self._evaluate_label = evaluate_label
        self.in_permission_container = in_permission_container
        self.clicks = 0
        self.click_attempts = 0

    async def is_visible(self) -> bool:
        return self.visible

    async def is_enabled(self) -> bool:
        return self.enabled and self.attrs.get("aria-disabled") != "true"

    async def get_attribute(self, name: str):
        return self.attrs.get(name)

    async def inner_text(self) -> str:
        return self._get_text() if self._get_text else self.text

    async def evaluate(self, script: str):
        if "focus" in script:
            return None
        if "cloneNode" in script and self._evaluate_label is not None:
            return self._evaluate_label()
        if "value" in script or "innerText" in script or "textContent" in script:
            return self._get_text() if self._get_text else self.text
        if "flow-permission-actions" in script and self.in_permission_container:
            return True
        return self.attrs.get("class", "")

    async def click(self, **kwargs):
        self.click_attempts += 1
        if not await self.is_enabled():
            raise TimeoutError("Locator.click: Timeout 15000ms exceeded — element is disabled")
        self.clicks += 1
        if self.on_click:
            res = self.on_click(**kwargs)
            if hasattr(res, "__await__"):
                await res


class _FakeSubmitKeyboard:
    def __init__(self, page: "_FakeSubmitPage"):
        self._page = page

    async def press(self, key: str):
        self._page.pressed_keys.append(key)

    async def insert_text(self, text: str):
        self._page.inserted_while_chip_busy.append(
            self._page.sleep_ticks < self._page.busy_chip_ticks
        )
        self._page.insert_text_calls.append(text)
        if self._page.editor_focused and self._page.accept_text:
            self._page.editor_text += text

    async def type(self, text: str, delay: int = 0):
        self._page.inserted_while_chip_busy.append(
            self._page.sleep_ticks < self._page.busy_chip_ticks
        )
        self._page.type_calls.append(text)
        # Simulate Flow ProseMirror submitting & clearing editor if raw newline hits Enter
        if "\n" in text:
            self._page.editor_text = ""
            return
        if self._page.editor_focused and self._page.accept_text:
            self._page.editor_text += text


class _FakeSubmitPage:
    """Fake modeling 2027 flow-base-prompt-box ProseMirror + scoped submit button."""

    def __init__(
        self,
        *,
        busy_chip_ticks: int = 0,
        enable_after_ticks: int = 0,
        always_disabled: bool = False,
        accept_text: bool = True,
    ):
        self.editor_text = ""
        self.editor_focused = False
        self.busy_chip_ticks = busy_chip_ticks
        self.enable_after_ticks = enable_after_ticks
        self.always_disabled = always_disabled
        self.accept_text = accept_text
        self.sleep_ticks = 0
        self.pressed_keys: list[str] = []
        self.insert_text_calls: list[str] = []
        self.inserted_while_chip_busy: list[bool] = []
        self.type_calls: list[str] = []
        self.scoped_submit_clicks = 0
        self.unrelated_arrow_clicks = 0
        self.keyboard = _FakeSubmitKeyboard(self)

    async def advance_sleep(self, _delay: float = 0.0):
        self.sleep_ticks += 1

    def _scoped_enabled(self) -> bool:
        if self.always_disabled:
            return False
        if self.sleep_ticks < self.busy_chip_ticks:
            return False
        if not self.editor_text.strip():
            return False
        return self.sleep_ticks >= self.enable_after_ticks

    def _make_editor(self) -> _SubmitNode:
        def _on_focus(**_kw):
            self.editor_focused = True

        return _SubmitNode(
            visible=True,
            enabled=True,
            attrs={"contenteditable": "true", "class": "ProseMirror"},
            on_click=_on_focus,
            get_text=lambda: self.editor_text,
        )

    def _make_scoped_submit(self) -> _SubmitNode:
        enabled = self._scoped_enabled()

        def _on_click(**_kw):
            self.scoped_submit_clicks += 1

        cls = "generate-icon-button" + ("" if enabled else " mat-mdc-button-disabled")
        return _SubmitNode(
            visible=True,
            enabled=enabled,
            attrs={"aria-label": "开始生成", "class": cls},
            text="arrow_forward",
            on_click=_on_click,
        )

    def _make_unrelated_enabled_decoy_arrow(self) -> _SubmitNode:
        def _on_click(**_kw):
            self.unrelated_arrow_clicks += 1

        return _SubmitNode(
            visible=True,
            enabled=True,
            attrs={"aria-label": "视频默认设置", "class": "video-defaults-row"},
            text="arrow_forward",
            on_click=_on_click,
        )

    def locator(self, selector: str):
        def resolve():
            if "glue-cookie-notification-bar" in selector or ".cdk-overlay" in selector or ".mobile-overlay" in selector:
                return []
            if "add-menu-trigger" in selector or "在提示框中添加素材" in selector:
                return []
            if "aria-busy='true'" in selector:
                if self.sleep_ticks < self.busy_chip_ticks:
                    return [_SubmitNode(visible=True, attrs={"aria-busy": "true"})]
                return []
            is_submit_sel = (
                "generate-icon-button" in selector
                or "开始生成" in selector
                or "arrow_forward" in selector
            )
            if "flow-base-prompt-box" in selector and is_submit_sel:
                return [self._make_scoped_submit()]
            # Unscoped submit selector hits an enabled out-of-box decoy arrow_forward LAST!
            if is_submit_sel:
                return [self._make_scoped_submit(), self._make_unrelated_enabled_decoy_arrow()]
            if "ProseMirror" in selector or "contenteditable" in selector or "textbox" in selector:
                return [self._make_editor()]
            return []

        return _DynamicLocator(resolve)


@pytest.mark.asyncio
async def test_submit_inserts_chinese_multiline_waits_for_chip_and_clicks_scoped_button(monkeypatch):
    """Negative test: enabled unscoped arrow_forward decoy + busy chip + CJK multiline + delayed enable."""
    # busy_chip_ticks=2 + 2 insert sleeps = 4; enable_after_ticks=6 forces genuine enabled polling.
    page = _FakeSubmitPage(busy_chip_ticks=2, enable_after_ticks=6)
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", AsyncMock(side_effect=page.advance_sleep))

    assert all(part.strip().startswith("flow-base-prompt-box ") for part in PROMPT_BOX_SUBMIT_SELECTOR.split(","))

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    box = await ui._find_box(page)
    await ui._submit(page, box, "用这张图片作为首帧生成一段视频：\n江豚跃出鄱阳湖水面，时长 4 秒。")

    assert page.scoped_submit_clicks == 1
    assert page.unrelated_arrow_clicks == 0
    assert len(page.insert_text_calls) == 1
    assert page.inserted_while_chip_busy == [False]
    assert page.sleep_ticks >= 6
    assert "\n" not in page.insert_text_calls[0]
    assert "江豚跃出鄱阳湖水面" in page.editor_text


@pytest.mark.asyncio
async def test_submit_fails_closed_when_editor_empty_or_button_stays_disabled(monkeypatch):
    """Negative test: empty editor or permanently disabled scoped submit button raises GenerationError."""
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", AsyncMock())

    # 1. Editor never receives text
    page_empty = _FakeSubmitPage(accept_text=False)
    ui = AgentUI(browser_manager=None, project_id="proj-1")
    box_empty = await ui._find_box(page_empty)
    with pytest.raises(GenerationError, match="editor|empty"):
        await ui._submit(page_empty, box_empty, "生成一段中文视频")
    assert page_empty.scoped_submit_clicks == 0

    # 2. Editor has text, but submit button stays disabled
    page_dis = _FakeSubmitPage(always_disabled=True)
    box_dis = await ui._find_box(page_dis)
    with pytest.raises(GenerationError, match="disabled"):
        await ui._submit(page_dis, box_dis, "生成一段中文视频")
    assert page_dis.scoped_submit_clicks == 0


# ── 2027 Confirmation Card (_wait_card / _FIND_LIVE_APPROVE / _approve / verify_cost) ──


class _FakeCardPage:
    """Fake modeling 2027 compact card (collapsed/expanded) and /chat/ confirmation card."""

    def __init__(
        self,
        *,
        collapsed_initially: bool = False,
        card_only_in_conversation: bool = False,
        card_text: str = "要消耗 12 个点数，生成 1 个视频吗？\n批准\n在项目中一律批准\n拒绝",
        stop_ticks: int = 10,
    ):
        self.collapsed = collapsed_initially
        self.card_only_in_conversation = card_only_in_conversation
        self.in_conversation = False
        self.card_text = card_text
        self.stop_ticks = stop_ticks
        self.sleep_ticks = 0
        self.expand_clicks = 0
        self.open_conv_clicks = 0

    async def advance_sleep(self, _delay: float = 0.0):
        self.sleep_ticks += 1

    def _card_is_live(self) -> bool:
        if self.card_only_in_conversation:
            return self.in_conversation
        return not self.collapsed

    async def evaluate(self, script: str):
        if "出了点问题" in script:
            return False
        if "hasCost" in script:
            return self.card_text if self._card_is_live() else ""
        # _FIND_LIVE_APPROVE
        return 1 if self._card_is_live() else 0

    def locator(self, selector: str):
        def resolve():
            if "card-expand-button" in selector or "展开卡片" in selector:
                if self.collapsed and not self.in_conversation:
                    def _expand(**_kw):
                        self.expand_clicks += 1
                        self.collapsed = False

                    return [_SubmitNode(
                        visible=True,
                        attrs={"aria-label": "展开卡片", "aria-expanded": "false"},
                        text="expand_less",
                        on_click=_expand,
                    )]
                return []
            if "open-conversation-row-trigger" in selector or "在对话中打开" in selector:
                if self.card_only_in_conversation and not self.in_conversation:
                    def _open_conv(**_kw):
                        self.open_conv_clicks += 1
                        self.in_conversation = True

                    return [_SubmitNode(
                        visible=True,
                        attrs={"aria-label": "在对话中打开", "class": "open-conversation-row-trigger"},
                        on_click=_open_conv,
                    )]
                return []
            if "stop-icon-button" in selector or "停止" in selector or ":has-text('stop')" in selector:
                if self.sleep_ticks < self.stop_ticks:
                    return [_SubmitNode(visible=True, attrs={"aria-label": "停止", "class": "stop-icon-button"}, text="stop")]
                return []
            return []

        return _DynamicLocator(resolve)


@pytest.mark.asyncio
async def test_wait_card_auto_expands_collapsed_2027_compact_card(monkeypatch):
    """Negative test: collapsed compact card with live stop-icon-button must expand instead of timing out 150s."""
    page = _FakeCardPage(collapsed_initially=True, stop_ticks=20)
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", AsyncMock(side_effect=page.advance_sleep))

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    text = await ui._wait_card(page, timeout_s=30)

    assert page.expand_clicks == 1
    assert text is not None
    assert parse_credit_cost(text) == 12


@pytest.mark.asyncio
async def test_wait_card_opens_conversation_when_card_not_in_compact_view(monkeypatch):
    """Negative test: when turn settles without compact permission actions, click open-conversation trigger."""
    page = _FakeCardPage(
        collapsed_initially=False,
        card_only_in_conversation=True,
        card_text="I will generate a 4-second video with Omni 1.2 Flash.\nUse 12 credits to start generating?",
        stop_ticks=1,
    )
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", AsyncMock(side_effect=page.advance_sleep))

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    text = await ui._wait_card(page, timeout_s=30)

    assert page.open_conv_clicks == 1
    assert text is not None
    assert parse_credit_cost(text) == 12


def test_js_probes_cover_2027_permission_actions_and_ignore_readonly_history():
    """Structural check: JS probes recognize 2027 permission containers, strip inline icons, and exclude dead cards."""
    assert "flow-permission-actions" in _FIND_LIVE_APPROVE
    assert "flow-permission-message" in _FIND_LIVE_APPROVE
    assert "read-only" in _FIND_LIVE_APPROVE
    assert "aria-disabled" in _FIND_LIVE_APPROVE
    # Fallback must never revive dead/read-only cards inside 2027 permission containers
    assert "closest?.('flow-permission-actions, flow-permission-message')" in _FIND_LIVE_APPROVE
    # Shared label extractor strips mat-icon/svg even when nested inside .mdc-button__label
    assert "cloneNode" in _LIVE_APPROVE_COLLECT_JS and "cloneNode" in _EXTRACT_CONTROL_LABEL_JS
    assert "mat-icon, .mat-icon, svg" in _LIVE_APPROVE_COLLECT_JS
    assert "readClean(inner)" in _LIVE_APPROVE_COLLECT_JS
    assert "flow-agent-response-header" in _CARD_TEXT
    assert "flow-permission-message" in _CARD_TEXT
    assert "flow-prompt-box" in _CARD_TEXT


@pytest.mark.asyncio
async def test_approve_prefers_2027_permission_actions_and_ignores_always_approve_and_readonly():
    """Negative test: _approve skips read-only historical cards and '在项目中一律批准', clicks only live '批准'."""
    dead_radio = _SubmitNode(
        visible=True,
        enabled=False,
        attrs={"role": "radio", "class": "option-row selected read-only", "aria-disabled": "true", "aria-label": "批准"},
        text="check\n批准",
    )
    always_btn = _SubmitNode(
        visible=True,
        enabled=True,
        attrs={"class": "mdc-button flow-button-primary"},
        text="check\n在项目中一律批准",
    )
    live_btn = _SubmitNode(
        visible=True,
        enabled=True,
        attrs={"class": "mdc-button flow-button-primary"},
        text="check\n批准",
    )

    class _CardApprovePage:
        def locator(self, selector: str):
            def resolve():
                if "flow-permission-actions" in selector:
                    # live_btn first so reverse scan hits always_btn first (kills exact=False M3b)
                    return [live_btn, always_btn]
                if "flow-permission-message" in selector:
                    return [dead_radio]
                return []

            return _DynamicLocator(resolve)

        def get_by_text(self, _text: str, exact: bool = True):
            return _DynamicLocator(lambda: [])

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    ok = await ui._approve(_CardApprovePage())
    assert ok is True
    assert dead_radio.clicks == 0
    assert always_btn.clicks == 0
    assert live_btn.clicks == 1


@pytest.mark.asyncio
async def test_approve_rejects_disabled_radio_without_readonly_class():
    """Negative test (kills M3a): _approve returns False and never attempts click when only disabled radio exists."""
    dead_radio = _SubmitNode(
        visible=True,
        enabled=False,
        attrs={"role": "radio", "class": "option-row", "aria-label": "批准"},
        text="check\n批准",
    )

    class _DeadRadioOnlyPage:
        def locator(self, selector: str):
            def resolve():
                if "flow-permission-message" in selector:
                    return [dead_radio]
                return []

            return _DynamicLocator(resolve)

        def get_by_text(self, _text: str, exact: bool = True):
            return _DynamicLocator(lambda: [])

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    ok = await ui._approve(_DeadRadioOnlyPage())
    assert ok is False
    assert dead_radio.click_attempts == 0


@pytest.mark.asyncio
async def test_approve_extracts_inline_mat_icon_label_and_ignores_front_text_distractor():
    """Regression test (P1-1): inline <mat-icon>check</mat-icon>批准 must match primary control, not front text."""
    front_text = _SubmitNode(
        visible=True,
        enabled=True,
        attrs={"class": "prompt-echo"},
        text="批准",
    )
    # In real Chromium, <button><mat-icon>check</mat-icon><span class="mdc-button__label">批准</span></button>
    # has inner_text == "check批准" (no newline), while DOM cloneNode stripping mat-icon extracts "批准".
    live_inline_btn = _SubmitNode(
        visible=True,
        enabled=True,
        attrs={"class": "mdc-button flow-button-primary"},
        text="check批准",
        evaluate_label=lambda: "批准",
    )

    class _InlineIconPage:
        def locator(self, selector: str):
            def resolve():
                if "flow-permission-actions" in selector:
                    return [live_inline_btn]
                return []

            return _DynamicLocator(resolve)

        def get_by_text(self, text: str, exact: bool = True):
            if text == "批准":
                return _DynamicLocator(lambda: [front_text])
            return _DynamicLocator(lambda: [])

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    ok = await ui._approve(_InlineIconPage())
    assert ok is True
    assert live_inline_btn.clicks == 1
    assert front_text.clicks == 0


@pytest.mark.asyncio
async def test_approve_fallback_scans_reverse_and_excludes_permission_containers():
    """Negative test (P1-1): fallback get_by_text scans reverse and never clicks inside permission containers."""
    front_text = _SubmitNode(visible=True, enabled=True, text="批准")
    dead_perm_btn = _SubmitNode(
        visible=True,
        enabled=True,
        attrs={"class": "mdc-button"},
        text="批准",
        in_permission_container=True,
    )
    later_legacy_btn = _SubmitNode(visible=True, enabled=True, text="批准")

    class _FallbackReversePage:
        def __init__(self, text_nodes):
            self._text_nodes = text_nodes

        def locator(self, _selector: str):
            return _DynamicLocator(lambda: [])

        def get_by_text(self, text: str, exact: bool = True):
            if text == "批准":
                return _DynamicLocator(lambda: self._text_nodes)
            return _DynamicLocator(lambda: [])

    ui = AgentUI(browser_manager=None, project_id="proj-1")
    ok = await ui._approve(_FallbackReversePage([front_text, later_legacy_btn, dead_perm_btn]))
    assert ok is True
    assert dead_perm_btn.clicks == 0
    assert front_text.clicks == 0
    assert later_legacy_btn.clicks == 1

    # When only dead container node exists in fallback, must fail closed
    ok_only_perm = await ui._approve(_FallbackReversePage([dead_perm_btn]))
    assert ok_only_perm is False
    assert dead_perm_btn.clicks == 0


# ── _ensure_confirm_always 2027 fail-closed gate (P1-3 / M5b) ───────────────


class _ConfirmKeyboard:
    def __init__(self, page: "_FakeConfirmAlwaysPage"):
        self._page = page

    async def press(self, key: str):
        if key == "Escape":
            self._page.popover_open = False


class _FakeConfirmAlwaysPage:
    def __init__(
        self,
        *,
        radio_after_ticks: int = 0,
        initially_checked: bool = False,
        click_sets_checked: bool = True,
        checked_after_click_ticks: int = 0,
        include_always_radio: bool = True,
        settings_click_error: Exception | None = None,
        radio_click_error: Exception | None = None,
    ):
        self.popover_open = False
        self.sleep_ticks = 0
        self.radio_after_ticks = radio_after_ticks
        self.initially_checked = initially_checked
        self.click_sets_checked = click_sets_checked
        self.checked_after_click_ticks = checked_after_click_ticks
        self.include_always_radio = include_always_radio
        self.settings_click_error = settings_click_error
        self.radio_click_error = radio_click_error
        self.click_tick: int | None = None
        self.always_clicks = 0
        self.keyboard = _ConfirmKeyboard(self)

    async def advance_sleep(self, _delay: float = 0.0):
        self.sleep_ticks += 1

    def _is_checked_now(self) -> bool:
        if self.initially_checked:
            return True
        if not self.click_sets_checked or self.click_tick is None:
            return False
        return (self.sleep_ticks - self.click_tick) >= self.checked_after_click_ticks

    def _make_settings_btn(self) -> _SubmitNode:
        def _on_click(**_kw):
            if self.settings_click_error is not None:
                raise self.settings_click_error
            self.popover_open = True

        return _SubmitNode(
            visible=True,
            enabled=True,
            attrs={"class": "agent-settings-button"},
            on_click=_on_click,
        )

    def _make_radios(self) -> list[_SubmitNode]:
        if not self.popover_open or self.sleep_ticks < self.radio_after_ticks:
            return []
        never_radio = _SubmitNode(
            visible=True,
            enabled=True,
            attrs={"role": "radio", "aria-checked": "false"},
            text="永不\ninfo",
        )
        if not self.include_always_radio:
            return [never_radio]

        def _on_always_click(**_kw):
            self.always_clicks += 1
            if self.radio_click_error is not None:
                raise self.radio_click_error
            self.click_tick = self.sleep_ticks

        always_radio = _SubmitNode(
            visible=True,
            enabled=True,
            attrs={"role": "radio", "aria-checked": "true" if self._is_checked_now() else "false"},
            text="始终\ninfo",
            on_click=_on_always_click,
        )
        return [always_radio, never_radio]

    def locator(self, selector: str):
        def resolve():
            if "glue-cookie-notification-bar" in selector or ".mobile-overlay" in selector:
                return []
            if "agent-settings-button" in selector:
                return [self._make_settings_btn()]
            if ".cdk-overlay-backdrop" in selector:
                return [_SubmitNode(visible=True)] if self.popover_open else []
            if "role='radio'" in selector and ".cdk-overlay-container" in selector:
                return self._make_radios()
            return []

        return _DynamicLocator(resolve)


@pytest.mark.asyncio
async def test_ensure_confirm_always_2027_waits_clicks_verifies_and_caches(monkeypatch):
    """Positive test (P1-3): delayed radio (>0.8s) is awaited, clicked, verified checked, then cached."""
    confirmed: set[str] = set()
    monkeypatch.setattr("flow._flow_ui._CONFIRMED_PROJECTS", confirmed)
    page = _FakeConfirmAlwaysPage(
        radio_after_ticks=6,
        initially_checked=False,
        click_sets_checked=True,
        checked_after_click_ticks=1,
    )
    monkeypatch.setattr("flow._flow_ui.asyncio.sleep", AsyncMock(side_effect=page.advance_sleep))

    ui = AgentUI(browser_manager=None, project_id="proj-confirm-ok")
    await ui._ensure_confirm_always(page)

    assert page.always_clicks == 1
    assert "proj-confirm-ok" in confirmed
    assert page.popover_open is False


@pytest.mark.asyncio
async def test_ensure_confirm_always_2027_fails_closed_without_caching(monkeypatch):
    """Negative test (kills M5b): timeout, missing radio, click error, or unchecked state must raise and never cache."""
    confirmed: set[str] = set()
    monkeypatch.setattr("flow._flow_ui._CONFIRMED_PROJECTS", confirmed)

    cases = [
        ("timeout", _FakeConfirmAlwaysPage(radio_after_ticks=999)),
        ("missing_always", _FakeConfirmAlwaysPage(include_always_radio=False)),
        ("click_error", _FakeConfirmAlwaysPage(radio_click_error=RuntimeError("click blocked"))),
        ("stays_unchecked", _FakeConfirmAlwaysPage(initially_checked=False, click_sets_checked=False)),
        ("settings_error", _FakeConfirmAlwaysPage(settings_click_error=RuntimeError("popover open failed"))),
    ]

    for name, page in cases:
        monkeypatch.setattr("flow._flow_ui.asyncio.sleep", AsyncMock(side_effect=page.advance_sleep))
        pid = f"proj-fail-{name}"
        ui = AgentUI(browser_manager=None, project_id=pid)
        with pytest.raises(GenerationError):
            await ui._ensure_confirm_always(page)
        assert pid not in confirmed, f"{name} must not cache project_id"
        assert page.popover_open is False, f"{name} must close overlays on failure"


@pytest.mark.asyncio
async def test_generate_video_compact_card_verify_cost_fail_closed(monkeypatch):
    """Regression + negative test: compact card (cost only, no model name) verifies against HTrJv & enforces cap."""
    omni_cfg = {
        "videoModels": [
            {"displayName": "Omni 1.2 Flash", "durationS": 3, "creditCost": 3},
            {"displayName": "Omni 1.2 Flash", "durationS": 3, "creditCost": 9},
            {"displayName": "Omni 1.2 Flash", "durationS": 4, "creditCost": 4},
            {"displayName": "Omni 1.2 Flash", "durationS": 4, "creditCost": 12},
            {"displayName": "Omni 1.2 Flash", "durationS": 5, "creditCost": 15},
            {"displayName": "Omni 1.2 Flash", "durationS": 6, "creditCost": 18},
        ]
    }
    client, run_turn = _client_capturing_turns(monkeypatch, cfg=omni_cfg)
    await client.generate_video(
        "江豚跃出水面，时长 4 秒，分辨率 720p",
        model="Omni 1.2 Flash",
        start_image="media-porpoise",
    )
    verify = run_turn.await_args.kwargs["verify_cost"]

    # Real 2027 compact card text (quotes cost only, no model name or duration)
    assert verify(AgentUI.parse_card("要消耗 12 个点数，生成 1 个视频吗？")) is True
    # Over default 15cr cap -> MUST fail closed
    assert verify(AgentUI.parse_card("要消耗 18 个点数，生成 1 个视频吗？")) is False
    # Wrong duration tier (15cr is 5s, not 4s) -> MUST fail closed
    assert verify(AgentUI.parse_card("要消耗 15 个点数，生成 1 个视频吗？")) is False
    # Missing credit quote -> MUST fail closed
    assert verify(AgentUI.parse_card("开始生成这 1 个视频吗？")) is False
