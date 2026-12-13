from pydantic_settings import BaseSettings
from pydantic import ConfigDict
from typing import Optional
import os

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '../..'))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, 'trading_bot.db').replace('\\', '/')

class Settings(BaseSettings):
    model_config = ConfigDict(env_file='.env', case_sensitive=True)

    # Server
    # Local only. The API is a personal tool; it must not listen on the network.
    HOST: str = '127.0.0.1'
    PORT: int = 8000
    DEBUG: bool = False
    SECRET_KEY: str = 'dev-secret-key-change-in-production'
    ALLOWED_ORIGINS: list = [
        'http://localhost:3000',
        'http://127.0.0.1:3000',
        'http://localhost:8000',
        'http://127.0.0.1:8000',
    ]

    # Database
    DATABASE_URL: str = f'sqlite:///{DEFAULT_DB_PATH}'
    REDIS_URL: str = 'redis://localhost:6379'

    # ML Model
    MODEL_PATH: str = 'models/ensemble_model.pkl'
    SCALER_PATH: str = 'models/scaler.pkl'
    LABEL_ENCODER_PATH: str = 'models/label_encoder.pkl'
    MODEL_VERSION: str = '1.0.0'
    # Single source of truth for the signal gate. The predictor reads this value.
    CONFIDENCE_THRESHOLD: float = 0.68

    # Trading Safety
    MAX_TRADES_PER_HOUR: int = 10
    MAX_CONSECUTIVE_LOSSES: int = 3
    DAILY_LOSS_LIMIT: float = 50.0
    DAILY_PROFIT_TARGET: float = 100.0
    COOLDOWN_SECONDS: int = 30
    DEFAULT_TRADE_AMOUNT: float = 10.0

    # Data
    ALPHA_VANTAGE_API_KEY: str = ''
    DATA_REFRESH_INTERVAL: int = 300

    # Camelai camelRun (Claude Managed Agents). Server-side only, never sent to the browser.
    CAMELRUN_API_KEY: str = ''

    # Retraining
    RETRAIN_INTERVAL_DAYS: int = 7
    MIN_ACCURACY_THRESHOLD: float = 0.52

settings = Settings()

# Some terminals set the environment variable PORT=0. With port 0 the server
# picks a random port, so the extension can never find the API. Use 8000 then.
if not (1 <= settings.PORT <= 65535):
    settings.PORT = 8000
