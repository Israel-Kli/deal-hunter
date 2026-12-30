"""Config loader. JSON file on disk, env vars override secrets."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

log = logging.getLogger(__name__)


class SearchCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rooms_min: float = 2.5
    rooms_max: float = 5.0
    price_min: int = 1_500_000
    price_max: int = 10_000_000
    min_sqm: int = 55
    max_listing_age_days: int = 30
    exclude_ground_floor: bool = False
    property_types: list[str] = Field(default_factory=list)


class CityCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    city_code: str
    slug: str = "tel-aviv-area"
    yad2_id: str = ""
    yad2_area: str = ""
    yad2_region: str = ""
    onmap_slug: str = ""
    hebrew_name: str = ""
    filter_areas: bool = False
    area_keywords: list[str] = Field(default_factory=list)
    # Yad2 gw map-feed geo targeting (numeric region id + lat_min,lon_min,lat_max,lon_max box).
    # tiles = n for an n×n grid split to avoid the endpoint's marker cap / clustering.
    yad2_region_id: int = 0
    yad2_bbox: str = ""
    yad2_tiles: int = 3


class SourcesCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    yad2: bool = True
    madlan: bool = False
    onmap: bool = False
    ad: bool = False
    reariel: bool = False
    spectra: bool = False
    nadlanh: bool = False
    simplestate: bool = False
    komo: bool = False


class CompsCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    yad2_deals: bool = True
    nadlan_gov: bool = False


class ScheduleCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    poll_interval_minutes: int = 60
    delay_between_requests_sec: float = 3.0
    max_pages: int = 10


class NotificationsCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    telegram_enabled: bool = False
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    score_threshold: float = 7.0
    price_drop_pct: float = 3.0
    # Telegram message after this many consecutive scans of a source fetch nothing. 0 disables.
    source_failure_alert_after: int = 3


class ScoringCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    alert_threshold: float = 7.0


class AIMapperCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    base_url: str = "https://tokenharbor.ai/v1"
    model: str = "deepseek-v4.1-flash:free"
    api_key_env: str = "TOKENHARBOR_API_KEY"
    # Answers when the model above fails or its free allowance is spent. Skipped without its key.
    fallback_base_url: str = "https://openrouter.ai/api/v1"
    fallback_model: str = "nvidia/nemotron-3-ultra-550b-a55b:free"
    fallback_api_key_env: str = "OPENROUTER_API_KEY"
    batch_size: int = Field(default=8, ge=1)
    timeout_sec: float = 120.0
    # Per source and scan. Ads left over are read on the next scan.
    max_calls_per_run: int = 30

    @field_validator("model", "fallback_model")
    @classmethod
    def _free_only(cls, model: str) -> str:
        if model and not model.endswith(":free"):
            raise ValueError(f"must be a free model id ending in ':free', not {model!r}")
        return model


class FreebieWatchCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str
    source: str = "agora"
    keyword: str
    city: str
    condition: int = 2
    deal_type: int = 1
    category: int | None = None
    subcategory: int | None = None
    title_must_contain: list[str] = Field(default_factory=list)


class FacebookGroupCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    label: str = ""


class FacebookTopicCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str
    # Case-insensitive regexes; a post matches the topic if any of them matches its text.
    patterns: list[str]


class FacebookCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    scrolls: int = 3
    groups: list[FacebookGroupCfg] = Field(default_factory=list)
    topics: list[FacebookTopicCfg] = Field(default_factory=list)


class FreebiesCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    interval_minutes: int = 180
    watches: list[FreebieWatchCfg] = Field(default_factory=list)
    facebook: FacebookCfg = Field(default_factory=FacebookCfg)


class GSheetsCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    sheet_id: str = ""
    credentials_path: str = "credentials.json"
    tab_name: str = "Deal Hunter-2026"
    archive_tab_name: str = ""
    archive_cities: list[str] = Field(default_factory=list)
    disappeared_cutoff_minutes: int | None = None
    audit_max_entries: int = 20


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    search: SearchCfg = Field(default_factory=SearchCfg)
    cities: list[CityCfg] = Field(default_factory=list)
    sources: SourcesCfg = Field(default_factory=SourcesCfg)
    comps: CompsCfg = Field(default_factory=CompsCfg)
    schedule: ScheduleCfg = Field(default_factory=ScheduleCfg)
    notifications: NotificationsCfg = Field(default_factory=NotificationsCfg)
    scoring: ScoringCfg = Field(default_factory=ScoringCfg)
    ai_mapper: AIMapperCfg = Field(default_factory=AIMapperCfg)
    gsheets: GSheetsCfg = Field(default_factory=GSheetsCfg)
    freebies: FreebiesCfg = Field(default_factory=FreebiesCfg)
    dashboard_port: int = 8081
    dashboard_host: str = "127.0.0.1"
    data_dir: str = "data"
    onmap_cities: list[str] = Field(default_factory=list)
    ad_city_paths: list[str] = Field(default_factory=list)


def _env_override(cfg: dict[str, Any]) -> dict[str, Any]:
    n = cfg.setdefault("notifications", {})
    if tok := os.environ.get("TELEGRAM_BOT_TOKEN"):
        n["telegram_bot_token"] = tok
        log.debug("TELEGRAM_BOT_TOKEN overridden from env")
    if cid := os.environ.get("TELEGRAM_CHAT_ID"):
        n["telegram_chat_id"] = cid
        log.debug("TELEGRAM_CHAT_ID overridden from env")
    g = cfg.setdefault("gsheets", {})
    if sid := os.environ.get("GSHEET_ID"):
        g["sheet_id"] = sid
        log.debug("GSHEET_ID overridden from env")
    if gc := os.environ.get("GSHEET_CREDENTIALS"):
        g["credentials_path"] = gc
        log.debug("GSHEET_CREDENTIALS overridden from env")
    return cfg


def load(path: str | Path = "configs/config.json") -> Config:
    p = Path(path)
    log.info("Loading config: %s", p)
    raw = json.loads(p.read_text(encoding="utf-8"))
    return Config.model_validate(_env_override(raw))
