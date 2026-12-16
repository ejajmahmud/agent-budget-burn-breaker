"""Core token/tool cost meter, sliding-window burn-rate detector, and circuit breaker FSM."""
import time
from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Deque, Dict, List, Mapping, Optional, Tuple


class BreakerError(ValueError):
    """Raised on invalid budget policy or usage telemetry inputs."""


class BreakerState(str, Enum):
    CLOSED = "closed"
    SOFT_WARN = "soft_warn"
    DEGRADE_MODEL = "degrade_model"
    HARD_TRIP = "hard_trip"


STATE_SEVERITY: Dict[BreakerState, int] = {
    BreakerState.CLOSED: 0,
    BreakerState.SOFT_WARN: 1,
    BreakerState.DEGRADE_MODEL: 2,
    BreakerState.HARD_TRIP: 3,
}


@dataclass(frozen=True)
class ModelRate:
    """Per-1M token pricing in USD and fallback degradation target."""

    input_per_1m_usd: float
    output_per_1m_usd: float
    cached_input_per_1m_usd: float = 0.0
    fallback_model: Optional[str] = None


def default_pricing_catalog() -> Dict[str, ModelRate]:
    """Built-in USD pricing table for common frontier and fast tier models."""
    return {
        "gpt-4o": ModelRate(2.50, 10.00, 1.25, fallback_model="gpt-4o-mini"),
        "gpt-4o-mini": ModelRate(0.15, 0.60, 0.075, fallback_model=None),
        "claude-sonnet-4": ModelRate(3.00, 15.00, 0.30, fallback_model="claude-haiku-3.5"),
        "claude-haiku-3.5": ModelRate(0.80, 4.00, 0.08, fallback_model=None),
        "gemini-2.5-pro": ModelRate(1.25, 10.00, 0.31, fallback_model="gemini-2.5-flash"),
        "gemini-2.5-flash": ModelRate(0.15, 0.60, 0.0375, fallback_model=None),
    }


@dataclass(frozen=True)
class BudgetPolicy:
    """Thresholds controlling soft warnings, model degradation, and hard circuit trips."""

    session_limit_usd: float = 2.0
    tenant_limit_usd: float = 50.0
    soft_warn_ratio: float = 0.70
    degrade_ratio: float = 0.85
    window_seconds: float = 60.0
    burn_rate_limit_usd_per_min: float = 1.0
    spike_multiplier: float = 4.0
    min_events_for_spike: int = 3
    per_tool_limits_usd: Dict[str, float] = field(default_factory=dict)
    tool_invocation_fees_usd: Dict[str, float] = field(default_factory=dict)

    def validate(self) -> None:
        if self.session_limit_usd <= 0 or self.tenant_limit_usd <= 0:
            raise BreakerError("session_limit_usd and tenant_limit_usd must be > 0")
        if not (0.0 < self.soft_warn_ratio < self.degrade_ratio <= 1.0):
            raise BreakerError("Require 0 < soft_warn_ratio < degrade_ratio <= 1.0")
        if self.window_seconds <= 0 or self.burn_rate_limit_usd_per_min <= 0:
            raise BreakerError("window_seconds and burn_rate_limit_usd_per_min must be > 0")


@dataclass(frozen=True)
class UsageEvent:
    """Metered single LLM or tool invocation cost event."""

    timestamp: float
    session_id: str
    tenant_id: str
    tool_name: str
    model: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cost_usd: float


@dataclass
class BreakerDecision:
    """Current circuit breaker state and FinOps telemetry after an event or precheck."""

    state: BreakerState
    allowed: bool
    recommended_model: str
    session_spend_usd: float
    tenant_spend_usd: float
    tool_spend_usd: float
    burn_rate_usd_per_min: float
    triggers: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state.value,
            "allowed": self.allowed,
            "recommended_model": self.recommended_model,
            "session_spend_usd": round(self.session_spend_usd, 6),
            "tenant_spend_usd": round(self.tenant_spend_usd, 6),
            "tool_spend_usd": round(self.tool_spend_usd, 6),
            "burn_rate_usd_per_min": round(self.burn_rate_usd_per_min, 6),
            "triggers": list(self.triggers),
        }


class BudgetBreaker:
    """Real-time FinOps spend tracker and sliding-window burn-rate circuit breaker."""

    def __init__(
        self,
        policy: Optional[BudgetPolicy] = None,
        pricing: Optional[Mapping[str, ModelRate]] = None,
    ) -> None:
        self.policy = policy or BudgetPolicy()
        self.policy.validate()
        self.pricing: Dict[str, ModelRate] = dict(pricing or default_pricing_catalog())
        self.session_spend: Dict[str, float] = {}
        self.tenant_spend: Dict[str, float] = {}
        self.tool_spend: Dict[Tuple[str, str], float] = {}
        self._session_windows: Dict[str, Deque[UsageEvent]] = {}
        self._session_states: Dict[str, BreakerState] = {}

    def estimate_cost(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
        tool_name: str = "",
    ) -> float:
        """Calculate USD cost for token usage plus optional tool flat fee."""
        if input_tokens < 0 or output_tokens < 0 or cached_tokens < 0:
            raise BreakerError("Token counts must be non-negative")
        rate = self.pricing.get(model)
        if rate is None:
            raise BreakerError(f"Unknown model '{model}' in pricing catalog")
        billable_input = max(0, input_tokens - cached_tokens)
        token_cost = (
            (billable_input / 1_000_000.0) * rate.input_per_1m_usd
            + (cached_tokens / 1_000_000.0) * rate.cached_input_per_1m_usd
            + (output_tokens / 1_000_000.0) * rate.output_per_1m_usd
        )
        tool_fee = self.policy.tool_invocation_fees_usd.get(tool_name, 0.0)
        return token_cost + tool_fee

    def _prune_window(self, session_id: str, now: float) -> Deque[UsageEvent]:
        dq = self._session_windows.setdefault(session_id, deque())
        cutoff = now - self.policy.window_seconds
        while dq and dq[0].timestamp < cutoff:
            dq.popleft()
        return dq

    def _window_burn_rate_per_min(self, dq: Deque[UsageEvent]) -> float:
        if not dq:
            return 0.0
        total = sum(ev.cost_usd for ev in dq)
        return total * (60.0 / self.policy.window_seconds)

    def _escalate_state(self, current: BreakerState, candidate: BreakerState) -> BreakerState:
        return candidate if STATE_SEVERITY[candidate] > STATE_SEVERITY[current] else current

    def record_usage(
        self,
        session_id: str,
        tenant_id: str,
        tool_name: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
        timestamp: Optional[float] = None,
    ) -> BreakerDecision:
        """Record actual token/tool usage and compute updated circuit breaker state."""
        if not session_id.strip() or not tenant_id.strip():
            raise BreakerError("session_id and tenant_id must be non-empty")
        now = time.monotonic() if timestamp is None else float(timestamp)
        cost = self.estimate_cost(model, input_tokens, output_tokens, cached_tokens, tool_name)

        dq = self._prune_window(session_id, now)
        prior_avg = (sum(e.cost_usd for e in dq) / len(dq)) if len(dq) >= self.policy.min_events_for_spike else 0.0

        ev = UsageEvent(
            timestamp=now,
            session_id=session_id,
            tenant_id=tenant_id,
            tool_name=tool_name,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cost_usd=cost,
        )
        dq.append(ev)

        s_spend = self.session_spend.get(session_id, 0.0) + cost
        t_spend = self.tenant_spend.get(tenant_id, 0.0) + cost
        tool_key = (session_id, tool_name)
        tl_spend = self.tool_spend.get(tool_key, 0.0) + cost

        self.session_spend[session_id] = s_spend
        self.tenant_spend[tenant_id] = t_spend
        self.tool_spend[tool_key] = tl_spend

        burn_rate = self._window_burn_rate_per_min(dq)
        state = self._session_states.get(session_id, BreakerState.CLOSED)
        triggers: List[str] = []

        s_ratio = s_spend / self.policy.session_limit_usd
        t_ratio = t_spend / self.policy.tenant_limit_usd

        if s_ratio >= 1.0:
            state = self._escalate_state(state, BreakerState.HARD_TRIP)
            triggers.append(f"session_limit_exceeded ({s_spend:.4f} >= {self.policy.session_limit_usd:.4f})")
        elif s_ratio >= self.policy.degrade_ratio:
            state = self._escalate_state(state, BreakerState.DEGRADE_MODEL)
            triggers.append(f"session_degrade_threshold ({s_ratio:.2%})")
        elif s_ratio >= self.policy.soft_warn_ratio:
            state = self._escalate_state(state, BreakerState.SOFT_WARN)
            triggers.append(f"session_soft_warn ({s_ratio:.2%})")

        if t_ratio >= 1.0:
            state = self._escalate_state(state, BreakerState.HARD_TRIP)
            triggers.append(f"tenant_limit_exceeded ({t_spend:.4f} >= {self.policy.tenant_limit_usd:.4f})")

        tool_cap = self.policy.per_tool_limits_usd.get(tool_name)
        if tool_cap is not None and tl_spend >= tool_cap:
            state = self._escalate_state(state, BreakerState.HARD_TRIP)
            triggers.append(f"tool_limit_exceeded:{tool_name}")

        if burn_rate >= self.policy.burn_rate_limit_usd_per_min:
            state = self._escalate_state(state, BreakerState.DEGRADE_MODEL)
            triggers.append(f"burn_rate_exceeded ({burn_rate:.4f}/min)")
        if prior_avg > 0.0 and cost >= prior_avg * self.policy.spike_multiplier:
            state = self._escalate_state(state, BreakerState.SOFT_WARN)
            triggers.append(f"cost_spike_anomaly ({cost:.4f} vs avg {prior_avg:.4f})")

        self._session_states[session_id] = state
        rec_model = model
        if state in (BreakerState.DEGRADE_MODEL, BreakerState.HARD_TRIP):
            fb = self.pricing[model].fallback_model
            if fb:
                rec_model = fb

        return BreakerDecision(
            state=state,
            allowed=state != BreakerState.HARD_TRIP,
            recommended_model=rec_model,
            session_spend_usd=s_spend,
            tenant_spend_usd=t_spend,
            tool_spend_usd=tl_spend,
            burn_rate_usd_per_min=burn_rate,
            triggers=triggers,
        )

    def precheck(
        self,
        session_id: str,
        tenant_id: str,
        model: str,
        estimated_usd: float = 0.0,
        timestamp: Optional[float] = None,
    ) -> BreakerDecision:
        """Check whether a proposed next call should proceed, degrade model, or trip."""
        if model not in self.pricing:
            raise BreakerError(f"Unknown model '{model}' in pricing catalog")
        now = time.monotonic() if timestamp is None else float(timestamp)
        dq = self._prune_window(session_id, now)
        burn_rate = self._window_burn_rate_per_min(dq)
        s_spend = self.session_spend.get(session_id, 0.0)
        t_spend = self.tenant_spend.get(tenant_id, 0.0)
        state = self._session_states.get(session_id, BreakerState.CLOSED)
        triggers: List[str] = []

        if s_spend + estimated_usd > self.policy.session_limit_usd:
            state = self._escalate_state(state, BreakerState.HARD_TRIP)
            triggers.append("projected_session_limit_breach")
        if t_spend + estimated_usd > self.policy.tenant_limit_usd:
            state = self._escalate_state(state, BreakerState.HARD_TRIP)
            triggers.append("projected_tenant_limit_breach")

        rec_model = model
        if state in (BreakerState.DEGRADE_MODEL, BreakerState.HARD_TRIP):
            fb = self.pricing[model].fallback_model
            if fb:
                rec_model = fb

        return BreakerDecision(
            state=state,
            allowed=state != BreakerState.HARD_TRIP,
            recommended_model=rec_model,
            session_spend_usd=s_spend,
            tenant_spend_usd=t_spend,
            tool_spend_usd=0.0,
            burn_rate_usd_per_min=burn_rate,
            triggers=triggers,
        )

    def reset_session(self, session_id: str) -> None:
        self.session_spend.pop(session_id, None)
        self._session_windows.pop(session_id, None)
        self._session_states.pop(session_id, None)
