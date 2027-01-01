"""Validated infrastructure and owner settings; importing never starts the bot."""

from __future__ import annotations

import math
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from .detector_config import FAMILIES, effective_parameters, preset, validate_parameters

FAST_TIMEFRAMES = ("1m", "3m")
BASE_TIMEFRAMES = ("5m", "15m")
TIMEFRAMES = FAST_TIMEFRAMES + BASE_TIMEFRAMES
SCAN_MARKETS = ("spot", "linear")
MAJOR_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT")
MAJOR_INSTRUMENTS = tuple(f"{market}/{symbol}" for market in ("spot", "linear") for symbol in MAJOR_SYMBOLS)
METADATA_REFRESH_SECONDS = 600
TICKER_REFRESH_SECONDS = 300
SOURCE_REFRESH_GRACE_SECONDS = 60
CLOSED_CANDLE_GRACE_MS = 30_000


class ConfigError(ValueError):
    """Messages name the invalid field and never echo its value."""


def number(value: Any, field: str, *, minimum: float = 0, integer: bool = False) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        result = float(value)
        if not math.isfinite(result) or result <= minimum:
            raise ValueError
        if integer and not result.is_integer():
            raise ValueError
        return result
    except (ValueError, TypeError, OverflowError) as exc:
        raise ConfigError(f"Invalid {field}") from exc


def normalize_pair(raw: str) -> str:
    pair = raw.strip().upper().replace("/", "")
    if not pair.endswith("USDT"):
        pair += "USDT"
    if not re.fullmatch(r"[A-Z0-9]{1,60}USDT", pair):
        raise ConfigError("Invalid instrument symbol")
    return pair


def instrument_key(raw: str, default_market: str = "spot") -> str:
    parts = raw.strip().split("/", 1)
    if len(parts) == 2 and parts[1].upper() == "USDT":
        market, symbol = default_market, raw
    else:
        market, symbol = parts if len(parts) == 2 else (default_market, parts[0])
    market = market.lower()
    if market not in ("spot", "linear"):
        raise ConfigError("Invalid instrument market")
    return f"{market}/{normalize_pair(symbol)}"


@dataclass(frozen=True)
class InstrumentProfile:
    timeframes: tuple[str, ...] | None = None
    price_move_min: float | None = None
    turnover_spike_min: float | None = None

    def __post_init__(self) -> None:
        if self.timeframes is not None and (
            not isinstance(self.timeframes, tuple)
            or any(tf not in TIMEFRAMES for tf in self.timeframes)
            or len(set(self.timeframes)) != len(self.timeframes)
        ):
            raise ConfigError("Invalid instrument timeframes")
        for field, minimum in (("price_move_min", 0), ("turnover_spike_min", 1)):
            value = getattr(self, field)
            if value is not None:
                object.__setattr__(self, field, number(value, field, minimum=minimum))

    @classmethod
    def from_payload(cls, value: Any) -> InstrumentProfile:
        if not isinstance(value, dict) or set(value) - set(cls.__dataclass_fields__):
            raise ConfigError("Invalid instrument profile")
        parsed = dict(value)
        timeframes = parsed.get("timeframes")
        if timeframes is not None:
            if not isinstance(timeframes, (list, tuple)):
                raise ConfigError("Invalid instrument timeframes")
            parsed["timeframes"] = tuple(timeframes)
        return cls(**parsed)


@dataclass(frozen=True)
class OwnerSettings:
    bybit_category: str = "spot"
    scan_markets: tuple[str, ...] = SCAN_MARKETS
    excluded_instruments: tuple[str, ...] = ()
    alert_universe_mode: str = "top"
    custom_pairs: tuple[str, ...] = ()
    watchlist: tuple[str, ...] = ()
    watchlist_multiplier: float = 0.75
    signal_timeframe: str = "5m"
    price_move_min: float = 2.0
    turnover_spike_min: float = 3.0
    liquidity_floor_24h: float = 1_000_000.0
    radar_poll_sec: int = 90
    cooldown_min: int = 10
    sma_periods: int = 12
    profile: str = "custom"
    detector_parameters: tuple[tuple[str, float], ...] = ()
    instrument_profiles: tuple[tuple[str, InstrumentProfile], ...] = ()
    active_detectors: tuple[str, ...] = FAMILIES
    alert_detectors: tuple[str, ...] = ("composite",)
    digest_interval_min: int = 60
    enrichment_enabled: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.instrument_profiles, tuple) or any(
            not isinstance(entry, tuple)
            or len(entry) != 2
            or not isinstance(entry[0], str)
            or instrument_key(entry[0]) != entry[0]
            or not isinstance(entry[1], InstrumentProfile)
            for entry in self.instrument_profiles
        ):
            raise ConfigError("Invalid instrument profile")
        if len(dict(self.instrument_profiles)) != len(self.instrument_profiles):
            raise ConfigError("Duplicate instrument profile")
        if self.bybit_category not in ("spot", "linear"):
            raise ConfigError("Invalid bybit_category")
        if self.scan_markets not in (SCAN_MARKETS, ("spot",), ("linear",)):
            raise ConfigError("Выберите Spot, Perpetual или оба рынка")
        if (
            not isinstance(self.excluded_instruments, tuple)
            or any(
                not isinstance(key, str) or instrument_key(key) != key for key in self.excluded_instruments
            )
            or len(set(self.excluded_instruments)) != len(self.excluded_instruments)
        ):
            raise ConfigError("Некорректный список исключений")
        if self.alert_universe_mode not in ("top", "custom"):
            raise ConfigError("Invalid alert_universe_mode")
        if self.signal_timeframe not in TIMEFRAMES:
            raise ConfigError("Invalid signal_timeframe")
        for key in ("price_move_min", "liquidity_floor_24h"):
            number(getattr(self, key), key)
        number(self.turnover_spike_min, "turnover_spike_min", minimum=1)
        for key in ("radar_poll_sec", "cooldown_min", "sma_periods"):
            number(getattr(self, key), key, minimum=1 if key == "sma_periods" else 0, integer=True)
        if not isinstance(self.custom_pairs, tuple) or any(
            not isinstance(x, str) or normalize_pair(x) != x for x in self.custom_pairs
        ):
            raise ConfigError("Invalid custom_pairs")
        if len(set(self.custom_pairs)) != len(self.custom_pairs):
            raise ConfigError("Duplicate custom_pairs")
        if not isinstance(self.watchlist, tuple) or any(
            not isinstance(x, str) or instrument_key(x) != x for x in self.watchlist
        ):
            raise ConfigError("Invalid watchlist")
        if len(set(self.watchlist)) != len(self.watchlist):
            raise ConfigError("Duplicate watchlist")
        number(self.watchlist_multiplier, "watchlist_multiplier")
        if self.profile not in ("custom", "normal", "conservative", "sensitive"):
            raise ConfigError("Invalid sensitivity profile")
        if not isinstance(self.detector_parameters, tuple) or any(
            not isinstance(p, tuple) for p in self.detector_parameters
        ):
            raise ConfigError("Invalid immutable detector parameters")
        try:
            validate_parameters(self.detector_parameters)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        if self.profile != "custom" and dict(self.detector_parameters) != dict(preset(self.profile)):
            raise ConfigError("Profile parameters do not match preset")
        for key in ("active_detectors", "alert_detectors"):
            selection = getattr(self, key)
            if (
                not isinstance(selection, tuple)
                or any(not isinstance(x, str) or x not in FAMILIES for x in selection)
                or len(set(selection)) != len(selection)
            ):
                raise ConfigError("Invalid " + key)
        number(self.digest_interval_min, "digest_interval_min", integer=True)
        if type(self.enrichment_enabled) is not bool:
            raise ConfigError("Invalid enrichment_enabled")

    def instruments(self) -> tuple[str, ...]:
        return self.watchlist or tuple(instrument_key(x, self.bybit_category) for x in self.custom_pairs)

    def scans(self, instrument: str) -> bool:
        return (
            instrument.split("/", 1)[0] in self.scan_markets and instrument not in self.excluded_instruments
        )

    def can_configure_instrument(self, instrument: str) -> bool:
        return instrument in MAJOR_INSTRUMENTS or instrument in self.instruments()

    def instrument_profile(self, instrument: str) -> InstrumentProfile | None:
        if not self.can_configure_instrument(instrument):
            return None
        for key, profile in self.instrument_profiles:
            if instrument == key:
                return profile
        return None

    def instrument_timeframes(self, instrument: str) -> tuple[str, ...]:
        profile = self.instrument_profile(instrument)
        return profile.timeframes if profile is not None and profile.timeframes is not None else TIMEFRAMES

    def fast_timeframes(self, instrument: str) -> tuple[str, ...]:
        return tuple(tf for tf in self.instrument_timeframes(instrument) if tf in FAST_TIMEFRAMES)

    def with_instrument_profile(self, instrument: str, profile: InstrumentProfile) -> OwnerSettings:
        if not self.can_configure_instrument(instrument):
            raise ConfigError("Настройки доступны для основных и закреплённых инструментов")
        configured = dict(self.instrument_profiles)
        if profile == InstrumentProfile():
            configured.pop(instrument, None)
        else:
            configured[instrument] = profile
        return self.changed(
            instrument_profiles=tuple((key, asdict(value)) for key, value in sorted(configured.items()))
        )

    def payload(self) -> dict[str, Any]:
        values = asdict(self)
        if self.scan_markets == SCAN_MARKETS:
            values.pop("scan_markets")
        if not self.excluded_instruments:
            values.pop("excluded_instruments")
        if not self.instrument_profiles:
            values.pop("instrument_profiles")
        return values

    @classmethod
    def from_payload(cls, values: Mapping[str, Any]) -> OwnerSettings:
        if not isinstance(values, dict):
            raise ConfigError("Invalid owner settings")
        fields = cls.__dataclass_fields__
        if set(values) - set(fields):
            raise ConfigError("Unknown owner settings field")
        parsed = dict(values)
        for key in (
            "custom_pairs",
            "watchlist",
            "active_detectors",
            "alert_detectors",
            "scan_markets",
            "excluded_instruments",
        ):
            if key in parsed:
                if not isinstance(parsed[key], (list, tuple)):
                    raise ConfigError(f"Invalid {key}")
                parsed[key] = tuple(parsed[key])
        if "instrument_profiles" in parsed:
            profiles = parsed["instrument_profiles"]
            if not isinstance(profiles, (list, tuple)) or any(
                not isinstance(entry, (list, tuple)) or len(entry) != 2 for entry in profiles
            ):
                raise ConfigError("Invalid instrument profiles")
            parsed["instrument_profiles"] = tuple(
                (key, InstrumentProfile.from_payload(profile)) for key, profile in profiles
            )
        if "detector_parameters" in parsed:
            try:
                parsed["detector_parameters"] = validate_parameters(parsed["detector_parameters"])
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
        for key in (
            "radar_poll_sec",
            "cooldown_min",
            "sma_periods",
            "digest_interval_min",
        ):
            if key in parsed:
                parsed[key] = int(number(parsed[key], key, integer=True))
        for key in ("price_move_min", "turnover_spike_min", "liquidity_floor_24h", "watchlist_multiplier"):
            if key in parsed:
                parsed[key] = number(parsed[key], key)
        return cls(**parsed)

    @classmethod
    def from_stored(cls, values: Mapping[str, Any]) -> OwnerSettings:
        if not isinstance(values, dict):
            raise ConfigError("Invalid stored settings")
        return cls.from_payload({k: v for k, v in values.items() if k not in ARCHIVE_SETTINGS})

    def changed(self, **changes: Any) -> OwnerSettings:
        if self.detector_parameters and "detector_parameters" not in changes:
            parameters = dict(self.detector_parameters)
            if "price_move_min" in changes:
                parameters.update({f"price_{tf}": changes["price_move_min"] for tf in TIMEFRAMES})
            if "turnover_spike_min" in changes:
                parameters["turnover_ratio"] = changes["turnover_spike_min"]
            if "sma_periods" in changes:
                parameters["turnover_lookback"] = changes["sma_periods"]
            if any(k in changes for k in ("price_move_min", "turnover_spike_min", "sma_periods")):
                changes.update(profile="custom", detector_parameters=tuple(parameters.items()))
        working = {k: v for k, v in self.payload().items() if k not in ARCHIVE_SETTINGS}
        return OwnerSettings.from_payload({**working, **changes})

    def with_profile(self, name: str) -> OwnerSettings:
        try:
            values = preset(name)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        return self.changed(profile=name, detector_parameters=values)

    def with_parameter(self, key: str, value: Any) -> OwnerSettings:
        parameters = effective_parameters(self)
        parameters[key] = value
        return self.changed(profile="custom", detector_parameters=tuple(parameters.items()))

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> OwnerSettings:
        defaults = cls().payload()
        for field, key in (
            ("bybit_category", "BYBIT_CATEGORY"),
            ("signal_timeframe", "SIGNAL_TIMEFRAME"),
            ("price_move_min", "PRICE_MOVE_MIN"),
            ("turnover_spike_min", "TURNOVER_SPIKE_MIN"),
            ("liquidity_floor_24h", "LIQUIDITY_FLOOR_24H"),
            ("radar_poll_sec", "RADAR_POLL_SEC"),
            ("cooldown_min", "COOLDOWN_MIN"),
            ("sma_periods", "SMA_PERIODS"),
        ):
            if key in env:
                defaults[field] = env[key]
        return cls.from_payload(defaults)


ARCHIVE_SETTINGS = frozenset(("outcome_horizons", "detail_retention_days", "candle_retention_days"))


@dataclass(frozen=True)
class ArchivedOwnerSettings(OwnerSettings):
    """Decode schema-2 metadata for the offline reader."""

    outcome_horizons: tuple[int, ...] = (5, 15, 30, 60)
    detail_retention_days: int = 30
    candle_retention_days: int = 3

    @classmethod
    def decode(cls, raw: dict[str, Any]) -> ArchivedOwnerSettings:
        working = OwnerSettings.from_stored(raw)
        horizons = raw.get("outcome_horizons", (5, 15, 30, 60))
        if (
            not isinstance(horizons, (list, tuple))
            or not horizons
            or any(type(h) is not int or h <= 0 for h in horizons)
        ):
            raise ConfigError("Invalid archived outcome horizons")
        return cls(
            **vars(working),
            outcome_horizons=tuple(horizons),
            detail_retention_days=int(
                number(raw.get("detail_retention_days", 30), "detail_retention_days", integer=True)
            ),
            candle_retention_days=int(
                number(raw.get("candle_retention_days", 3), "candle_retention_days", integer=True)
            ),
        )


def validated_owner_settings(raw: dict[str, Any], schema: int) -> OwnerSettings:
    """Retain archived parameters when verifying the identity of an older backup."""
    if schema == 2 or ARCHIVE_SETTINGS.intersection(raw):
        return ArchivedOwnerSettings.decode(raw)
    return OwnerSettings.from_payload(raw)


@dataclass(frozen=True)
class Infrastructure:
    owner_id: int
    delivery_chat_id: int
    expected_bot_id: int
    bot_token: str
    database: Path
    legacy_state: Path
    engine_interval: int
    defaults: OwnerSettings
    source_revision: str
    additional_owner_id: int | None = None

    @property
    def owner_chat_ids(self) -> tuple[int, ...]:
        if self.additional_owner_id is None or self.additional_owner_id == self.owner_id:
            return (self.owner_id,)
        return (self.owner_id, self.additional_owner_id)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Infrastructure:
        env = os.environ if env is None else env
        owner = int(number(env.get("OWNER_USER_ID"), "OWNER_USER_ID", integer=True))
        chat = int(number(env.get("DELIVERY_CHAT_ID", str(owner)), "DELIVERY_CHAT_ID", integer=True))
        if chat != owner:
            raise ConfigError("DELIVERY_CHAT_ID must be the owner's private chat")
        token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not re.fullmatch(r"[1-9][0-9]+:[A-Za-z0-9_-]{20,}", token):
            raise ConfigError("Invalid TELEGRAM_BOT_TOKEN")
        expected = int(number(env.get("EXPECTED_BOT_ID"), "EXPECTED_BOT_ID", integer=True))
        if int(token.split(":", 1)[0]) != expected:
            raise ConfigError("TELEGRAM_BOT_TOKEN bot identity mismatch")
        additional = env.get("ADDITIONAL_OWNER_USER_ID", "").strip()
        if additional and re.fullmatch(r"[1-9][0-9]{0,15}", additional) is None:
            raise ConfigError("Invalid ADDITIONAL_OWNER_USER_ID")
        legacy = Path(env.get("STATE_FILE", "/data/state_crypto_watcher.json"))
        revision = env.get("SOURCE_REVISION", "UNSET")
        if revision != "UNSET" and not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ConfigError("Invalid SOURCE_REVISION")
        return cls(
            owner_id=owner,
            delivery_chat_id=chat,
            expected_bot_id=expected,
            bot_token=token,
            database=Path(env.get("DATABASE_FILE", str(legacy.with_name("cryptowatcher.sqlite3")))),
            legacy_state=legacy,
            engine_interval=int(
                number(env.get("ENGINE_INTERVAL_SEC", "60"), "ENGINE_INTERVAL_SEC", integer=True)
            ),
            defaults=OwnerSettings.from_env(env),
            source_revision=revision,
            additional_owner_id=int(additional) if additional else None,
        )


def authorized(update: Any, infrastructure: Infrastructure) -> bool:
    """No state read or write precedes this shared command/callback guard."""
    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    return bool(
        user
        and chat
        and infrastructure.delivery_chat_id == infrastructure.owner_id
        and user.id in infrastructure.owner_chat_ids
        and chat.id == user.id
        and chat.type == "private"
    )
