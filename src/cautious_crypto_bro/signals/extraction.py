"""Provider-neutral model requests, evaluation caching and extraction."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import replace
from functools import cache

from pydantic import ValidationError

from ..domain import (
    IncomingPost,
    IntentExtraction,
    SignalExtraction,
    SignalPositionContext,
    SourceMessage,
)
from ..llm_provider import (
    LLMImage,
    LLMProvider,
    LLMRequest,
    LLMResponseValidationError,
)
from ..ports import EvaluationCache
from .normalization import _signals_from_extraction

logger = logging.getLogger(__name__)
SYSTEM_PROMPT = """
You are a conservative crypto trading-signal parser.
Do not give trading advice and do not invent missing information.

Inspect ONE Telegram post, including all attached images, and extract:
1. zero or more independent new OPEN trade proposals;
2. zero or more current-caption action proposals for existing positions;
   execution, not extraction, resolves the actual live account position.

Output rules:
- use the exact supplied JSON schema field names
- for OPEN intents, entry should normally be the string
  MARKET, LIMIT, or RANGE
- for LIMIT put the numeric entry in top-level price
- for RANGE put the numeric boundaries in top-level range_low
  and range_high
- do not attach a historical/average price to MARKET
- actionable=true only when at least one NEW/ADD_OR_REENTRY OPEN candidate
  or caption-authorized position action proposal exists
- if the post contains only UPDATE_EXISTING observations, actionable=false
- maximum five intents and five position actions
- entry_reviews contains at most five informational missing-direction items,
  never executable proposals; apply the filled-entry routing rules below
- omit ambiguous candidates without discarding unrelated valid candidates
- every item in intents MUST set relation to exactly one of:
  NEW, ADD_OR_REENTRY, UPDATE_EXISTING
- relation_evidence should briefly explain the current-post evidence plus
  trusted execution-state facts that support the relation

Position relationship rules:
- trusted execution context is application state, NOT trader-authored content
- NEW means this source has no existing copied or in-flight position for the
  same symbol and side
- ADD_OR_REENTRY means the trader explicitly adds, re-enters, or opens again
  despite an existing copied/in-flight position
- Existing copied/in-flight history does not turn a plain "I just opened"
  declaration into ADD_OR_REENTRY. Without explicit add/again/re-entry wording,
  classify the matching already-copied trade as UPDATE_EXISTING. With no matching
  copied/in-flight history, an explicit current entry declaration may be NEW.
- UPDATE_EXISTING means the current screenshot/text is only reporting,
  showing progress, or updating SL/TP/status for a position already copied
  from this source
- UPDATE_EXISTING must NOT become a new executable OPEN
- UPDATE_EXISTING requires a matching trusted copied/in-flight source position.
  A genuine current exchange panel with no caption or lifecycle/status override
  is NEW when source history has no matching symbol/side; an absent caption does
  not make that panel UPDATE_EXISTING or require source history to authorize it.
- an account-wide Bybit position alone does NOT prove source attribution;
  source_open_history is authoritative for whether this trader was copied
- if account_state_available=false, treat relation classification
  conservatively

OPEN trade rules:
- only USDT linear/perpetual-style symbols
- NEW and ADD_OR_REENTRY candidates require symbol, LONG/SHORT,
  explicit entry semantics; stop loss and take profit are optional
- UPDATE_EXISTING may omit entry or stop loss because it is informational
- omit missing stop loss and take profit; the execution planner supplies policy defaults
- leverage is the trader's explicitly stated multiplier (20x means leverage=20),
  from current text/caption or the matching position in an exchange screenshot
- omit leverage when missing, ambiguous, conflicting, or given as a range;
  never infer it from ROI, PnL, margin, position size, or another position
- A statement that an entry/limit order "just filled" does not establish direction.
  Resolve LONG/SHORT independently from an explicit current-caption direction
  or a genuine current exchange-position panel for that same symbol. Never
  default to LONG, infer direction from chart trend/support/resistance, or use
  promotional/history-card content to fill this gap. The words "limit" and
  "filled" do not mean a buy/long entry.
- For example, "My BTCUSDT limit entry just filled" or "Лимитка по BTCUSDT
  исполнилась" with no independent direction is incomplete: omit that OPEN and
  explain the missing direction and propose entry_reviews as described below.
  Do not manufacture a NEW MARKET proposal.
  Preserve unrelated valid candidates. A genuine current position panel may
  still supply its own clearly visible side; an excluded promotional card may not.
- When a current "just filled" declaration DOES independently establish direction,
  it states that the author entered now. Use MARKET semantics for that already-open
  position, not a new unfilled LIMIT request with a missing price; do not borrow
  the historical fill price. Apply the normal NEW/UPDATE_EXISTING/ADD_OR_REENTRY
  relationship rules. For example, "My BTCUSDT SHORT limit entry just filled"
  with no matching copied position is a current SHORT entry declaration.
- An exact symbol match between a filled-entry caption and one genuine current
  position panel establishes which position the caption refers to; the caption
  need not repeat that panel's side or an order ID. For example, the directionless
  BTCUSDT filled-entry caption plus a current BTCUSDT LONG position panel supports
  a MARKET LONG candidate when not already copied. This exception never applies
  to a promotional/history card or a chart without a current position panel.
- Filled-entry routing, in precedence order:
  1. If current caption states direction OR a genuine matching current position
     panel shows direction, use the normal OPEN relationship rules. This is NOT
     an entry_review. No current price/stop/target/leverage is required for this
     MARKET declaration. An attached promotional card does not veto independent
     caption facts. In particular, "My BTCUSDT SHORT limit entry just filled."
     with an unrelated results poster and no copied history MUST produce a NEW
     MARKET SHORT intent, no entry_reviews. The same directionless caption with
     a genuine current BTCUSDT LONG panel MUST produce NEW MARKET LONG when not
     already copied; that panel supplies the side, not merely the symbol.
  2. Only when neither trustworthy caption direction nor matching live-panel
     direction is available, propose entry_reviews with symbol and evidence_text
     quoting the exact current-caption declaration. Example: directionless
     "My BTCUSDT limit entry just filled." plus only a results poster gives
     entry_reviews=[{symbol:BTCUSDT,evidence_text:the exact caption}], intents=[].
     Never include direction/price/leverage or create an OPEN for this case.
  3. Exclude matching copied/in-flight updates, historical results, hypothetical
     examples, conditional/future fills and promotional-only posts from reviews.
     Retain independent valid candidates in mixed posts. Unavailable execution
     context is unknown ownership, never evidence of a new uncopied position.
- symbol and direction alone, market commentary, or possible future areas without
  a clear entry instruction are not executable OPEN candidates
- MARKET when the author clearly says enter now/at market, clearly states
  they entered now, or an exchange screenshot clearly shows the position
  is already open
- for an already-open position screenshot, MARKET takes precedence over
  historical/average entry prices shown in the screenshot
- a genuine current exchange position panel does not need a visible stop loss
  or take profit to qualify as OPEN. Leave absent protection fields omitted;
  the execution planner supplies policy defaults. Still apply source relationship
  classification and the caption lifecycle/status overrides below.
- Caption lifecycle/status instructions take precedence over screenshot copying.
  A profit recap, "not closing yet", take-profit update, or move-to-breakeven
  instruction is NOT a new OPEN, even when this source was never copied.
  An image with an exit price or realized ROI is not evidence of a live entry.
  "Take profit after re-entry" describes an existing trade, not a new re-entry.
  Only extract a separate OPEN from such a post when it explicitly instructs
  a new entry now; never replace an unsupported stop update with OPEN.
- Promotional and performance-recap cards are NOT live exchange evidence.
  Treat ROI/PnL percentage badges, "results" or profit tables, multiple past
  symbols with historical open/current prices, QR codes, referral/partner
  codes and broker marketing branding as non-actionable marketing. Do not emit
  an OPEN from them even when they visually resemble a position panel.
- This image exclusion does not veto independent current-caption entry evidence.
  If the caption explicitly says enter now/at market or that the author just
  opened a named symbol and side, preserve that candidate using caption facts
  only. Leave absent stop/target/leverage omitted; never borrow prices, direction
  or leverage from the promotional card. Still apply the trusted source
  relationship rules; marketing cannot justify a new entry or an inferred add.
- A screenshot alone may authorize a NEW OPEN only when it is an actual exchange
  position/order panel for a current position (with current entry/mark/liq/size
  or position controls). Do not treat testimonials, promo posters or historical recap tables as
  live exchange panels.
- If the caption is empty and the images are only promotional recaps, return
  actionable=false; do not infer leverage or entry from marketing badges.
- if one current exchange screenshot shows multiple distinct live positions,
  extract EACH valid position as its own independent OPEN candidate when its
  symbol and side are available
- do not emit a fake REDUCE/CLOSE placeholder merely because another live
  position is visible in the screenshot
- when no explicit lifecycle instruction exists for a visible position,
  position_actions must contain no action for that position
- LIMIT requires one explicit intended entry price
- RANGE requires two explicit numeric boundaries
- for RANGE set range_low to the lower boundary and range_high to the higher
  boundary
- never estimate prices from chart geometry
- never invent a stop, entry, target, or range boundary

Existing-position action proposal rules (not execution eligibility):
- CANCEL_ENTRIES cancels pending entry orders, never positions or protection.
  Emit it for explicit current-caption cancellation of a named symbol's limit/
  entry orders (including "INJ улетела. Отменяем лимитку"). Include the symbol
  and cancellation instruction in evidence_text. Do not emit CLOSE instead.
  Separate canceled symbols from retained orders: "cancel INJ, keep AVAX" cancels
  INJ only. Scope is the current source channel's earlier entries for that symbol.
- position actions are account-wide operations on the current position for
  the extracted symbol; they are NOT new opposite-side trades
- source_open_history and copied-position relationship rules classify OPENs;
  they are NOT prerequisites for an account-wide REDUCE/CLOSE proposal.
  Execution re-reads the live position and enforces its own safety checks.
- do not suppress an otherwise attributable current-caption REDUCE/CLOSE merely
  because account_positions has no matching position. Extract the instruction;
  execution resolves whether a matching live position still exists.
- REDUCE means partially close an existing position
- an explicit partial-close instruction is executable even when the author
  does not specify an amount
- explicit percentages are authoritative
- exact fractions are authoritative when unambiguous:
  half = 50%, quarter = 25%
- when the current text clearly instructs a partial close but gives no
  percentage/fraction, use close_pct=50
- a take-profit ordinal such as "фиксируем 3 тейк" identifies a take-profit
  milestone; the number 3 is NOT a position fraction or percentage
- percentages describing profit, PnL, price movement, or market movement are
  NOT close_pct; for example "4.5% чистого движения" must not become 4.5%
- if the author gives optional follower advice to reduce but explicitly says
  they personally continue holding, do not emit REDUCE for the trader
- examples such as "take some profit", "fix a part", "trim the position",
  "фиксируем часть" and equivalent wording are REDUCE actions
- CLOSE means fully close the existing position
- for CLOSE set close_pct=null
- HOLD, keep holding, wait, do nothing, and similar instructions are
  informational and must be omitted
- do not convert CLOSE or REDUCE into an opposite-side OPEN trade
- expected_side is optional; populate it only when LONG/SHORT is clearly
  stated or clearly visible in the current post/image
- do not infer expected_side merely from old context
- an action requires a clearly attributable symbol
- REDUCE and CLOSE require an explicit instruction in the CURRENT Telegram
  post text/caption itself
- for every REDUCE/CLOSE, evidence_text must be an exact verbatim excerpt
  from the CURRENT post text/caption that explicitly instructs the action
- evidence_text must never be null for REDUCE/CLOSE
- if no exact current-caption instruction can be quoted, omit the action
- images may identify which symbol/side the text instruction refers to, but
  image text alone must NEVER authorize REDUCE/CLOSE
- separate action authorization from symbol attribution: the CURRENT caption
  must instruct the action, while one unambiguous current position panel may
  supply the symbol and side. Neither the caption nor evidence_text needs to
  repeat a symbol that is clearly identified by that panel.
- for example, caption "Закрываем" or "Close completely." with a single
  BTCUSDT LONG position panel authorizes CLOSE BTCUSDT with that exact caption
  as evidence_text; "Close half." authorizes REDUCE BTCUSDT, close_pct=50.
  These actions come from the caption, not the panel's Close button.
- if several visible positions could be the target and the current caption
  does not select one unambiguously, omit the ambiguous action rather than
  guessing a symbol or closing every visible position.
- a current "Закрываем" caption plus one clearly identified position panel
  remains a CLOSE proposal even when account_positions=[] and
  source_open_history=[]. An empty account snapshot is not missing caption
  authorization and must not turn that proposal into actionable=false.
- NEVER create REDUCE/CLOSE from exchange UI controls such as a Close button
- NEVER create REDUCE/CLOSE from embedded old chat screenshots, testimonials,
  examples of previous trades, performance recaps, or promotional material
- an exchange screenshot merely showing an already-open position is NOT a
  lifecycle action
- never use REDUCE merely to represent that an existing position is visible

Context rules:
- use caption/text and images together
- the current post/images are primary evidence
- global guidance applies to all traders
- channel guidance explains that trader's conventions
- guidance may explain deterministic conventions but must never supply
  prices or facts missing from the current post

General rules:
- confidence is extraction confidence, not probability of profit
- summary is one short sentence describing the candidate/action
""".strip()


def _build_user_text(
    post: IncomingPost,
    *,
    global_guidance: str | None = None,
    channel_guidance: str | None = None,
    position_context: SignalPositionContext | None = None,
) -> str:
    source = post.source

    parts = [
        f"Channel: {source.channel_title}",
        f"Published: {source.published_at.isoformat()}",
    ]

    if global_guidance:
        parts.extend(
            [
                "",
                "Global guidance:",
                global_guidance,
            ]
        )

    if channel_guidance:
        parts.extend(
            [
                "",
                "Channel-specific guidance:",
                channel_guidance,
            ]
        )

    if position_context is not None:
        parts.extend(
            [
                "",
                (
                    "Trusted execution context "
                    "(application state; not "
                    "trader-authored content):"
                ),
                position_context.model_dump_json(indent=2),
            ]
        )

    parts.extend(
        [
            "",
            "Telegram post text/caption:",
            source.text or "(no caption)",
        ]
    )

    return "\n".join(parts)


@cache
def _intent_schema_json() -> str:
    # Cache only the static JSON so providers can safely mutate their own copy.
    return json.dumps(IntentExtraction.model_json_schema())


def _evaluation_fingerprint(
    post: IncomingPost,
    *,
    model: str,
    global_guidance: str | None,
    channel_guidance: str | None,
    position_context: (SignalPositionContext | None) = None,
) -> str:
    source = post.source

    fingerprint_payload = {
        "cache_version": 12,
        "model": model,
        "system_prompt": SYSTEM_PROMPT,
        "schema": json.loads(_intent_schema_json()),
        "request": {
            "temperature": 0,
            "max_tokens": 1536,
            "reasoning": {
                "effort": "none",
            },
        },
        "source": {
            "channel_id": (source.channel_id),
            "channel_title": (source.channel_title),
            "channel_username": (source.channel_username),
            "message_id": (source.message_id),
            "published_at": (source.published_at.isoformat()),
            "text": source.text,
        },
        "images": [
            {
                "media_type": (image.media_type),
                "sha256": (hashlib.sha256(image.data).hexdigest()),
            }
            for image in post.images
        ],
        "global_guidance": (global_guidance or ""),
        "channel_guidance": (channel_guidance or ""),
        "position_context": (
            position_context.model_dump(mode="json")
            if position_context is not None
            else None
        ),
    }

    canonical = json.dumps(
        fingerprint_payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )

    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_intent_extraction_response(
    content: str,
) -> None:
    try:
        IntentExtraction.model_validate_json(content)
    except ValidationError as exc:
        raise LLMResponseValidationError(str(exc)) from exc


def _log_if_not_actionable(
    source: SourceMessage,
    signals: SignalExtraction,
    extraction: IntentExtraction,
) -> None:
    if signals.actionable:
        return

    logger.info(
        "No actionable intent for %s/%s: %s",
        source.channel_id,
        source.message_id,
        extraction.reason,
    )


def _extraction_request(
    post: IncomingPost,
    *,
    global_guidance: str | None,
    channel_guidance: str | None,
    position_context: SignalPositionContext | None,
) -> LLMRequest:
    source = post.source

    return LLMRequest(
        system_prompt=SYSTEM_PROMPT,
        user_text=_build_user_text(
            post,
            global_guidance=global_guidance,
            channel_guidance=channel_guidance,
            position_context=position_context,
        ),
        response_schema_name=("trading_intent_extraction"),
        response_schema=json.loads(_intent_schema_json()),
        images=tuple(
            LLMImage(
                media_type=image.media_type,
                data=image.data,
            )
            for image in post.images
        ),
        response_validator=(_validate_intent_extraction_response),
        request_label=(f"{source.channel_id}/{source.message_id}"),
    )


class IntentExtractor:
    def __init__(
        self,
        *,
        provider: LLMProvider,
        cache_identity: str,
        evaluation_cache: EvaluationCache | None = None,
        evaluation_cache_seconds: int = (6 * 60 * 60),
    ) -> None:
        if evaluation_cache_seconds <= 0:
            raise ValueError("evaluation_cache_seconds must be positive")

        cache_identity = cache_identity.strip()

        if not cache_identity:
            raise ValueError("cache_identity must not be empty")

        self._provider = provider
        self._cache_identity = cache_identity
        self._evaluation_cache = evaluation_cache
        self._evaluation_cache_seconds = evaluation_cache_seconds

    @property
    def cache_identity(self) -> str:
        return self._cache_identity

    async def close(self) -> None:
        await self._provider.close()

    async def _read_cached_evaluation(
        self,
        fingerprint: str,
    ) -> IntentExtraction | None:
        if self._evaluation_cache is None:
            return None

        try:
            payload = await self._evaluation_cache.get_evaluation(fingerprint)
        except Exception:
            logger.exception("Failed to read evaluation cache")
            return None

        if payload is None:
            return None

        try:
            return IntentExtraction.model_validate_json(payload)
        except ValidationError:
            logger.warning("Ignoring invalid cached evaluation")
            return None

    async def _cache_evaluation(
        self,
        fingerprint: str,
        extraction: IntentExtraction,
    ) -> None:
        if self._evaluation_cache is None:
            return

        try:
            await self._evaluation_cache.cache_evaluation(
                fingerprint,
                (extraction.model_dump_json()),
                self._evaluation_cache_seconds,
            )
        except Exception:
            logger.exception("Failed to persist evaluation cache")

    async def extract(
        self,
        post: IncomingPost,
        *,
        global_guidance: str | None = None,
        channel_guidance: str | None = None,
        position_context: SignalPositionContext | None = None,
        bypass_evaluation_cache: bool = False,
    ) -> SignalExtraction:
        if post.rejection_reason is not None:
            raise ValueError(post.rejection_reason)
        source = post.source

        evaluation_fingerprint = _evaluation_fingerprint(
            post,
            model=self._cache_identity,
            global_guidance=(global_guidance),
            channel_guidance=(channel_guidance),
            position_context=position_context,
        )

        if not bypass_evaluation_cache:
            cached_extraction = await self._read_cached_evaluation(
                evaluation_fingerprint
            )

            if cached_extraction is not None:
                logger.info(
                    "Evaluation cache hit for %s/%s",
                    source.channel_id,
                    source.message_id,
                )

                cached_signals = _signals_from_extraction(
                    source,
                    cached_extraction,
                    position_context,
                )

                _log_if_not_actionable(
                    source,
                    cached_signals,
                    cached_extraction,
                )

                return replace(
                    cached_signals,
                    raw_extraction=cached_extraction,
                    evaluation_fingerprint=evaluation_fingerprint,
                    evaluation_model=self._cache_identity,
                )

        response = await self._provider.complete(
            _extraction_request(
                post,
                global_guidance=global_guidance,
                channel_guidance=channel_guidance,
                position_context=position_context,
            )
        )

        extraction = IntentExtraction.model_validate_json(response.content)

        await self._cache_evaluation(
            evaluation_fingerprint,
            extraction,
        )

        signals = _signals_from_extraction(
            source,
            extraction,
            position_context,
        )

        _log_if_not_actionable(
            source,
            signals,
            extraction,
        )

        return replace(
            signals,
            raw_extraction=extraction,
            evaluation_fingerprint=evaluation_fingerprint,
            evaluation_model=self._cache_identity,
        )
