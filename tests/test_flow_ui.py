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
    _FIND_LIVE_APPROVE,
    _HAS_ERROR,
    ADD_MEDIA_ARIA_LABELS,
    ADD_TO_PROMPT_LABELS,
    APPROVE_LABELS,
    CONFIRM_ALWAYS_LABELS,
    DOWNLOAD_MEDIA_ARIA_LABELS,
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

    # Upscale 4K must match official cost
    verify_upscale_menu_cost("4K 已高清重塑（消耗 50 个点数）", is_4k=True, official_4k_cost=50)
    verify_upscale_menu_cost("4K Upscaled (50 credits)", is_4k=True, official_4k_cost=50)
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
