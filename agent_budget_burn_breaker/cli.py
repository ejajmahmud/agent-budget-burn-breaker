"""CLI entrypoint for Agent Budget Burn Breaker."""
import argparse
import json
import sys
from typing import Any, Dict, List, Optional

from .core import BreakerError, BudgetBreaker, BudgetPolicy


def _run_demo() -> Dict[str, Any]:
    policy = BudgetPolicy(
        session_limit_usd=0.50,
        tenant_limit_usd=10.00,
        burn_rate_limit_usd_per_min=0.35,
        tool_invocation_fees_usd={"code_sandbox": 0.02},
    )
    breaker = BudgetBreaker(policy)
    steps = [
        breaker.record_usage("sess-finops", "tenant-a", "search", "gpt-4o", 10_000, 3_000, timestamp=100.0),
        breaker.record_usage("sess-finops", "tenant-a", "code_sandbox", "gpt-4o", 30_000, 12_000, timestamp=110.0),
        breaker.record_usage("sess-finops", "tenant-a", "code_sandbox", "gpt-4o", 40_000, 15_000, timestamp=120.0),
    ]
    pre = breaker.precheck("sess-finops", "tenant-a", "gpt-4o", estimated_usd=0.05, timestamp=125.0)
    return {
        "demo": True,
        "steps": [s.to_dict() for s in steps],
        "final_precheck": pre.to_dict(),
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-budget-burn-breaker",
        description="Track agent token/tool spend and enforce FinOps burn-rate circuit breakers.",
    )
    parser.add_argument("--demo", action="store_true", help="Run progressive spend & circuit trip demo")
    parser.add_argument("--session-limit", type=float, default=2.0, help="Session USD limit")
    parser.add_argument("--burn-limit", type=float, default=1.0, help="Burn rate USD/min threshold")
    parser.add_argument("--model", type=str, default="gpt-4o", help="Model name")
    parser.add_argument("--input-tokens", type=int, default=0, help="Input tokens")
    parser.add_argument("--output-tokens", type=int, default=0, help="Output tokens")
    parser.add_argument("--tool", type=str, default="llm_call", help="Tool name")
    args = parser.parse_args(argv)

    try:
        if args.demo:
            print(json.dumps(_run_demo(), indent=2))
            return 0

        policy = BudgetPolicy(
            session_limit_usd=args.session_limit,
            burn_rate_limit_usd_per_min=args.burn_limit,
        )
        breaker = BudgetBreaker(policy)
        decision = breaker.record_usage(
            session_id="cli-session",
            tenant_id="cli-tenant",
            tool_name=args.tool,
            model=args.model,
            input_tokens=args.input_tokens,
            output_tokens=args.output_tokens,
            timestamp=1.0,
        )
        print(json.dumps(decision.to_dict(), indent=2))
        return 0 if decision.allowed else 1
    except BreakerError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
