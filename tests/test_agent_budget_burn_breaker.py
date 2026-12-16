"""Unit tests for agent-budget-burn-breaker."""
import io
import json
import unittest
from contextlib import redirect_stdout

from agent_budget_burn_breaker import (
    BreakerError,
    BreakerState,
    BudgetBreaker,
    BudgetPolicy,
)
from agent_budget_burn_breaker.cli import main


class TestAgentBudgetBurnBreaker(unittest.TestCase):
    def test_progressive_state_transitions_and_model_degradation(self) -> None:
        policy = BudgetPolicy(
            session_limit_usd=0.20,
            tenant_limit_usd=5.0,
            soft_warn_ratio=0.50,
            degrade_ratio=0.80,
            burn_rate_limit_usd_per_min=10.0,
        )
        breaker = BudgetBreaker(policy)

        d1 = breaker.record_usage("s1", "t1", "plan", "gpt-4o", 10_000, 5_000, timestamp=10.0)
        self.assertEqual(d1.state, BreakerState.CLOSED)
        self.assertTrue(d1.allowed)

        d2 = breaker.record_usage("s1", "t1", "plan", "gpt-4o", 6_000, 3_000, timestamp=20.0)
        self.assertEqual(d2.state, BreakerState.SOFT_WARN)

        d3 = breaker.record_usage("s1", "t1", "plan", "gpt-4o", 8_000, 3_000, timestamp=30.0)
        self.assertEqual(d3.state, BreakerState.DEGRADE_MODEL)
        self.assertEqual(d3.recommended_model, "gpt-4o-mini")
        self.assertTrue(d3.allowed)

        d4 = breaker.record_usage("s1", "t1", "plan", "gpt-4o", 6_000, 3_000, timestamp=40.0)
        self.assertEqual(d4.state, BreakerState.HARD_TRIP)
        self.assertFalse(d4.allowed)

    def test_sliding_window_burn_rate_pruning_and_trigger(self) -> None:
        policy = BudgetPolicy(
            session_limit_usd=50.0,
            window_seconds=60.0,
            burn_rate_limit_usd_per_min=0.10,
        )
        breaker = BudgetBreaker(policy)
        breaker.record_usage("s2", "t1", "chat", "gpt-4o", 8_000, 6_000, timestamp=0.0)
        d_later = breaker.record_usage("s2", "t1", "chat", "gpt-4o", 8_000, 6_000, timestamp=70.0)
        self.assertEqual(d_later.state, BreakerState.CLOSED)

        d_burst = breaker.record_usage("s2", "t1", "chat", "gpt-4o", 8_000, 6_000, timestamp=80.0)
        self.assertEqual(d_burst.state, BreakerState.DEGRADE_MODEL)
        self.assertTrue(any("burn_rate_exceeded" in t for t in d_burst.triggers))

    def test_per_tool_cap_and_precheck_breach(self) -> None:
        policy = BudgetPolicy(
            session_limit_usd=5.0,
            per_tool_limits_usd={"expensive_search": 0.05},
            tool_invocation_fees_usd={"expensive_search": 0.05},
        )
        breaker = BudgetBreaker(policy)
        dec = breaker.record_usage("s3", "t1", "expensive_search", "gpt-4o-mini", 100, 100, timestamp=1.0)
        self.assertEqual(dec.state, BreakerState.HARD_TRIP)
        self.assertFalse(dec.allowed)

        pre = breaker.precheck("s4", "t1", "gpt-4o", estimated_usd=6.0, timestamp=1.0)
        self.assertFalse(pre.allowed)
        self.assertEqual(pre.state, BreakerState.HARD_TRIP)

    def test_invalid_policy_and_unknown_model_raise_errors(self) -> None:
        with self.assertRaises(BreakerError):
            BudgetPolicy(session_limit_usd=-1.0).validate()
        breaker = BudgetBreaker()
        with self.assertRaises(BreakerError):
            breaker.record_usage("s", "t", "tool", "nonexistent-model", 10, 10)
        with self.assertRaises(BreakerError):
            breaker.estimate_cost("gpt-4o", -5, 10)

    def test_cli_demo_returns_zero(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--demo"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["demo"])
        self.assertFalse(data["final_precheck"]["allowed"])


if __name__ == "__main__":
    unittest.main()
