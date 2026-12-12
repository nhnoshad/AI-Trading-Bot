"""Turn the reason text of a signal into short reason codes.

Every /api/predict call already stores a list of human reasons. This module
groups those reasons, so the dashboard and the API can show in one line why a
candle got BUY, SELL or WAIT.
"""

from typing import Any, Dict, List, Optional

# Ordered: first match wins. Put the broad rules last.
_RULES = (
    ('LOSS_STREAK_COOLDOWN', ('cooldown', 'consecutive losses')),
    ('HIGH_ENTROPY', ('entropy',)),
    ('ORDER_FLOW_DIVERGENCE', ('ofi divergence', 'order flow divergence')),
    ('LOW_ADX_CHOP', ('< 18', 'low-volatility', 'low volatility')),
    ('CHOPPY_REGIME', ('choppy', 'random_walk', 'random walk', 'consolidat', 'sideways')),
    ('MICRO_TRAP', ('micro-tick', 'micro tick', 'trap', 'velocity')),
    ('EXHAUSTION', ('exhaustion', 'consecutive bull', 'consecutive bear')),
    ('COUNTER_TREND', ('macro trend', 'counter-trend', 'counter trend', 'lock:')),
    ('LOW_CONFIDENCE', ('below sniper threshold', 'confidence')),
)


def classify_reason(text: str) -> str:
    """Return a short code for one reason sentence."""
    low = (text or '').lower()
    for code, needles in _RULES:
        if any(n in low for n in needles):
            return code
    return 'OTHER'


def explain(
    signal: str,
    confidence: float,
    threshold: Optional[float],
    reasons: List[str],
) -> Dict[str, Any]:
    """Build the compact 'why this candle' block for one signal."""
    codes: List[str] = []
    for reason in reasons or []:
        code = classify_reason(reason)
        if code not in codes:
            codes.append(code)

    blocking = [c for c in codes if c not in ('OTHER',)]
    if signal in ('BUY', 'SELL'):
        primary = 'SIGNAL_OK'
    else:
        primary = blocking[0] if blocking else 'LOW_CONFIDENCE'

    return {
        'signal': signal,
        'confidence': confidence,
        'threshold': threshold,
        'primary_blocker': primary,
        'reason_codes': codes,
        'top_reasons': list(reasons or [])[:3],
    }
