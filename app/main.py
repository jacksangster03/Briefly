"""Application entry point and top-level orchestration functions.

Each function here represents a complete workflow:
- run_morning_briefing: fetch, process, format, deliver
- run_intraday_update: fetch new events, dedupe against sent, deliver
- run_breaking_check: poll for high-importance events, alert if threshold met
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, time, timedelta
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from sqlalchemy.exc import IntegrityError

try:
    import fcntl
except ImportError:  # pragma: no cover - non-Unix fallback
    fcntl = None

from app.briefing.email_formatter import EmailFormatter
from app.briefing.formatter import TelegramFormatter
from app.briefing.breaking_generator import BreakingAlertGenerator
from app.briefing.llm_email_renderer import LLMEmailRenderer
from app.briefing.morning_generator import MorningBriefingGenerator
from app.briefing.market_clock import build_market_clock_context
from app.briefing.session_delivery import (
    SessionDeliveryContext,
    canonical_session_message_key,
    claim_session_send,
    finalize_session_send_claim,
)
from app.schemas.delivery import EmailRenderResult
from app.briefing.session_materiality import compute_materiality
from app.briefing.session_routing import SESSION_WINDOWS, next_session_window, resolve_session_window, session_window_for_key
from app.briefing.session_templates import get_session_template_for_profile
from app.briefing.session_delta import previous_session_context, split_events_against_previous_snapshot, split_news_since_previous
from app.briefing.news_audit import build_classifier_audit, format_counts
from app.ml.news_classifier_shadow import classify_news_event_shadow, compare_deterministic_vs_ml, ml_news_classifier_enabled
from app.ml.news_dataset import (
    build_news_label_row,
    dedupe_news_label_payload_rows,
    upsert_news_label_rows,
)
from app.briefing.session_snapshot_service import get_session_snapshot
from app.briefing.session_snapshot import load_previous_snapshot, persist_snapshot, snapshot_metrics
from app.cadence.engine import DecisionEngine
from app.cadence.state_store import (
    breaking_sends_last_hour,
    close_breaking_story,
    due_breaking_followups,
    has_cadence_marker,
    record_cadence_marker,
    recent_storyline_send_exists,
    upsert_breaking_story_initial,
    mark_followup_sent,
)
from app.data_sources.macro_data import MacroDataService
from app.data_sources.market_data import MarketDataService
from app.data_sources.news_data import NewsDataService
from app.db.models import BreakingStoryState
from app.db.models import DeliveryFailureAlertState, NewsClassifierShadowRun, SentMessage, SessionSendState
from app.db.session import get_session, init_db
from app.logger import get_logger
from app.verticals.engine import (
    persisted_vertical_diagnostics_for_date,
    registered_verticals,
    vertical_breaking_candidates,
    vertical_mode_for_profile,
    verticals_status_for_profile,
)
from app.messaging.email import EmailMessenger
from app.messaging.telegram import TelegramMessenger
from app.personalization.user_profile import UserProfile, load_user_profile
from app.processing.event_store import record_sent_events
from app.schemas.briefings import BreakingAlert, BreakingClassification
from app.schemas.events import NormalisedEvent
from app.settings import Settings, get_settings
from app.universe.sector_universe import SectorUniverse, load_sector_universe

logger = get_logger("main")


def _build_services(settings: Settings):
    """Instantiate all services needed for briefing generation."""
    return (
        MarketDataService(settings),
        NewsDataService(settings),
        MacroDataService(settings),
    )


def _resolve_llm_delivery_overrides(profile: UserProfile) -> tuple[bool | None, bool | None]:
    """Resolve profile-level LLM email overrides from delivery preferences."""
    enabled_raw = profile.delivery.get("llm_email_morning")
    shadow_raw = profile.delivery.get("llm_shadow_mode")
    enabled = enabled_raw if isinstance(enabled_raw, bool) else None
    shadow = shadow_raw if isinstance(shadow_raw, bool) else None
    return enabled, shadow


def _persist_scheduler_classifier_labels(
    *,
    briefing,
    session_key: str,
    local_date: date,
) -> int:
    """Persist deduped deterministic classifier label rows (non-blocking call site)."""
    included = list(briefing.global_news or []) + list(briefing.top_themes or []) + list(briefing.watchlist_events or []) + list(briefing.portfolio_focus or [])
    candidate = getattr(briefing, "events_pool", None)
    if not isinstance(candidate, list):
        candidate = included
    rows = [
        build_news_label_row(
            evt,
            session_key=session_key,
            local_date=local_date,
            included_in_briefing=evt in included,
            sent_as_breaking=False,
        )
        for evt in candidate
    ]
    rows = dedupe_news_label_payload_rows(rows)
    for row in rows:
        row.pop("_stable_story_key", None)
    if not rows:
        return 0
    with get_session() as db:
        return upsert_news_label_rows(db, rows)


@dataclass(frozen=True)
class BackfillContext:
    """Carries metadata for historical backfill sends (catch-up for past dates).

    When catch-up targets a date before today, every generated message is
    labelled so recipients can see it was produced after the fact using the
    latest available provider data, not the original session-time snapshot.
    """
    session_date: date
    generated_at_local: datetime
    timezone_name: str


def _apply_backfill_telegram_banner(messages: list[str], ctx: BackfillContext) -> list[str]:
    """Prepend a prominent backfill notice to the first Telegram message."""
    gen_str = ctx.generated_at_local.strftime("%Y-%m-%d %H:%M")
    session_str = ctx.session_date.strftime("%a %d %b %Y")
    banner = (
        "<b>HISTORICAL BACKFILL - NOT LIVE</b>\n"
        f"Original session date: {session_str}\n"
        f"Generated: {gen_str} {ctx.timezone_name}\n"
        "Data: latest available provider data (not original session-time snapshot)\n\n"
        "This report approximates the missed session. It is not a real-time "
        "reconstruction of the original session window.\n"
        "================================\n\n"
    )
    if messages:
        return [banner + messages[0]] + messages[1:]
    return [banner]


def _apply_backfill_email_banner(email_content: EmailRenderResult, ctx: BackfillContext) -> EmailRenderResult:
    """Prepend a backfill warning block and update the subject line."""
    gen_str = ctx.generated_at_local.strftime("%Y-%m-%d %H:%M")
    session_str = ctx.session_date.strftime("%a %d %b %Y")
    plain_banner = (
        "HISTORICAL BACKFILL - NOT LIVE\n"
        f"Original session date: {session_str}\n"
        f"Generated: {gen_str} {ctx.timezone_name}\n"
        "Data: latest available provider data, not the original live session snapshot.\n\n"
        "This report approximates the missed session. It should not be treated as a "
        "real-time reconstruction of the original session window.\n"
        f"{'=' * 64}\n\n"
    )
    html_banner = (
        '<div style="background:#fff3cd;border-left:4px solid #ffc107;'
        'padding:12px 16px;margin-bottom:16px;font-family:Arial,sans-serif;font-size:13px;">'
        "<strong>HISTORICAL BACKFILL - NOT LIVE</strong><br>"
        f"Original session date: {session_str}<br>"
        f"Generated: {gen_str} {ctx.timezone_name}<br>"
        "Data basis: latest available provider data, not the original live session snapshot.<br><br>"
        "<em>This report approximates the missed session. It should not be treated as a "
        "real-time reconstruction of the original session window.</em>"
        "</div>"
    )
    return EmailRenderResult(
        subject=f"[BACKFILL] {email_content.subject}",
        plain_text=plain_banner + email_content.plain_text,
        html_body=html_banner + email_content.html_body,
        inline_assets=email_content.inline_assets,
    )


_ALERT_COOLDOWN_MINUTES = 360
_ALERT_MESSAGE_TYPE = "delivery_alert"


def _delivery_alert_hash(profile_name: str, session_key: str, local_date: "date") -> str:
    import hashlib
    key = f"{_ALERT_MESSAGE_TYPE}:{profile_name}:{session_key}:{local_date.isoformat()}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _delivery_failed_channels_hash(
    *,
    profile_name: str,
    session_key: str,
    local_date: "date",
    failed_channels: list[str],
) -> str:
    import hashlib
    scope = ",".join(sorted({str(ch).strip().lower() for ch in failed_channels if str(ch).strip()}))
    key = f"delivery_failure:{profile_name}:{session_key}:{local_date.isoformat()}:{scope}"
    return hashlib.sha256(key.encode()).hexdigest()[:24]


def _normalize_failure_alert_channels(value: object) -> list[str]:
    if isinstance(value, str):
        channels = [item.strip().lower() for item in value.split(",") if item.strip()]
    elif isinstance(value, list):
        channels = [str(item).strip().lower() for item in value if str(item).strip()]
    else:
        channels = []
    allowed = {"telegram", "email"}
    unique: list[str] = []
    seen: set[str] = set()
    for channel in channels:
        if channel in allowed and channel not in seen:
            seen.add(channel)
            unique.append(channel)
    return unique


def _resolve_failure_alert_controls(
    *,
    settings: Settings,
    failure_alerts_enabled: bool | None,
    failure_alert_channels: list[str] | str | None,
    failure_alert_cooldown_minutes: int | None,
) -> tuple[bool, list[str], int]:
    enabled = (
        bool(failure_alerts_enabled)
        if failure_alerts_enabled is not None
        else bool(getattr(settings, "delivery_failure_alerts_enabled", True))
    )
    channels = (
        _normalize_failure_alert_channels(failure_alert_channels)
        if failure_alert_channels is not None
        else _normalize_failure_alert_channels(getattr(settings, "delivery_failure_alert_channels", "email"))
    )
    try:
        cooldown = int(
            failure_alert_cooldown_minutes
            if failure_alert_cooldown_minutes is not None
            else getattr(settings, "delivery_failure_alert_cooldown_minutes", _ALERT_COOLDOWN_MINUTES)
        )
    except Exception:
        cooldown = _ALERT_COOLDOWN_MINUTES
    return enabled, channels, max(0, cooldown)


def _success_session_key_aliases(session_key: str) -> list[str]:
    key = str(session_key or "").strip().lower()
    aliases = [key]
    # Backward-compatibility for pre-weekend-routing sends where Saturday/Sunday
    # content could have been delivered under `morning`.
    if key in {"saturday_weekend_briefing", "sunday_weekend_watch"}:
        aliases.append("morning")
    return aliases


def _authoritative_success_channels(
    *,
    profile_name: str,
    session_key: str,
    local_date: "date",
    requested_channels: set[str],
    timezone_name: str,
) -> set[str]:
    success: set[str] = set()
    if not requested_channels:
        return success
    session_keys = _success_session_key_aliases(session_key)
    session_message_types = [canonical_session_message_key(k) for k in session_keys]
    try:
        with get_session() as db_sess:
            state_rows = (
                db_sess.query(SessionSendState)
                .filter(
                    SessionSendState.profile_name == profile_name,
                    SessionSendState.session_key.in_(session_keys),
                    SessionSendState.local_date == local_date,
                    SessionSendState.replay_namespace == "",
                    SessionSendState.success.is_(True),
                )
                .all()
            )
            for row in state_rows:
                ch = str(row.channel or "").strip().lower()
                if ch in requested_channels:
                    success.add(ch)

            if success >= requested_channels:
                return success

            # Supplemental check for legacy/partial state gaps in session_send_state.
            tz = ZoneInfo(timezone_name or "Europe/Madrid")
            day_start = datetime.combine(local_date, time.min, tzinfo=tz).astimezone(timezone.utc)
            day_end = datetime.combine(local_date, time.max, tzinfo=tz).astimezone(timezone.utc)
            sent_rows = (
                db_sess.query(SentMessage)
                .filter(
                    SentMessage.message_type.in_(session_message_types),
                    SentMessage.success.is_(True),
                    SentMessage.channel.in_(list(requested_channels)),
                    SentMessage.sent_at >= day_start,
                    SentMessage.sent_at <= day_end,
                )
                .all()
            )
            for row in sent_rows:
                ch = str(row.channel or "").strip().lower()
                if ch in requested_channels:
                    success.add(ch)
    except Exception:
        logger.debug("Failed authoritative success-channel lookup (non-fatal)", exc_info=True)
    return success


def _should_emit_delivery_failure_alert(
    *,
    profile_name: str,
    session_key: str,
    local_date: "date",
    unresolved_failed_channels: list[str],
    now_utc: datetime,
    cooldown_minutes: int = _ALERT_COOLDOWN_MINUTES,
) -> tuple[bool, str]:
    failed_hash = _delivery_failed_channels_hash(
        profile_name=profile_name,
        session_key=session_key,
        local_date=local_date,
        failed_channels=unresolved_failed_channels,
    )
    legacy_alert_hash = _delivery_alert_hash(profile_name, session_key, local_date)
    cooldown_cutoff = now_utc - timedelta(minutes=max(0, int(cooldown_minutes)))
    # Primary durable dedupe against prior alert attempts in SentMessage.
    # We intentionally suppress repeated user-facing alerts even if the prior
    # alert transport failed, to prevent recursive spam loops.
    try:
        with get_session() as db_sess:
            recent_alert = (
                db_sess.query(SentMessage)
                .filter(
                    SentMessage.message_type == _ALERT_MESSAGE_TYPE,
                    SentMessage.content_hash.in_([failed_hash, legacy_alert_hash]),
                    SentMessage.sent_at >= cooldown_cutoff,
                )
                .first()
            )
            if recent_alert is not None:
                return False, "cooldown"
    except Exception:
        logger.debug("Failed SentMessage delivery-failure dedupe lookup (non-fatal)", exc_info=True)

    # Secondary dedupe via explicit alert-state table with atomic claim.
    if not _claim_delivery_failure_alert_slot(
        profile_name=profile_name,
        session_key=session_key,
        local_date=local_date,
        unresolved_failed_channels=unresolved_failed_channels,
        failed_hash=failed_hash,
        now_utc=now_utc,
        cooldown_minutes=cooldown_minutes,
    ):
        return False, "cooldown"
    return True, failed_hash


def _claim_delivery_failure_alert_slot(
    *,
    profile_name: str,
    session_key: str,
    local_date: "date",
    unresolved_failed_channels: list[str],
    failed_hash: str,
    now_utc: datetime,
    cooldown_minutes: int,
) -> bool:
    """Atomically claim alert emission rights for this cooldown scope."""
    cooldown_cutoff = now_utc - timedelta(minutes=max(0, int(cooldown_minutes)))
    try:
        with get_session() as db_sess:
            row = (
                db_sess.query(DeliveryFailureAlertState)
                .filter(
                    DeliveryFailureAlertState.profile_name == profile_name,
                    DeliveryFailureAlertState.local_date == local_date,
                    DeliveryFailureAlertState.session_key == session_key,
                    DeliveryFailureAlertState.failed_channels_hash == failed_hash,
                )
                .one_or_none()
            )
            if row is None:
                db_sess.add(
                    DeliveryFailureAlertState(
                        profile_name=profile_name,
                        local_date=local_date,
                        session_key=session_key,
                        failed_channels_hash=failed_hash,
                        failed_channels_json=sorted({str(ch).lower() for ch in unresolved_failed_channels}),
                        first_alerted_at=now_utc,
                        last_alerted_at=now_utc,
                        alert_count=0,
                    )
                )
                return True
            if row.last_alerted_at and row.last_alerted_at >= cooldown_cutoff:
                return False
            row.failed_channels_json = sorted({str(ch).lower() for ch in unresolved_failed_channels})
            row.last_alerted_at = now_utc
            return True
    except IntegrityError:
        # Unique key race: another scheduler process has already claimed.
        return False
    except Exception:
        logger.debug("Failed alert-state claim for delivery-failure dedupe (non-fatal)", exc_info=True)
        return False


def _record_delivery_failure_alert_state(
    *,
    profile_name: str,
    session_key: str,
    local_date: "date",
    unresolved_failed_channels: list[str],
    failed_hash: str,
    now_utc: datetime,
) -> None:
    try:
        with get_session() as db_sess:
            row = (
                db_sess.query(DeliveryFailureAlertState)
                .filter(
                    DeliveryFailureAlertState.profile_name == profile_name,
                    DeliveryFailureAlertState.local_date == local_date,
                    DeliveryFailureAlertState.session_key == session_key,
                    DeliveryFailureAlertState.failed_channels_hash == failed_hash,
                )
                .one_or_none()
            )
            if row is None:
                row = DeliveryFailureAlertState(
                    profile_name=profile_name,
                    local_date=local_date,
                    session_key=session_key,
                    failed_channels_hash=failed_hash,
                    failed_channels_json=sorted({str(ch).lower() for ch in unresolved_failed_channels}),
                    first_alerted_at=now_utc,
                    last_alerted_at=now_utc,
                    alert_count=1,
                )
                db_sess.add(row)
                return
            row.failed_channels_json = sorted({str(ch).lower() for ch in unresolved_failed_channels})
            row.last_alerted_at = now_utc
            row.alert_count = int(row.alert_count or 0) + 1
    except Exception:
        logger.debug("Failed delivery-failure alert state persistence (non-fatal)", exc_info=True)


def _send_delivery_failure_alert(
    *,
    settings: Settings,
    profile_name: str,
    session_key: str,
    session_title: str,
    local_date: "date",
    generated_at_str: str,
    timezone_name: str,
    channel_status: dict[str, str],
    channel_reason: dict[str, str],
    generated_local_date: "date | None" = None,
    allow_stale_historical_alert: bool = False,
    manual_context_label: str = "",
    failure_alerts_enabled: bool | None = None,
    failure_alert_channels: list[str] | str | None = None,
    failure_alert_cooldown_minutes: int | None = None,
) -> None:
    """Send a Telegram self-alert when the scheduler fails to deliver a session.

    Non-blocking. Respects dedupe + cooldown (default 6h) keyed by
    profile/date/session + failed-channel set.
    """
    try:
        enabled, alert_channels, cooldown_minutes = _resolve_failure_alert_controls(
            settings=settings,
            failure_alerts_enabled=failure_alerts_enabled,
            failure_alert_channels=failure_alert_channels,
            failure_alert_cooldown_minutes=failure_alert_cooldown_minutes,
        )
        failed = [str(ch).lower() for ch, st in channel_status.items() if st == "failed"]
        sent_ok = [ch for ch, st in channel_status.items() if st == "sent"]
        if not failed:
            return
        # Guardrail: suppress user-facing alerts for stale historical sessions
        # during automatic scheduler runs. We still log these internally.
        try:
            tz = ZoneInfo(timezone_name or "Europe/Madrid")
        except Exception:
            tz = ZoneInfo("Europe/Madrid")
        today_local = datetime.now(timezone.utc).astimezone(tz).date()
        is_stale_historical = local_date < today_local
        stale_generated_payload = bool(generated_local_date and generated_local_date < today_local)
        stale_guard_hit = is_stale_historical or stale_generated_payload
        if stale_guard_hit and not allow_stale_historical_alert:
            logger.info(
                "Suppressed stale historical delivery failure alert | profile=%s session=%s local_date=%s generated_local_date=%s today=%s",
                profile_name,
                session_key,
                local_date,
                generated_local_date,
                today_local,
            )
            return
        requested_channels = {str(ch).lower() for ch in channel_status.keys()}
        success_channels = _authoritative_success_channels(
            profile_name=profile_name,
            session_key=session_key,
            local_date=local_date,
            requested_channels=requested_channels,
            timezone_name=timezone_name,
        )
        unresolved_failed = [ch for ch in failed if ch not in success_channels]
        if not unresolved_failed:
            logger.info(
                "Suppressed stale delivery failure alert because session already delivered | profile=%s session=%s date=%s",
                profile_name, session_key, local_date,
            )
            return

        now_utc = datetime.now(timezone.utc)
        should_emit, dedupe_result = _should_emit_delivery_failure_alert(
            profile_name=profile_name,
            session_key=session_key,
            local_date=local_date,
            unresolved_failed_channels=unresolved_failed,
            now_utc=now_utc,
            cooldown_minutes=cooldown_minutes,
        )
        if not should_emit:
            logger.info(
                "Suppressed duplicate delivery failure alert within cooldown | profile=%s session=%s date=%s failed_channels=%s",
                profile_name, session_key, local_date, ",".join(sorted(unresolved_failed)),
            )
            return
        failed_hash = dedupe_result

        failed_lines = "\n".join(
            f"  {ch}: {channel_reason.get(ch, 'unknown error')}" for ch in unresolved_failed
        )
        resolved_sent = sorted({str(ch).lower() for ch in sent_ok} | success_channels)
        sent_lines = (
            "\n".join(f"  {ch}: delivered" for ch in resolved_sent)
            if resolved_sent else "  (none)"
        )
        retry_eligible = bool(unresolved_failed)
        retry_lines = ""
        if retry_eligible:
            retry_lines = (
                "The scheduler will retry automatically on the next poll cycle.\n"
                f"To resend immediately:\n"
                f"  python -m app.cli session-send --session {session_key} --force"
            )
        context_line = ""
        if stale_guard_hit and allow_stale_historical_alert:
            label = (manual_context_label or "manual backfill/recovery context").strip()
            context_line = f"Context: historical session alert allowed ({label}).\n\n"
        alert_text = (
            "[DELIVERY FAILURE] Briefly scheduler alert\n\n"
            f"Session: {session_title} ({session_key})\n"
            f"Date: {local_date.isoformat()}  Generated: {generated_at_str} {timezone_name}\n\n"
            f"{context_line}"
            f"Failed channels:\n{failed_lines}\n\n"
            f"Sent channels:\n{sent_lines}\n\n"
            f"{retry_lines}".rstrip()
        )
        transport_attempted = False
        any_alert_send_success = False
        if enabled and alert_channels:
            for channel in alert_channels:
                messenger = TelegramMessenger(settings) if channel == "telegram" else EmailMessenger(settings)
                if not messenger.is_configured():
                    logger.debug("Delivery failure alert skipped: %s not configured.", channel)
                    continue
                transport_attempted = True
                channel_success = bool(messenger.send_messages([alert_text]))
                any_alert_send_success = any_alert_send_success or channel_success
                with get_session() as db_sess:
                    db_sess.add(SentMessage(
                        message_type=_ALERT_MESSAGE_TYPE,
                        channel=channel,
                        event_ids=[f"alert:{session_key}:{local_date.isoformat()}"],
                        content_preview=alert_text[:500],
                        content_hash=failed_hash,
                        sent_at=datetime.now(timezone.utc),
                        success=channel_success,
                        error_message=None if channel_success else str(getattr(messenger, "last_error", "") or "alert send failed"),
                    ))
        else:
            logger.info(
                "Delivery failure user-alert suppressed by config | enabled=%s channels=%s profile=%s session=%s",
                enabled,
                ",".join(alert_channels) if alert_channels else "(none)",
                profile_name,
                session_key,
            )
        # Record dedupe/cooldown state regardless of alert-send outcome to avoid
        # recursive user-facing alert loops when Telegram transport is flaky.
        _record_delivery_failure_alert_state(
            profile_name=profile_name,
            session_key=session_key,
            local_date=local_date,
            unresolved_failed_channels=unresolved_failed,
            failed_hash=failed_hash,
            now_utc=now_utc,
        )
        if any_alert_send_success:
            logger.info(
                "Delivery failure alert emitted for unresolved channels: %s | session=%s date=%s",
                ",".join(sorted(unresolved_failed)),
                session_key,
                local_date,
            )
        else:
            if transport_attempted:
                logger.warning(
                    "Delivery failure alert itself failed to send | session=%s failed_channels=%s",
                    session_key, unresolved_failed,
                )
    except Exception:
        logger.debug("Delivery failure alert raised unexpectedly (non-blocking)", exc_info=True)


def _allowed_sessions_for_mode(mode: str) -> set[str]:
    normalised = (mode or "default").strip().lower()
    if normalised == "quiet":
        return {"morning"}
    if normalised == "active":
        return {"morning", "europe_midday", "us_pre_open", "us_intraday_risk", "into_close", "closing_wrap"}
    return {"morning", "us_pre_open"}


def _weekend_allowed_sessions(*, weekend_mode: str, weekday_idx: int) -> set[str]:
    mode = (weekend_mode or "saturday_only").strip().lower()
    if mode == "off":
        return set()
    if weekday_idx == 5:
        return {"saturday_weekend_briefing"}
    if weekday_idx == 6 and mode == "saturday_and_sunday_news":
        return {"sunday_weekend_watch"}
    return set()


def _allowed_sessions_for_profile_day(*, mode: str, weekend_mode: str, weekday_idx: int) -> set[str]:
    if weekday_idx >= 5:
        return _weekend_allowed_sessions(weekend_mode=weekend_mode, weekday_idx=weekday_idx)
    return _allowed_sessions_for_mode(mode)


def _has_material_weekend_news(briefing) -> bool:
    pools = list(briefing.global_news or []) + list(briefing.top_themes or []) + list(briefing.watchlist_events or []) + list(briefing.portfolio_focus or [])
    for evt in pools:
        score = float(getattr(evt, "final_score", 0.0) or 0.0)
        size = int(getattr(evt, "cluster_size", 0) or 0)
        raw = getattr(evt, "raw_data", {}) or {}
        if score >= 1.1 or size >= 6:
            return True
        if bool(raw.get("news_breaking_eligible")):
            return True
        if str(raw.get("news_story_type", "")).lower() in {
            "breaking_market_moving",
            "macro_policy",
            "geopolitical_energy",
            "regulatory_legal",
            "mna_deal",
            "guidance_change",
            "earnings_results",
        }:
            return True
    return False


def _make_sunday_no_material_compact(briefing) -> None:
    briefing.what_changed_header = "WEEKEND WATCH"
    briefing.what_changed_lines = ["No material weekend developments so far. Monitoring for Monday setup catalysts."]
    briefing.global_news = []
    briefing.top_themes = []
    briefing.sector_scan = []
    briefing.watchlist_events = []
    briefing.portfolio_focus = []
    briefing.earnings_calendar = []
    briefing.regional_lens = []
    briefing.market_setup.index_quotes = []
    briefing.market_setup.macro_quotes = []
    briefing.market_setup.market_breadth = []
    briefing.macro_context = []
    briefing.commodity_strip = []


def _session_marker_key(session_key: str, local_now: datetime) -> str:
    return f"session:{session_key}:{local_now.date().isoformat()}"


def _get_messengers(settings: Settings, profile: UserProfile, *, message_type: str = ""):
    """Return configured messengers in priority order."""
    plan = _delivery_channel_plan(settings=settings, profile=profile, message_type=message_type)
    messengers = [item["messenger"] for item in plan if item.get("attempted") and item.get("messenger")]
    if not messengers:
        logger.warning(
            "No delivery channels active for this run (delivery_channel=%s, dry_run=%s)",
            settings.normalized_delivery_channel,
            settings.dry_run,
        )
    return messengers


_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _delivery_channel_plan(*, settings: Settings, profile: UserProfile, message_type: str) -> list[dict[str, object]]:
    """Resolve channel attempt/skip decisions with explicit reasons."""
    channel_override = settings.normalized_delivery_channel
    preferred_channels = set(profile.channels_for(message_type))
    if message_type == "breaking":
        preferred_channels = {"telegram"}
    if not preferred_channels:
        preferred_channels = {"telegram"} if message_type == "breaking" else {"telegram", "email"}

    plan: list[dict[str, object]] = []
    for channel_name in ("telegram", "email"):
        if channel_name not in preferred_channels:
            plan.append(
                {
                    "channel": channel_name,
                    "attempted": False,
                    "status": "skipped",
                    "reason": f"profile delivery for {message_type or 'default'} excludes {channel_name}",
                    "messenger": None,
                }
            )
            continue
        if channel_override not in {"all", channel_name}:
            plan.append(
                {
                    "channel": channel_name,
                    "attempted": False,
                    "status": "skipped",
                    "reason": f"delivery_channel={channel_override} excludes {channel_name}",
                    "messenger": None,
                }
            )
            continue

        messenger = TelegramMessenger(settings) if channel_name == "telegram" else EmailMessenger(settings)
        is_configured = messenger.is_configured()
        allow_dry_run_email_probe = bool(settings.dry_run and channel_override == "email" and channel_name == "email")
        if is_configured or (channel_name == "telegram" and settings.dry_run) or allow_dry_run_email_probe:
            plan.append(
                {
                    "channel": channel_name,
                    "attempted": True,
                    "status": "attempted",
                    "reason": "delivery allowed",
                    "messenger": messenger,
                }
            )
            continue

        reason = "not configured"
        if channel_name == "email":
            reason += " (set EMAIL_USER, EMAIL_PASSWORD, EMAIL_TO)"
        plan.append(
            {
                "channel": channel_name,
                "attempted": False,
                "status": "skipped",
                "reason": reason,
                "messenger": None,
            }
        )
    return plan


def _print_terminal_output(messages: list[str], msg_type: str) -> None:
    """Print rendered Telegram payloads to stdout for manual inspection.

    Strips HTML tags so the terminal view matches what a reader would see,
    and labels each chunk so multi-message briefings stay readable.
    """
    banner = "=" * 60
    print(f"\n{banner}")
    print(f"[OUTPUT] {msg_type} ({len(messages)} message{'s' if len(messages) != 1 else ''})")
    print(banner)
    for idx, msg in enumerate(messages, 1):
        if len(messages) > 1:
            print(f"\n--- part {idx}/{len(messages)} ---")
        print(_HTML_TAG_RE.sub("", msg))
    print(f"{banner}\n")


def _print_email_output(subject: str, plain_text: str, inline_assets, msg_type: str) -> None:
    """Print a concise preview of rich email output for local verification."""
    banner = "=" * 60
    print(f"\n{banner}")
    print(f"[EMAIL OUTPUT] {msg_type}")
    print(banner)
    print(subject)
    if inline_assets:
        print(f"Inline charts: {', '.join(asset.title for asset in inline_assets)}")
    print(plain_text[:2400])
    print(f"{banner}\n")


def _record_delivery(
    *,
    channel: str,
    msg_type: str,
    success: bool,
    content_preview: str,
    error_message: str | None = None,
    events: list | None = None,
    tracking_ids: list[str] | None = None,
) -> None:
    """Persist a delivery attempt to SentMessage."""
    with get_session() as session:
        import hashlib

        event_ids: list[str] = []
        for evt in events or []:
            preferred_ids: list[str] = []
            if getattr(evt, "cluster_id", None):
                preferred_ids.append(evt.cluster_id)
            if getattr(evt, "content_hash", None):
                preferred_ids.append(evt.content_hash)
            if getattr(evt, "event_id", None):
                preferred_ids.append(evt.event_id)
            storyline_key = getattr(evt, "raw_data", {}).get("storyline_key")
            if isinstance(storyline_key, str) and storyline_key:
                preferred_ids.append(f"storyline:{storyline_key}")
            for value in preferred_ids:
                if value and value not in event_ids:
                    event_ids.append(value)
        for value in tracking_ids or []:
            if isinstance(value, str) and value and value not in event_ids:
                event_ids.append(value)

        record = SentMessage(
            message_type=msg_type,
            channel=channel,
            event_ids=event_ids,
            content_preview=content_preview[:500],
            content_hash=hashlib.sha256(content_preview.encode()).hexdigest()[:16],
            sent_at=datetime.now(timezone.utc),
            success=success,
            error_message=(error_message or "")[:500] or None,
        )
        session.add(record)


def _record_suppressed_session(
    *,
    profile_name: str,
    session_key: str,
    local_date,
    suppress_reason: str,
    command_source: str,
) -> None:
    """Write a suppressed-session delivery log entry. Never raises."""
    try:
        from app.db.models import SessionSendState
        from datetime import datetime as _dt, timezone as _tz
        import os
        now_utc = _dt.now(_tz.utc)
        with get_session() as db_sess:
            db_sess.add(SessionSendState(
                profile_name=profile_name,
                channel="suppressed",
                session_key=session_key,
                local_date=local_date,
                replay_namespace="live",
                message_type=f"session_brief:{session_key}",
                idempotency_key=(
                    f"{profile_name}:suppressed:session_brief:{session_key}"
                    f":{local_date.isoformat()}:live:suppressed_{now_utc.strftime('%H%M%S')}"
                ),
                in_progress=False,
                success=False,
                command_source=command_source,
                process_id=os.getpid(),
                created_at=now_utc,
                updated_at=now_utc,
                error_message=f"suppressed: {suppress_reason}"[:500],
            ))
    except Exception:
        pass  # suppression logging is best-effort


def _load_recent_sent_tracking_ids(lookback_hours: int = 24) -> set[str]:
    """Return recently delivered event tracking IDs from SentMessage rows."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    tracking_ids: set[str] = set()
    with get_session() as session:
        rows = (
            session.query(SentMessage)
            .filter(SentMessage.sent_at >= cutoff, SentMessage.success.is_(True))
            .all()
        )
    for row in rows:
        for value in row.event_ids or []:
            if isinstance(value, str) and value:
                tracking_ids.add(value)
    return tracking_ids


def _extract_breaking_title_from_preview(preview: str) -> str:
    """Best-effort extraction of a breaking headline from stored preview text."""
    if not preview:
        return ""
    text = _HTML_TAG_RE.sub("", preview)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    if lines[0].upper() == "BREAKING" and len(lines) > 1:
        return lines[1]
    for line in lines:
        if line.upper() != "BREAKING":
            return line
    return ""


def _title_token_set(title: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", (title or "").lower())
    return {
        token
        for token in cleaned.split()
        if token and token not in {"the", "a", "an", "and", "or", "to", "of", "in", "for", "on", "with"}
    }


def _title_similarity(left: str, right: str) -> float:
    left_tokens = _title_token_set(left)
    right_tokens = _title_token_set(right)
    if not left_tokens or not right_tokens:
        return 0.0
    return len(left_tokens & right_tokens) / len(left_tokens | right_tokens)


def _load_recent_breaking_titles(lookback_hours: int = 6) -> list[str]:
    """Load recently-sent breaking titles for short-term repeat suppression."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)
    with get_session() as session:
        rows = (
            session.query(SentMessage)
            .filter(
                SentMessage.message_type == "breaking",
                SentMessage.sent_at >= cutoff,
                SentMessage.success.is_(True),
            )
            .order_by(SentMessage.sent_at.desc())
            .all()
        )

    titles: list[str] = []
    for row in rows:
        title = _extract_breaking_title_from_preview(row.content_preview or "")
        if title:
            titles.append(title)
    return titles


def _is_repetitive_breaking_title(
    candidate_title: str,
    recent_titles: list[str],
    *,
    similarity_threshold: float = 0.55,
) -> bool:
    return any(_title_similarity(candidate_title, previous) >= similarity_threshold for previous in recent_titles)


@contextmanager
def _breaking_run_lock(settings: Settings):
    """Prevent concurrent breaking checks across multiple local processes."""
    if fcntl is None:
        yield True
        return
    lock_path = Path(settings.data_dir) / "state" / "breaking_run.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.warning("Another breaking-check process is already running; skipping this cycle.")
        handle.close()
        yield False
        return
    try:
        yield True
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _deliver(
    messengers,
    messages: list[str],
    msg_type: str,
    events: list | None = None,
    settings: Settings | None = None,
    tracking_ids: list[str] | None = None,
    session_delivery_context: SessionDeliveryContext | None = None,
):
    """Deliver messages via all configured channels and record to DB."""
    any_success = False
    if settings and settings.show_output:
        _print_terminal_output(messages, msg_type)
    for messenger in messengers:
        claim = None
        is_dry_run = bool(getattr(messenger, "dry_run", False))
        if not is_dry_run and session_delivery_context and msg_type.startswith("session_brief:"):
            claim = claim_session_send(channel=messenger.name, context=session_delivery_context)
            if not claim.acquired:
                if claim.existing_success:
                    logger.info(
                        "Skipping %s send; existing successful session delivery found | channel=%s idempotency_key=%s",
                        msg_type,
                        messenger.name,
                        claim.idempotency_key,
                    )
                else:
                    logger.warning(
                        "Skipping %s send; session delivery already claimed by another process | channel=%s idempotency_key=%s",
                        msg_type,
                        messenger.name,
                        claim.idempotency_key,
                    )
                continue
        success = messenger.send_messages(messages)
        any_success = any_success or bool(success)
        try:
            if not is_dry_run:
                _record_delivery(
                    channel=messenger.name,
                    msg_type=msg_type,
                    success=success,
                    content_preview="\n".join(messages),
                    error_message=None if success else str(getattr(messenger, "last_error", "") or "delivery returned unsuccessful status"),
                    events=events,
                    tracking_ids=tracking_ids,
                )
        except Exception:
            logger.debug("Failed to record sent message", exc_info=True)
        if claim is not None:
            try:
                finalize_session_send_claim(
                    claim=claim,
                    success=bool(success),
                    error_message=None
                    if success
                    else str(getattr(messenger, "last_error", "") or "delivery returned unsuccessful status"),
                )
            except Exception:
                logger.debug("Failed to finalize session send claim", exc_info=True)
        if success and not is_dry_run:
            try:
                record_sent_events(events or [])
            except Exception:
                logger.debug("Failed to record sent events", exc_info=True)
    return any_success


def _deliver_rich_email(
    messenger: EmailMessenger,
    email_content,
    msg_type: str,
    events: list | None = None,
    settings: Settings | None = None,
    session_delivery_context: SessionDeliveryContext | None = None,
) -> bool:
    """Deliver a rich HTML email with inline assets and record the result."""
    if settings and settings.show_output:
        _print_email_output(
            email_content.subject,
            email_content.plain_text,
            email_content.inline_assets,
            msg_type,
        )

    is_dry_run = bool(getattr(messenger, "dry_run", False))
    claim = None
    if not is_dry_run and session_delivery_context and msg_type.startswith("session_brief:"):
        claim = claim_session_send(channel=messenger.name, context=session_delivery_context)
        if not claim.acquired:
            if claim.existing_success:
                logger.info(
                    "Skipping %s send; existing successful session delivery found | channel=%s idempotency_key=%s",
                    msg_type,
                    messenger.name,
                    claim.idempotency_key,
                )
            else:
                logger.warning(
                    "Skipping %s send; session delivery already claimed by another process | channel=%s idempotency_key=%s",
                    msg_type,
                    messenger.name,
                    claim.idempotency_key,
                )
            return False

    success = messenger.send_rich(
        subject=email_content.subject,
        plain_text=email_content.plain_text,
        html_body=email_content.html_body,
        inline_assets=email_content.inline_assets,
    )
    try:
        if not is_dry_run:
            _record_delivery(
                channel=messenger.name,
                msg_type=msg_type,
                success=success,
                content_preview=email_content.plain_text,
                error_message=None if success else str(getattr(messenger, "last_error", "") or "email send returned unsuccessful status"),
                events=events,
            )
    except Exception:
        logger.debug("Failed to record rich email message", exc_info=True)
    if claim is not None:
        try:
            finalize_session_send_claim(
                claim=claim,
                success=bool(success),
                error_message=None
                if success
                else str(getattr(messenger, "last_error", "") or "email send returned unsuccessful status"),
            )
        except Exception:
            logger.debug("Failed to finalize rich email session send claim", exc_info=True)
    if success and not is_dry_run:
        try:
            record_sent_events(events or [])
        except Exception:
            logger.debug("Failed to record sent events for rich email", exc_info=True)
    return bool(success)


def _send_telegram_chart_preview(
    messenger: TelegramMessenger,
    chart_assets,
    settings: Settings,
) -> None:
    """Optionally send the first morning chart to Telegram before text content."""
    if not getattr(settings, "telegram_send_charts", False) or not chart_assets:
        return
    hero = chart_assets[0]
    if not messenger.send_photo(hero, caption=hero.title):
        logger.debug("Telegram chart preview failed for %s", hero.title)


def _apply_morning_section_preferences(briefing, profile: UserProfile) -> None:
    """Apply per-profile morning section visibility overrides."""
    if not profile.morning_section_enabled("market_setup"):
        briefing.market_setup.index_quotes = []
        briefing.market_setup.macro_quotes = []
        briefing.market_setup.treasury_10y = None
        briefing.market_setup.treasury_2y = None
        briefing.market_setup.vix = None
    if not profile.morning_section_enabled("macro_context"):
        briefing.macro_context = []
    if not profile.morning_section_enabled("global_news"):
        briefing.global_news = []
    if not profile.morning_section_enabled("top_themes"):
        briefing.top_themes = []
    if not profile.morning_section_enabled("portfolio_focus"):
        briefing.portfolio_focus = []
        briefing.portfolio_quotes = []
    if not profile.morning_section_enabled("sector_scan"):
        briefing.sector_scan = []
    if not profile.morning_section_enabled("watchlist"):
        briefing.watchlist_events = []
        briefing.watchlist_quotes = []


def _build_followup_alert_from_state(
    state: BreakingStoryState,
    *,
    context_quotes,
    reason: str,
) -> BreakingAlert:
    synthetic_event = NormalisedEvent(
        event_id=state.event_id or "",
        source="followup_state",
        source_type="news",
        title=state.event_title,
        summary="Follow-up check after initial breaking alert.",
        published_at=state.first_sent_at,
        event_type="followup",
        final_score=0.9,
        factual_confidence_score=0.8,
        cluster_size=1,
        raw_data={"storyline_key": state.storyline_key},
    )
    classification = BreakingClassification(
        tier="breaking",
        category=state.category or "macro",
        impact_score=4,
        confidence_score=3,
        novelty_score=3,
        immediacy_score=3,
        breadth_score=3,
        why_markets_care=reason,
        watch_assets=[],
        watch_symbols=[str(symbol) for symbol in (state.watch_symbols or [])],
        confirm_signals=[],
        invalidate_signals=[],
        storyline_key=state.storyline_key,
    )
    return BreakingAlert(
        event=synthetic_event,
        market_context=context_quotes or [],
        reason=reason,
        classification=classification,
        tracking_ids=[
            f"storyline:{state.storyline_key}",
            f"breaking:{state.storyline_key}:followup",
        ],
    )


def _evaluate_followup_confirmation(
    state: BreakingStoryState,
    *,
    market_svc: MarketDataService,
    fallback_symbols: list[str],
    min_asset_move_pct: float,
) -> tuple[bool, str, list]:
    symbols = [str(symbol) for symbol in (state.watch_symbols or []) if str(symbol).strip()]
    if not symbols:
        symbols = fallback_symbols
    # Keep quote fanout small and predictable.
    symbols = symbols[:6]

    quotes = market_svc.get_quotes(symbols)
    if not quotes:
        return False, "No quote data available for follow-up confirmation.", []

    movers = [
        quote
        for quote in quotes
        if abs(float(getattr(quote, "change_percent", 0.0) or 0.0)) >= min_asset_move_pct
    ]
    if movers:
        label = movers[0].display_name or movers[0].symbol
        move = float(movers[0].change_percent or 0.0)
        return True, f"Follow-up: mapped assets confirmed with {label} {move:+.2f}% move.", quotes
    return False, "Follow-up closed: mapped assets did not confirm meaningful move.", quotes


# -- Morning Briefing ---------------------------------------------------------

def run_morning_briefing(
    settings: Settings | None = None,
    *,
    respect_cadence: bool = False,
    force_morning: bool = False,
    auto_route_session: bool = True,
    session_override: str | None = None,
    command_source: str = "cli",
    force_send: bool = False,
    override_suppress_materiality: bool = False,
    backfill_context: BackfillContext | None = None,
    qa_session_preview: bool = False,
) -> None:
    """Generate and deliver the morning briefing."""
    settings = settings or get_settings()
    init_db()

    logger.info("Starting session briefing pipeline...")
    profile = load_user_profile(settings)
    now_utc = datetime.now(timezone.utc)
    local_tz_name = profile.timezone or settings.timezone
    local_now_pre = now_utc.astimezone(ZoneInfo(local_tz_name))
    weekday_idx = local_now_pre.weekday()
    session_window = resolve_session_window(
        now=now_utc,
        timezone_name=local_tz_name,
        session_template=getattr(profile, "session_template", None),
    )
    session_key = "morning"
    session_title = "Morning Briefing"
    if session_override:
        explicit = session_window_for_key(session_override)
        session_key = explicit.key
        session_title = explicit.title
    elif auto_route_session and not force_morning:
        if weekday_idx == 5:
            session_key = "saturday_weekend_briefing"
            session_title = "Weekend Briefing"
        elif weekday_idx == 6:
            session_key = "sunday_weekend_watch"
            session_title = "Sunday Weekend Watch"
        else:
            session_key = session_window.key
            session_title = session_window.title
            if session_key != "morning":
                logger.info(
                    "Outside morning window. Rendering %s; use --force-morning to override.",
                    session_title,
                )
    decision_engine = DecisionEngine(
        settings,
        profile_name=profile.name,
        local_timezone=profile.timezone or settings.timezone,
    )
    local_now = decision_engine.cadence.now_local()
    marker_date = _effective_session_local_date(
        session_key=session_key,
        generated_at=local_now.astimezone(timezone.utc),
        timezone_name=profile.timezone or settings.timezone,
    )
    session_marker = f"session:{session_key}:{marker_date.isoformat()}"
    if respect_cadence:
        if session_override and command_source != "scheduler":
            allowed = _allowed_sessions_for_mode(profile.session_mode)
        else:
            allowed = _allowed_sessions_for_profile_day(
                mode=profile.session_mode,
                weekend_mode=profile.weekend_mode,
                weekday_idx=local_now.weekday(),
            )
        always_send = set(profile.always_send_sessions)
        if session_key not in allowed and session_key not in always_send:
            logger.info(
                "Cadence decision (session): suppress | session=%s mode=%s reason=not_in_mode_schedule",
                session_key,
                profile.session_mode,
            )
            return
        if has_cadence_marker(profile.name, session_marker):
            logger.info(
                "Cadence decision (session): suppress | session=%s reason=already_sent_today",
                session_key,
            )
            return

    universe = load_sector_universe(settings)
    market_svc, news_svc, macro_svc = _build_services(settings)

    generator = MorningBriefingGenerator(
        settings=settings,
        profile=profile,
        universe=universe,
        market_data=market_svc,
        news_data=news_svc,
        macro_data=macro_svc,
    )

    briefing = generator.generate(session_key=session_key, session_title=session_title)
    if briefing.session_key == "sunday_weekend_watch":
        has_material = _has_material_weekend_news(briefing)
        materiality_pref = profile.sunday_news_materiality
        if (respect_cadence or command_source == "scheduler") and not has_material and materiality_pref == "material_only":
            logger.info(
                "Cadence decision (session): suppress | session=%s reason=no_material_weekend_news",
                briefing.session_key,
            )
            return
        if not has_material and materiality_pref == "always_short":
            _make_sunday_no_material_compact(briefing)
    _template_name, _template_items = get_session_template_for_profile(profile)
    _template_map = {item.key: item for item in _template_items}
    _clock_item = _template_map.get(briefing.session_key)
    if _clock_item is not None:
        briefing.market_clock_context = build_market_clock_context(
            profile=profile,
            now_local=briefing.generated_at.astimezone(ZoneInfo(profile.timezone or settings.timezone)),
            session_template_item=_clock_item,
        )
    _apply_morning_section_preferences(briefing, profile)
    if qa_session_preview:
        # Explicit non-live preview label for operator safety.
        caveat = "QA SESSION PREVIEW, NOT LIVE."
        if caveat not in briefing.data_basis_lines:
            briefing.data_basis_lines.insert(0, caveat)
        forced_outside_schedule = session_override and session_window.key != session_key
        if local_now_pre.weekday() >= 5 and session_key in {
            "morning", "europe_midday", "us_pre_open", "us_intraday_risk", "into_close", "closing_wrap"
        }:
            forced_outside_schedule = True
        if forced_outside_schedule:
            preview_caveat = "QA preview: session key forced outside normal schedule."
            if preview_caveat not in briefing.data_basis_lines:
                briefing.data_basis_lines.insert(1, preview_caveat)
    previous_ts, previous_snapshot = load_previous_snapshot(
        profile_name=profile.name,
        session_key=briefing.session_key,
        before=briefing.generated_at,
    )

    if respect_cadence:
        always_send = set(profile.always_send_sessions)
        materiality = compute_materiality(briefing, previous=previous_snapshot)
        logger.info(
            "Session materiality | session=%s score=%d decision=%s reasons=%s",
            briefing.session_key,
            materiality.score,
            materiality.decision,
            "; ".join(materiality.reasons),
        )
        if (
            profile.suppress_low_materiality
            and not override_suppress_materiality
            and briefing.session_key != "morning"
            and briefing.session_key not in always_send
        ):
            if materiality.decision in {"suppress", "hold_for_next_session"}:
                next_window = next_session_window(
                    now=briefing.generated_at,
                    timezone_name=profile.timezone or settings.timezone,
                    session_template=getattr(profile, "session_template", None),
                )
                logger.info(
                    "Cadence decision (session): %s | session=%s next_eligible_session=%s",
                    materiality.decision,
                    briefing.session_key,
                    next_window.key,
                )
                return
            if materiality.decision == "breaking_alert":
                logger.info(
                    "Cadence decision (session): escalate_to_breaking | session=%s score=%d",
                    briefing.session_key,
                    materiality.score,
                )
                run_breaking_check(settings)
                return

    # Freshness-aware send gating: suppress stale-snapshot briefings without fresh news.
    from app.briefing.send_decision import classify_briefing_statuses, make_send_decision
    classify_briefing_statuses(briefing)
    _is_scheduled = command_source == "scheduler"
    _is_dry_run = getattr(backfill_context, "is_dry_run", False) if backfill_context else False
    _send_dec = make_send_decision(
        briefing,
        is_scheduled=_is_scheduled,
        is_dry_run=_is_dry_run,
    )
    briefing.briefing_mode = _send_dec.mode
    if not _send_dec.should_send and _is_scheduled:
        logger.info(
            "Freshness gate: suppressed | session=%s log_label=%s reason=%s",
            briefing.session_key,
            _send_dec.log_label,
            _send_dec.suppress_reason,
        )
        # Record suppression in delivery log (non-failing state)
        _record_suppressed_session(
            profile_name=profile.name,
            session_key=briefing.session_key,
            local_date=local_now.date(),
            suppress_reason=_send_dec.suppress_reason,
            command_source=command_source,
        )
        return

    formatter = TelegramFormatter(profile.timezone)
    messages = formatter.format_morning_briefing(briefing)
    email_content = EmailFormatter(profile.timezone).format_morning_briefing(briefing)

    # Use the session key directly so profile.channels_for() can be configured
    # per session; falls back to "morning" defaults for unconfigured sessions,
    # which always include both telegram and email.
    message_type = session_key or "morning"
    delivery_plan = _delivery_channel_plan(settings=settings, profile=profile, message_type=message_type)
    messengers = [item["messenger"] for item in delivery_plan if item.get("attempted") and item.get("messenger")]
    display_events = []
    seen_tracking_ids = set()
    for evt in briefing.global_news + briefing.top_themes + briefing.watchlist_events + briefing.portfolio_focus + [
        sector_evt
        for sector in briefing.sector_scan
        for sector_evt in sector.top_events
    ]:
        tracking_id = evt.cluster_id or evt.content_hash or evt.event_id
        if tracking_id in seen_tracking_ids:
            continue
        seen_tracking_ids.add(tracking_id)
        display_events.append(evt)

    llm_enabled_override, llm_shadow_override = _resolve_llm_delivery_overrides(profile)
    llm_decision = LLMEmailRenderer(settings).render_morning(
        briefing=briefing,
        deterministic_email=email_content,
        selected_events=display_events,
        enabled_override=llm_enabled_override,
        shadow_mode_override=llm_shadow_override,
        profile_name=profile.name,
        session_key=session_key,
        local_date=local_now.date(),
    )
    active_email_content = llm_decision.active_email
    if backfill_context is not None:
        messages = _apply_backfill_telegram_banner(messages, backfill_context)
        active_email_content = _apply_backfill_email_banner(active_email_content, backfill_context)
    if settings.show_output and llm_decision.shadow_preview:
        _print_email_output(
            llm_decision.shadow_preview.subject,
            llm_decision.shadow_preview.plain_text,
            llm_decision.shadow_preview.inline_assets,
            "morning_email_llm_shadow",
        )

    telegram_messengers = [m for m in messengers if isinstance(m, TelegramMessenger)]
    email_messengers = [m for m in messengers if isinstance(m, EmailMessenger)]
    channel_status: dict[str, str] = {}
    channel_reason: dict[str, str] = {}
    for item in delivery_plan:
        channel = str(item.get("channel"))
        if item.get("attempted"):
            channel_status[channel] = "attempted"
            channel_reason[channel] = str(item.get("reason") or "")
        else:
            channel_status[channel] = "skipped"
            channel_reason[channel] = str(item.get("reason") or "")

    delivered_ok = False
    for messenger in telegram_messengers:
        _send_telegram_chart_preview(messenger, briefing.chart_assets, settings)
    canonical_session_key = briefing.session_key or session_key
    delivery_msg_type = canonical_session_message_key(canonical_session_key)
    if backfill_context is not None:
        idempotency_date = backfill_context.session_date
    else:
        tz_name = profile.timezone or settings.timezone or "Europe/Madrid"
        try:
            local_tz = ZoneInfo(tz_name)
        except Exception:
            local_tz = ZoneInfo("Europe/Madrid")
        generated_at = briefing.generated_at
        if generated_at.tzinfo is None:
            generated_at = generated_at.replace(tzinfo=timezone.utc)
        idempotency_date = _effective_session_local_date(
            session_key=canonical_session_key,
            generated_at=generated_at,
            timezone_name=str(local_tz.key) if hasattr(local_tz, "key") else (profile.timezone or settings.timezone),
        )
    session_delivery_context = SessionDeliveryContext(
        profile_name=profile.name,
        session_key=canonical_session_key,
        local_date=idempotency_date,
        command_source=command_source,
        force_send=force_send,
    )
    if telegram_messengers:
        for messenger in telegram_messengers:
            telegram_ok = _deliver(
                [messenger],
                messages,
                delivery_msg_type,
                display_events,
                settings=settings,
                session_delivery_context=session_delivery_context,
            )
            delivered_ok = telegram_ok or delivered_ok
            if settings.dry_run:
                channel_status["telegram"] = "dry-run" if telegram_ok else "failed"
                channel_reason["telegram"] = (
                    "dry-run preview only"
                    if telegram_ok
                    else str(getattr(messenger, "last_error", "") or "telegram dry-run transport failed")
                )
            else:
                channel_status["telegram"] = "sent" if telegram_ok else "failed"
                channel_reason["telegram"] = (
                    "delivered"
                    if telegram_ok
                    else str(getattr(messenger, "last_error", "") or "telegram transport failed")
                )
    if (
        settings.show_output
        and settings.normalized_delivery_channel != "telegram"
        and not email_messengers
        and (briefing.chart_assets or settings.enable_llm_email_render)
    ):
        _print_email_output(
            active_email_content.subject,
            active_email_content.plain_text,
            active_email_content.inline_assets,
            f"session_email_preview:{briefing.session_key or session_key}",
        )
    for messenger in email_messengers:
        email_ok = _deliver_rich_email(
            messenger,
            active_email_content,
            delivery_msg_type,
            display_events,
            settings=settings,
            session_delivery_context=session_delivery_context,
        )
        delivered_ok = email_ok or delivered_ok
        if settings.dry_run:
            channel_status["email"] = "dry-run" if email_ok else "failed"
            channel_reason["email"] = (
                "dry-run preview only"
                if email_ok
                else str(getattr(messenger, "last_error", "") or "email dry-run transport failed")
            )
        else:
            channel_status["email"] = "sent" if email_ok else "failed"
            channel_reason["email"] = (
                "delivered"
                if email_ok
                else str(getattr(messenger, "last_error", "") or "email transport failed")
            )
        if not email_ok:
            logger.warning(
                "Email delivery failed. Next checks: run `python -m app.cli preflight` and "
                "`python -m app.cli --show-output --email-only morning`."
            )

    logger.info(
        "%s delivery status | telegram=%s (%s) | email=%s (%s)",
        briefing.session_title or "Session",
        channel_status.get("telegram", "skipped"),
        channel_reason.get("telegram", "n/a"),
        channel_status.get("email", "skipped"),
        channel_reason.get("email", "n/a"),
    )

    if (
        command_source == "scheduler"
        and not settings.dry_run
        and backfill_context is None
        and any(v == "failed" for v in channel_status.values())
    ):
        _send_delivery_failure_alert(
            settings=settings,
            profile_name=profile.name,
            session_key=canonical_session_key,
            session_title=briefing.session_title or session_title,
            local_date=idempotency_date,
            generated_at_str=generated_at.astimezone(local_tz).strftime("%Y-%m-%d %H:%M"),
            generated_local_date=generated_at.astimezone(local_tz).date(),
            timezone_name=profile.timezone or settings.timezone,
            channel_status=channel_status,
            channel_reason=channel_reason,
            failure_alerts_enabled=profile.delivery_failure_alerts_enabled,
            failure_alert_channels=profile.delivery_failure_alert_channels,
            failure_alert_cooldown_minutes=profile.delivery_failure_alert_cooldown_minutes,
        )

    if respect_cadence and delivered_ok and not settings.dry_run:
        local_now = decision_engine.cadence.now_local()
        record_cadence_marker(
            profile_name=profile.name,
            marker_key=session_marker,
            action_type=briefing.session_key,
            local_date=idempotency_date,
            local_timezone=profile.timezone or settings.timezone,
            sent_at_local=local_now,
        )
    if delivered_ok and (not settings.dry_run or settings.persist_dry_run_session_snapshots):
        try:
            persist_snapshot(
                profile_name=profile.name,
                session_key=briefing.session_key,
                generated_at=briefing.generated_at,
                metrics=snapshot_metrics(briefing),
            )
        except Exception:
            logger.debug("Failed to persist session snapshot", exc_info=True)

    if settings.dry_run:
        logger.info(
            "%s dry-run complete: %d messages, %d events",
            briefing.session_title,
            len(messages),
            briefing.events_sent,
        )
    else:
        logger.info(
            "%s delivered: %d messages, %d events",
            briefing.session_title,
            len(messages),
            briefing.events_sent,
        )

    if command_source == "scheduler" and delivered_ok and not settings.dry_run and backfill_context is None:
        try:
            persisted_rows = _persist_scheduler_classifier_labels(
                briefing=briefing,
                session_key=canonical_session_key,
                local_date=idempotency_date,
            )
            if persisted_rows:
                logger.info(
                    "Scheduler ML-label capture persisted | session=%s date=%s rows=%d",
                    canonical_session_key,
                    idempotency_date.isoformat(),
                    persisted_rows,
                )
        except Exception:
            logger.debug("Scheduler ML-label capture failed (non-fatal)", exc_info=True)

    # --- Phase 8.9 Lite: live session archive snapshot ----------------------
    try:
        from app.briefing.session_snapshot_service import (
            SnapshotCaptureRequest,
            _compact_chart_selection,
            _compact_macro_summary,
            _compact_market_summary,
            _compact_portfolio_summary,
            create_session_snapshot,
            prune_old_snapshots,
            should_store_snapshot,
            source_type_from_command_source,
        )
        from app.personalization.preferences_service import get_preferences

        snap_prefs = get_preferences(profile.name)
        snapshots_enabled = bool(snap_prefs.get("snapshots.enabled", True))
        store_email_html = bool(snap_prefs.get("snapshots.store_email_html", True))
        store_failed = bool(snap_prefs.get("snapshots.store_failed_attempts", True))
        retention_days = int(snap_prefs.get("snapshots.retention_days", 30))

        delivery_was_attempted = any(item.get("attempted") for item in delivery_plan)

        if should_store_snapshot(
            command_source=command_source,
            dry_run=settings.dry_run,
            is_backfill=backfill_context is not None,
            session_key=canonical_session_key,
            delivery_attempted=delivery_was_attempted,
            snapshots_enabled=snapshots_enabled,
        ) and (delivered_ok or store_failed):
            snap_req = SnapshotCaptureRequest(
                profile_name=profile.name,
                session_key=canonical_session_key,
                session_title=briefing.session_title or session_title,
                local_date=idempotency_date,
                generated_at_utc=datetime.now(timezone.utc),
                timezone_name=profile.timezone or settings.timezone,
                source_type=source_type_from_command_source(
                    command_source,
                    is_backfill=backfill_context is not None,
                    is_dry_run=settings.dry_run,
                ),
                delivery_attempted=delivery_was_attempted,
                delivery_success=delivered_ok,
                delivery_channels=channel_status,
                delivery_reasons=channel_reason,
                telegram_messages=messages,
                email_subject=active_email_content.subject,
                email_plain_text=active_email_content.plain_text,
                email_html=active_email_content.html_body if store_email_html else "",
                market_summary=_compact_market_summary(briefing),
                macro_summary=_compact_macro_summary(briefing),
                portfolio_summary=_compact_portfolio_summary(briefing),
                chart_selection=_compact_chart_selection(briefing),
                events_count=briefing.events_sent,
                store_email_html=store_email_html,
            )
            saved = create_session_snapshot(snap_req)
            if saved:
                logger.info(
                    "Session archive snapshot saved | session=%s date=%s",
                    canonical_session_key, local_now.date(),
                )
                snapshot_reference = briefing.generated_at
                if snapshot_reference.tzinfo is None:
                    snapshot_reference = snapshot_reference.replace(tzinfo=timezone.utc)
                pruned = prune_old_snapshots(
                    profile.name,
                    retention_days=retention_days,
                    reference_time=snapshot_reference,
                )
                if pruned:
                    logger.debug(
                        "Pruned %d old session archive snapshot(s) (retention_days=%d)",
                        pruned, retention_days,
                    )
    except Exception:
        logger.debug("Session archive snapshot failed (non-blocking)", exc_info=True)


def run_session_brief(
    settings: Settings | None = None,
    *,
    respect_cadence: bool = False,
    command_source: str = "cli",
) -> None:
    """Render the correct session-aware briefing for local time."""
    run_morning_briefing(
        settings,
        force_morning=False,
        auto_route_session=True,
        respect_cadence=respect_cadence,
        command_source=command_source,
    )


# -- Intraday Update ----------------------------------------------------------

def run_intraday_update(
    settings: Settings | None = None,
    *,
    respect_cadence: bool = False,
    command_source: str = "cli",
) -> None:
    """Render a session-based US intraday risk check."""
    run_morning_briefing(
        settings,
        respect_cadence=respect_cadence,
        auto_route_session=False,
        session_override="us_intraday_risk",
        command_source=command_source,
    )


# -- Daily summary ------------------------------------------------------------

def run_daily_summary(
    settings: Settings | None = None,
    *,
    target_date_str: str = "today",
    profile_name: str = "default_user",
) -> str:
    """Generate and return a plain-text daily summary of session send states.

    Reads from SessionSendState; no provider calls are made. The summary is
    returned as a string so the CLI and scheduler can both use it.

    Args:
        settings: Settings instance (uses get_settings() if None).
        target_date_str: "today", "yesterday", or "YYYY-MM-DD".
        profile_name: Profile to inspect.

    Returns:
        Multi-line plain-text summary string.
    """
    from app.briefing.session_metadata import ASIA_COVERAGE_NOTE, SessionMeta, sessions_for_profile
    from app.briefing.session_templates import get_session_template_for_profile
    from app.briefing.session_snapshot_service import list_session_snapshots

    settings = settings or get_settings()
    init_db()
    from app.personalization.user_profile import load_user_profile
    profile_obj = load_user_profile(settings)
    template_name, profile_sessions = get_session_template_for_profile(profile_obj)
    tz = ZoneInfo(profile_obj.timezone or settings.timezone)
    now_utc = datetime.now(timezone.utc)
    local_now = now_utc.astimezone(tz)

    if target_date_str in ("today", ""):
        target_date = local_now.date()
    elif target_date_str == "yesterday":
        target_date = (local_now - timedelta(days=1)).date()
    else:
        from datetime import date as _date
        target_date = _date.fromisoformat(target_date_str)

    is_today = target_date == local_now.date()
    current_local_tod = local_now.time() if is_today else None

    channels = ["telegram", "email"]
    with get_session() as db_sess:
        rows = (
            db_sess.query(SessionSendState)
            .filter(
                SessionSendState.profile_name == profile_name,
                SessionSendState.local_date == target_date,
                SessionSendState.replay_namespace == "",
            )
            .all()
        )

    state_map: dict[tuple[str, str], SessionSendState] = {
        (r.session_key, r.channel): r for r in rows
    }

    try:
        snapshots = list_session_snapshots(profile_name=profile_name, target_date=target_date)
        snapped_keys = {s["session_key"] for s in snapshots}
    except Exception:
        snapped_keys = set()

    # UTC window covering the target local date (for breaking alerts count)
    from datetime import time as _time, datetime as _dt
    day_start_utc = _dt.combine(target_date, _time.min, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
    day_end_utc = _dt.combine(target_date + timedelta(days=1), _time.min, tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)

    header_time = local_now.strftime("%H:%M") if is_today else "end of day"
    lines: list[str] = [
        f"[DAILY SUMMARY] Briefly — {target_date.strftime('%A %d %b %Y')} (as of {header_time} {profile_obj.timezone or settings.timezone})",
        "",
    ]

    weekday_idx = target_date.weekday()
    weekend_mode = getattr(profile_obj, "weekend_mode", "saturday_only")
    sunday_materiality = getattr(profile_obj, "sunday_news_materiality", "material_only")
    if weekday_idx == 5:
        if weekend_mode in {"saturday_only", "saturday_and_sunday_news"}:
            report_sessions: tuple[SessionMeta, ...] = (
                SessionMeta(
                    key="saturday_weekend_briefing",
                    label="Weekend Briefing",
                    focus="Friday close recap + weekend developments + next-week setup",
                    window_start=time(6, 0),
                    window_end=time(23, 59),
                ),
            )
        else:
            report_sessions = tuple()
    elif weekday_idx == 6:
        if weekend_mode == "saturday_and_sunday_news":
            report_sessions = (
                SessionMeta(
                    key="sunday_weekend_watch",
                    label="Sunday Weekend Watch",
                    focus="Material weekend developments for Monday setup",
                    window_start=time(9, 0),
                    window_end=time(23, 59),
                ),
            )
        else:
            report_sessions = tuple()
    else:
        report_sessions = profile_sessions

    failures = 0
    archived = 0

    for meta in report_sessions:
        sk = meta.key
        window_started = current_local_tod is None or meta.window_start <= current_local_tod

        session_lines: list[str] = []
        for ch in channels:
            row = state_map.get((sk, ch))
            if row is None:
                continue
            if row.success:
                # sent_at is stored as naive UTC; convert to local for display
                if row.sent_at:
                    sent_utc = row.sent_at.replace(tzinfo=timezone.utc)
                    sent_local = sent_utc.astimezone(tz)
                    sent_str = sent_local.strftime("%H:%M")
                else:
                    sent_str = "?"
                session_lines.append(f"  {ch}: sent at {sent_str}")
            elif row.in_progress:
                session_lines.append(f"  {ch}: in progress")
            else:
                failures += 1
                err = (row.error_message or "unknown error")[:80]
                session_lines.append(f"  {ch}: FAILED — {err}")

        status = _session_send_status_summary(state_map, sk, channels)

        if not window_started and status == "not attempted":
            # Window hasn't opened yet today; show as upcoming
            lines.append(f"{meta.label}: upcoming ({meta.window_str})")
            lines.append(f"  Focus: {meta.focus}")
        elif session_lines:
            lines.append(f"{meta.label}: {status}")
            lines.append(f"  Focus: {meta.focus}")
            lines.extend(session_lines)
            if sk in snapped_keys:
                archived += 1
        else:
            lines.append(f"{meta.label}: not sent")
            lines.append(f"  Focus: {meta.focus}")

        lines.append("")

    if weekday_idx >= 5:
        lines.append("Weekend routing:")
        lines.append(f"  weekend_mode: {weekend_mode}")
        lines.append(f"  sunday_news_materiality: {sunday_materiality}")
        if not report_sessions:
            lines.append("  No automatic weekend scheduled sessions are eligible for this profile/mode.")
        suppressed_weekday_count = sum(
            1 for m in profile_sessions
            if m.key in {"morning", "europe_midday", "us_pre_open", "us_intraday_risk", "into_close", "closing_wrap"}
        )
        if suppressed_weekday_count:
            lines.append(f"  Weekday sessions suppressed today: {suppressed_weekday_count} (normal weekday cadence disabled on weekends)")
        lines.append("")

        expected_keys = {m.key for m in report_sessions}
        legacy_rows = [
            r for r in rows
            if r.session_key not in expected_keys
            and r.session_key in {"morning", "europe_midday", "us_pre_open", "us_intraday_risk", "into_close", "closing_wrap"}
        ]
        if legacy_rows:
            lines.append("Historical/legacy weekday-key records found for this weekend date:")
            for row in legacy_rows[:12]:
                if row.success:
                    if row.sent_at:
                        sent_utc = row.sent_at.replace(tzinfo=timezone.utc)
                        sent_local = sent_utc.astimezone(tz).strftime("%H:%M")
                        status = f"sent at {sent_local}"
                    else:
                        status = "sent"
                elif row.in_progress:
                    status = "in progress"
                else:
                    status = "failed"
                lines.append(f"  - {row.session_key} | {row.channel}: {status} (legacy pre-fix weekend key)")
            lines.append("")

    # Breaking alerts scoped to the target date in local time
    with get_session() as db_sess:
        breaking_count = (
            db_sess.query(SentMessage)
            .filter(
                SentMessage.message_type == "breaking",
                SentMessage.channel.in_(("telegram", "email")),
                SentMessage.success.is_(True),
                SentMessage.sent_at >= day_start_utc,
                SentMessage.sent_at < day_end_utc,
            )
            .count()
        )

    lines.append(f"Failures:          {failures}")
    lines.append(f"Archived snapshots: {archived}/{len(report_sessions)}")
    lines.append(f"Breaking alerts:   {breaking_count} (today)")
    lines.append("")
    lines.append(f"Template: {template_name} | Region: {getattr(profile_obj, 'market_region', '') or 'EMEA'} | Sub-region: {getattr(profile_obj, 'sub_region', '') or 'Eurozone'}")
    lines.append(f"Note: {ASIA_COVERAGE_NOTE}")

    return "\n".join(lines)


def _session_send_status_summary(
    state_map: dict[tuple[str, str], SessionSendState],
    session_key: str,
    channels: list[str],
) -> str:
    """Return a short status string ('sent', 'failed', 'not attempted') for a session."""
    rows = [state_map.get((session_key, ch)) for ch in channels]
    rows = [r for r in rows if r is not None]
    if not rows:
        return "not attempted"
    if any(r.success for r in rows):
        return "sent"
    if any(r.in_progress for r in rows):
        return "in progress"
    return "failed"


def _effective_session_local_date(*, session_key: str, generated_at: datetime, timezone_name: str) -> date:
    """Resolve the session date key used for idempotency and summaries.

    Closing Wrap windows that execute shortly after midnight are attributed to
    the prior trading/session date so they do not block tonight's 22:00 wrap.
    """
    tz = ZoneInfo(timezone_name)
    local_dt = generated_at.astimezone(tz) if generated_at.tzinfo else generated_at.replace(tzinfo=tz)
    local_date = local_dt.date()
    if (session_key or "").strip().lower() == "closing_wrap" and local_dt.time() < time(6, 0):
        return local_date - timedelta(days=1)
    return local_date


def run_session_audit(
    settings: Settings | None = None,
    *,
    target_date_str: str = "today",
    profile_name: str = "default_user",
    live_check: bool = False,
    classifier_details: bool = False,
    vertical_details: bool = False,
) -> str:
    """Deterministic session audit for freshness + incremental behavior."""
    settings = settings or get_settings()
    init_db()
    profile = load_user_profile(settings)
    tz = ZoneInfo(profile.timezone or settings.timezone)
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)
    if target_date_str in ("today", ""):
        target_date = now_local.date()
    elif target_date_str == "yesterday":
        target_date = (now_local - timedelta(days=1)).date()
    else:
        from datetime import date as _date
        target_date = _date.fromisoformat(target_date_str)

    template_name, sessions = get_session_template_for_profile(profile)
    mode_label = "provider-backed live-check" if live_check else "local-only | no provider calls"
    lines: list[str] = [
        f"SESSION AUDIT | {mode_label}",
        f"date={target_date.isoformat()} | profile={profile_name} | tz={profile.timezone}",
        f"template={template_name}",
        "",
    ]
    try:
        vertical_rows = verticals_status_for_profile(profile=profile)
    except Exception:
        vertical_rows = []
    if vertical_rows:
        active_rows = [
            row for row in vertical_rows
            if str(row.get("mode", "off")) != "off"
            or str(row.get("activation_status", "")) in {"active", "ready", "error"}
        ]
        if active_rows:
            lines.append("verticals:")
            for row in active_rows:
                lines.append(
                    "  - "
                    f"{row.get('vertical_key')} mode={row.get('mode')} "
                    f"status={row.get('activation_status')} reason={row.get('activation_reason')} "
                    f"candidates={row.get('candidate_count')} included={row.get('included_count')} "
                    f"suppressed={row.get('suppressed_count')} error={row.get('plugin_error') or '-'}"
                )
            lines.append("")
    with get_session() as db:
        rows = (
            db.query(SessionSendState)
            .filter(
                SessionSendState.profile_name == profile_name,
                SessionSendState.local_date == target_date,
                SessionSendState.replay_namespace == "",
            )
            .all()
        )
    state_map: dict[tuple[str, str], SessionSendState] = {(r.session_key, r.channel): r for r in rows}
    persisted_verticals = persisted_vertical_diagnostics_for_date(profile_name=profile_name, local_date=target_date)

    if live_check:
        universe = load_sector_universe(settings)
        market_svc, news_svc, macro_svc = _build_services(settings)
        generator = MorningBriefingGenerator(
            settings=settings,
            profile=profile,
            universe=universe,
            market_data=market_svc,
            news_data=news_svc,
            macro_data=macro_svc,
        )

    for item in sessions:
        previous_key, previous_label, previous_sent = previous_session_context(
            profile_name=profile_name,
            session_key=item.key,
            local_date=target_date,
            timezone_name=profile.timezone,
        )
        with get_session() as db:
            snapshot = get_session_snapshot(profile_name, target_date, item.key)
            previous_snapshot = get_session_snapshot(profile_name, target_date, previous_key) if previous_key else None
        channel_state = {
            "telegram": _session_channel_state(state_map.get((item.key, "telegram")), profile.timezone),
            "email": _session_channel_state(state_map.get((item.key, "email")), profile.timezone),
        }
        freshness_counts = _snapshot_freshness_counts(snapshot)
        news_counts = _snapshot_news_counts(snapshot, previous_snapshot)
        warnings: list[str] = []
        if not snapshot:
            warnings.append("No snapshot stored; local-only audit cannot compute freshness/delta details.")
        if freshness_counts.get("stale", 0) and not _snapshot_has_stale_label(snapshot):
            warnings.append("stale_data_without_basis_label")

        if live_check:
            briefing = generator.generate(session_key=item.key, session_title=item.label)
            delta = split_news_since_previous(
                profile_name=profile.name,
                session_key=item.key,
                local_date=target_date,
                timezone_name=profile.timezone,
                events=briefing.global_news,
            )
            new_themes, repeated_themes, carried_themes, prev_label = split_events_against_previous_snapshot(
                profile_name=profile.name,
                session_key=item.key,
                local_date=target_date,
                timezone_name=profile.timezone,
                events=briefing.top_themes,
            )
            news_counts = {
                "new": len(delta.new_news_items),
                "repeated": len(delta.repeated_news_items),
                "carried": len(delta.carried_forward_items),
                "themes_new": len(new_themes),
                "themes_repeated": len(repeated_themes),
                "themes_carried": len(carried_themes),
                "themes_prev": prev_label or "-",
            }
            freshness_counts = _freshness_counts_from_briefing(briefing)
            included = briefing.global_news + briefing.top_themes + briefing.watchlist_events + briefing.portfolio_focus
            candidate = getattr(briefing, "events_pool", None)
            if not isinstance(candidate, list):
                candidate = included
            # Persist deterministic label rows for local ML dataset foundation.
            persisted_rows = 0
            try:
                rows = [
                    build_news_label_row(
                        evt,
                        session_key=item.key,
                        local_date=target_date,
                        included_in_briefing=evt in included,
                        sent_as_breaking=False,
                    )
                    for evt in candidate
                ]
                with get_session() as db:
                    persisted_rows = upsert_news_label_rows(db, rows)
            except Exception:
                logger.debug("session-audit label persistence failed (non-fatal)", exc_info=True)
            news_counts["dataset_rows_persisted"] = persisted_rows

            ml_status = "disabled"
            ml_summary = {
                "evaluated": 0,
                "agreement": 0,
                "disagreement": 0,
                "det_include_ml_suppress": 0,
                "det_suppress_ml_include": 0,
                "det_nonbreaking_ml_breaking": 0,
                "examples": [],
            }
            if ml_news_classifier_enabled(settings):
                ml_status = "active"
            elif settings.enable_ml_news_classifier and not settings.ml_news_classifier_model_path:
                ml_status = "skipped_missing_model"
            elif settings.enable_ml_news_classifier:
                ml_status = "skipped"
            if settings.enable_ml_news_classifier and settings.ml_news_classifier_use_in_live:
                warnings.append("ML_NEWS_CLASSIFIER_USE_IN_LIVE ignored in Phase 1 (audit-only).")

            run_id = f"audit:{profile.name}:{target_date.isoformat()}:{item.key}"
            shadow_rows: list[NewsClassifierShadowRun] = []
            max_items = max(1, min(int(settings.ml_news_classifier_max_items or 100), len(candidate)))
            for evt in candidate[:max_items]:
                ml_result = classify_news_event_shadow(evt, settings)
                cmp = compare_deterministic_vs_ml(evt, ml_result)
                if cmp.get("agreement") is None:
                    if ml_result and ml_result.unavailable_reason:
                        ml_status = f"skipped ({ml_result.unavailable_reason})"
                    continue
                ml_summary["evaluated"] += 1
                if cmp.get("agreement"):
                    ml_summary["agreement"] += 1
                else:
                    ml_summary["disagreement"] += 1
                    if len(ml_summary["examples"]) < 3:
                        ml_summary["examples"].append(
                            {
                                "title": evt.title,
                                "reason": cmp.get("disagreement_reason", ""),
                                "det_story": cmp.get("deterministic_story_type", ""),
                                "ml_story": cmp.get("ml_story_type", ""),
                            }
                        )
                det_suppress = bool((evt.raw_data or {}).get("news_suppress_reason"))
                ml_suppress = bool(cmp.get("ml_suppression_reason"))
                if not det_suppress and ml_suppress:
                    ml_summary["det_include_ml_suppress"] += 1
                if det_suppress and not ml_suppress:
                    ml_summary["det_suppress_ml_include"] += 1
                if (not bool(cmp.get("deterministic_breaking_eligible"))) and bool(cmp.get("ml_breaking_eligible")):
                    ml_summary["det_nonbreaking_ml_breaking"] += 1

                shadow_rows.append(
                    NewsClassifierShadowRun(
                        run_id=run_id,
                        event_id=str(evt.event_id or ""),
                        session_key=item.key,
                        local_date=target_date,
                        model_name=str(cmp.get("model_name", "")),
                        model_version=str(cmp.get("model_version", "")),
                        deterministic_story_type=str(cmp.get("deterministic_story_type", "")),
                        ml_story_type=str(cmp.get("ml_story_type", "")),
                        deterministic_suppression_reason=str(cmp.get("deterministic_suppression_reason", "")),
                        ml_suppression_reason=str(cmp.get("ml_suppression_reason", "")),
                        deterministic_breaking_eligible=bool(cmp.get("deterministic_breaking_eligible")),
                        ml_breaking_eligible=bool(cmp.get("ml_breaking_eligible")),
                        ml_confidence=float(cmp.get("ml_confidence", 0.0) or 0.0),
                        agreement=bool(cmp.get("agreement")),
                        disagreement_reason=str(cmp.get("disagreement_reason", "")),
                    )
                )
            if shadow_rows:
                try:
                    with get_session() as db:
                        for row in shadow_rows:
                            db.add(row)
                except Exception:
                    logger.debug("session-audit shadow-run persistence failed (non-fatal)", exc_info=True)
            news_counts["ml_shadow_status"] = ml_status
            news_counts["ml_shadow_summary"] = ml_summary

            diagnostics = build_classifier_audit(
                candidate_events=candidate,
                included_events=included,
                max_examples=3,
            )
            news_counts["story_type_counts"] = diagnostics.story_type_counts
            news_counts["freshness_state_counts"] = diagnostics.freshness_state_counts
            news_counts["update_status_counts"] = diagnostics.update_status_counts
            news_counts["suppression_reason_counts"] = diagnostics.suppression_reason_counts
            news_counts["included_examples"] = diagnostics.included_examples
            news_counts["suppressed_examples"] = diagnostics.suppressed_examples
            news_counts["breaking_rejected_examples"] = diagnostics.breaking_rejected_examples

        section_mode = {
            "what_changed": "incremental only" if item.key != "morning" else "full context by design",
            "market_snapshot": "mixed",
            "global_news": "incremental only" if item.key != "morning" else "full context by design",
            "top_themes": "incremental only" if item.key != "morning" else "full context by design",
            "sector_scan": "full context by design" if item.key in {"morning", "closing_wrap"} else "incremental only",
            "watchlist": "mixed",
            "portfolio_impact": "mixed",
            "earnings_calendar": "mixed",
        }
        lines.append(f"[{item.key}] {item.label} ({item.window_str})")
        lines.append(f"  previous_session={previous_key or 'none'} ({previous_label or '-'}) sent_at={previous_sent or '-'}")
        lines.append(f"  send_state={channel_state}")
        lines.append(f"  snapshot={'yes' if snapshot else 'no'}")
        lines.append(
            f"  news: new={news_counts.get('new', 'n/a')} repeated={news_counts.get('repeated', 'n/a')} carried={news_counts.get('carried', 'n/a')}"
        )
        lines.append(
            f"  themes: new={news_counts.get('themes_new', 'n/a')} repeated={news_counts.get('themes_repeated', 'n/a')} carried={news_counts.get('themes_carried', 'n/a')} prev={news_counts.get('themes_prev', '-')}"
        )
        if news_counts.get("story_type_counts") is not None:
            lines.append(f"  story_type_counts={format_counts(news_counts.get('story_type_counts', {}))}")
            lines.append(f"  freshness_state_counts={format_counts(news_counts.get('freshness_state_counts', {}))}")
            lines.append(f"  update_status_counts={format_counts(news_counts.get('update_status_counts', {}))}")
            lines.append(f"  suppression_reason_counts={format_counts(news_counts.get('suppression_reason_counts', {}))}")
            lines.append(f"  dataset_rows_persisted={news_counts.get('dataset_rows_persisted', 0)}")
            lines.append(f"  ml_shadow_classifier={news_counts.get('ml_shadow_status', 'disabled')}")
            ml_sum = news_counts.get("ml_shadow_summary") or {}
            if ml_sum:
                lines.append(
                    "  ml_shadow: "
                    f"evaluated={ml_sum.get('evaluated', 0)} "
                    f"agreement={ml_sum.get('agreement', 0)} "
                    f"disagreement={ml_sum.get('disagreement', 0)} "
                    f"det_include_ml_suppress={ml_sum.get('det_include_ml_suppress', 0)} "
                    f"det_suppress_ml_include={ml_sum.get('det_suppress_ml_include', 0)} "
                    f"det_nonbreaking_ml_breaking={ml_sum.get('det_nonbreaking_ml_breaking', 0)}"
                )
            if classifier_details:
                lines.extend(_format_classifier_examples(news_counts))
                for item in (ml_sum.get("examples") or [])[:3]:
                    lines.append(
                        "  ml_disagreement_example: "
                        f"{str(item.get('title', ''))[:90]} | reason={item.get('reason')} "
                        f"det={item.get('det_story')} ml={item.get('ml_story')}"
                    )
        lines.append(f"  quote_basis={freshness_counts or {'unavailable': 0}}")
        lines.append(f"  sections={section_mode}")
        show_verticals = bool(vertical_details or classifier_details)
        if not show_verticals:
            # Show when any vertical is configured non-off.
            for vkey in registered_verticals().keys():
                if vertical_mode_for_profile(profile=profile, vertical_key=vkey) != "off":
                    show_verticals = True
                    break
        if show_verticals:
            lines.append("  verticals:")
            found_any = False
            for vkey in registered_verticals().keys():
                diag = persisted_verticals.get(f"{item.key}:{vkey}")
                if diag is None:
                    lines.append(f"    {vkey}: diagnostics unavailable for this session")
                    continue
                found_any = True
                source_status = diag.get("source_status") or {}
                source_line = ", ".join(
                    f"{name}={source_status.get(name, 'unknown')}"
                    for name in ("fda", "clinicaltrials", "ema", "company_ir")
                )
                lines.append(f"    {vkey}:")
                lines.append(f"      mode: {diag.get('mode') or '-'}")
                lines.append(f"      status: {diag.get('activation_status') or '-'}")
                lines.append(f"      activation_reason: {diag.get('activation_reason') or '-'}")
                lines.append(f"      candidates: {diag.get('candidate_count') if diag.get('candidate_count') is not None else 'unavailable'}")
                lines.append(f"      included: {diag.get('included_count') if diag.get('included_count') is not None else 'unavailable'}")
                lines.append(f"      suppressed: {diag.get('suppressed_count') if diag.get('suppressed_count') is not None else 'unavailable'}")
                lines.append(f"      portfolio: {diag.get('portfolio_exposure_summary') or '-'}")
                lines.append(f"      watchlist: {diag.get('watchlist_exposure_summary') or '-'}")
                lines.append(f"      sources: {source_line or 'unavailable'}")
                if diag.get("plugin_error"):
                    lines.append(f"      error: {diag.get('plugin_error')}")
            if not found_any and not registered_verticals():
                lines.append("    none: no registered vertical plugins")
        if warnings:
            lines.append(f"  warnings={warnings}")
        lines.append("")
    return "\n".join(lines)


def _session_channel_state(row: SessionSendState | None, timezone_name: str) -> str:
    if row is None:
        return "not_attempted"
    if row.success:
        if row.sent_at:
            sent_utc = row.sent_at.replace(tzinfo=timezone.utc)
            sent_local = sent_utc.astimezone(ZoneInfo(timezone_name)).strftime("%H:%M")
            return f"sent@{sent_local}"
        return "sent"
    if row.in_progress:
        return "in_progress"
    return "failed"


def _snapshot_freshness_counts(snapshot: dict | None) -> dict[str, int]:
    # Snapshot currently stores compact summaries, not per-quote freshness map.
    # Return unknown unless future snapshots include quote freshness directly.
    if not snapshot:
        return {}
    return {"unknown": 1}


def _snapshot_news_counts(snapshot: dict | None, previous_snapshot: dict | None) -> dict[str, int | str]:
    if not snapshot:
        return {}
    current_titles = _titles_from_snapshot(snapshot)
    previous_titles = _titles_from_snapshot(previous_snapshot) if previous_snapshot else set()
    if not current_titles:
        return {"new": 0, "repeated": 0, "carried": 0}
    new = len([t for t in current_titles if t not in previous_titles])
    repeated = len(current_titles) - new
    return {"new": new, "repeated": repeated, "carried": 0}


def _format_classifier_examples(news_counts: dict) -> list[str]:
    lines: list[str] = []
    included = news_counts.get("included_examples") or []
    suppressed = news_counts.get("suppressed_examples") or []
    rejected = news_counts.get("breaking_rejected_examples") or []

    if included:
        lines.append("  included_examples:")
        for item in included[:3]:
            lines.append(
                f"    - {item.get('title', '')[:90]} | type={item.get('story_type')} "
                f"freshness={item.get('freshness_state')} update={item.get('update_status')} "
                f"score={item.get('score')} conf={item.get('confidence')} break_eligible={item.get('breaking_eligible')}"
            )
    if suppressed:
        lines.append("  suppressed_examples:")
        for item in suppressed[:3]:
            lines.append(
                f"    - {item.get('title', '')[:90]} | reason={item.get('suppress_reason')} "
                f"type={item.get('story_type')} freshness={item.get('freshness_state')} "
                f"update={item.get('update_status')} score={item.get('score')} conf={item.get('confidence')} "
                f"break_eligible={item.get('breaking_eligible')}"
            )
    if rejected:
        lines.append("  breaking_rejected_examples:")
        for item in rejected[:3]:
            lines.append(
                f"    - {item.get('title', '')[:90]} | reason={item.get('rejection_reason')} "
                f"published={item.get('published_time')} first_seen={item.get('first_seen_time')} age={item.get('age')} "
                f"update={item.get('update_status')} score={item.get('score')} conf={item.get('confidence')} "
                f"break_eligible={item.get('breaking_eligible')}"
            )
    return lines


def _titles_from_snapshot(snapshot: dict | None) -> set[str]:
    titles: set[str] = set()
    if not snapshot:
        return titles
    for row in snapshot.get("portfolio_summary", []) or []:
        title = str((row or {}).get("title") or "").strip().lower()
        if title:
            titles.add(title)
    text = str(snapshot.get("telegram_text") or "")
    for line in text.splitlines():
        raw = line.strip().lstrip("-•").strip().lower()
        if len(raw) >= 16:
            titles.add(raw)
    return titles


def _snapshot_has_stale_label(snapshot: dict | None) -> bool:
    if not snapshot:
        return False
    text = (snapshot.get("telegram_text") or "").lower()
    return "stale" in text or "prior close" in text


def _freshness_counts_from_briefing(briefing) -> dict[str, int]:
    freshness_states = [str((briefing.quote_freshness or {}).get(k, {}).get("freshness_state", "")) for k in (briefing.quote_freshness or {}).keys()]
    counts: dict[str, int] = {}
    for state in freshness_states:
        if not state:
            continue
        counts[state] = counts.get(state, 0) + 1
    return counts


# -- Catch-up -----------------------------------------------------------------

_CATCH_UP_SESSIONS: tuple[tuple[str, str, time], ...] = (
    ("morning",          "Morning Briefing",                 time(6, 0)),
    ("europe_midday",    "Europe Midday Check",              time(10, 30)),
    ("us_pre_open",      "US Pre-Open Setup",                time(13, 30)),
    ("us_intraday_risk", "US Intraday Risk Check",           time(15, 30)),
    ("into_close",       "Into Close Update",                time(17, 30)),
    ("closing_wrap",     "Closing Wrap / Next-Day Setup",    time(22, 0)),
)

_WEEKEND_CATCH_UP_SESSIONS: tuple[tuple[str, str, time], ...] = (
    ("saturday_weekend_briefing", "Weekend Briefing", time(6, 0)),
    ("sunday_weekend_watch", "Sunday Weekend Watch", time(9, 0)),
)


def _channel_send_states_today(
    profile_name: str,
    session_key: str,
    local_date: date,
    channels: list[str],
) -> dict[str, bool]:
    """Return {channel: sent_successfully} for each channel for a session today."""
    result: dict[str, bool] = {ch: False for ch in channels}
    with get_session() as db_sess:
        rows = (
            db_sess.query(SessionSendState)
            .filter(
                SessionSendState.profile_name == profile_name,
                SessionSendState.session_key == session_key,
                SessionSendState.local_date == local_date,
                SessionSendState.replay_namespace == "",
                SessionSendState.success.is_(True),
            )
            .all()
        )
    for row in rows:
        if row.channel in result:
            result[row.channel] = True
    return result


def _parse_catch_up_date(date_str: str, *, local_now: "datetime") -> date:
    """Parse today|yesterday|YYYY-MM-DD into a date. Raises ValueError for future dates."""
    s = (date_str or "today").strip().lower()
    if s == "today":
        return local_now.date()
    if s == "yesterday":
        return (local_now - timedelta(days=1)).date()
    from datetime import date as _date
    parsed = _date.fromisoformat(s)
    if parsed > local_now.date():
        raise ValueError(
            f"Cannot target a future date ({parsed.isoformat()}). "
            "Catch-up and backfill only work for today or past dates."
        )
    return parsed


def run_catch_up(
    settings: Settings | None = None,
    *,
    target_date_str: str = "today",
    force_all: bool = False,
    ignore_materiality: bool = False,
    active_mode: bool = False,
    command_source: str = "cli:catch-up",
) -> list[dict]:
    """Send all sessions that have started for the target date but not yet been delivered.

    target_date_str: 'today' | 'yesterday' | 'YYYY-MM-DD'

    Returns a summary list of dicts with keys:
      session, title, action (sent|skipped|already_sent), reason.
    """
    settings = settings or get_settings()
    init_db()

    profile = load_user_profile(settings)
    timezone_name = profile.timezone or settings.timezone
    now_utc = datetime.now(timezone.utc)
    tz = ZoneInfo(timezone_name)
    local_now = now_utc.astimezone(tz)

    target_date = _parse_catch_up_date(target_date_str, local_now=local_now)
    is_past_date = target_date < local_now.date()

    # For past dates every session window has already started; use 23:59 as the cutoff.
    # For today use the actual current time-of-day.
    current_tod = time(23, 59) if is_past_date else local_now.time()

    effective_mode = "active" if active_mode else profile.session_mode
    allowed = _allowed_sessions_for_profile_day(
        mode=effective_mode,
        weekend_mode=profile.weekend_mode,
        weekday_idx=target_date.weekday(),
    )
    always_send_set = set(profile.always_send_sessions)

    delivery_plan = _delivery_channel_plan(settings=settings, profile=profile, message_type="intraday")
    active_channels = [item["channel"] for item in delivery_plan if item.get("attempted")]
    if not active_channels:
        active_channels = ["telegram", "email"]

    date_label = target_date.isoformat()
    if is_past_date:
        logger.info("Catch-up targeting past date %s; all session windows treated as elapsed.", date_label)

    sessions_to_scan = _CATCH_UP_SESSIONS if target_date.weekday() < 5 else _WEEKEND_CATCH_UP_SESSIONS

    summary: list[dict] = []
    for session_key, session_title, window_start in sessions_to_scan:
        if window_start > current_tod:
            summary.append({
                "session": session_key,
                "title": session_title,
                "action": "skipped",
                "reason": "window not yet started",
            })
            continue

        is_allowed = session_key in allowed or session_key in always_send_set or force_all
        if not is_allowed:
            logger.info(
                "Catch-up: suppress | session=%s mode=%s reason=not_in_mode_schedule",
                session_key,
                effective_mode,
            )
            summary.append({
                "session": session_key,
                "title": session_title,
                "action": "skipped",
                "reason": f"not in {effective_mode} mode schedule",
            })
            continue

        if not force_all:
            channel_states = _channel_send_states_today(profile.name, session_key, target_date, active_channels)
            if all(channel_states.values()) and channel_states:
                logger.info(
                    "Catch-up: already sent | session=%s channels=%s",
                    session_key,
                    list(channel_states.keys()),
                )
                summary.append({
                    "session": session_key,
                    "title": session_title,
                    "action": "already_sent",
                    "reason": "successful delivery found for all channels",
                })
                continue

        backfill_ctx: BackfillContext | None = None
        if is_past_date:
            # Use the latest plausible send time within each session's window
            # (one minute before window close) so the banner reflects when the
            # session would have been sent, not when this backfill command ran.
            session_win = session_window_for_key(session_key)
            win_end = session_win.end
            session_generated_local = datetime(
                target_date.year, target_date.month, target_date.day,
                win_end.hour, win_end.minute, tzinfo=tz,
            ) - timedelta(minutes=1)
            backfill_ctx = BackfillContext(
                session_date=target_date,
                generated_at_local=session_generated_local,
                timezone_name=timezone_name,
            )
        logger.info("Catch-up: sending | session=%s force_all=%s ignore_materiality=%s backfill=%s", session_key, force_all, ignore_materiality, is_past_date)
        run_morning_briefing(
            settings,
            auto_route_session=False,
            session_override=session_key,
            respect_cadence=False,
            force_send=force_all,
            override_suppress_materiality=ignore_materiality,
            command_source=command_source,
            backfill_context=backfill_ctx,
        )
        summary.append({
            "session": session_key,
            "title": session_title,
            "action": "sent",
            "reason": "",
        })

    return summary


# -- Breaking Alerts ----------------------------------------------------------

def run_breaking_check(settings: Settings | None = None) -> None:
    """Poll for high-importance events and send breaking alerts."""
    settings = settings or get_settings()
    init_db()

    with _breaking_run_lock(settings) as acquired:
        if not acquired:
            return

        profile = load_user_profile(settings)
        if not profile.breaking_alerts_enabled:
            logger.info("Breaking alerts disabled for profile '%s'; skipping cycle.", profile.name)
            return

        decision_engine = DecisionEngine(
            settings,
            profile_name=profile.name,
            local_timezone=profile.timezone or settings.timezone,
        )
        universe = load_sector_universe(settings)
        market_svc, news_svc, _ = _build_services(settings)

        # 1) Due follow-up checks (event-driven, one max follow-up per storyline).
        now_utc = datetime.now(timezone.utc)
        due_states = due_breaking_followups(profile_name=profile.name, now_utc=now_utc)
        if due_states:
            formatter = TelegramFormatter(profile.timezone)
            messengers = _get_messengers(settings, profile, message_type="breaking")
            for state in due_states:
                local_date = decision_engine.cadence.now_local().date()
                confirmed, followup_reason, context_quotes = _evaluate_followup_confirmation(
                    state,
                    market_svc=market_svc,
                    fallback_symbols=universe.all_index_symbols[:4],
                    min_asset_move_pct=settings.breaking_followup_min_asset_move_pct,
                )
                if not confirmed:
                    close_breaking_story(
                        profile_name=profile.name,
                        storyline_key=state.storyline_key,
                        local_date=state.local_date,
                        reason=followup_reason,
                    )
                    logger.info(
                        "Breaking follow-up closed without send (storyline=%s): %s",
                        state.storyline_key,
                        followup_reason,
                    )
                    continue

                followup_alert = _build_followup_alert_from_state(
                    state,
                    context_quotes=context_quotes,
                    reason=followup_reason,
                )
                messages = formatter.format_breaking_alert(followup_alert)
                tracking_ids = [
                    f"storyline:{state.storyline_key}",
                    f"breaking:{state.storyline_key}:followup",
                ]
                _deliver(
                    messengers,
                    messages,
                    "breaking",
                    [followup_alert.event],
                    settings=settings,
                    tracking_ids=tracking_ids,
                )
                mark_followup_sent(
                    profile_name=profile.name,
                    storyline_key=state.storyline_key,
                    local_date=state.local_date if state.local_date else local_date,
                    sent_at=now_utc,
                    reason=followup_reason,
                )
                logger.info(
                    "Breaking follow-up sent for storyline=%s",
                    state.storyline_key,
                )

        # 2) Initial breaking detection and sends.
        generator = BreakingAlertGenerator(
            settings=settings,
            profile=profile,
            universe=universe,
            market_data=market_svc,
            news_data=news_svc,
        )
        # Keep breaking delivery concise: one highest-priority alert per cycle.
        alerts = generator.check(max_alerts=1)

        if not alerts:
            logger.debug("No breaking events above configured thresholds")
            return

        recently_sent_ids = _load_recent_sent_tracking_ids(lookback_hours=24)
        fresh_alerts: list[BreakingAlert] = []
        for alert in alerts:
            evt = alert.event
            tracking_ids = {evt.cluster_id, evt.content_hash, evt.event_id}
            if any(value in recently_sent_ids for value in tracking_ids if value):
                logger.info("Skipping duplicate breaking alert already sent recently: %s", evt.title[:80])
                continue
            fresh_alerts.append(alert)

        if not fresh_alerts:
            logger.debug("No fresh breaking alerts after recent-delivery suppression")
            return

        if profile.healthcare_enabled and bool(profile.healthcare_preferences.get("breaking_alerts", False)):
            hc_by_event_id = {
                evt.title: evt
                for evt in vertical_breaking_candidates(
                    profile=profile,
                    vertical_key="healthcare",
                    events=[alert.event for alert in fresh_alerts],
                )
            }
            for alert in fresh_alerts:
                hc_evt = hc_by_event_id.get(alert.event.title)
                if hc_evt is None:
                    continue
                alert.classification.tier = "breaking"
                alert.classification.category = "healthcare_biotech"
                alert.classification.impact_score = max(alert.classification.impact_score, 6)
                alert.classification.confidence_score = max(alert.classification.confidence_score, 5)
                alert.reason = (
                    f"Healthcare catalyst ({hc_evt.event_type}, {hc_evt.severity}): {hc_evt.market_relevance} "
                    f"{hc_evt.portfolio_lens}".strip()
                )

        tier_filtered_alerts: list[BreakingAlert] = []
        for alert in fresh_alerts:
            breaking_decision = decision_engine.decide_breaking(
                classification=alert.classification,
                related_event_id=alert.event.event_id,
            )
            if breaking_decision.action_type != "send_breaking":
                logger.info(
                    "Skipping non-breaking candidate: %s (%s)",
                    alert.event.title[:90],
                    breaking_decision.reason,
                )
                continue
            tier_filtered_alerts.append(alert)

        if not tier_filtered_alerts:
            logger.debug("No breaking-tier candidates after classification")
            return

        recent_breaking_titles = _load_recent_breaking_titles(lookback_hours=6)
        filtered_alerts: list[BreakingAlert] = []
        for alert in tier_filtered_alerts:
            repetitive = _is_repetitive_breaking_title(alert.event.title, recent_breaking_titles)
            # Suppress near-duplicate thread churn unless significance is
            # clearly above normal breaking noise.
            if repetitive and alert.event.final_score < 0.90 and alert.event.cluster_size < 8:
                logger.info(
                    "Suppressing repetitive breaking headline in cooldown window: %s",
                    alert.event.title[:90],
                )
                continue
            filtered_alerts.append(alert)

        if not filtered_alerts:
            logger.debug("No fresh breaking alerts after repetitive-headline cooldown")
            return

        storyline_filtered_alerts: list[BreakingAlert] = []
        for alert in filtered_alerts:
            storyline_id = f"storyline:{alert.classification.storyline_key}" if alert.classification.storyline_key else ""
            if not storyline_id:
                storyline_filtered_alerts.append(alert)
                continue
            is_recent_storyline = storyline_id in recently_sent_ids
            if is_recent_storyline and alert.classification.impact_score < 5 and alert.event.final_score < 0.93:
                logger.info(
                    "Suppressing repeat storyline within cooldown: %s (storyline=%s)",
                    alert.event.title[:90],
                    alert.classification.storyline_key,
                )
                continue
            storyline_filtered_alerts.append(alert)

        if not storyline_filtered_alerts:
            logger.debug("No fresh breaking alerts after storyline cooldown")
            return

        flood_filtered_alerts: list[BreakingAlert] = []
        local_now = decision_engine.cadence.now_local()
        for alert in storyline_filtered_alerts:
            storyline_key = alert.classification.storyline_key
            if not storyline_key:
                flood_filtered_alerts.append(alert)
                continue

            sends_last_hour = breaking_sends_last_hour(
                profile_name=profile.name,
                now_utc=now_utc,
            )
            if sends_last_hour >= settings.breaking_max_alerts_per_hour:
                logger.info(
                    "Flood control blocked breaking send (storyline=%s): %d in last hour",
                    storyline_key,
                    sends_last_hour,
                )
                continue

            if recent_storyline_send_exists(
                profile_name=profile.name,
                storyline_key=storyline_key,
                now_utc=now_utc,
                cooldown_minutes=settings.breaking_storyline_cooldown_minutes,
            ):
                logger.info(
                    "Cooldown blocked storyline repeat: %s",
                    storyline_key,
                )
                continue
            flood_filtered_alerts.append(alert)

        if not flood_filtered_alerts:
            logger.debug("No fresh breaking alerts after flood/cooldown guards")
            return

        formatter = TelegramFormatter(profile.timezone)
        messengers = _get_messengers(settings, profile, message_type="breaking")

        for alert in flood_filtered_alerts:
            storyline_key = alert.classification.storyline_key
            if storyline_key:
                alert.tracking_ids = list(dict.fromkeys(
                    (alert.tracking_ids or []) + [
                        f"storyline:{storyline_key}",
                        f"breaking:{storyline_key}:initial",
                    ]
                ))
            messages = formatter.format_breaking_alert(alert)
            _deliver(
                messengers,
                messages,
                "breaking",
                [alert.event],
                settings=settings,
                tracking_ids=alert.tracking_ids,
            )
            if storyline_key and not settings.dry_run:
                upsert_breaking_story_initial(
                    profile_name=profile.name,
                    storyline_key=storyline_key,
                    local_date=local_now.date(),
                    category=alert.classification.category,
                    event_id=alert.event.event_id,
                    event_title=alert.event.title,
                    why_markets_care=alert.reason or alert.classification.why_markets_care,
                    watch_symbols=alert.classification.watch_symbols,
                    first_sent_at=now_utc,
                    followup_due_at=now_utc + timedelta(minutes=settings.breaking_followup_delay_minutes),
                    reason="initial_breaking_sent",
                )
                followup_decision = decision_engine.decide_schedule_followup(
                    related_event_id=alert.event.event_id,
                    now=now_utc,
                    reason=(
                        "Initial BREAKING sent; follow-up due in "
                        f"{settings.breaking_followup_delay_minutes}m."
                    ),
                )
                logger.info(
                    "Cadence decision (breaking follow-up): %s | %s",
                    followup_decision.action_type,
                    followup_decision.reason,
                )
            logger.info(
                "Breaking alert sent: %s (score=%.3f)",
                alert.event.title[:60],
                alert.event.final_score,
            )


if __name__ == "__main__":
    from app.scheduler import start_scheduler

    start_scheduler()
