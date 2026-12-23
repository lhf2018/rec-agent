from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from rec_agent.secrets import (
    DEFAULT_LLM_API_KEY_FILE,
    DEFAULT_LLM_CONFIG_FILE,
    load_llm_external_config,
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="REC_AGENT_",
        env_file=".env",
        extra="ignore",
        protected_namespaces=("settings_",),
    )

    use_mock_llm: bool = True
    enable_plan_scheduler: bool = True
    plan_poll_seconds: float = Field(default=15, ge=1, le=300)
    enable_behavior_learning: bool = True
    enable_personalization: bool = True
    enable_preference_decay: bool = True
    enable_learned_diversity: bool = True
    learning_utc_offset_minutes: int = 480
    preference_half_life_days: float = Field(default=30.0, gt=0, allow_inf_nan=False)
    preference_half_lives: dict[str, float] = {'taste': 14.0, 'category': 21.0, 'merchant': 30.0}
    confidence_parameters: dict[str, float] = {'strength_scale':4.0, 'independent_target':3.0,
        'strong_threshold':0.5, 'span_days':7.0, 'span_floor':0.7, 'cap':0.95}
    preference_strength_scale: float = Field(default=4.0, gt=0, allow_inf_nan=False)
    preference_expiry_half_lives: float = Field(default=6.0, gt=0, allow_inf_nan=False)
    preference_min_confidence: float = Field(default=0.12, ge=0, le=1, allow_inf_nan=False)
    personalization_max_boost: float = Field(default=8.0, ge=0, le=50, allow_inf_nan=False)
    repetition_max_penalty: float = Field(default=2.0, ge=0, le=10, allow_inf_nan=False)
    novelty_max_boost: float = Field(default=0.5, ge=0, le=5, allow_inf_nan=False)
    diversity_penalty: float = Field(default=1.0, ge=0, le=5, allow_inf_nan=False)
    behavior_weights: dict[str, float] = {'impression': 0, 'click': .2, 'select': 1.0,
        'favorite': 1.5, 'order': 2.0, 'consume': 2.5, 'dislike': -2.0,
        'not_interested': -2.5, 'dismiss': 0, 'rating': 0}
    llm_api_key: str = ""
    # Outside-repo paths (e.g. G:\code\api-key.txt). Empty = do not read files.
    llm_api_key_file: str = ""
    llm_config_file: str = ""
    llm_base_url: str = ""
    llm_model: str = "mock"
    llm_timeout_s: float = 30.0
    llm_temperature: float = 0.0
    task_timeout_ms: int = 20_000
    model_min_remaining_ms: int = 500
    enable_react: bool = True
    enable_llm: bool = True
    force_route: str = ""  # SKIP|FALLBACK|RULE_ENGINE|DIRECT|REACT for eval

    # Policy defaults — marked as assumptions in docs/待确认.md
    freq_cap_per_day: int = 10
    freq_window_hours: int = 24
    cooldown_minutes: int = 0
    similar_suppress_minutes: int = 120
    scene_dedupe_minutes: int = 60
    exposure_history_window_hours: int = 72
    not_interested_ttl_days: int = 30
    dnd_start_hour: int = 23
    dnd_end_hour: int = 7

    max_merchants: int = 3
    max_products_per_merchant: int = 3
    max_same_category: int = 2
    candidate_limit: int = 30
    recall_limit: int = 20
    react_max_steps: int = 6
    max_submit_failures: int = 2
    tool_timeout_ms: int = 2000
    supplement_timeout_ms: int = 5000
    supplement_min: int = 3
    # Evidence about to expire within this window → need_freshness (0 = only missing/expired)
    freshness_horizon_minutes: int = 0
    # When set, submit self_score below this rejects the draft (counts toward max_submit_failures)
    display_confidence_threshold: float | None = None
    # When set, opportunity heuristic score below this → suppress (reason=low_opportunity_score)
    opportunity_min_score: float | None = None

    @model_validator(mode="after")
    def _resolve_llm_secrets(self) -> "Settings":
        import math
        if any(not math.isfinite(v) or v <= 0 for v in self.preference_half_lives.values()):
            raise ValueError('preference_half_lives_must_be_positive_finite')
        if any(not math.isfinite(v) or abs(v) > 10 for v in self.behavior_weights.values()):
            raise ValueError('behavior_weights_must_be_bounded_finite')
        if any(not math.isfinite(v) or v <= 0 for v in self.confidence_parameters.values()):
            raise ValueError('confidence_parameters_must_be_positive_finite')
        if any(self.confidence_parameters.get(k, 1) > 1 for k in ('cap', 'span_floor')):
            raise ValueError('confidence_cap_and_span_floor_at_most_one')
        key_file = self.llm_api_key_file.strip() if self.llm_api_key_file else ""
        cfg_file = self.llm_config_file.strip() if self.llm_config_file else ""
        external = load_llm_external_config(
            key_file=key_file or None,
            config_file=cfg_file or None,
            allow_default_files=False,
        )
        key = (self.llm_api_key or "").strip() or (external.get("api_key") or "").strip()
        if not key:
            # env-only fallback (REC_AGENT_LLM_API_KEY / REC_AGENT_LLM_API_KEY_FILE)
            external_env = load_llm_external_config(allow_default_files=False)
            key = (external_env.get("api_key") or "").strip()
            for k in ("base_url", "model"):
                if external_env.get(k) and k not in external:
                    external[k] = external_env[k]
        object.__setattr__(self, "llm_api_key", key)

        base = (self.llm_base_url or "").strip() or (external.get("base_url") or "").strip()
        model = (self.llm_model or "").strip()
        if not model or model == "mock":
            model = (external.get("model") or "").strip() or ("gpt-4o-mini" if key else "mock")
        if key and not base:
            base = "https://api.openai.com/v1"
        if base:
            object.__setattr__(self, "llm_base_url", base)
        if model:
            object.__setattr__(self, "llm_model", model)
        return self

    def llm_ready(self) -> bool:
        return bool(self.llm_api_key and self.llm_base_url and self.llm_model not in {"", "mock"})


def live_llm_settings(**overrides) -> Settings:
    """Settings for real tool-calling (key/config from external files). Does not enable mock."""
    base = {
        "use_mock_llm": False,
        "llm_api_key_file": str(DEFAULT_LLM_API_KEY_FILE),
        "llm_config_file": str(DEFAULT_LLM_CONFIG_FILE),
        "cooldown_minutes": 0,
        "scene_dedupe_minutes": 0,
        "enable_llm": True,
        "enable_react": True,
        # Real providers are slower than mock; keep headroom for tool loops.
        "task_timeout_ms": 120_000,
        "llm_timeout_s": 60.0,
        "react_max_steps": 8,
        "max_submit_failures": 2,
    }
    base.update(overrides)
    return Settings(**base)


@lru_cache
def get_settings() -> Settings:
    return Settings()


def clear_settings_cache() -> None:
    get_settings.cache_clear()
