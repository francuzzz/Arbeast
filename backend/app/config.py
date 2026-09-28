import os
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Все секреты берутся из .env, боевые ключи сюда не кладём."""

    model_config = SettingsConfigDict(
        env_file=os.getenv("ENV_FILE", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Сеть при старте процесса: testnet или mainnet. Переключается на ходу, но
    # выбор не переживает перезапуск — стартуем всегда отсюда.
    network: str = "testnet"

    # Binance USDS-M futures, ключи тестовой сети
    binance_api_key: str = ""
    binance_api_secret: str = ""
    # Ключи боевой сети лежат отдельно. Общие поля на обе сети опасны: боевой
    # ключ, положенный по ошибке в тестовое поле, торговал бы настоящими
    # деньгами под надписью «тестнет».
    binance_mainnet_api_key: str = ""
    binance_mainnet_api_secret: str = ""
    # переопределение хоста, если Binance снова переедет
    binance_base_url: str = ""

    # Aster futures. На testnet работает только V3 (EIP-712),
    # поэтому нужен адрес основного кошелька, адрес API-кошелька и его приватный ключ.
    aster_user: str = ""
    aster_signer: str = ""
    aster_private_key: str = ""
    aster_mainnet_user: str = ""
    aster_mainnet_signer: str = ""
    aster_mainnet_private_key: str = ""
    # V1 (HMAC, только mainnet) — оставлено для будущего боевого режима
    aster_api_key: str = ""
    aster_api_secret: str = ""

    # Bybit (V5) и Gate (v4): ключ и секрет, отдельно тестнет и бой — по той же
    # причине, что у Binance
    bybit_api_key: str = ""
    bybit_api_secret: str = ""
    bybit_mainnet_api_key: str = ""
    bybit_mainnet_api_secret: str = ""
    gate_api_key: str = ""
    gate_api_secret: str = ""
    gate_mainnet_api_key: str = ""
    gate_mainnet_api_secret: str = ""
    # Какие биржи в работе. Выключенная пропадает отовсюду — сканер, анализатор,
    # сборщики истории, балансы, позиции, портфель — и к ней не уходит ни
    # одного запроса; код адаптера остаётся, флаг и перезапуск возвращают её.
    # Bybit и Hyperliquid выключены по умолчанию: у Bybit нет ключей, а каждая
    # биржа добавляет анализатору пар и фоновых запросов — бэкенд на машине с
    # гигабайтом упирался в потолок памяти (28.09.2026)
    binance_enabled: bool = True
    aster_enabled: bool = True
    gate_enabled: bool = True
    bybit_enabled: bool = False
    hyperliquid_enabled: bool = False
    # Variational — только источник цен и фандинга для портфеля
    variational_enabled: bool = True
    # Hyperliquid: адрес счёта (основного кошелька) и приватный ключ API-кошелька
    # (agent wallet), которому счёт выдал право торговать. Выводить средства
    # агент не может
    hyperliquid_address: str = ""
    hyperliquid_private_key: str = ""
    hyperliquid_mainnet_address: str = ""
    hyperliquid_mainnet_private_key: str = ""

    # Общий секрет для доступа к API. Пусто — API отвечает только запросам с
    # этой же машины (127.0.0.1): торговые ручки не должны оказаться открытыми
    # из-за пропущенной строки в .env.
    web_token: str = ""
    # Явно разрешить API без токена для любых клиентов. Только для изолированной
    # сети, где кроме вас никого нет.
    allow_no_auth: bool = False

    # Предохранитель: исполнитель откажется работать на боевой бирже, пока не снят
    allow_mainnet: bool = False

    # Поднимать ли после перезапуска охоты и задачи, прерванные остановкой
    # процесса. Выключается, если что-то пойдёт не так.
    resume_on_start: bool = True

    # Роль экземпляра при выкладке без простоя: a или b. Работает всегда один,
    # второй ждёт (см. activation). Имя переменной с приставкой: короткое ROLE
    # слишком легко занять чем-то посторонним.
    role: str = Field(default="a", validation_alias="ARBEAST_ROLE")


    # Журнал охоты: история кругов охотника, переживающая перезапуск
    journal_path: str = "data/hunts.jsonl"

    http_timeout: float = 15.0
    recv_window: int = 5000


@lru_cache
def get_settings() -> Settings:
    return Settings()
