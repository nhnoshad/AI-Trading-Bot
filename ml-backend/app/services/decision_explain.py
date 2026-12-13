"""Turn the reason text of a signal into short reason codes.

Every /api/predict call already stores a list of human reasons. This module
groups those reasons, so the dashboard and the API can show in one line why a
candle got BUY, SELL or WAIT.
"""

from typing import Any, Dict, List, Optional

# Ordered: first match wins, so the specific rules must come before the broad
# ones. The old order put CHOPPY first with the word 'consolidat' and the bare
# word 'trap' later, so an exhaustion-trap reason came back as CHOPPY_REGIME and
# a micro-tick trap also came back as MICRO_TRAP, and every reason that just
# mentioned 'confidence' came back as LOW_CONFIDENCE.
_RULES = (
    ('LOSS_STREAK_COOLDOWN', ('cooldown', 'consecutive losses')),
    ('EXHAUSTION', ('exhaustion', 'consecutive bull', 'consecutive bear')),
    ('MICRO_TRAP', ('micro-tick trap', 'micro tick trap', 'last-second trap',
                    'algorithmic trap', 'velocity lock')),
    ('HIGH_ENTROPY', ('entropy',)),
    ('ORDER_FLOW_DIVERGENCE', ('ofi divergence', 'order flow divergence')),
    ('LOW_ADX_CHOP', ('< 18', 'low-volatility', 'low volatility')),
    ('COUNTER_TREND', ('counter-trend', 'counter trend', 'penalised, not blocked')),
    ('LOW_CONFIDENCE', ('below sniper threshold', 'below the sniper threshold',
                        'below threshold', 'low confidence')),
    ('CHOPPY_REGIME', ('choppy', 'random_walk', 'random walk', 'sideways')),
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
    elif threshold is not None and confidence < threshold:
        # Below the gate is the honest main reason. The old code picked the
        # first matched reason, so a neutral note could be shown as the blocker.
        primary = 'LOW_CONFIDENCE'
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
