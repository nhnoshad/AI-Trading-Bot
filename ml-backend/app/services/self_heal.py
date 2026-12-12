"""Self-healing watchdog for the trading bot.

The bot cannot rewrite its own source code, but most real breakages are data or
model breakages. This service finds those and fixes them by itself:

1. The SQLite database is readable and passes PRAGMA quick_check.
2. All model files and the scaler exist and load.
3. Every sub-model still tells one candle from another (same health probe that
   the predictor uses).
4. The rolling learning memory is readable and not empty.

If a model is missing, corrupt, or degenerate, the watchdog backs up the current
model files, retrains the ensemble from the rolling memory, reloads the
predictor, and checks again. If the retrain does not help, it restores the
backup. Every action is written to data/self_heal_log.jsonl.
"""

import json
import logging
import os
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import text

from app.core.database import engine

logger = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
MODELS_DIR = os.path.join(BASE_DIR, 'models')
DATA_DIR = os.path.join(BASE_DIR, 'data')
BACKUP_DIR = os.path.join(MODELS_DIR, 'backup')
LOG_PATH = os.path.join(DATA_DIR, 'self_heal_log.jsonl')
MEMORY_CSV_PATH = os.path.join(DATA_DIR, 'rolling_30d_learning_memory.csv')

MODEL_FILES = (
    'ensemble_model.pkl', 'xgb_model.pkl', 'lgbm_model.pkl', 'cb_model.pkl',
    'rf_model.pkl', 'mlp_model.pkl', 'meta_model.pkl', 'scaler.pkl',
    'model_meta.json',
)

DEFAULT_INTERVAL = 900      # 15 minutes
MIN_REPAIR_GAP = 600        # do not repair more often than every 10 minutes


def _now() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def backup_models(tag: str = 'manual') -> Optional[str]:
    """Copy the model files to models/backup/<timestamp>_<tag>. Returns the path."""
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
        dest = os.path.join(BACKUP_DIR, f'{stamp}_{tag}')
        os.makedirs(dest, exist_ok=True)
        copied = 0
        for name in MODEL_FILES:
            src = os.path.join(MODELS_DIR, name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(dest, name))
                copied += 1
        return dest if copied else None
    except Exception as e:
        logger.warning(f'Model backup failed: {e}')
        return None


def latest_backup() -> Optional[str]:
    try:
        if not os.path.isdir(BACKUP_DIR):
            return None
        entries = [os.path.join(BACKUP_DIR, d) for d in os.listdir(BACKUP_DIR)]
        dirs = [d for d in entries if os.path.isdir(d)]
        return max(dirs, key=os.path.getmtime) if dirs else None
    except Exception:
        return None


def restore_models(source_dir: str) -> int:
    """Copy model files from a backup folder back into models/."""
    restored = 0
    try:
        for name in MODEL_FILES:
            src = os.path.join(source_dir, name)
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(MODELS_DIR, name))
                restored += 1
    except Exception as e:
        logger.error(f'Model restore failed: {e}')
    return restored


class SelfHealer:
    def __init__(self):
        self.lock = threading.Lock()
        self.last_repair_ts = 0.0
        self.state: Dict[str, Any] = {
            'checks': 0,
            'repairs': 0,
            'last_check': None,
            'last_repair': None,
            'healthy': None,
            'issues': [],
            'last_actions': [],
        }

    # ── Checks ───────────────────────────────────────────────────────────────
    def check(self, repair: bool = True) -> Dict[str, Any]:
        with self.lock:
            issues: List[str] = []

            # 1. Database
            try:
                with engine.connect() as conn:
                    result = conn.execute(text('PRAGMA quick_check')).scalar()
                if str(result).lower() != 'ok':
                    issues.append(f'database_corrupt: {result}')
            except Exception as e:
                issues.append(f'database_error: {e}')

            # 2. Model files
            missing = [n for n in MODEL_FILES
                       if not os.path.exists(os.path.join(MODELS_DIR, n))]
            if missing:
                issues.append('missing_model_files: ' + ', '.join(missing))

            # 3. Predictor state and sub-model health
            predictor = None
            try:
                from app.services.predictor import get_predictor
                predictor = get_predictor()
                if predictor.scaler is None:
                    issues.append('scaler_not_loaded')
                if predictor.model is None and predictor.xgb_model is None:
                    issues.append('no_ensemble_loaded')
                probe_x, _ = predictor._probe_data()
                if probe_x is None:
                    issues.append('no_learning_memory_for_probe')
                predictor._mark_unhealthy_models()
                if predictor.unhealthy_models:
                    issues.append('unhealthy_models: ' +
                                  ', '.join(sorted(predictor.unhealthy_models)))
            except Exception as e:
                issues.append(f'predictor_error: {e}')

            # 4. Rolling learning memory
            try:
                if not os.path.exists(MEMORY_CSV_PATH):
                    issues.append('learning_memory_missing')
                elif os.path.getsize(MEMORY_CSV_PATH) < 100:
                    issues.append('learning_memory_empty')
            except Exception as e:
                issues.append(f'learning_memory_error: {e}')

            actions: List[str] = []
            if issues and repair:
                actions = self._repair(issues, predictor)
                self.state['repairs'] += 1
                self.state['last_repair'] = _now()

            self.state['checks'] += 1
            self.state['last_check'] = _now()
            self.state['issues'] = issues
            self.state['last_actions'] = actions
            self.state['healthy'] = not issues

            if issues:
                self._log({'time': _now(), 'event': 'check', 'issues': issues,
                           'actions': actions})
                logger.warning(f'Self-heal found {len(issues)} issue(s): {issues}')
            return {'healthy': not issues, 'issues': issues, 'actions': actions}

    # ── Repair ───────────────────────────────────────────────────────────────
    def _repair(self, issues: List[str], predictor) -> List[str]:
        actions: List[str] = []

        if time.time() - self.last_repair_ts < MIN_REPAIR_GAP:
            actions.append('repair_skipped_recently')
            return actions
        self.last_repair_ts = time.time()

        need_retrain = any(
            i.startswith(('missing_model_files', 'unhealthy_models',
                          'no_ensemble_loaded', 'scaler_not_loaded',
                          'predictor_error'))
            for i in issues
        )
        if not need_retrain:
            return actions

        backup = backup_models('before_repair')
        if backup:
            actions.append(f'backup_created: {os.path.basename(backup)}')

        try:
            from app.services.adaptive_learner import get_adaptive_learner
            learner = get_adaptive_learner()
            if getattr(learner, '_is_retraining', False):
                actions.append('retrain_already_running')
                return actions
            learner._is_retraining = True
            try:
                result = learner.retrain_from_rolling_memory()
            finally:
                learner._is_retraining = False
            actions.append(f'retrain: {result}')

            if not result.get('deployed'):
                actions.append('retrain_not_deployed')
        except Exception as e:
            actions.append(f'retrain_failed: {e}')
            logger.error(f'Self-heal retrain failed: {e}')

        # Reload and re-check the models
        try:
            if predictor is None:
                from app.services.predictor import get_predictor
                predictor = get_predictor()
            predictor.reload_models()
            predictor._mark_unhealthy_models()
            if predictor.unhealthy_models:
                actions.append('still_unhealthy: ' +
                               ', '.join(sorted(predictor.unhealthy_models)))
                source = latest_backup()
                if source:
                    restored = restore_models(source)
                    predictor.reload_models()
                    actions.append(f'restored_backup: {os.path.basename(source)} '
                                   f'({restored} files)')
            else:
                actions.append('models_healthy_after_retrain')
        except Exception as e:
            actions.append(f'reload_failed: {e}')
            logger.error(f'Self-heal reload failed: {e}')

        for action in actions:
            self._log({'time': _now(), 'event': 'repair', 'action': action})
        return actions

    # ── Reporting ────────────────────────────────────────────────────────────
    def _log(self, entry: Dict[str, Any]):
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(LOG_PATH, 'a', encoding='utf-8') as f:
                f.write(json.dumps(entry) + '\n')
        except Exception as e:
            logger.warning(f'Could not write self-heal log: {e}')

    def status(self) -> Dict[str, Any]:
        recent: List[Dict[str, Any]] = []
        try:
            if os.path.exists(LOG_PATH):
                with open(LOG_PATH, 'r', encoding='utf-8') as f:
                    lines = f.readlines()[-20:]
                for line in lines:
                    try:
                        recent.append(json.loads(line))
                    except Exception:
                        pass
        except Exception:
            pass

        backups: List[str] = []
        try:
            if os.path.isdir(BACKUP_DIR):
                backups = sorted(os.listdir(BACKUP_DIR))[-5:]
        except Exception:
            pass

        return {
            **self.state,
            'watchdog_interval_seconds': self.interval,
            'model_files_missing': [
                n for n in MODEL_FILES
                if not os.path.exists(os.path.join(MODELS_DIR, n))
            ],
            'recent_log': recent,
            'recent_backups': backups,
        }

    interval = DEFAULT_INTERVAL


_healer: Optional[SelfHealer] = None
_watchdog_started = False


def get_self_healer() -> SelfHealer:
    global _healer
    if _healer is None:
        _healer = SelfHealer()
    return _healer


def start_watchdog(interval: int = DEFAULT_INTERVAL) -> None:
    """Start one background thread that checks the bot again and again."""
    global _watchdog_started
    if _watchdog_started:
        return
    if os.environ.get('PYTEST_CURRENT_TEST') or 'pytest' in sys.modules:
        logger.info('Self-heal watchdog not started under pytest')
        return
    _watchdog_started = True
    healer = get_self_healer()
    healer.interval = max(60, int(interval))

    def _loop():
        time.sleep(45)     # let the API finish starting
        while True:
            try:
                healer.check(repair=True)
            except Exception as e:
                logger.error(f'Self-heal watchdog error: {e}')
            time.sleep(healer.interval)

    threading.Thread(target=_loop, daemon=True, name='self-heal-watchdog').start()
    logger.info(f'Self-heal watchdog started (every {healer.interval}s)')
