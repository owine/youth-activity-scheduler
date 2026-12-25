"""Claude client that performs structured extraction via tool use.

The model is prompted to call a `report_offerings` tool whose input_schema
mirrors `ExtractionResponse`. We extract the tool input, validate it with
pydantic, and compute per-call cost from token usage.

A generic `call_tool` method provides the same underlying pattern for other
discovery-specific tool calls (e.g. the classifier)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import ValidationError

from yas.llm.prompt import build_extraction_prompt
from yas.llm.schemas import ExtractedOffering, ExtractionResponse
from yas.logging import get_logger

log = get_logger("yas.llm.client")

# Public per-MTok pricing as (input, output), matched by model-ID prefix so dated
# snapshots (claude-haiku-4-5-20251001) resolve to their alias. Update if Anthropic
# revises. Longest prefix wins, so 4-x entries can't be shadowed by a shorter one.
#
# Cache-token rates are deliberately absent: this workload sends unique page HTML
# per call behind a content-hash cache, so there is no reusable prefix to cache.
_PRICING_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-4-6": (3.00, 15.00),
    # Also covers claude-sonnet-5-5 and claude-sonnet-5-6, which are priced the same.
    "claude-sonnet-5": (2.00, 10.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5-6": (4.00, 20.00),
    "claude-fable-5": (10.00, 50.00),
    "claude-fable-5-2": (8.00, 40.00),
    "claude-mythos-5-1": (10.00, 50.00),
    "claude-mythos-5-2": (8.00, 40.00),
}

# Models with a second rate card for long prompts, as prefix -> (max prompt tokens
# at the base rate, input, output). Past the threshold the whole call, output
# included, bills at the higher rate. Matched by the same prefix rules as above.
_LONG_PROMPT_PRICING_PER_MTOK: dict[str, tuple[int, float, float]] = {
    "claude-haiku-5-5": (100_000, 0.50, 2.50),
}

# Enough headroom for a listing page of many sessions. Truncation is now a hard
# error (see _call_messages), and unused output tokens are never billed, so the
# only cost of a generous cap is the ceiling we never hit. 20000 is the old 16000
# scaled by Haiku 5.5's tokenizer, which counts the same text as ~25-30% more
# tokens, and thinking now spends from the same budget. It stays under the
# 21,333 the SDK allows without streaming.
DEFAULT_MAX_TOKENS = 20000

# Extraction lets the model think before it calls report_offerings: tool_choice
# "auto" plus this effort, instead of a forced call, which skips thinking. On real
# registered pages that cut omitted offerings and invented years for about
# +$0.0002 a page. "medium" is Haiku 5.5's default; it is sent explicitly so an
# upstream default change can't move it.
EXTRACTION_EFFORT = "medium"

# Models that reject `output_config.effort` with a 400: everything before Opus 4.5
# and Sonnet 4.6, in both alias and dated forms (claude-sonnet-4-0,
# claude-sonnet-4-20250514, claude-4-sonnet-20250514). They get the forced tool call
# this client always sent, so setting YAS_LLM_EXTRACTION_MODEL back to
# claude-haiku-4-5-20251001 restores the old request shape. Only the higher
# DEFAULT_MAX_TOKENS differs, which only gives more room before truncation.
_NO_EFFORT_PREFIXES = (
    "claude-haiku-4-5",
    "claude-sonnet-4-5",
    "claude-sonnet-4-0",
    "claude-sonnet-4-2",  # dated claude-sonnet-4-2025MMDD
    "claude-opus-4-0",
    "claude-opus-4-1",
    "claude-opus-4-2",  # dated claude-opus-4-2025MMDD
    "claude-4-",  # claude-4-sonnet-*, claude-4-opus-*
    "claude-3",
)

# Models that reject a forced tool_choice with a 400 ("tool_choice: type "tool" and
# "any" are not supported for this model"). call_tool, which forces its tool
# everywhere else, sends them tool_choice auto at CALL_TOOL_EFFORT instead.
_NO_FORCED_TOOL_PREFIXES = (
    "claude-sonnet-5-5",
    "claude-sonnet-5-6",
    "claude-opus-5-5",
    "claude-opus-5-6",
    "claude-fable-5-1",
    "claude-fable-5-2",
    "claude-mythos-5-1",
    "claude-mythos-5-2",
)
CALL_TOOL_EFFORT = "low"

# Whenever a call can think, its max_tokens is raised to at least this, because
# thinking spends from the same budget. The digest top-line asks for 256, which is
# sized for an answer with no thinking. The Opus and Fable models listed above can't
# turn thinking off, and unused tokens aren't billed, so the floor costs nothing.
_THINKING_MAX_TOKENS_FLOOR = 2048

# Other stop reasons whose tool input must be discarded even if it parses, for the
# same reason as max_tokens (see _call_messages). The first cuts the reply short when
# prompt plus output fill the context window. The second needs a strict tool or an
# output format, which this client doesn't send today.
_UNUSABLE_STOP_REASONS = frozenset({"model_context_window_exceeded", "schema_enforcement_failed"})


@dataclass(frozen=True)
class ExtractionResult:
    offerings: list[ExtractedOffering]
    model: str
    cost_usd: float


class ExtractionError(Exception):
    """LLM call succeeded but output didn't conform to our schema.

    `cost_usd` is what the failed call is estimated to have cost, from its usage,
    so crawl-run totals include calls that produced nothing usable."""

    def __init__(self, raw: str, detail: str, *, cost_usd: float = 0.0):
        super().__init__(detail)
        self.raw = raw
        self.detail = detail
        self.cost_usd = cost_usd


class ExtractionRefused(ExtractionError):
    """The model's safety classifiers declined the page (`stop_reason: "refusal"`).

    A subclass so every `except ExtractionError` still catches it, while callers that
    care can tell a classifier decision from a parse failure. `category` is the API's
    `stop_details.category` (e.g. "general_harms"), or None when it sends none.
    """

    def __init__(self, raw: str, detail: str, category: str | None, *, cost_usd: float = 0.0):
        super().__init__(raw=raw, detail=detail, cost_usd=cost_usd)
        self.category = category


class ToolCallError(Exception):
    """Generic tool-use call failed — model did not invoke the requested tool."""

    def __init__(self, raw: str, detail: str, *, cost_usd: float = 0.0):
        super().__init__(detail)
        self.raw = raw
        self.detail = detail
        self.cost_usd = cost_usd


class _ToolUseFailure(Exception):
    """Internal: the call returned, but not a usable tool input.

    Carries a ready-made `detail` so the public wrappers only have to pick which
    exception type to re-raise as. `refused` marks a `stop_reason: "refusal"`, with
    the API's category when it sends one.
    """

    def __init__(
        self,
        raw: str,
        detail: str,
        *,
        cost_usd: float,
        refused: bool = False,
        category: str | None = None,
    ):
        super().__init__(detail)
        self.raw = raw
        self.detail = detail
        self.cost_usd = cost_usd
        self.refused = refused
        self.category = category


class LLMClient(Protocol):
    async def extract_offerings(
        self, *, html: str, url: str, site_name: str
    ) -> ExtractionResult: ...

    async def call_tool(
        self,
        *,
        system: str,
        user: str,
        tool_name: str,
        tool_description: str,
        input_schema: dict[str, Any],
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ) -> tuple[dict[str, Any], str, float]: ...


def _tool_schema() -> dict[str, Any]:
    """input_schema for the report_offerings tool — derived from Pydantic."""
    return ExtractionResponse.model_json_schema()


class AnthropicClient:
    """Production LLM client backed by the Anthropic SDK."""

    def __init__(
        self,
        api_key: str,
        model: str = "claude-haiku-5-5",
        *,
        sdk_client: Any | None = None,
    ) -> None:
        self._model = model
        if sdk_client is not None:
            self._client = sdk_client
        else:
            # Import lazily so tests can run without the SDK wired up.
            from anthropic import AsyncAnthropic

            self._client = AsyncAnthropic(api_key=api_key)

    async def _call_messages(
        self,
        *,
        system: str,
        user: str,
        tool_name: str,
        tool_description: str,
        input_schema: dict[str, Any],
        max_tokens: int = DEFAULT_MAX_TOKENS,
        effort: str | None = None,
    ) -> tuple[dict[str, Any], str, float]:
        """`effort=None` forces the tool call, so the model doesn't think first.
        With an effort level the call is `tool_choice: auto` and the model may
        think; the system prompt must then tell it to call the tool, and a reply
        without the call fails below like any other missing call."""
        tool = {
            "name": tool_name,
            "description": tool_description,
            "input_schema": input_schema,
        }
        mode: dict[str, Any] = (
            {"tool_choice": {"type": "tool", "name": tool_name}}
            if effort is None
            else {"tool_choice": {"type": "auto"}, "output_config": {"effort": effort}}
        )
        if effort is not None:
            max_tokens = max(max_tokens, _THINKING_MAX_TOKENS_FLOOR)
        msg = await self._client.messages.create(
            model=self._model,
            max_tokens=max_tokens,
            system=system,
            tools=[tool],
            messages=[{"role": "user", "content": user}],
            **mode,
        )
        stop_reason = str(getattr(msg, "stop_reason", "?"))
        # Priced up front so every failure below can report what the call cost.
        cost = _estimate_cost_usd(msg)
        # A refusal is an HTTP 200, so no SDK exception fires. It can also land
        # mid-generation, leaving a partial tool input that parses as a short list,
        # the same hazard as max_tokens below. Check it before reading content.
        if stop_reason == "refusal":
            category = getattr(getattr(msg, "stop_details", None), "category", None)
            raise _ToolUseFailure(
                raw=_dump_msg(msg),
                detail=f"model declined the request (stop_reason=refusal, category={category})",
                cost_usd=cost,
                refused=True,
                category=category,
            )
        # A max_tokens cutoff truncates the tool input mid-JSON. It may still parse
        # into a well-formed-but-short result, which the reconciler would read as
        # "these offerings are gone" and withdraw. Never let it through.
        if stop_reason == "max_tokens":
            raise _ToolUseFailure(
                raw=_dump_msg(msg),
                detail=(
                    f"response truncated at max_tokens={max_tokens} "
                    f"(stop_reason=max_tokens); result is incomplete"
                ),
                cost_usd=cost,
            )
        if stop_reason in _UNUSABLE_STOP_REASONS:
            raise _ToolUseFailure(
                raw=_dump_msg(msg),
                detail=f"response is incomplete or invalid (stop_reason={stop_reason})",
                cost_usd=cost,
            )
        tool_input = _find_tool_input(msg, tool_name)
        if tool_input is None:
            raise _ToolUseFailure(
                raw=_dump_msg(msg),
                detail=f"model stopped without calling {tool_name} (stop_reason={stop_reason})",
                cost_usd=cost,
            )
        model = str(getattr(msg, "model", self._model))
        return tool_input, model, cost

    async def call_tool(
        self,
        *,
        system: str,
        user: str,
        tool_name: str,
        tool_description: str,
        input_schema: dict[str, Any],
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ) -> tuple[dict[str, Any], str, float]:
        # Forced (no thinking) wherever the model allows it, including the default
        # Haiku 5.5: neither the digest top-line nor the /discover classifier was in
        # the Haiku 5.5 eval, so they keep the request they always sent.
        forced_rejected = self._model.startswith(_NO_FORCED_TOOL_PREFIXES)
        try:
            return await self._call_messages(
                system=system,
                user=user,
                tool_name=tool_name,
                tool_description=tool_description,
                input_schema=input_schema,
                max_tokens=max_tokens,
                effort=CALL_TOOL_EFFORT if forced_rejected else None,
            )
        except _ToolUseFailure as exc:
            raise ToolCallError(raw=exc.raw, detail=exc.detail, cost_usd=exc.cost_usd) from exc

    async def extract_offerings(self, *, html: str, url: str, site_name: str) -> ExtractionResult:
        system, user = build_extraction_prompt(html=html, url=url, site_name=site_name)
        try:
            tool_input, model, cost = await self._call_messages(
                system=system,
                user=user,
                tool_name="report_offerings",
                tool_description="Report the list of offerings extracted from the page.",
                input_schema=_tool_schema(),
                effort=None if self._model.startswith(_NO_EFFORT_PREFIXES) else EXTRACTION_EFFORT,
            )
        except _ToolUseFailure as exc:
            if exc.refused:
                raise ExtractionRefused(
                    raw=exc.raw, detail=exc.detail, category=exc.category, cost_usd=exc.cost_usd
                ) from exc
            raise ExtractionError(raw=exc.raw, detail=exc.detail, cost_usd=exc.cost_usd) from exc
        try:
            parsed = ExtractionResponse.model_validate(tool_input)
        except ValidationError as exc:
            raise ExtractionError(raw=str(tool_input), detail=str(exc), cost_usd=cost) from exc
        return ExtractionResult(
            offerings=list(parsed.offerings),
            model=model,
            cost_usd=cost,
        )


def _find_tool_input(msg: Any, tool_name: str = "report_offerings") -> dict[str, Any] | None:
    for block in getattr(msg, "content", []) or []:
        if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == tool_name:
            inp = getattr(block, "input", None)
            if isinstance(inp, dict):
                return inp
    return None


def _dump_msg(msg: Any) -> str:
    """A diagnostic handle for the failed call — deliberately not the response body.

    The assistant message echoes scraped page content, and the truncation path
    calls this exactly when that content is largest. Log the request id and
    stop_reason; pull the body from the Anthropic console if you need it.
    """
    return (
        f"id={getattr(msg, 'id', '?')} "
        f"stop_reason={getattr(msg, 'stop_reason', '?')} "
        f"model={getattr(msg, 'model', '?')}"
    )


def _longest_prefix(model: str, prefixes: Iterable[str]) -> str:
    match = ""
    for prefix in prefixes:
        if model.startswith(prefix) and len(prefix) > len(match):
            match = prefix
    return match


def _rate_for(model: str, prompt_tokens: int) -> tuple[float, float] | None:
    long_match = _longest_prefix(model, _LONG_PROMPT_PRICING_PER_MTOK)
    if long_match:
        threshold, in_per_mtok, out_per_mtok = _LONG_PROMPT_PRICING_PER_MTOK[long_match]
        if prompt_tokens > threshold:
            return in_per_mtok, out_per_mtok
    match = _longest_prefix(model, _PRICING_PER_MTOK)
    return _PRICING_PER_MTOK[match] if match else None


def _estimate_cost_usd(msg: Any) -> float:
    """Price the call from the model that actually answered.

    An unknown model yields 0.0 plus a warning rather than a guess: a missing
    number is visibly missing, whereas one silently computed at the wrong tier
    corrupts the spend totals surfaced on crawl runs.
    """
    usage = getattr(msg, "usage", None)
    if usage is None:
        return 0.0
    model = str(getattr(msg, "model", "") or "")
    inp = getattr(usage, "input_tokens", 0) or 0
    out = getattr(usage, "output_tokens", 0) or 0
    rate = _rate_for(model, prompt_tokens=inp)
    if rate is None:
        log.warning("llm.unknown_model_pricing", model=model)
        return 0.0
    in_per_mtok, out_per_mtok = rate
    return (inp / 1_000_000) * in_per_mtok + (out / 1_000_000) * out_per_mtok
