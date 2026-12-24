import os
from pathlib import Path

from psycopg.conninfo import make_conninfo
from pydantic import BaseModel, SecretStr, TypeAdapter, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SERVICES = ("order-gateway", "inventory-service", "payment-worker")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parents[2] / ".env",
        extra="ignore",
        env_ignore_empty=True,
    )
    aegisops_offline_mode: bool = False

    def __init__(self, **values):
        flag = values.get(
            "aegisops_offline_mode", os.getenv("AEGISOPS_OFFLINE_MODE") or False
        )
        if TypeAdapter(bool).validate_python(flag):
            # BaseSettings snapshots the entire environment and dotenv before validation.
            # Explicit offline startup only loads allowlisted infrastructure settings.
            inputs = {
                name: value
                for name in type(self).model_fields
                if name.startswith(("postgres_", "sandbox_")) or name == "memory_saver"
                if (value := os.getenv(name.upper()))
            }
            inputs.update(values)
            inputs.update(aegisops_offline_mode=True, llm_api_key="")
            BaseModel.__init__(self, **inputs)
        else:
            super().__init__(**values)

    @model_validator(mode="after")
    def discard_offline_key(self):
        if self.aegisops_offline_mode:
            self.llm_api_key = SecretStr("")
        return self

    llm_base_url: str = ""
    llm_api_key: SecretStr = SecretStr("")
    ollama_base_url: str = "http://127.0.0.1:11434"
    fast_model: str = "qwen2.5:3b"
    strong_model: str = "qwen2.5:7b"
    fast_input_price: float = 0
    fast_output_price: float = 0
    strong_input_price: float = 0
    strong_output_price: float = 0
    postgres_host: str = "127.0.0.1"
    postgres_port: int = 5432
    postgres_db: str = "aegisops"
    postgres_user: str = "aegisops"
    postgres_password: SecretStr = SecretStr("local-demo-only")
    sandbox_admin_token: SecretStr = SecretStr("")
    sandbox_order_gateway_url: str = "http://127.0.0.1:8001"
    sandbox_inventory_service_url: str = "http://127.0.0.1:8002"
    sandbox_payment_worker_url: str = "http://127.0.0.1:8003"
    memory_saver: bool = False
    poll_seconds: float = 5

    def urls(self):
        return {
            s: getattr(self, "sandbox_" + s.replace("-", "_") + "_url").rstrip("/")
            for s in SERVICES
        }

    def dsn(self):
        return make_conninfo(
            host=self.postgres_host,
            port=self.postgres_port,
            dbname=self.postgres_db,
            user=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            connect_timeout=5,
        )
