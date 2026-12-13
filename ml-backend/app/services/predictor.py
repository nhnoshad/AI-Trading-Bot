import os
import time
import json
import joblib
import numpy as np
import pandas as pd
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from app.services.indicators import (
    calculate_indicators, FEATURE_COLUMNS,
    get_indicator_signals, generate_reasons
)
from app.services.pattern_recognizer import detect_candlestick_pattern
from app.services.quotex_engine import analyze_quotex_algorithm_dynamics
from app.services.adaptive_learner import get_adaptive_learner
from app.core.config import settings
import logging

logger = logging.getLogger(__name__)

# ── Guard policy ────────────────────────────────────────────────────────────
# Only the final-second micro-tick trap may turn a signal into WAIT by itself.
# Every other guard (entropy, OFI divergence, ADX, model deadlock, choppy
# regime) only lowers the confidence. This stops four guards from blocking the
# same candle at the same time.
SOFT_GUARD_PENALTY = 0.05

# The extension now sends real candles only. Below this depth the 38 indicators
# are not stable, so the bot answers WAIT and says how many candles it needs.
MIN_PREDICT_CANDLES = 55

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
MODELS_DIR = os.path.join(BASE_DIR, 'models')
PAIR_DATA_DIR = os.path.join(BASE_DIR, 'data', 'pair_datasets')
os.makedirs(PAIR_DATA_DIR, exist_ok=True)


class TradingPredictor:
    """
    Core ML prediction engine for trading signals:
    - Uses trained XGBoost + LightGBM + CatBoost + Random Forest + MLP ensemble with 33 technical indicators
    - Supports pair-specific historical datasets (EUR/USD, GBP/USD, USD/JPY, OTC pairs, etc.)
    - Outputs decisive BUY, SELL, or WAIT signals based on model confidence & indicator agreement
    """

    def __init__(self):
        self.model = None
        self.xgb_model = None
        self.lgbm_model = None
        self.cb_model = None
        self.rf_model = None
        self.mlp_model = None
        self.meta_model = None
        self.scaler = None
        self.unhealthy_models = set()
        self.model_version = settings.MODEL_VERSION
        # Single source of truth: app.core.config.settings.CONFIDENCE_THRESHOLD
        # (0.68). The old hardcoded 0.68 here made the config value unused.
        self.confidence_threshold = float(settings.CONFIDENCE_THRESHOLD)
        self.last_prediction_time: Optional[str] = None
        self.start_time = time.time()
        self._load_models()

    def _load_models(self):
        """Load pre-trained models and metadata from disk."""
        try:
            ens_path = os.path.join(MODELS_DIR, 'ensemble_model.pkl')
            xgb_path = os.path.join(MODELS_DIR, 'xgb_model.pkl')
            lgbm_path = os.path.join(MODELS_DIR, 'lgbm_model.pkl')
            cb_path = os.path.join(MODELS_DIR, 'cb_model.pkl')
            rf_path = os.path.join(MODELS_DIR, 'rf_model.pkl')
            mlp_path = os.path.join(MODELS_DIR, 'mlp_model.pkl')
            meta_model_path = os.path.join(MODELS_DIR, 'meta_model.pkl')
            scaler_path = os.path.join(MODELS_DIR, 'scaler.pkl')
            meta_path = os.path.join(MODELS_DIR, 'model_meta.json')

            if os.path.exists(ens_path):
                self.model = joblib.load(ens_path)
                logger.info(f'Loaded ensemble model from {ens_path}')
            if os.path.exists(xgb_path):
                self.xgb_model = joblib.load(xgb_path)
            if os.path.exists(lgbm_path):
                self.lgbm_model = joblib.load(lgbm_path)
            if os.path.exists(cb_path):
                self.cb_model = joblib.load(cb_path)
                logger.info(f'Loaded CatBoost model from {cb_path}')
            if os.path.exists(rf_path):
                self.rf_model = joblib.load(rf_path)
            if os.path.exists(mlp_path):
                self.mlp_model = joblib.load(mlp_path)
                logger.info(f'Loaded Deep MLP model from {mlp_path}')
            if os.path.exists(meta_model_path):
                self.meta_model = joblib.load(meta_model_path)
                logger.info(f'Loaded Stacking Meta-Model from {meta_model_path}')
            if os.path.exists(scaler_path):
                self.scaler = joblib.load(scaler_path)
                logger.info(f'Loaded scaler from {scaler_path}')
            if os.path.exists(meta_path):
                with open(meta_path, 'r') as f:
                    meta = json.load(f)
                    self.model_version = meta.get('version', self.model_version)
            # A model that returns nearly the same value for every candle is
            # broken. It must not vote, or it pushes every signal one way.
            self._mark_unhealthy_models()
        except Exception as e:
            logger.error(f'Error loading models: {e}')

    def _probe_data(self, n: int = 300):
        """Return scaled feature rows and labels from the rolling memory, for a health check."""
        try:
            mem_csv = os.path.join(BASE_DIR, 'data', 'rolling_30d_learning_memory.csv')
            if not os.path.exists(mem_csv) or self.scaler is None:
                return None, None
            wanted = set(FEATURE_COLUMNS) | {'label'}
            df = pd.read_csv(mem_csv, usecols=lambda c: c in wanted).tail(n)
            if len(df) < 50:
                return None, None
            X = np.nan_to_num(df[FEATURE_COLUMNS].fillna(0.0).values, nan=0.0)
            y = df['label'].astype(int).values if 'label' in df.columns else None
            return np.nan_to_num(self.scaler.transform(X), nan=0.0), y
        except Exception:
            return None, None

    def _mark_unhealthy_models(self):
        """
        Flags sub-models that no longer tell one candle from another.

        A real model gives a spread of probabilities. A broken model (for example
        after too many single-row online updates) gives the same extreme value
        for almost every row. Such a model would force BUY or SELL on every
        signal, so we keep it out of the vote.
        """
        self.unhealthy_models = set()
        Xs, y = self._probe_data()
        if Xs is None:
            return
        candidates = (
            ('xgb', self.xgb_model), ('lgbm', self.lgbm_model),
            ('cb', self.cb_model), ('rf', self.rf_model), ('mlp', self.mlp_model),
        )
        for key, model in candidates:
            if model is None:
                continue
            try:
                p = np.asarray(model.predict_proba(Xs))[:, 1]
            except Exception as e:
                logger.warning(f'Model {key} failed the health probe ({e}) — skipped')
                self.unhealthy_models.add(key)
                continue
            spread = float(np.std(p))
            bias = abs(float(np.mean(p)) - 0.5)
            extreme_share = float(np.mean((p > 0.95) | (p < 0.05)))
            probe_acc = float(np.mean((p >= 0.5).astype(int) == y)) if y is not None else 0.5
            unusable = (
                spread < 0.05            # same answer for every candle
                or bias > 0.30           # one-way model (always BUY or always SELL)
                or extreme_share > 0.90  # fully saturated
                or probe_acc < 0.45      # actively wrong
            )
            if unusable:
                self.unhealthy_models.add(key)
                logger.warning(
                    f'Model {key} is not usable (spread {spread:.3f}, bias {bias:.2f}, '
                    f'extreme share {extreme_share:.2f}, probe acc {probe_acc:.2f}) — '
                    'kept out of the ensemble'
                )

    def healthy_models(self) -> Dict[str, Any]:
        """Return the sub-models that passed the health check."""
        pool = {
            'xgb': self.xgb_model, 'lgbm': self.lgbm_model, 'cb': self.cb_model,
            'rf': self.rf_model, 'mlp': self.mlp_model,
        }
        return {k: m for k, m in pool.items() if m is not None and k not in self.unhealthy_models}

    def _rule_based_score(self, row: pd.Series) -> tuple:
        """
        Calculates technical indicator consensus score from the 28 indicators.
        Handles both:
        1. Mean-reversion at true extremes (RSI < 30 / > 70, Stoch < 20 / > 80, BB < 0.18 / > 0.82)
        2. Trend & momentum continuation in normal ranges (EMA 9/21 cross, MACD hist, SMA 50, RSI 32-68)
        Returns (direction: 1=BUY / 0=SELL / -1=WAIT, agreement_ratio: 0.0 to 1.0)
        """
        buy_pts = 0.0
        sell_pts = 0.0

        rsi14 = float(row.get('rsi_14', 50))
        rsi7 = float(row.get('rsi_7', 50))
        stoch_k = float(row.get('stoch_k', 50))
        bb_pos = float(row.get('bb_position', 0.5))
        macd_hist = float(row.get('macd_hist', 0))
        ema_cross = int(row.get('ema_cross', 0))
        sma50_rel = float(row.get('sma_50', 0))
        cci = float(row.get('cci', 0))
        williams = float(row.get('williams_r', -50))
        pc3 = float(row.get('price_change_3', 0))
        is_hammer = int(row.get('is_hammer', 0))
        is_engulfing = int(row.get('is_engulfing', 0))

        adx = float(row.get('adx', 20))
        is_trending = adx >= 25
        is_ranging = adx < 20

        # 1. Overbought / Oversold Signals (ADX Regime Aware)
        # In a strong trend (ADX >= 25), Stoch > 75 is Bullish Trend Momentum, NOT a sell signal!
        if is_trending:
            if stoch_k > 70 and rsi14 >= 50:
                buy_pts += 1.4   # Strong Bullish Trend Momentum
            elif stoch_k < 30 and rsi14 <= 50:
                sell_pts += 1.4  # Strong Bearish Trend Momentum
        elif is_ranging:
            if stoch_k < 20:
                buy_pts += 1.5   # Mean reversion bounce off floor
            elif stoch_k > 80:
                sell_pts += 1.5  # Mean reversion rejection off ceiling
        else:
            if 55 <= stoch_k <= 78 and rsi14 <= 68:
                buy_pts += 0.6
            elif 22 <= stoch_k <= 45 and rsi14 >= 32:
                sell_pts += 0.6

        if rsi14 < 30:
            buy_pts += 2.0
        elif rsi14 > 70:
            sell_pts += 2.0
        elif 52 <= rsi14 <= 68:
            buy_pts += 0.9
        elif 32 <= rsi14 <= 48:
            sell_pts += 0.9

        # Bollinger Band Position
        if is_ranging:
            if bb_pos < 0.18:
                buy_pts += 1.5
            elif bb_pos > 0.82:
                sell_pts += 1.5
        else:
            if bb_pos > 0.60 and rsi14 >= 52:
                buy_pts += 1.0  # Riding upper band in trend
            elif bb_pos < 0.40 and rsi14 <= 48:
                sell_pts += 1.0  # Riding lower band in trend

        # 2. Trend & MACD Momentum Signals (Require meaningful magnitude, not micro-noise)
        ema9_rel = float(row.get('ema_9', 0))
        if ema_cross == 1 and ema9_rel > 0.02:
            buy_pts += 1.1
        elif ema_cross == 0 and ema9_rel < -0.02:
            sell_pts += 1.1

        if abs(macd_hist) > 0.005:
            if macd_hist > 0:
                buy_pts += 1.1
            else:
                sell_pts += 1.1

        # SMA 50 relative deviation
        if sma50_rel > 0.05:
            buy_pts += 0.7
        elif sma50_rel < -0.05:
            sell_pts += 0.7

        if pc3 > 0.10:
            buy_pts += 0.6
        elif pc3 < -0.10:
            sell_pts += 0.6

        if cci < -100:
            buy_pts += 0.9
        elif cci > 100:
            sell_pts += 0.9

        if williams < -80:
            buy_pts += 0.8
        elif williams > -20:
            sell_pts += 0.8

        if rsi7 < 30 and rsi14 < 45:
            buy_pts += 0.7
        elif rsi7 > 70 and rsi14 > 55:
            sell_pts += 0.7

        if is_hammer == 1:
            buy_pts += 0.8
        if is_engulfing == 1:
            if ema_cross == 1:
                buy_pts += 0.7
            else:
                sell_pts += 0.7

        # ── World-Famous Indicators Integration ──────────────────────────────
        st_val = float(row.get('supertrend', 0))
        if st_val > 0.5:
            buy_pts += 1.0
        elif st_val < -0.5:
            sell_pts += 1.0

        cmo_val = float(row.get('cmo_14', 0))
        if cmo_val < -45:
            buy_pts += 1.0
        elif cmo_val > 45:
            sell_pts += 1.0

        mfi_val = float(row.get('mfi_14', 50))
        if mfi_val < 22:
            buy_pts += 1.2
        elif mfi_val > 78:
            sell_pts += 1.2

        hma_val = float(row.get('hma_16_slope', 0))
        if hma_val > 0.04:
            buy_pts += 0.8
        elif hma_val < -0.04:
            sell_pts += 0.8

        # ── v3 Elite Indicators (Vortex, TRIX, DPO, Candle Cluster, Velocity) ─
        vortex_diff = float(row.get('vortex_diff', 0.0))
        if vortex_diff > 0.08:
            buy_pts += 1.2    # Strong bullish vortex — high reliability trend signal
        elif vortex_diff < -0.08:
            sell_pts += 1.2

        trix = float(row.get('trix_15', 0.0))
        if trix > 0.0001:
            buy_pts += 0.9    # Triple-smoothed momentum is bullish
        elif trix < -0.0001:
            sell_pts += 0.9

        dpo = float(row.get('dpo_14', 0.0))
        if dpo > 0.05:
            buy_pts += 0.7    # Price above detrended equilibrium — bullish cycle
        elif dpo < -0.05:
            sell_pts += 0.7

        cluster = float(row.get('candle_cluster_bull', 2.5))
        if cluster >= 4:
            buy_pts += 1.0    # 4-5 bullish candles in a row — momentum continuation
        elif cluster <= 1:
            sell_pts += 1.0   # 0-1 bullish candles — bearish cluster

        velocity = float(row.get('price_velocity', 0.0))
        if velocity > 0.4:
            buy_pts += 0.7    # Accelerating price movement upward
        elif velocity < -0.4:
            sell_pts += 0.7

        total = buy_pts + sell_pts + 1e-9
        diff = abs(buy_pts - sell_pts)
        if diff < 1.0:
            # Market is flat/indecisive -> WAIT
            return -1, 0.52

        direction = 1 if buy_pts > sell_pts else 0
        ratio = max(buy_pts, sell_pts) / total
        return direction, min(0.95, max(0.55, ratio))

    def _collecting_candles_result(
        self,
        candles: List[Dict],
        pair: str,
        timeframe: str,
        t0: float,
    ) -> Dict[str, Any]:
        """Return an honest WAIT while the real candle history is too short."""
        last_close = 0.0
        if candles:
            try:
                last_close = float(candles[-1].get('close') or 0.0)
            except (TypeError, ValueError):
                last_close = 0.0
        have = len(candles)
        analysis_ms = round((time.perf_counter() - t0) * 1000, 2)
        reason = (
            f'⏳ Collecting real candles: {have}/{MIN_PREDICT_CANDLES}. '
            'No signal is made until the history is deep enough.'
        )
        return {
            'signal': 'WAIT',
            'confidence': 0.0,
            'strength': 'WEAK',
            'entry_price': last_close,
            'pair': pair,
            'timeframe': timeframe,
            'dynamic_gate_threshold': round(self.confidence_threshold * 100, 1),
            'next_candle_summary': reason,
            'sniper_entry_advice': 'Wait and let the bot collect real candles',
            'epistemic_uncertainty': {'ensemble_std': 0.0, 'uncertainty_level': 'HIGH', 'unanimous_consensus': False},
            'pattern': {'pattern_name': 'Normal Price Action', 'direction': 'NEUTRAL', 'type': 'NONE', 'reliability': 'LOW', 'action_advice': 'Wait'},
            'detected_pattern': {'pattern_name': 'Normal Price Action', 'direction': 'NEUTRAL', 'type': 'NONE', 'reliability': 'LOW', 'action_advice': 'Wait'},
            'quotex_dynamics': {},
            'candles_analyzed': have,
            'history_hours': 0,
            'analysis_ms': analysis_ms,
            'indicators': {},
            'features': {},
            'model_votes': {},
            'ensemble_weights': {},
            'reasons': [reason],
            'recommended_duration': 60,
            'current_candle': {'direction': 'NEUTRAL', 'change_pct': 0.0, 'achieved_position': 'Collecting candles'},
            'next_candle_prediction': {'action': 'WAIT', 'direction': 'WAIT', 'duration_seconds': 60, 'duration_text': '1 min (60s)', 'summary': 'Collecting candles'},
            'timestamp': datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + 'Z',
            'model_version': self.model_version,
        }

    def predict(
        self,
        candles: List[Dict],
        timeframe: str = '1m',
        pair: str = 'EUR/USD',
        min_confidence_override: Optional[float] = None,
        micro_ticks: Optional[Dict[str, Any]] = None,
        min_confidence: Optional[float] = None
    ) -> Dict[str, Any]:
        """
        Analyzes the selected pair's candle data using all 38 technical indicators
        and the trained ML ensemble (XGBoost + LightGBM + CatBoost + RF + MLP),
        returning BUY, SELL, or WAIT with per-pair smart loss streak protection.
        """
        if min_confidence_override is None and min_confidence is not None:
            min_confidence_override = min_confidence / 100.0 if min_confidence > 1 else min_confidence
        t0 = time.perf_counter()
        if len(candles) < MIN_PREDICT_CANDLES:
            return self._collecting_candles_result(candles, pair, timeframe, t0)
        df = calculate_indicators(candles)
        latest_row = df.iloc[-1]
        entry_price = float(latest_row['close'])

        features_dict = {col: round(float(latest_row.get(col, 0.0)), 6) for col in FEATURE_COLUMNS}
        learner = get_adaptive_learner()
        weights = learner.weights

        # ── Smart Loss Streak Protection: Per-Pair Cooldown Check ────────────
        # If this pair has 3+ consecutive losses, force WAIT to protect capital
        pair_conf_adj = learner.get_pair_confidence_adjustment(pair)
        if pair_conf_adj <= -0.95:  # Cooldown active
            secs_left = int(max(0, learner.pair_cooldown_until.get(pair, 0) - time.time()))
            analysis_ms = round((time.perf_counter() - t0) * 1000, 2)
            return {
                'signal': 'WAIT',
                # No model ran, so report no fake confidence value.
                'confidence': 0.0,
                'strength': 'BLOCKED',
                'entry_price': entry_price,
                'pair': pair,
                'timeframe': timeframe,
                'dynamic_gate_threshold': round(self.confidence_threshold * 100, 1),
                'next_candle_summary': f'Smart Loss Streak Filter: {pair} in cooldown — {secs_left}s remaining',
                'sniper_entry_advice': f'Capital Protection Mode: 3 consecutive losses detected — waiting {secs_left}s before re-engaging',
                'epistemic_uncertainty': {'ensemble_std': 0.0, 'uncertainty_level': 'HIGH', 'unanimous_consensus': False},
                'pattern': {'pattern_name': 'Normal Price Action', 'direction': 'NEUTRAL', 'type': 'NONE', 'reliability': 'LOW', 'action_advice': 'Wait'},
                'detected_pattern': {'pattern_name': 'Normal Price Action', 'direction': 'NEUTRAL', 'type': 'NONE', 'reliability': 'LOW', 'action_advice': 'Wait'},
                'quotex_dynamics': {},
                'candles_analyzed': len(candles),
                'history_hours': 0,
                'analysis_ms': analysis_ms,
                'indicators': {},
                'features': features_dict,
                'model_votes': {},
                'ensemble_weights': weights,
                'reasons': [
                    f'🛡️ Smart Capital Protection: {pair} had 3+ consecutive losses',
                    f'⏳ Cooldown active — resuming in {secs_left}s',
                    'AI is recalibrating this pair before re-engaging'
                ],
                'recommended_duration': 60,
                'current_candle': {'direction': 'NEUTRAL', 'change_pct': 0.0, 'achieved_position': 'Cooldown active'},
                'next_candle_prediction': {'action': 'WAIT', 'direction': 'WAIT', 'duration_seconds': 60, 'duration_text': '1 min (60s)', 'summary': 'Cooldown active'},
                'timestamp': datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + 'Z',
                'model_version': self.model_version
            }

        rule_dir, rule_conf = self._rule_based_score(latest_row)
        model_preds = {}

        healthy = self.healthy_models()
        xgb_m, lgbm_m, rf_m = healthy.get('xgb'), healthy.get('lgbm'), healthy.get('rf')
        cb_m, mlp_m = healthy.get('cb'), healthy.get('mlp')

        adx_val = float(latest_row.get('adx', 0))
        adx_choppy = adx_val < 18
        early_guard_notes: List[str] = []

        if self.scaler is not None and (self.model is not None or xgb_m is not None):
            features = np.nan_to_num(df[FEATURE_COLUMNS].iloc[-1:].values, nan=0.0)
            features_scaled = np.nan_to_num(self.scaler.transform(features), nan=0.0)

            if xgb_m is not None and lgbm_m is not None and rf_m is not None:
                p_xgb = xgb_m.predict_proba(features_scaled)[0]
                p_lgbm = lgbm_m.predict_proba(features_scaled)[0]
                p_rf = rf_m.predict_proba(features_scaled)[0]

                model_preds = {
                    'xgb': round(float(p_xgb[1]), 4),
                    'lgbm': round(float(p_lgbm[1]), 4),
                    'rf': round(float(p_rf[1]), 4)
                }

                w_xgb = weights.get('xgb', 0.24)
                w_lgbm = weights.get('lgbm', 0.20)
                w_cb = weights.get('cb', 0.22)
                w_rf = weights.get('rf', 0.16)
                w_mlp = weights.get('mlp', 0.18)

                components = [(w_xgb, p_xgb), (w_lgbm, p_lgbm), (w_rf, p_rf)]

                if cb_m is not None:
                    p_cb = cb_m.predict_proba(features_scaled)[0]
                    model_preds['cb'] = round(float(p_cb[1]), 4)
                    components.append((w_cb, p_cb))

                if mlp_m is not None:
                    p_mlp = mlp_m.predict_proba(features_scaled)[0]
                    model_preds['mlp'] = round(float(p_mlp[1]), 4)
                    components.append((w_mlp, p_mlp))

                tot_w = sum(w for w, _ in components)
                weighted_proba = sum(w * p for w, p in components) / tot_w

                if self.meta_model is not None and cb_m is not None and mlp_m is not None:
                    try:
                        meta_features = np.array([[p_xgb[1], p_lgbm[1], p_cb[1], p_rf[1], p_mlp[1]]])
                        meta_proba = self.meta_model.predict_proba(meta_features)[0]
                        # 60% Stacking Meta-Learner + 40% Dynamic EMA Weighted Ensemble
                        ml_proba = 0.60 * meta_proba + 0.40 * weighted_proba
                    except Exception:
                        ml_proba = weighted_proba
                else:
                    ml_proba = weighted_proba
            else:
                ml_proba = self.model.predict_proba(features_scaled)[0]

            if not model_preds:
                # Sub-models are out of the vote (unhealthy or missing). Keep one
                # entry so the vote counters and the API stay consistent.
                model_preds = {'ensemble': round(float(ml_proba[1]), 4)}

            ml_dir = int(np.argmax(ml_proba))
            ml_conf = float(ml_proba[ml_dir])

            # ── Epistemic Uncertainty & Model Disagreement Variance Gate ────────────
            # Computes variance and standard deviation across all 5 sub-models:
            # Low variance (std <= 0.045) = Strong unanimous consensus across all model architectures.
            # High variance (std > 0.085) or deadlock = Epistemic ambiguity (dangerous coin-flip noise).
            ensemble_std = 0.0
            # Always defined: the fallback single-model path leaves model_preds empty,
            # and the disagreement branch below reads these counters.
            votes_buy = 0
            votes_sell = 0
            n_models = 0
            if model_preds:
                prob_vals = list(model_preds.values())
                ensemble_std = float(np.std(prob_vals))
                votes_buy = sum(1 for v in model_preds.values() if v > 0.50)
                votes_sell = sum(1 for v in model_preds.values() if v <= 0.50)
                n_models = len(model_preds)

                is_deadlock = (n_models % 2 == 0 and votes_buy == votes_sell)
                majority_thresh = (n_models // 2) + 1
                majority_agrees = (ml_dir == 1 and votes_buy >= majority_thresh) or \
                                  (ml_dir == 0 and votes_sell >= majority_thresh)
                is_unanimous = (ml_dir == 1 and votes_buy == n_models) or \
                               (ml_dir == 0 and votes_sell == n_models)

                if is_deadlock:
                    # Soft guard: keep the vote, cut the trust
                    ml_conf = max(0.50, ml_conf - 0.03)
                    early_guard_notes.append('⚖️ Model deadlock: sub-models split evenly — confidence reduced, not blocked')
                elif is_unanimous:
                    # Unanimous consensus across all 5 architectures!
                    ml_conf = min(0.97, ml_conf + 0.04)
                elif not majority_agrees:
                    ml_conf = max(0.50, ml_conf - 0.03)
                    early_guard_notes.append('⚖️ No model majority — confidence reduced, not blocked')
                elif ensemble_std > 0.16:
                    # Wide dispersion and not unanimous: soft penalty
                    ml_conf = max(0.50, ml_conf - 0.04)
                elif ensemble_std <= 0.045:
                    ml_conf = min(0.97, ml_conf + 0.03)

            # ── ADX-aware trend gate ──────────────────────────────────────────────────
            # Strong trend: allow threshold to relax slightly
            adx_trending = adx_val > 28

            # ── Combine ML + indicator rule with ADX-adaptive blend ───────────────────
            # ADX no longer hard-blocks; the soft ADX penalty below handles it
            chop_gate = False
            req_chop_conf = 0.78 if min_confidence_override is None else min_confidence_override
            req_conflict_conf = 0.74 if min_confidence_override is None else min_confidence_override

            if rule_dir == -1:
                # Indicators are neutral: keep the model's direction and its real
                # confidence, with a small discount. Do not throw the model away.
                if ml_conf >= req_chop_conf and not chop_gate:
                    prediction = ml_dir
                    confidence_raw = ml_conf * 0.85
                elif min_confidence_override is not None and ml_conf >= min_confidence_override:
                    prediction = ml_dir
                    confidence_raw = ml_conf
                else:
                    prediction = ml_dir
                    confidence_raw = ml_conf * 0.90
                    early_guard_notes.append(
                        'ℹ️ Neutral indicators: model direction kept with a 10% confidence discount'
                    )
            elif rule_dir == ml_dir:
                # Both trained ML model and technical indicators agree → High confidence
                prediction = ml_dir
                # ADX trending: trust ML more (65% weight); ranging: trust indicators more (45%)
                ml_weight = 0.65 if adx_trending else 0.60
                rule_weight = 1.0 - ml_weight
                confidence_raw = min(0.95, ml_conf * ml_weight + rule_conf * rule_weight + 0.02)
                # Extra suppression in choppy markets even when both agree
                if chop_gate and confidence_raw < 0.72:
                    confidence_raw = max(0.48, confidence_raw - SOFT_GUARD_PENALTY)
            else:
                # ML model and short-term indicators disagree on direction
                votes_for_ml = votes_buy if ml_dir == 1 else votes_sell
                if votes_for_ml >= 3 and ml_conf >= req_conflict_conf and not chop_gate:
                    prediction = ml_dir
                    confidence_raw = ml_conf * 0.90
                elif min_confidence_override is not None and ml_conf >= min_confidence_override:
                    prediction = ml_dir
                    confidence_raw = ml_conf
                else:
                    # Model and indicators disagree: keep the model direction but
                    # trust it less. Hard WAIT with a fixed 0.54 hid real signals.
                    prediction = ml_dir
                    confidence_raw = ml_conf * 0.85
                    early_guard_notes.append(
                        'ℹ️ Indicators disagree with the model: model direction kept with a 15% confidence discount'
                    )
                if chop_gate:
                    confidence_raw = max(0.48, confidence_raw - SOFT_GUARD_PENALTY)
        else:
            prediction, confidence_raw = rule_dir, rule_conf
            p_up = confidence_raw if prediction == 1 else (1.0 - confidence_raw)
            model_preds = {'xgb': round(p_up, 4), 'lgbm': round(p_up, 4), 'rf': round(p_up, 4), 'mlp': round(p_up, 4)}

        # ADX soft guard: weak trend lowers confidence, it does not force WAIT
        if adx_choppy and min_confidence_override is None:
            confidence_raw = max(0.48, confidence_raw - SOFT_GUARD_PENALTY)
            early_guard_notes.append(
                f'⏳ ADX {adx_val:.1f} < 18: weak trend — confidence reduced, not blocked'
            )

        # ── World-Famous Candlestick Pattern Detection ───────────────────────────
        detected_pattern = detect_candlestick_pattern(candles)
        pattern_dir = detected_pattern.get('direction', 'NEUTRAL')
        pattern_rel = detected_pattern.get('reliability', 'LOW')

        # Pattern Synergy with ML / Technical Consensus
        if pattern_dir == 'BULLISH':
            if prediction == 1:
                boost = 0.035 if pattern_rel == 'HIGH' else 0.02
                confidence_raw = min(0.96, confidence_raw + boost)
            elif prediction == 0:
                penalty = 0.05 if pattern_rel == 'HIGH' else 0.03
                confidence_raw = max(0.50, confidence_raw - penalty)
        elif pattern_dir == 'BEARISH':
            if prediction == 0:
                boost = 0.035 if pattern_rel == 'HIGH' else 0.02
                confidence_raw = min(0.96, confidence_raw + boost)
            elif prediction == 1:
                penalty = 0.05 if pattern_rel == 'HIGH' else 0.03
                confidence_raw = max(0.50, confidence_raw - penalty)
        elif pattern_dir == 'NEUTRAL' and detected_pattern.get('type') == 'INDECISION':
            confidence_raw = min(confidence_raw, 0.62)

        # ── Quotex Algorithmic Dynamics & Global Quant 4-Method Integration ──
        quotex_dyn = analyze_quotex_algorithm_dynamics(candles, micro_ticks=micro_ticks)
        q_bias = quotex_dyn.get('quotex_bias', 'WAIT')
        q_regime = quotex_dyn.get('regime', 'RANGING')
        q_memory = quotex_dyn.get('market_memory', 'RANDOM_WALK_NOISE')
        q_exhaustion = quotex_dyn.get('exhaustion_risk', False)
        q_adj = quotex_dyn.get('confidence_adjustment', 0.0)
        vsa_info = quotex_dyn.get('vsa', {})
        vsa_bias = vsa_info.get('bias', 'NEUTRAL')
        mtf_info = quotex_dyn.get('mtf', {})
        mtf_trend = mtf_info.get('mtf_trend', 'NEUTRAL')
        micro_vel = quotex_dyn.get('micro_velocity', {})

        quant_reasons = list(early_guard_notes)

        # ── Global Quant 4-Method Rules Engine (Enforced during Live Execution) ──
        if min_confidence_override is None:
            # Method 1: Strict Multi-Timeframe Macro Trend Lock (5M / 15M Confluence)
            if mtf_trend == 'BULLISH':
                if prediction == 1:
                    confidence_raw = min(0.98, confidence_raw + 0.045)
                    quant_reasons.append("🎯 Quant Rule 1: 1M Trigger aligned with 5M Macro Bullish Trend")
                elif prediction == 0:
                    # Soft penalty: counter-trend trades are weaker, not forbidden
                    confidence_raw = max(0.48, confidence_raw - 0.06)
                    quant_reasons.append("⚠️ Quant Rule 1: 5M Macro Trend is BULLISH — counter-trend SELL penalised, not blocked")
            elif mtf_trend == 'BEARISH':
                if prediction == 0:
                    confidence_raw = min(0.98, confidence_raw + 0.045)
                    quant_reasons.append("🎯 Quant Rule 1: 1M Trigger aligned with 5M Macro Bearish Trend")
                elif prediction == 1:
                    # Soft penalty: counter-trend trades are weaker, not forbidden
                    confidence_raw = max(0.48, confidence_raw - 0.06)
                    quant_reasons.append("⚠️ Quant Rule 1: 5M Macro Trend is BEARISH — counter-trend BUY penalised, not blocked")

            # Method 2: The 3-to-5 Candle Exhaustion Rule (Anti-Trap)
            consec = int(latest_row.get('consecutive_same_direction', 0))
            cluster_bull = float(latest_row.get('candle_cluster_bull', 2.5))
            stoch_k_val = float(latest_row.get('stoch_k', 50))
            rsi_val = float(latest_row.get('rsi_14', 50))

            if (q_exhaustion or consec >= 3 or cluster_bull >= 4.0) and prediction == 1:
                if stoch_k_val > 75 or rsi_val > 67 or q_bias == 'SELL':
                    prediction = -1
                    confidence_raw = 0.50
                    quant_reasons.append("⚠️ Quant Rule 2 Guard: 3+ Consecutive Bull Bars Exhaustion Trap — Avoid buying at ceiling!")
            elif (q_exhaustion or consec <= -3 or cluster_bull <= 1.0) and prediction == 0:
                if stoch_k_val < 25 or rsi_val < 33 or q_bias == 'BUY':
                    prediction = -1
                    confidence_raw = 0.50
                    quant_reasons.append("⚠️ Quant Rule 2 Guard: 3+ Consecutive Bear Bars Exhaustion Trap — Avoid selling at floor!")

            # Method 3: Volatility & Regime Filter (Strict ADX & Hurst Gate)
            adx_val = float(latest_row.get('adx', 20))
            if adx_val < 18:
                if not (stoch_k_val < 18 or stoch_k_val > 82):
                    confidence_raw = max(0.48, confidence_raw - SOFT_GUARD_PENALTY)
                    quant_reasons.append(f"⏳ Quant Rule 3 Filter: Choppy low-volatility chop (ADX {adx_val:.1f} < 18) — confidence reduced, not blocked")
            elif adx_val >= 25 and prediction != -1:
                confidence_raw = min(0.98, confidence_raw + 0.03)
                quant_reasons.append(f"🚀 Quant Rule 3 Momentum: Strong institutional trend active (ADX {adx_val:.1f} >= 25)")
        else:
            # Unit Test / Calibration Mode: soft confluence scoring
            if (prediction == 1 and mtf_trend == 'BULLISH') or (prediction == 0 and mtf_trend == 'BEARISH'):
                confidence_raw = min(0.98, confidence_raw + 0.03)

        # ── Global Quant Method 4: Sub-Second Order Flow & Micro-Tick Velocity (WebSocket) ──
        if micro_ticks:
            m_dir = micro_ticks.get('direction', 'FLAT')
            m_vel = float(micro_ticks.get('velocity', 0.0))
            m_entropy = float(micro_ticks.get('entropy', 0.50))
            m_ofi = float(micro_ticks.get('ofi', 0.0))
            m_intensity = float(micro_ticks.get('intensity', 0.0))
            m_surge = bool(micro_ticks.get('is_surge', False))
            is_trap = micro_vel.get('last_second_trap', False)

            # Hard blocks: only these two can force WAIT
            if is_trap and min_confidence_override is None:
                prediction = -1
                confidence_raw = min(confidence_raw, 0.48)
                quant_reasons.append("⚡ Quant Rule 4 Trap: Micro-tick algorithmic trap detected in final seconds")
            elif abs(m_vel) > 0.40 and min_confidence_override is None:
                if prediction == 1 and (m_dir == 'DOWN' or m_vel < -0.35):
                    prediction = -1
                    confidence_raw = 0.49
                    quant_reasons.append("⚡ Quant Rule 4 Trap: Downward tick velocity in final seconds — BUY blocked to prevent wick loss")
                elif prediction == 0 and (m_dir == 'UP' or m_vel > 0.35):
                    prediction = -1
                    confidence_raw = 0.49
                    quant_reasons.append("⚡ Quant Rule 4 Trap: Upward tick velocity in final seconds — SELL blocked to prevent wick loss")
                elif (prediction == 1 and m_dir == 'UP') or (prediction == 0 and m_dir == 'DOWN'):
                    boost = 0.04
                    if m_surge and ((prediction == 1 and m_ofi > 0.3) or (prediction == 0 and m_ofi < -0.3)):
                        boost = 0.06
                        quant_reasons.append(f"🚀 Quant Rule 4 Order Flow & Surge: Strong OFI ({m_ofi:+.2f}) with {m_intensity:.1f} ticks/s confirms institutional move!")
                    else:
                        quant_reasons.append("✅ Quant Rule 4 Order Flow: Sub-second micro-tick velocity strongly confirms breakout!")
                    confidence_raw = min(0.98, confidence_raw + boost)
            elif (prediction == 1 and m_ofi > 0.40) or (prediction == 0 and m_ofi < -0.40):
                confidence_raw = min(0.98, confidence_raw + 0.03)
                quant_reasons.append(f"✅ Quant Rule 4 Order Flow: Favorable micro tick pressure (OFI {m_ofi:+.2f})")

            # Soft guards: entropy and OFI divergence cut confidence only
            if min_confidence_override is None:
                if m_entropy >= 0.88 and abs(m_ofi) < 0.15:
                    confidence_raw = max(0.48, confidence_raw - 0.06)
                    quant_reasons.append(f"⏳ Quant Rule 4 Entropy Guard: High micro-tick disorder ({m_entropy:.2f}) — confidence reduced, not blocked")
                if (prediction == 1 and m_ofi <= -0.50) or (prediction == 0 and m_ofi >= 0.50):
                    confidence_raw = max(0.48, confidence_raw - 0.07)
                    opp_dir = "Bearish" if m_ofi <= -0.50 else "Bullish"
                    quant_reasons.append(f"⚡ Quant Rule 4 OFI Divergence: Heavy opposing tick order flow ({opp_dir} OFI {m_ofi:+.2f}) — confidence reduced, not blocked")

            # Footprint (per-price tick buys vs sells) from the extension.
            # Quotex sends no trade size, so counts are tick counts.
            fp = micro_ticks.get('footprint') if isinstance(micro_ticks.get('footprint'), dict) else None
            if fp and min_confidence_override is None:
                fp_total = int(float(fp.get('total') or 0))
                fp_dom = float(fp.get('dominance') or 0.0)
                fp_poc = fp.get('poc')
                if prediction == -1 and fp_total >= 8:
                    side = 'buyers' if fp_dom > 0 else ('sellers' if fp_dom < 0 else 'neither side')
                    quant_reasons.insert(0, f"👣 Footprint: {side} control ({fp_dom:+.0%} tick delta, {fp_total} ticks)")
                if prediction != -1 and fp_total >= 10 and abs(fp_dom) >= 0.30:
                    if (prediction == 1 and fp_dom > 0) or (prediction == 0 and fp_dom < 0):
                        confidence_raw = min(0.98, confidence_raw + 0.02)
                        quant_reasons.insert(0, f"👣 Footprint: tick flow agrees ({fp_dom:+.0%} delta, {fp_total} ticks)")
                    else:
                        confidence_raw = max(0.48, confidence_raw - 0.04)
                        quant_reasons.insert(0, f"👣 Footprint divergence: tick delta {fp_dom:+.0%} against the signal ({fp_total} ticks)")
                elif prediction != -1 and fp_poc is not None and fp_total >= 5:
                    quant_reasons.insert(0, f"👣 Footprint balanced: POC near {fp_poc} ({fp_total} ticks)")

        # Quotex Algorithmic Trend, VSA & Fractal Hurst Synergy
        if not q_exhaustion and prediction != -1:
            if (prediction == 1 and q_bias == 'BUY') or (prediction == 0 and q_bias == 'SELL'):
                confidence_raw = min(0.96, confidence_raw + q_adj)
                if vsa_bias == q_bias:
                    confidence_raw = min(0.98, confidence_raw + 0.03)
            elif (prediction == 1 and q_bias == 'SELL') or (prediction == 0 and q_bias == 'BUY'):
                confidence_raw = max(0.48, confidence_raw - 0.08)
            elif (q_regime == 'CHOPPY_SIDEWAYS' or (q_memory == 'RANDOM_WALK_NOISE' and confidence_raw < 0.74)) and min_confidence_override is None:
                # Soft guard: choppy regime cuts confidence, it does not block
                confidence_raw = max(0.48, confidence_raw - SOFT_GUARD_PENALTY)
                quant_reasons.append(f'⏳ Choppy regime ({q_regime}) — confidence reduced, not blocked')

        # 5. Dynamic Volatility-Adaptive Confidence Gate
        base_threshold = min_confidence_override if min_confidence_override is not None else self.confidence_threshold
        if min_confidence_override is not None:
            adaptive_threshold = min_confidence_override
        elif q_regime == 'CHOPPY_SIDEWAYS' or q_memory == 'RANDOM_WALK_NOISE':
            # Choppy market: demand more certainty, but not 78% (that blocked almost
            # everything on USD/INR type pairs).
            adaptive_threshold = max(0.72, base_threshold + 0.04)
        elif (prediction == 1 and mtf_trend == 'BULLISH') or (prediction == 0 and mtf_trend == 'BEARISH'):
            # In confirmed multi-timeframe trend, allow 65%+
            adaptive_threshold = max(0.65, base_threshold - 0.02)
        elif q_exhaustion:
            adaptive_threshold = max(0.72, base_threshold)
        else:
            adaptive_threshold = base_threshold

        confidence_pct = round(confidence_raw * 100, 2)
        threshold = adaptive_threshold

        # ── Per-Pair Performance Adjustment ──────────────────────────────────
        # Apply pair-specific confidence bonus/penalty based on recent accuracy
        if pair_conf_adj != 0.0 and prediction != -1:
            confidence_raw = max(0.48, min(0.98, confidence_raw + pair_conf_adj))
            confidence_pct = round(confidence_raw * 100, 2)

        if prediction == -1 or confidence_raw < threshold:
            signal = 'WAIT'
            strength = 'WEAK'
        elif confidence_raw >= 0.78:
            signal = 'BUY' if prediction == 1 else 'SELL'
            strength = 'STRONG'
        elif confidence_raw >= 0.68:
            signal = 'BUY' if prediction == 1 else 'SELL'
            strength = 'MEDIUM'
        else:
            signal = 'BUY' if prediction == 1 else 'SELL'
            strength = 'WEAK'

        indicator_signals = get_indicator_signals(latest_row)
        if signal == 'WAIT':
            reasons = [
                f"Market consolidating on {pair} (Confidence {confidence_pct}% below sniper threshold {int(threshold*100)}%)",
                f"Quotex Regime: {q_regime} — sniper filter waiting for high-probability A+ setup"
            ]
        else:
            reasons = generate_reasons(indicator_signals, 1 if signal == 'BUY' else 0, confidence_pct)

        if detected_pattern.get('pattern_name') != 'Normal Price Action':
            pat_text = f"Pattern: {detected_pattern['pattern_name']} ({detected_pattern['direction']} {detected_pattern['type']}) — {detected_pattern['action_advice']}"
            reasons.insert(0, pat_text)

        if quant_reasons:
            for qr in reversed(quant_reasons):
                reasons.insert(0, qr)

        if quotex_dyn.get('reasons'):
            for qr in quotex_dyn['reasons']:
                reasons.insert(0, f"Quotex Engine: {qr}")

        # Footprint is the newest evidence, so the overlay shows it first.
        for i, r in enumerate(reasons):
            if r.startswith('👣'):
                reasons.insert(0, reasons.pop(i))
                break

        duration_map = {'30s': 30, '1m': 60, '5m': 300, '15m': 900, '30m': 1800, '1h': 3600}
        recommended_duration = duration_map.get(timeframe, 60)

        # Current candle achieved position analysis
        candle_open = float(latest_row.get('open', entry_price))
        candle_high = float(latest_row.get('high', max(candle_open, entry_price)))
        candle_low = float(latest_row.get('low', min(candle_open, entry_price)))
        candle_delta = entry_price - candle_open
        candle_pct = round((candle_delta / (candle_open + 1e-9)) * 100, 3)

        if candle_delta > 0:
            c_direction = "BULLISH"
            c_achieved = f"Current candle achieved Bullish advance (+{candle_pct:.2f}%) from {candle_open:.5f} to {entry_price:.5f}"
        elif candle_delta < 0:
            c_direction = "BEARISH"
            c_achieved = f"Current candle achieved Bearish drop ({candle_pct:.2f}%) from {candle_open:.5f} to {entry_price:.5f}"
        else:
            c_direction = "DOJI"
            c_achieved = f"Current candle indecisive (Doji/Flat) at {entry_price:.5f}"

        # Next candle prediction details
        scale = 0.0001 if entry_price < 5 else (0.1 if entry_price > 1000 else 0.01)
        if signal == 'BUY':
            next_action = "BUY (CALL UP)"
            next_summary = f"Next {timeframe} candle predicted to go UP for {recommended_duration}s"
            ideal_entry = round(entry_price - 0.6 * scale, 5 if entry_price < 5 else 2)
            sniper_entry_advice = f"Sniper CALL: Target micro-pullback to ~{ideal_entry} in :02s-:10s for peak win-margin"
        elif signal == 'SELL':
            next_action = "SELL (PUT DOWN)"
            next_summary = f"Next {timeframe} candle predicted to go DOWN for {recommended_duration}s"
            ideal_entry = round(entry_price + 0.6 * scale, 5 if entry_price < 5 else 2)
            sniper_entry_advice = f"Sniper PUT: Target micro-bounce to ~{ideal_entry} in :02s-:10s for peak win-margin"
        else:
            next_action = "WAIT (CHOP)"
            next_summary = f"Next {timeframe} candle direction uncertain — wait for breakout"
            sniper_entry_advice = "Market in consolidation — Await confirmed breakout before entering"

        duration_text = f"{recommended_duration // 60} min ({recommended_duration}s)" if recommended_duration >= 60 else f"{recommended_duration}s"

        analysis_ms = round((time.perf_counter() - t0) * 1000, 2)
        now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat() + 'Z'
        self.last_prediction_time = now_iso

        uncertainty_level = 'LOW' if ensemble_std <= 0.05 else ('MEDIUM' if ensemble_std <= 0.08 else 'HIGH')

        return {
            'signal': signal,
            'confidence': confidence_pct,
            'strength': strength,
            'entry_price': entry_price,
            'pair': pair,
            'timeframe': timeframe,
            'dynamic_gate_threshold': round(adaptive_threshold * 100, 1),
            'next_candle_summary': next_summary,
            'sniper_entry_advice': sniper_entry_advice,
            'epistemic_uncertainty': {
                'ensemble_std': round(float(ensemble_std), 4),
                'uncertainty_level': uncertainty_level,
                'unanimous_consensus': bool(ensemble_std <= 0.05)
            },
            'pattern': detected_pattern,
            'detected_pattern': detected_pattern,
            'quotex_dynamics': quotex_dyn,
            'candles_analyzed': len(candles),
            'history_hours': round((len(candles) * (300 if timeframe == '5m' else 60)) / 3600.0, 1),
            'analysis_ms': analysis_ms,
            'indicators': indicator_signals,
            'features': features_dict,
            'model_votes': model_preds,
            'ensemble_weights': {
                'xgb': weights.get('xgb', 0.30),
                'lgbm': weights.get('lgbm', 0.25),
                'cb': weights.get('cb', 0.25),
                'rf': weights.get('rf', 0.20)
            },
            'reasons': reasons,
            'recommended_duration': recommended_duration,
            'current_candle': {
                'open': candle_open,
                'high': candle_high,
                'low': candle_low,
                'close': entry_price,
                'direction': c_direction,
                'change_pct': candle_pct,
                'achieved_position': c_achieved
            },
            'next_candle_prediction': {
                'action': next_action,
                'direction': 'UP' if signal == 'BUY' else ('DOWN' if signal == 'SELL' else 'WAIT'),
                'duration_seconds': recommended_duration,
                'duration_text': duration_text,
                'summary': next_summary
            },
            'timestamp': now_iso,
            'model_version': self.model_version
        }

    def get_uptime_str(self) -> str:
        elapsed = int(time.time() - self.start_time)
        hrs, rem = divmod(elapsed, 3600)
        mins, secs = divmod(rem, 60)
        return f'{hrs}h {mins}m {secs}s'

    def reload_models(self):
        """Reload models from disk (called after retraining)."""
        self._load_models()


_predictor: Optional[TradingPredictor] = None


def get_predictor() -> TradingPredictor:
    global _predictor
    if _predictor is None:
        _predictor = TradingPredictor()
    return _predictor
