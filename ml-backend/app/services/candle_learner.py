"""Learn from every closed candle, with or without a trade.

The Chrome extension sends the candle list on each /api/predict call. That list
carries a free label: once candle N has closed, we know if its close was higher
or lower than candle N-1. So the bot can learn from each candle:

    features of candle N-1  ->  did candle N close UP or DOWN?

This adds real, self-labelled samples for every pair and timeframe, including
candles that got a WAIT signal and candles where the user took no trade. The
rows go into the same rolling memory file that retraining and the model health
probe already read, so no new model is needed.
"""

import csv
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pandas as pd

from app.services.indicators import FEATURE_COLUMNS, calculate_indicators

logger = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
DATA_DIR = os.path.join(BASE_DIR, 'data')
MEMORY_CSV_PATH = os.path.join(DATA_DIR, 'rolling_30d_learning_memory.csv')
SEEN_PATH = os.path.join(DATA_DIR, 'candle_learning_seen.json')
STATE_PATH = os.path.join(DATA_DIR, 'candle_learning_state.json')

MIN_CANDLES = 55
MAX_SEEN = 20000
SOURCE = 'candle_self_label'


class CandleLearner:
    """Labels closed candles and appends them to the rolling learning memory."""

    def __init__(self):
        self.lock = threading.Lock()
        self.seen: List[str] = []
        self.seen_set = set()
        self.header: Optional[List[str]] = None
        self.retrain_every = self._read_retrain_every()
        self.state: Dict[str, Any] = {
            'total_learned': 0,
            'pending_since_retrain': 0,
            'last_learned_at': None,
            'last_candle': None,
            'last_retrain_at': None,
            'last_retrain_result': None,
            'recent': [],
        }
        os.makedirs(DATA_DIR, exist_ok=True)
        self._load()

    @staticmethod
    def _read_retrain_every() -> int:
        try:
            value = int(os.environ.get('CANDLE_RETRAIN_EVERY', '1000'))
            return max(100, value)
        except Exception:
            return 1000

    # ── Persistence ──────────────────────────────────────────────────────────
    def _load(self):
        try:
            if os.path.exists(SEEN_PATH):
                with open(SEEN_PATH, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                self.seen = list(data.get('keys', []))[-MAX_SEEN:]
                self.seen_set = set(self.seen)
        except Exception as e:
            logger.warning(f'Could not load candle dedupe keys: {e}')
        try:
            if os.path.exists(STATE_PATH):
                with open(STATE_PATH, 'r', encoding='utf-8') as f:
                    saved = json.load(f)
                for k in self.state:
                    if k in saved:
                        self.state[k] = saved[k]
        except Exception as e:
            logger.warning(f'Could not load candle learning state: {e}')

    def _save_state(self):
        try:
            tmp = STATE_PATH + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.state, f, indent=2)
            os.replace(tmp, STATE_PATH)
        except Exception as e:
            logger.warning(f'Could not save candle learning state: {e}')

    def _save_seen(self):
        try:
            tmp = SEEN_PATH + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({'keys': self.seen[-MAX_SEEN:]}, f)
            os.replace(tmp, SEEN_PATH)
        except Exception as e:
            logger.warning(f'Could not save candle dedupe keys: {e}')

    # ── CSV append (keeps the existing header) ───────────────────────────────
    def _read_header(self) -> List[str]:
        if self.header is not None:
            return self.header
        if os.path.exists(MEMORY_CSV_PATH):
            try:
                with open(MEMORY_CSV_PATH, 'r', encoding='utf-8', newline='') as f:
                    first = f.readline().strip()
                if first:
                    self.header = first.split(',')
                    return self.header
            except Exception:
                pass
        self.header = ['timestamp', 'pair', 'timeframe', 'label', 'was_correct',
                       'source'] + list(FEATURE_COLUMNS)
        return self.header

    def _append_row(self, row: Dict[str, Any]):
        header = self._read_header()
        exists = os.path.exists(MEMORY_CSV_PATH) and os.path.getsize(MEMORY_CSV_PATH) > 0
        with open(MEMORY_CSV_PATH, 'a', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=header, extrasaction='ignore')
            if not exists:
                writer.writeheader()
                self.header = header
            writer.writerow({k: row.get(k, '') for k in header})

    # ── Main entry ───────────────────────────────────────────────────────────
    @staticmethod
    def _key(pair: str, timeframe: str, candle: Dict[str, Any]) -> str:
        ts = candle.get('timestamp', candle.get('time', candle.get('t')))
        if ts is None:
            ts = f"{candle.get('open')}-{candle.get('close')}"
        return f'{pair}|{timeframe}|{ts}'

    def learn_from_candles(
        self,
        candles: List[Dict[str, Any]],
        pair: str,
        timeframe: str = '1m',
    ) -> Dict[str, Any]:
        """Learn from the last candle that is closed and whose next candle is closed."""
        try:
            # Never write test data into the real learning memory.
            if os.environ.get('PYTEST_CURRENT_TEST'):
                return {'learned': False, 'reason': 'test_mode'}
            if not candles or len(candles) < MIN_CANDLES:
                return {'learned': False, 'reason': 'not_enough_candles'}

            target = candles[-3]      # closed candle whose result we can check
            nxt = candles[-2]         # the candle after it, also closed
            key = self._key(pair, timeframe, target)

            with self.lock:
                if key in self.seen_set:
                    return {'learned': False, 'reason': 'already_learned'}

            try:
                target_close = float(target.get('close'))
                next_close = float(nxt.get('close'))
            except (TypeError, ValueError):
                return {'learned': False, 'reason': 'bad_candle'}

            if abs(next_close - target_close) <= 1e-12:
                with self.lock:
                    self._remember(key)
                self._save_state()
                return {'learned': False, 'reason': 'flat_candle'}

            label = 1 if next_close > target_close else 0

            df = calculate_indicators(candles[:-2])
            if df.empty:
                return {'learned': False, 'reason': 'no_features'}
            last = df.iloc[-1]
            features = {
                col: round(float(last.get(col, 0.0) or 0.0), 6)
                for col in FEATURE_COLUMNS
            }

            now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
            # Features are computed at the close of candle N-1, which is exactly
            # what the live predictor saw when it made the call. The label is the
            # direction of candle N. There was no prediction, so 'was_correct' is
            # left empty: copying the label into it claimed 100% accuracy.
            row: Dict[str, Any] = {
                'timestamp': now,
                'pair': pair,
                'timeframe': timeframe,
                'label': label,
                'was_correct': '',
                'source': SOURCE,
            }
            row.update(features)

            with self.lock:
                self._append_row(row)
                self._remember(key)
                self.state['total_learned'] += 1
                self.state['pending_since_retrain'] += 1
                self.state['last_learned_at'] = now
                self.state['last_candle'] = key
                recent = self.state.get('recent') or []
                recent.append({
                    'time': now,
                    'pair': pair,
                    'timeframe': timeframe,
                    'label': 'UP' if label == 1 else 'DOWN',
                    'close': target_close,
                    'next_close': next_close,
                })
                self.state['recent'] = recent[-20:]
                self._save_state()
                self._save_seen()

            retrained = self._maybe_retrain()
            return {
                'learned': True,
                'pair': pair,
                'label': 'UP' if label == 1 else 'DOWN',
                'total_learned': self.state['total_learned'],
                'retrain_started': retrained,
            }
        except Exception as e:
            logger.warning(f'Candle learning skipped: {e}')
            return {'learned': False, 'reason': str(e)}

    def _remember(self, key: str):
        self.seen.append(key)
        self.seen_set.add(key)
        if len(self.seen) > MAX_SEEN:
            drop = self.seen[:-MAX_SEEN]
            self.seen = self.seen[-MAX_SEEN:]
            for old in drop:
                self.seen_set.discard(old)

    # ── Retraining ───────────────────────────────────────────────────────────
    def _maybe_retrain(self) -> bool:
        if self.state['pending_since_retrain'] < self.retrain_every:
            return False
        from app.services.adaptive_learner import get_adaptive_learner
        learner = get_adaptive_learner()
        if getattr(learner, '_is_retraining', False):
            return False

        self.state['pending_since_retrain'] = 0
        self._save_state()

        def _bg():
            learner._is_retraining = True
            try:
                from app.core.database import SessionLocal
                with SessionLocal() as db:
                    res = learner.retrain_from_rolling_memory(db)
                self.state['last_retrain_at'] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                self.state['last_retrain_result'] = res
                self._save_state()
                logger.info(f'Candle-driven retrain finished: {res}')
            except Exception as e:
                logger.error(f'Candle-driven retrain failed: {e}')
            finally:
                learner._is_retraining = False

        threading.Thread(target=_bg, daemon=True).start()
        return True

    # ── Status ───────────────────────────────────────────────────────────────
    def stats(self) -> Dict[str, Any]:
        return {
            'learned_from_candles': self.state['total_learned'],
            'pending_since_retrain': self.state['pending_since_retrain'],
            'retrain_every': self.retrain_every,
            'last_learned_at': self.state['last_learned_at'],
            'last_candle': self.state['last_candle'],
            'last_retrain_at': self.state['last_retrain_at'],
            'last_retrain_result': self.state['last_retrain_result'],
            'recent': list(self.state.get('recent') or [])[-10:],
            'memory_file': MEMORY_CSV_PATH,
        }


_instance: Optional[CandleLearner] = None
_instance_lock = threading.Lock()


def get_candle_learner() -> CandleLearner:
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = CandleLearner()
    return _instance
