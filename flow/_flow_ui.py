"""Agent UI automation for Google Flow AI (flow.google.com).

The current Flow app has no direct generation API: the project page's
right-hand panel is a chat agent that plans the generation and asks for
approval on a confirmation card before spending credits. This driver
implements the flow verified live on 2026-11-18:

  * open panel / new conversation via the edit_square button
  * type into the ProseMirror editor, send with the arrow_forward button
  * a bare prompt makes the agent generate IMAGES; a video must be
    requested explicitly ("生成一段视频：…")
  * if the turn fails ("出了点问题" / "Something went wrong"), click its retry control once
  * the confirmation card quotes model + duration + credit cost; the
    caller verifies the quote against the official model-config price
    and only then approves
  * approval MUST be a real input click — synthetic DOM clicks are
    silently ignored, and cards from dead turns carry a `dimmed` class

Completion is detected by the caller through the RPC media list
(flow._rpc.FlowRPC.list_project_media), not by scraping this panel.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Optional, Sequence

from ._exceptions import GenerationError, NotFoundError
from .guardrails import (
    has_nonzero_credit_quote as has_nonzero_credit_quote,
    parse_credit_cost as parse_credit_cost,
)

log = logging.getLogger(__name__)

# ── Bilingual UI labels (Chinese primary, English fallback) ──────────────────

APPROVE_LABELS = ("批准", "Approve")
RETRY_LABELS = ("重试", "Retry", "Try again")
SAVE_LABELS = ("保存", "Save")
ADD_TO_PROMPT_LABELS = ("添加到提示", "Add to prompt")
UPLOAD_MEDIA_LABELS = ("上传媒体", "上传", "Upload media", "Upload")
UPLOAD_TAB_LABELS = ("全部", "上传的内容", "All", "Uploads", "Uploaded")
SETTINGS_ARIA_LABELS = ("设置", "Settings")
BACK_ARIA_LABELS = ("返回", "Back")
CLEAR_PROMPT_ARIA_LABELS = ("清除提示", "Clear prompt")
ADD_MEDIA_ARIA_LABELS = (
    "在提示框中添加素材",
    "Add media to prompt",
    "Add media",
    "Add ingredients",
)
ADD_MEDIA_TRIGGER_FALLBACK = "button.add-menu-trigger"
ASSET_PICKER_READY_SELECTOR = ", ".join((
    ".cdk-overlay-container flow-add-menu-popover-content",
    ".cdk-overlay-container flow-mobile-add-menu",
    ".cdk-overlay-container .flow-add-menu-dialog-panel",
    ".cdk-overlay-container button.sidebar-upload-btn",
    ".cdk-overlay-container button.asset-item",
    ".cdk-overlay-container input.search-input",
    ".mobile-overlay button.sidebar-upload-btn",
))
BLOCKING_OVERLAY_PANE_SELECTOR = (
    ".cdk-overlay-pane:has(flow-add-menu-popover-content, flow-mobile-add-menu, "
    "[role='dialog'], [role='menu'], [role='listbox'], button.sidebar-upload-btn, button.asset-item)"
)
COOKIE_BAR_ACCEPT_SELECTOR = (
    "#glue-cookie-notification-bar-1:not([aria-hidden='true']) "
    "button.glue-cookie-notification-bar__accept, "
    ".glue-cookie-notification-bar:not([aria-hidden='true']) "
    "button.glue-cookie-notification-bar__accept"
)
PROMPT_BOX_EDITOR_SELECTORS = (
    "flow-creative-agent-prompt-box .ProseMirror[contenteditable='true']",
    "flow-base-prompt-box .ProseMirror[contenteditable='true']",
    "flow-rich-text-editor [contenteditable='true']",
    "flow-creative-agent-prompt-box [role='textbox']",
    "flow-base-prompt-box [role='textbox']",
    "flow-prompt-box [contenteditable='true']",
    "textarea",
    "[contenteditable='true']",
    "[role='textbox']",
)
SEARCH_ASSET_ARIA_LABELS = (
    "搜索资源",
    "Search assets",
    "Search media",
    "Search",
)
STOP_ARIA_LABELS = ("停止", "Stop", "Stop generating")
SUBMIT_ARIA_LABELS = ("开始生成", "Generate", "Send", "Submit", "发送")
EXPAND_CARD_ARIA_LABELS = ("展开卡片", "Expand card")
OPEN_CONVERSATION_ARIA_LABELS = ("在对话中打开", "Open in conversation", "Open conversation")
DOWNLOAD_MEDIA_ARIA_LABELS = ("下载媒体内容", "Download media", "Download")
CONFIRM_ALWAYS_LABELS = ("始终", "Always")
UPSCALE_LABELS = ("高清重塑", "Upscaled", "Upscale")
ERROR_TEXTS = ("出了点问题", "Something went wrong")
PROMPT_BOX_BUSY_CHIP_SELECTOR = "flow-base-prompt-box flow-ingredient-chip [aria-busy='true']"
AGENT_SETTINGS_BUTTON_SELECTOR = "flow-base-prompt-box button.agent-settings-button"


def build_aria_selector(
    tag: str,
    labels: Sequence[str],
    *,
    prefix: str = "",
    suffix: str = "",
) -> str:
    """Build a comma-separated CSS selector matching any aria-label in *labels*."""
    parts = []
    for label in labels:
        escaped = label.replace("\\", "\\\\").replace("'", "\\'")
        ci_flag = " i" if any(c.isascii() and c.isalpha() for c in label) else ""
        parts.append(f"{prefix}{tag}[aria-label='{escaped}'{ci_flag}]{suffix}")
    return ", ".join(parts)


def build_add_media_trigger_selector(*, suffix: str = "") -> str:
    """Build selector for the prompt-box add-media trigger (bilingual aria-label + class)."""
    aria_sel = build_aria_selector("button", ADD_MEDIA_ARIA_LABELS, suffix=suffix)
    return f"{aria_sel}, {ADD_MEDIA_TRIGGER_FALLBACK}{suffix}"


PROMPT_BOX_SUBMIT_SELECTOR = ", ".join((
    "flow-base-prompt-box button.generate-icon-button",
    build_aria_selector("button", SUBMIT_ARIA_LABELS, prefix="flow-base-prompt-box "),
    "flow-base-prompt-box button:has-text('arrow_forward')",
))
STOP_BUTTON_SELECTOR = ", ".join((
    "flow-base-prompt-box button.stop-icon-button",
    build_aria_selector("button", STOP_ARIA_LABELS, prefix="flow-base-prompt-box "),
    "flow-base-prompt-box button:has-text('stop')",
))
CARD_EXPAND_BUTTON_SELECTOR = ", ".join((
    "flow-prompt-box button.card-expand-button[aria-expanded='false']",
    build_aria_selector("button", EXPAND_CARD_ARIA_LABELS, prefix="flow-prompt-box "),
))
OPEN_CONVERSATION_TRIGGER_SELECTOR = ", ".join((
    "flow-prompt-box button.open-conversation-row-trigger",
    build_aria_selector("button", OPEN_CONVERSATION_ARIA_LABELS, prefix="flow-prompt-box "),
))


def matches_any_label(text: str, labels: Sequence[str], *, exact: bool = True) -> bool:
    """Return True if *text* matches any label in *labels* (case-insensitive for ASCII)."""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    lowered = cleaned.lower()
    for label in labels:
        target = label.strip().lower()
        if exact and lowered == target:
            return True
        if not exact and target in lowered:
            return True
    return False


def parse_duration_s(text: str) -> Optional[int]:
    """Extract a video duration in seconds from Chinese or English text.

    A decimal second ("0.5s fade-out", "10.5 秒") is a timing cue, not a duration: it
    returns None so callers fall back to their default instead of the fractional digits.
    """
    if not text:
        return None
    m = re.search(r"(?<![\d.])(\d+)\s*秒", text)
    if m:
        return int(m.group(1))
    m = re.search(r"(?<![\d.])(\d+)\s*-?\s*(?:seconds?|secs?)\b", text, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"(?<![\d.])(\d{1,2})s\b", text, re.I)
    if m:
        return int(m.group(1))
    return None


async def _locate_first_by_text(page, labels: Sequence[str], *, exact: bool = True):
    """Return the first Playwright locator matching any label in *labels*, or None."""
    for label in labels:
        loc = page.get_by_text(label, exact=exact)
        if await loc.count() > 0:
            return loc
    return None


_APPROVE_LABELS_JS = json.dumps([s.lower() for s in APPROVE_LABELS], ensure_ascii=False)
_ERROR_TEXTS_JS = json.dumps([s.lower() for s in ERROR_TEXTS], ensure_ascii=False)

# Shared JS label extractor for 2027 buttons/radios: clones the inner label
# (or control root) and strips inline mat-icon / .mat-icon / svg elements so
# `<button><mat-icon>check</mat-icon><span class="mdc-button__label">批准</span></button>`
# yields "批准" instead of "check批准".
_EXTRACT_CONTROL_LABEL_BODY_JS = """
  const extractControlText = el => {
    if (!el) return '';
    const normSpace = s => (s || '').replace(/\\s+/g, ' ').trim();
    const readClean = node => {
      const clone = node?.cloneNode ? node.cloneNode(true) : null;
      if (clone) {
        clone.querySelectorAll?.('mat-icon, .mat-icon, svg').forEach(n => n.remove());
        return normSpace(clone.innerText || clone.textContent);
      }
      return normSpace(node?.innerText || node?.textContent);
    };
    const inner = el.querySelector?.(':scope > .mdc-button__label, :scope > .option-label');
    if (inner) {
      const innerText = readClean(inner);
      if (innerText) return innerText;
    }
    return readClean(el);
  };
"""

_EXTRACT_CONTROL_LABEL_JS = f"""el => {{
{_EXTRACT_CONTROL_LABEL_BODY_JS}
  return extractControlText(el);
}}"""

# Shared JS matcher for 2027 compact cards (flow-permission-actions), full chat
# cards (flow-permission-message), and legacy side-panel controls; rejects
# dimmed, read-only, disabled, and aria-disabled historical controls.
_LIVE_APPROVE_COLLECT_JS = f"""
  const labels = {_APPROVE_LABELS_JS};
  const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
{_EXTRACT_CONTROL_LABEL_BODY_JS}
  const isDead = el => {{
    if (!el) return true;
    const cls = (el.className || '').toString();
    if (cls.includes('dimmed') || cls.includes('read-only') || cls.includes('mat-mdc-button-disabled')) return true;
    if (el.disabled === true || el.getAttribute?.('aria-disabled') === 'true') return true;
    if (el.getAttribute?.('aria-hidden') === 'true') return true;
    return false;
  }};
  const isVisible = el => {{
    if (!el) return false;
    if (el.offsetParent !== null) return true;
    const st = window.getComputedStyle ? window.getComputedStyle(el) : null;
    return !!(st && st.display !== 'none' && st.visibility !== 'hidden' && st.position === 'fixed');
  }};
  const controlLabel = el => {{
    const aria = norm(el.getAttribute?.('aria-label'));
    if (labels.includes(aria)) return aria;
    return norm(extractControlText(el));
  }};
  const isLiveControl = el => {{
    if (!el || !isVisible(el)) return false;
    const ctrl = el.closest?.('button, [role="radio"], [role="button"], .option-row');
    if (isDead(el) || (ctrl && isDead(ctrl))) return false;
    return labels.includes(controlLabel(el));
  }};
  let hits = Array.from(document.querySelectorAll(
    'flow-permission-actions button, flow-permission-message [role="radio"]'
  )).filter(isLiveControl);
  if (!hits.length) {{
    hits = Array.from(document.querySelectorAll('span, div, button')).filter(el => {{
      // Never revive dead/read-only controls inside 2027 permission containers
      if (el.closest?.('flow-permission-actions, flow-permission-message')) return false;
      if (el.tagName !== 'BUTTON' && el.children && el.children.length > 0) return false;
      if (!isVisible(el)) return false;
      const ctrl = el.closest?.('button, [role="radio"], [role="button"], .option-row');
      if (isDead(el) || (ctrl && isDead(ctrl))) return false;
      return labels.includes(controlLabel(el));
    }});
  }}
"""

_FIND_LIVE_APPROVE = f"""() => {{
{_LIVE_APPROVE_COLLECT_JS}
  return hits.length;
}}"""

_CARD_TEXT = f"""() => {{
  const hasCost = t => t.includes('点数') || /\\bcredits?\\b/i.test(t);
  const hasDur = t => t.includes('秒') || /\\b\\d+\\s*(?:-?\\s*(?:seconds?|secs?)|s)\\b/i.test(t);
{_LIVE_APPROVE_COLLECT_JS}
  if (!hits.length) return '';
  const hit = hits[hits.length - 1];
  const header = hit.closest('flow-agent-response-header');
  if (header && hasCost(header.innerText || '')) return header.innerText;
  const row = hit.closest(
    '.reply-segment-group, .agent-reply, .agent-block, .agent-row, flow-chat-bubble, .agent-bubble, .agent-message-content'
  );
  if (row && hasCost(row.innerText || '')) return row.innerText;
  const perm = hit.closest('flow-permission-message');
  if (perm && hasCost(perm.innerText || '')) return perm.innerText;
  let e = hit;
  let best = '';
  let bestFull = '';
  for (let i = 0; i < 8 && e; i++) {{
    const tag = (e.tagName || '').toLowerCase();
    if (
      tag === 'flow-prompt-box'
      || tag === 'flow-creative-agent-prompt-box'
      || tag === 'flow-base-prompt-box'
      || tag === 'body'
      || (e.classList && e.classList.contains('messages-list'))
    ) break;
    const t = (e.innerText || '');
    if (hasCost(t)) {{
      if (t.length > best.length) best = t;
      if (hasDur(t) && t.length > bestFull.length) bestFull = t;
    }}
    e = e.parentElement;
  }}
  return bestFull || best;
}}"""

_HAS_ERROR = (
    "() => { const body = (document.body.innerText || '').toLowerCase(); "
    f"return {_ERROR_TEXTS_JS}.some(t => body.includes(t)); }}"
)
_CONFIRMED_PROJECTS: set[str] = set()


class AgentUI:
    """Drive the creation-agent panel on a flow.google.com project page."""

    def __init__(self, browser_manager, project_id: str):
        self._bm = browser_manager
        self.project_id = project_id
        self.project_url = f"https://flow.google.com/project/{project_id}"

    @staticmethod
    async def _first_visible(locator):
        count = await locator.count()
        for i in range(count):
            el = locator.nth(i)
            try:
                if await el.is_visible():
                    return el
            except Exception:
                continue
        return None

    @staticmethod
    async def _last_visible(locator):
        count = await locator.count()
        for i in range(count - 1, -1, -1):
            el = locator.nth(i)
            try:
                if await el.is_visible():
                    return el
            except Exception:
                continue
        return None

    @staticmethod
    async def _wait_until(check, *, timeout_s: float, poll_s: float = 0.2):
        """Poll async *check()* until truthy or *timeout_s* elapses."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout_s)
        max_polls = max(1, int(timeout_s / max(poll_s, 0.01)) + 1)
        for poll_idx in range(max_polls):
            result = await check()
            if result:
                return result
            remaining = deadline - loop.time()
            if remaining <= 0 or poll_idx + 1 >= max_polls:
                break
            await asyncio.sleep(min(poll_s, remaining))
        return await check()

    async def _has_blocking_overlay(self, page) -> bool:
        """Return True if a backdrop, interactive CDK overlay pane, or expanded add-menu is open."""
        if await page.locator(".cdk-overlay-backdrop").count() > 0:
            return True
        if await self._first_visible(page.locator(BLOCKING_OVERLAY_PANE_SELECTOR)) is not None:
            return True
        if await self._first_visible(page.locator(".mobile-overlay")) is not None:
            return True
        expanded_sel = build_add_media_trigger_selector(suffix="[aria-expanded='true']")
        return await page.locator(expanded_sel).count() > 0

    async def _dismiss_cookie_bar(self, page) -> bool:
        """Dismiss the fixed bottom Google Glue cookie bar if visible (it overlaps the prompt box)."""
        btn = await self._first_visible(page.locator(COOKIE_BAR_ACCEPT_SELECTOR))
        if btn is None:
            return False
        try:
            await btn.click(timeout=3000)
            await asyncio.sleep(0.2)
            return True
        except Exception:
            return False

    async def _close_overlays(self, page) -> None:
        # Dismiss bottom-anchored Google Glue cookie bar first (Escape does not close it).
        await self._dismiss_cookie_bar(page)
        # Pressing Escape triggers Angular flow-add-menu.Mm() to close both connected overlays
        # and MatDialog panels while resetting aria-expanded="false"; backdrop click is a fallback.
        for _ in range(3):
            if not await self._has_blocking_overlay(page):
                break
            try:
                await page.keyboard.press("Escape")
            except Exception as exc:
                log.debug("Escape while closing overlay failed: %s", exc)
            await asyncio.sleep(0.3)
            if not await self._has_blocking_overlay(page):
                break
            if await page.locator(".cdk-overlay-backdrop").count() > 0:
                try:
                    await page.locator(".cdk-overlay-backdrop").last.click(
                        force=True, position={"x": 5, "y": 5}, timeout=3000
                    )
                except Exception as exc:
                    log.debug("Backdrop fallback click failed: %s", exc)
                await asyncio.sleep(0.3)

    async def _find_box(self, page):
        for sel in PROMPT_BOX_EDITOR_SELECTORS:
            loc = page.locator(sel)
            for i in range(await loc.count()):
                el = loc.nth(i)
                try:
                    if await el.is_visible():
                        return el
                except Exception:
                    continue
        return None

    async def _ensure_confirm_always(self, page) -> None:
        """Verify once per project that agent confirmation before generation is ON."""
        if self.project_id in _CONFIRMED_PROJECTS:
            return
        # 2027 agent-centric UI: settings popover inside flow-base-prompt-box (fail-closed)
        agent_settings = await self._first_visible(page.locator(AGENT_SETTINGS_BUTTON_SELECTOR))
        if agent_settings is not None:
            async def _find_confirm_always_radio():
                radios = page.locator(
                    ".cdk-overlay-container button[role='radio'], "
                    ".cdk-overlay-container [role='radio']"
                )
                for i in range(await radios.count()):
                    cand = radios.nth(i)
                    try:
                        if hasattr(cand, "is_visible") and not await cand.is_visible():
                            continue
                        txt = (await cand.inner_text() or "").strip()
                        aria = (await cand.get_attribute("aria-label") or "").strip()
                        combined = f"{txt} {aria}"
                        if any(lbl.lower() in combined.lower() for lbl in CONFIRM_ALWAYS_LABELS):
                            return cand
                    except Exception:
                        continue
                return None

            async def _is_radio_checked(radio) -> bool:
                aria_checked = await radio.get_attribute("aria-checked")
                if aria_checked is not None:
                    val = aria_checked.strip().lower()
                    if val == "true":
                        return True
                    if val == "false":
                        return False
                checked_attr = await radio.get_attribute("checked")
                if checked_attr is not None and checked_attr.strip().lower() != "false":
                    return True
                if hasattr(radio, "is_checked"):
                    try:
                        if await radio.is_checked():
                            return True
                    except Exception:
                        pass
                cls = (await radio.get_attribute("class") or "").lower()
                if any(
                    tok in cls.split()
                    for tok in ("selected", "checked", "mat-button-toggle-checked", "mdc-radio--selected")
                ):
                    return True
                if hasattr(radio, "evaluate"):
                    try:
                        res = await radio.evaluate(
                            "el => Boolean(el.checked || el.getAttribute?.('aria-checked') === 'true' "
                            "|| el.closest?.('mat-button-toggle.mat-button-toggle-checked'))"
                        )
                        if res is True:
                            return True
                    except Exception:
                        pass
                return False

            try:
                await agent_settings.click(timeout=5000)
                target_radio = await self._wait_until(
                    _find_confirm_always_radio,
                    timeout_s=5.0,
                    poll_s=0.2,
                )
                if target_radio is None:
                    raise GenerationError(
                        "Failed to verify 'Always confirm before generation': "
                        "confirmation radio did not appear in settings popover"
                    )
                if not await _is_radio_checked(target_radio):
                    await target_radio.click(timeout=5000)

                    async def _verify_checked() -> bool:
                        cur = await _find_confirm_always_radio()
                        return await _is_radio_checked(cur if cur is not None else target_radio)

                    confirmed = await self._wait_until(
                        _verify_checked,
                        timeout_s=3.0,
                        poll_s=0.15,
                    )
                    if not confirmed:
                        raise GenerationError(
                            "Failed to verify 'Always confirm before generation': "
                            "target radio remained unchecked after click"
                        )
                _CONFIRMED_PROJECTS.add(self.project_id)
                return
            except GenerationError:
                raise
            except Exception as exc:
                raise GenerationError(
                    f"Failed to verify 'Always confirm before generation' setting: {exc}"
                ) from exc
            finally:
                try:
                    await self._close_overlays(page)
                except Exception as close_exc:
                    log.debug("Closing settings popover overlays failed: %s", close_exc)

        try:
            tune = page.locator(
                build_aria_selector("button", SETTINGS_ARIA_LABELS, suffix=":has-text('tune')")
            ).last
            if await tune.count() == 0:
                tune = page.locator("button:has-text('tune')").last
            if await tune.count() == 0:
                return
            await tune.click(timeout=5000)
            await asyncio.sleep(1.5)
            radios = page.locator("input.mdc-radio__native-control")
            radio_count = await radios.count()
            if radio_count >= 1:
                target_radio = radios.first
                for i in range(radio_count):
                    cand = radios.nth(i)
                    try:
                        label_text = await cand.evaluate(
                            "el => (el.closest('mat-radio-button, .mdc-form-field, label')?.innerText || '')"
                        )
                    except Exception:
                        label_text = ""
                    if any(lbl.lower() in label_text.lower() for lbl in CONFIRM_ALWAYS_LABELS):
                        target_radio = cand
                        break
                first_checked = await target_radio.is_checked()
                if not first_checked:
                    await target_radio.click(force=True)
                    await asyncio.sleep(0.8)
                    save_btn = await _locate_first_by_text(page, SAVE_LABELS, exact=True)
                    if save_btn is not None:
                        await save_btn.last.click(timeout=5000)
                        await asyncio.sleep(1.5)
                        _CONFIRMED_PROJECTS.add(self.project_id)
                        return
            back = page.locator(build_aria_selector("button", BACK_ARIA_LABELS)).last
            if await back.count() == 0:
                back = page.locator("button:has-text('arrow_back')").last
            if await back.count() > 0:
                await back.click(timeout=5000)
                await asyncio.sleep(1.0)
            _CONFIRMED_PROJECTS.add(self.project_id)
        except Exception:
            await self._close_overlays(page)

    async def open_session(self, page):
        """Open the project page, open the agent panel, start a new chat."""
        await self._close_overlays(page)
        await page.goto(self.project_url, wait_until="domcontentloaded", timeout=30_000)
        # Angular SPA hydration of the agent-centric prompt box can take ~7-9s after domcontentloaded.
        box = await self._wait_until(lambda: self._find_box(page), timeout_s=15.0, poll_s=0.5)
        await self._dismiss_cookie_bar(page)
        if box is None:
            comp = await self._first_visible(page.locator("button:has-text('edit_square')"))
            if comp is not None:
                await comp.click(timeout=5000)
                box = await self._wait_until(
                    lambda: self._find_box(page), timeout_s=5.0, poll_s=0.3
                )
        if box is None:
            cur_url = getattr(page, "url", "") or ""
            suffix = f" (url={cur_url})" if cur_url else ""
            raise GenerationError(f"Agent panel editor not found on project page{suffix}")
        await self._ensure_confirm_always(page)
        # Legacy side panel uses edit_square for new-session; new agent-centric UI already starts fresh.
        edit_sq = await self._last_visible(page.locator("button:has-text('edit_square')"))
        if edit_sq is not None:
            try:
                await edit_sq.click(timeout=5000)
                await asyncio.sleep(1.5)
            except Exception as exc:
                log.debug("Legacy edit_square new-session click skipped: %s", exc)
        if await page.locator("flow-ingredient-chip").count() > 0:
            clear_btn = await self._last_visible(
                page.locator(build_aria_selector("button", CLEAR_PROMPT_ARIA_LABELS))
            )
            if clear_btn is not None:
                try:
                    await clear_btn.click(timeout=3000)
                    await asyncio.sleep(0.5)
                except Exception as exc:
                    log.debug("Clear prompt chips click skipped: %s", exc)
        box = await self._wait_until(lambda: self._find_box(page), timeout_s=5.0, poll_s=0.25)
        if box is None:
            raise GenerationError("Agent editor lost after starting new session")
        return box

    async def _chip_matches(self, page, valid_ids: list[str], valid_toks: list[str]) -> bool:
        for i in valid_ids:
            if i and await page.locator(f"flow-ingredient-chip img[src*='{i}']").count() > 0:
                return True
        for t in valid_toks:
            if t and await page.locator(f"flow-ingredient-chip img[src*='{t}']").count() > 0:
                return True
        return False

    async def _is_asset_picker_open(self, page) -> bool:
        return await self._first_visible(page.locator(ASSET_PICKER_READY_SELECTOR)) is not None

    async def _open_asset_picker(self, page) -> None:
        await self._close_overlays(page)
        trigger_sel = build_add_media_trigger_selector()
        trigger = await self._wait_until(
            lambda: self._last_visible(page.locator(trigger_sel)),
            timeout_s=8.0,
            poll_s=0.2,
        )
        if trigger is None:
            raise GenerationError("Add media trigger not found in prompt box")
        if (await trigger.get_attribute("aria-expanded") or "").lower() == "true":
            if await self._is_asset_picker_open(page):
                return
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.3)
        await trigger.click(timeout=8000)
        opened = await self._wait_until(
            lambda: self._is_asset_picker_open(page),
            timeout_s=5.0,
            poll_s=0.2,
        )
        if not opened:
            await self._close_overlays(page)
            raise GenerationError("Asset picker did not open after clicking add-media trigger")

    async def _locate_upload_button_once(self, page):
        """Return a visible upload trigger button inside the open asset picker, or None."""
        containers = (".cdk-overlay-container", ".mobile-overlay", "[role='dialog']")
        exclude = ":not([role='tab']):not(.side-nav-list-item):not(.asset-item)"
        scoped_selectors = [
            f"{c} button.sidebar-upload-btn" for c in containers
        ] + [
            f"{c} button{exclude}:has(mat-icon:text-is('upload'))" for c in containers
        ]
        for lbl in UPLOAD_MEDIA_LABELS:
            escaped = lbl.replace("\\", "\\\\").replace("'", "\\'")
            for c in containers:
                scoped_selectors.append(f"{c} button{exclude}:text-is('{escaped}')")
                scoped_selectors.append(f"{c} button{exclude}:has(:text-is('{escaped}'))")
        for sel in scoped_selectors:
            vis = await self._last_visible(page.locator(sel))
            if vis is not None:
                return vis
        return None

    async def _switch_to_uploadable_picker_tab(self, page) -> bool:
        """Switch away from non-uploadable picker categories (e.g. Style/Character) to All/Uploads."""
        tabs = page.locator(
            ".cdk-overlay-container .side-nav-list-item, "
            ".cdk-overlay-container [role='tab'], "
            ".mobile-overlay [role='tab']"
        )
        tab_count = await tabs.count()
        if tab_count == 0:
            return False
        for label in UPLOAD_TAB_LABELS:
            for i in range(tab_count):
                tab = tabs.nth(i)
                try:
                    if not await tab.is_visible():
                        continue
                    txt = (await tab.inner_text() or "").strip()
                    if label.lower() in txt.lower():
                        if (await tab.get_attribute("aria-selected") or "").lower() == "true":
                            return False
                        await tab.click(timeout=5000)
                        return True
                except Exception:
                    continue
        return False

    async def _find_upload_trigger(self, page, *, timeout_s: float = 5.0):
        """Wait for the upload trigger button inside the open asset picker."""
        btn = await self._wait_until(
            lambda: self._locate_upload_button_once(page),
            timeout_s=min(timeout_s, 1.0),
            poll_s=0.15,
        )
        if btn is not None:
            return btn
        if await self._switch_to_uploadable_picker_tab(page):
            return await self._wait_until(
                lambda: self._locate_upload_button_once(page),
                timeout_s=timeout_s,
                poll_s=0.15,
            )
        remaining = max(0.0, timeout_s - 1.0)
        if remaining <= 0:
            return None
        return await self._wait_until(
            lambda: self._locate_upload_button_once(page),
            timeout_s=remaining,
            poll_s=0.15,
        )

    async def _select_and_add_row(self, page, row) -> None:
        cls = await row.get_attribute("class") or ""
        if "asset-item-active" not in cls:
            await row.click(timeout=5000)
            await asyncio.sleep(1.0)
        add_btn = page.locator(
            ".cdk-overlay-container button.detail-add-to-prompt-btn"
        )
        if await add_btn.count() == 0:
            add_btn = await _locate_first_by_text(page, ADD_TO_PROMPT_LABELS, exact=True)
        if add_btn is not None and await add_btn.count() > 0:
            await add_btn.last.click(timeout=5000)
            await asyncio.sleep(1.5)
        await self._close_overlays(page)

    async def _wait_for_asset_rows(self, page, *, timeout_s: float = 5.0) -> bool:
        """Wait boundedly for asset rows or an explicit empty-state node inside the open picker."""
        async def _rows_or_empty() -> bool:
            if await page.locator(".cdk-overlay-container button.asset-item").count() > 0:
                return True
            empty_sel = (
                ".cdk-overlay-container .empty-state, "
                ".cdk-overlay-container .no-results, "
                ".cdk-overlay-container .no-assets"
            )
            return await self._first_visible(page.locator(empty_sel)) is not None

        return bool(await self._wait_until(_rows_or_empty, timeout_s=timeout_s, poll_s=0.2))

    async def attach_media(self, page, pm: dict, media_id: str) -> dict:
        """Attach a project media item to the prompt box and verify its chip."""
        target = next(
            (m for m in pm.get("medias", [])
             if m["media_id"] == media_id or m["media_id"].startswith(media_id)),
            None,
        )
        if target is None:
            raise NotFoundError(f"Media {media_id} not found in project {self.project_id}")
        mid = target["media_id"]
        wf_id = target.get("workflow_id") or ""
        wf_medias = [
            m for m in pm.get("medias", [])
            if m["media_id"] == mid or (wf_id and m.get("workflow_id") == wf_id)
        ]
        valid_ids = [m["media_id"].replace("_upsampled", "") for m in wf_medias]
        valid_toks = [
            m["poster_url"].split("/asb/")[-1][:60]
            for m in wf_medias
            if "/asb/" in (m.get("poster_url") or "")
        ]
        if await self._chip_matches(page, valid_ids, valid_toks):
            return target

        await self._open_asset_picker(page)
        await self._wait_for_asset_rows(page)

        # Strategy 1: direct match by media_id or workflow poster token(s)
        direct_selectors = [
            f".cdk-overlay-container button.asset-item:has([src*='{i}'])"
            for i in dict.fromkeys(valid_ids) if i
        ] + [
            f".cdk-overlay-container button.asset-item:has([src*='{t}'])"
            for t in dict.fromkeys(valid_toks) if t
        ]
        for sel in direct_selectors:
            loc = page.locator(sel)
            if await loc.count() == 1:
                await self._select_and_add_row(page, loc.first)
                if await self._chip_matches(page, valid_ids, valid_toks):
                    return target

        # Strategy 2: search by workflow display_name and verify chip per candidate row
        title = (target.get("display_name") or "").strip()
        for idx in range(6):
            if await page.locator(".cdk-overlay-container button.asset-item").count() == 0:
                await self._open_asset_picker(page)
                await self._wait_for_asset_rows(page)
            if title:
                search = page.locator(
                    build_aria_selector(
                        "input", SEARCH_ASSET_ARIA_LABELS, prefix=".cdk-overlay-container "
                    )
                ).first
                if await search.count() > 0:
                    await search.fill(title[:40])
                    await asyncio.sleep(1.8)
            rows = page.locator(".cdk-overlay-container button.asset-item")
            if idx >= await rows.count():
                break
            await self._select_and_add_row(page, rows.nth(idx))
            if await self._chip_matches(page, valid_ids, valid_toks):
                return target
            # Wrong duplicate media attached; reset session before next row
            await self.open_session(page)

        await self._close_overlays(page)
        raise GenerationError(f"Could not attach media {mid} in agent asset picker")

    async def upload_media(self, page, rpc, file_path: str) -> dict:
        """Upload a local media file into the project and attach its chip."""
        p = Path(file_path).expanduser().resolve()
        if not p.is_file():
            raise NotFoundError(f"Local media file not found: {file_path}")
        before = {
            m["media_id"]
            for m in (await rpc.list_project_media(self.project_id))["medias"]
        }
        await self._open_asset_picker(page)
        try:
            upload_btn = await self._find_upload_trigger(page)
            if upload_btn is None:
                raise GenerationError("Upload media trigger not found in asset picker")
            async with page.expect_file_chooser(timeout=15_000) as fc:
                await upload_btn.click(timeout=8000)
            chooser = await fc.value
            await chooser.set_files(str(p))

            new_id = None
            for _ in range(20):
                await asyncio.sleep(2.5)
                pm = await rpc.list_project_media(self.project_id)
                for m in pm["medias"]:
                    if m["media_id"] not in before:
                        new_id = m["media_id"]
                        break
                if new_id:
                    await self._close_overlays(page)
                    return await self.attach_media(page, pm, new_id)
            raise GenerationError(f"Uploaded file {p.name} did not appear in project media list")
        finally:
            await self._close_overlays(page)

    async def attach_or_upload(self, page, rpc, pm: dict, media_or_path: str) -> dict:
        """Attach either a local file path or an existing project media_id."""
        if Path(media_or_path).expanduser().is_file():
            return await self.upload_media(page, rpc, media_or_path)
        return await self.attach_media(page, pm, media_or_path)

    async def _chips_ready(self, page) -> bool:
        return await page.locator(PROMPT_BOX_BUSY_CHIP_SELECTOR).count() == 0

    @staticmethod
    async def _read_editor_text(box) -> str:
        try:
            val = await box.evaluate(
                "e => (typeof e.value === 'string' ? e.value : (e.innerText || e.textContent || ''))"
            )
            return (val or "").strip()
        except Exception:
            try:
                return ((await box.inner_text()) or "").strip()
            except Exception:
                return ""

    async def _find_enabled_submit_button(self, page):
        loc = page.locator(PROMPT_BOX_SUBMIT_SELECTOR)
        count = await loc.count()
        for i in range(count - 1, -1, -1):
            el = loc.nth(i)
            try:
                if not await el.is_visible():
                    continue
                if hasattr(el, "is_enabled") and not await el.is_enabled():
                    continue
                if (await el.get_attribute("aria-disabled") or "").lower() == "true":
                    continue
                cls = (await el.get_attribute("class") or "")
                if "mat-mdc-button-disabled" in cls:
                    continue
                return el
            except Exception:
                continue
        return None

    async def _submit(self, page, box, text: str):
        await self._close_overlays(page)
        await self._wait_until(
            lambda: self._chips_ready(page),
            timeout_s=10.0,
            poll_s=0.2,
        )
        target_box = box or await self._find_box(page)
        if target_box is None:
            raise GenerationError("Prompt editor not found in flow-base-prompt-box")

        # Normalize newlines so ProseMirror never interprets Enter as a premature submit.
        clean_text = re.sub(r"[\r\n]+", " ", text or "").strip()
        if not clean_text:
            raise GenerationError("Prompt text is empty")

        async def _focus_and_insert() -> str:
            try:
                await target_box.click(timeout=8000)
            except Exception:
                await target_box.evaluate("e => e.focus()")
            await asyncio.sleep(0.2)
            if hasattr(page.keyboard, "insert_text"):
                await page.keyboard.insert_text(clean_text)
            else:
                await page.keyboard.type(clean_text, delay=25)
            await asyncio.sleep(0.2)
            return await self._read_editor_text(target_box)

        written = await _focus_and_insert()
        if not written:
            written = await _focus_and_insert()
        if not written:
            raise GenerationError("Prompt editor remained empty after text insertion")

        submit_btn = await self._wait_until(
            lambda: self._find_enabled_submit_button(page),
            timeout_s=10.0,
            poll_s=0.2,
        )
        if submit_btn is None:
            raise GenerationError(
                "Submit button in flow-base-prompt-box remained disabled after inserting prompt"
            )
        await submit_btn.click(timeout=15_000)

    async def _click_retry_once(self, page) -> bool:
        for label in RETRY_LABELS:
            retry = page.get_by_text(label, exact=True)
            for i in range(await retry.count()):
                el = retry.nth(i)
                try:
                    if await el.is_visible():
                        await el.click(timeout=8000)
                        return True
                except Exception:
                    continue
        return False

    async def _wait_card(self, page, timeout_s: float) -> Optional[str]:
        """Wait for a live confirmation card; expand compact card or open chat if needed."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        retried = False
        opened_conversation = False
        idle_ticks = 0
        while loop.time() < deadline:
            await asyncio.sleep(4)
            try:
                if await page.evaluate(_FIND_LIVE_APPROVE):
                    await asyncio.sleep(1.5)
                    return await page.evaluate(_CARD_TEXT)
                # 2027 compact card hides <flow-permission-actions> while collapsed
                # even though stop-icon-button remains visible; expand it before polling further.
                expand_btn = await self._first_visible(page.locator(CARD_EXPAND_BUTTON_SELECTOR))
                if expand_btn is not None:
                    await expand_btn.click(timeout=5000)
                    await asyncio.sleep(0.5)
                    if await page.evaluate(_FIND_LIVE_APPROVE):
                        await asyncio.sleep(1.0)
                        return await page.evaluate(_CARD_TEXT)
                if not retried and await page.evaluate(_HAS_ERROR):
                    if await self._click_retry_once(page):
                        retried = True
                        idle_ticks = 0
                        continue
                busy = await self._first_visible(page.locator(STOP_BUTTON_SELECTOR)) is not None
                if not busy:
                    idle_ticks += 1
                    if idle_ticks >= 2 and not opened_conversation:
                        open_conv = await self._first_visible(
                            page.locator(OPEN_CONVERSATION_TRIGGER_SELECTOR)
                        )
                        if open_conv is not None:
                            await open_conv.click(timeout=5000)
                            opened_conversation = True
                            idle_ticks = 0
                            await asyncio.sleep(1.5)
                            continue
                    if idle_ticks >= 3:
                        return None
                else:
                    idle_ticks = 0
            except Exception:
                continue
        return None

    @staticmethod
    def _normalize_control_label(text: str) -> str:
        lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
        filtered = [line for line in lines if line.lower() not in ("check", "close", "done")]
        return " ".join(filtered or lines).strip()

    @staticmethod
    async def _is_live_approve_node(el, *, exclude_permission_containers: bool = False) -> bool:
        if not await el.is_visible():
            return False
        if hasattr(el, "is_enabled"):
            try:
                if not await el.is_enabled():
                    return False
            except Exception:
                pass
        try:
            perm_check = (
                " || Boolean(e.closest?.('flow-permission-actions, flow-permission-message'))"
                if exclude_permission_containers
                else ""
            )
            dead = await el.evaluate(
                f"""e => {{
                  const check = n => {{
                    if (!n) return false;
                    const cls = (n.className || '').toString();
                    return cls.includes('dimmed') || cls.includes('read-only')
                      || cls.includes('mat-mdc-button-disabled')
                      || n.disabled === true
                      || n.getAttribute?.('aria-disabled') === 'true';
                  }};
                  const ctrl = e.closest?.('button, [role="radio"], [role="button"], .option-row');
                  return check(e) || check(ctrl){perm_check};
                }}"""
            )
            if isinstance(dead, str):
                if any(tok in dead for tok in ("dimmed", "read-only", "mat-mdc-button-disabled")):
                    return False
            elif dead:
                return False
        except Exception:
            pass
        return True

    async def _read_control_label(self, el) -> str:
        aria = (await el.get_attribute("aria-label") or "").strip()
        if matches_any_label(aria, APPROVE_LABELS, exact=True):
            return aria
        raw = ""
        if hasattr(el, "evaluate"):
            try:
                res = await el.evaluate(_EXTRACT_CONTROL_LABEL_JS)
                if isinstance(res, str):
                    raw = res
            except Exception:
                raw = ""
        if not raw:
            try:
                raw = await el.inner_text()
            except Exception:
                raw = ""
        return self._normalize_control_label(raw)

    async def _approve(self, page) -> bool:
        """Real-input click on the live card's approve control (never DOM click)."""
        if hasattr(page, "locator"):
            for sel in ("flow-permission-actions button", "flow-permission-message [role='radio']"):
                loc = page.locator(sel)
                count = await loc.count()
                for i in range(count - 1, -1, -1):
                    el = loc.nth(i)
                    try:
                        if not await self._is_live_approve_node(el):
                            continue
                        label = await self._read_control_label(el)
                        if matches_any_label(label, APPROVE_LABELS, exact=True):
                            await el.click(timeout=8000)
                            return True
                    except Exception:
                        continue

        for label in APPROVE_LABELS:
            loc = page.get_by_text(label, exact=True)
            count = await loc.count()
            for i in range(count - 1, -1, -1):
                el = loc.nth(i)
                try:
                    if not await self._is_live_approve_node(el, exclude_permission_containers=True):
                        continue
                    await el.click(timeout=8000)
                    return True
                except Exception:
                    continue
        return False

    @staticmethod
    def parse_card(card_text: str) -> dict:
        """Extract {cost, duration_s, raw} from a confirmation card's text."""
        return {
            "cost": parse_credit_cost(card_text or ""),
            "duration_s": parse_duration_s(card_text or ""),
            "raw": card_text or "",
        }

    async def run_turn(self, page, text: str, *, card_timeout_s: float = 150,
                       verify_cost=None, require_card: bool = False) -> dict:
        """Submit one agent turn and approve its confirmation card.

        ``verify_cost`` is an optional callable(parsed_card) -> bool; when
        it returns False the card is NOT approved and GenerationError is
        raised — the tool never approves a quote it could not verify.
        Turns that produce no card at all (e.g. free image generations)
        return {"cost": None, "no_card": True} unless ``require_card`` is True.
        """
        box = await self._find_box(page)
        if box is None:
            raise GenerationError("Agent editor not available for new turn")
        await self._submit(page, box, text)
        card_text = await self._wait_card(page, card_timeout_s)
        if card_text is None:
            if require_card:
                raise GenerationError(
                    "Agent turn finished without presenting a confirmation card"
                )
            return {"cost": None, "duration_s": None, "no_card": True, "raw": ""}
        parsed = self.parse_card(card_text)
        if verify_cost is not None and not verify_cost(parsed):
            raise GenerationError(
                "Confirmation card quote could not be verified against the "
                f"official price — NOT approving. Card: {parsed}"
            )
        if not await self._approve(page):
            raise GenerationError("Approval click failed on confirmation card")
        parsed["no_card"] = False
        return parsed
