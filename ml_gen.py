#!/usr/bin/env python3
"""
ML Gen — Synthetic metrics generator for TrackMe ML Outlier Detection testing.

Generates realistic time-series data (dcount_hosts, events_count) with seasonality
patterns for multiple entities, sending them to Splunk via HEC.

Entities can run in normal mode (baseline), lower_outlier mode (dip), or
upper_outlier mode (spike) to test outlier detection thresholds.

One short-burst entity keeps that steady seasonal baseline except for a
single historical spike, so a short-lived burst can inflate an upper bound.
An optional live burst can be placed at an absolute UTC time for a one-off
detection check. It stays off unless SHORT_BURST_LIVE_AT is set.

Each container run gets a unique instance_id, so restarting the container
creates a fresh instance that can be tracked independently in TrackMe.
"""

import hashlib
import json
import logging
import math
import os
import random
import signal
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

__author__ = "TrackMe Limited"
__copyright__ = "Copyright 2026, TrackMe Limited, U.K."
__credits__ = ["Guilhem Marchand"]
__license__ = "TrackMe Limited, all rights reserved"
__maintainer__ = "TrackMe Limited, U.K."
__email__ = "support@trackme-solutions.com"
__status__ = "PRODUCTION"

# Load version from version.json
_version_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "version.json")
try:
    with open(_version_file) as _vf:
        __version__ = json.load(_vf).get("version", "0.0.0")
except (FileNotFoundError, json.JSONDecodeError):
    __version__ = "0.0.0"

# ---------------------------------------------------------------------------
# Configuration from environment
# ---------------------------------------------------------------------------


def load_config() -> dict:
    """Load configuration from environment variables."""
    config = {
        "hec_url": os.environ.get("SPLUNK_HEC_URL", "https://localhost:8088"),
        "hec_token": os.environ.get("SPLUNK_HEC_TOKEN", ""),
        "index": os.environ.get("SPLUNK_INDEX", "mlgen"),
        "sourcetype": os.environ.get("SPLUNK_SOURCETYPE", "_json"),
        # Backfill settings
        "backfill_days": int(os.environ.get("BACKFILL_DAYS", "90")),
        # Entity counts by behavior (seasonal — follow day/hour patterns)
        "num_normal": int(os.environ.get("NUM_NORMAL", "5")),
        "num_lower_outlier": int(os.environ.get("NUM_LOWER_OUTLIER", "1")),
        "num_upper_outlier": int(os.environ.get("NUM_UPPER_OUTLIER", "1")),
        # Flat entities (no seasonality — steady IT ops / metrics collection)
        "num_flat_normal": int(os.environ.get("NUM_FLAT_NORMAL", "1")),
        "num_flat_lower_outlier": int(os.environ.get("NUM_FLAT_LOWER_OUTLIER", "1")),
        # Behavior-change entities (progressive ramp-up then baseline shift)
        "num_behavior_change": int(os.environ.get("NUM_BEHAVIOR_CHANGE", "1")),
        # Short-burst entity: one historical spike on a steady seasonal baseline.
        # The spike stays in the past relative to generation time, then the
        # series returns to normal and stays there.
        "num_short_burst": int(os.environ.get("NUM_SHORT_BURST", "1")),
        "short_burst_offset_days": int(os.environ.get("SHORT_BURST_OFFSET_DAYS", "37")),
        "short_burst_duration_hours": int(
            os.environ.get("SHORT_BURST_DURATION_HOURS", "24")
        ),
        "short_burst_ramp_hours": int(os.environ.get("SHORT_BURST_RAMP_HOURS", "2")),
        "short_burst_multiplier": float(os.environ.get("SHORT_BURST_MULTIPLIER", "5")),
        # Optional one-off live burst. Empty SHORT_BURST_LIVE_AT leaves the
        # historical spike as the only excursion. The timestamp is the start
        # of the window; ramps are the historical SHORT_BURST_RAMP_HOURS.
        "short_burst_live_at": os.environ.get("SHORT_BURST_LIVE_AT", "").strip(),
        "short_burst_live_start": None,
        "short_burst_live_duration_hours": int(
            os.environ.get("SHORT_BURST_LIVE_DURATION_HOURS", "24")
        ),
        "short_burst_live_multiplier": float(
            os.environ.get("SHORT_BURST_LIVE_MULTIPLIER", "5")
        ),
        # Outlier variation percentage (applied as +/- to baseline)
        "variation_pct": int(os.environ.get("VARIATION_PCT", "75")),
        # Anomaly cycling: comma-separated hours for anomaly and normal durations
        "anomaly_durations": [
            int(h) for h in os.environ.get("ANOMALY_DURATIONS", "12,24,48").split(",")
        ],
        "normal_durations": [
            int(h) for h in os.environ.get("NORMAL_DURATIONS", "48,72,96,168").split(",")
        ],
        # Generation settings
        "generation_interval": int(os.environ.get("GENERATION_INTERVAL", "60")),
        "backfill_interval": int(os.environ.get("BACKFILL_INTERVAL", "60")),
        "hec_batch_size": int(os.environ.get("HEC_BATCH_SIZE", "1000")),
        # Seasonality mode: curve | stdev
        "seasonality_mode": os.environ.get("SEASONALITY_MODE", "curve").lower(),
        # Entity naming fallback prefix (used when more entities than catalog entries)
        "entity_prefix": os.environ.get("ENTITY_PREFIX", "custom"),
        # Logging
        "log_level": os.environ.get("LOG_LEVEL", "INFO").upper(),
        "ssl_verify": os.environ.get("SSL_VERIFY", "false").lower() in ("true", "1", "yes"),
        "dry_run": os.environ.get("DRY_RUN", "false").lower() in ("true", "1", "yes"),
        # Instance ID: if set, use this value; if empty, generate a new UUID per run
        "instance_id": os.environ.get("INSTANCE_ID", "").strip(),
        # Disable all anomalies: override all outlier behaviors to normal
        "disable_all_anomalies": os.environ.get("DISABLE_ALL_ANOMALIES", "0") in ("1", "true", "yes"),
        # Entities exempt from DISABLE_ALL_ANOMALIES: comma-separated list of refs
        # that keep generating anomalies even when all anomalies are disabled
        "keep_anomalies_entities": [
            ref.strip()
            for ref in os.environ.get("KEEP_ANOMALIES_ENTITIES", "").split(",")
            if ref.strip()
        ],
        # Full-versus-incremental paired qualification scenario (default-on)
        "qualification_profile": (
            os.environ.get("QUALIFICATION_PROFILE", "incremental_ab").strip().lower()
            or "incremental_ab"
        ),
        "qualification_seed": int(os.environ.get("QUALIFICATION_SEED", "42")),
        "qualification_window_minutes": int(
            os.environ.get("QUALIFICATION_WINDOW_MINUTES", "1440")
        ),
        "qualification_warmup_minutes": int(
            os.environ.get("QUALIFICATION_WARMUP_MINUTES", "10")
        ),
        "qualification_new_regime_minutes": int(
            os.environ.get("QUALIFICATION_NEW_REGIME_MINUTES", "1500")
        ),
        "qualification_return_minutes": int(
            os.environ.get("QUALIFICATION_RETURN_MINUTES", "180")
        ),
        "qualification_regime_a_pct": int(
            os.environ.get("QUALIFICATION_REGIME_A_PCT", "100")
        ),
        "qualification_regime_b_pct": int(
            os.environ.get("QUALIFICATION_REGIME_B_PCT", "140")
        ),
        "qualification_noise_pct": int(
            os.environ.get("QUALIFICATION_NOISE_PCT", "2")
        ),
        "qualification_start_time": os.environ.get(
            "QUALIFICATION_START_TIME", ""
        ).strip(),
    }

    if not config["hec_token"] and not config["dry_run"]:
        print(
            "ERROR: SPLUNK_HEC_TOKEN is required (or set DRY_RUN=true).",
            file=sys.stderr,
        )
        sys.exit(1)

    return config


def validate_config(config: dict):
    """Validate related configuration values before generation starts."""
    count = config["num_short_burst"]
    if count < 0:
        raise ValueError("NUM_SHORT_BURST must be zero or greater")

    # Parsed once so every short-burst entity shares one UTC instant. Left
    # as None when the live burst is disabled, which is the default.
    live_at = config["short_burst_live_at"]
    live_start = None
    if live_at:
        live_start = parse_utc_datetime(live_at, "SHORT_BURST_LIVE_AT")
        live_duration = config["short_burst_live_duration_hours"]
        live_multiplier = config["short_burst_live_multiplier"]
        ramp_hours = config["short_burst_ramp_hours"]
        if live_duration <= 0:
            raise ValueError(
                "SHORT_BURST_LIVE_DURATION_HOURS must be greater than zero"
            )
        if live_multiplier <= 1:
            raise ValueError(
                "SHORT_BURST_LIVE_MULTIPLIER must be greater than 1"
            )
        if ramp_hours < 0:
            raise ValueError("SHORT_BURST_RAMP_HOURS must be zero or greater")
        if ramp_hours * 2 > live_duration:
            raise ValueError(
                "SHORT_BURST_RAMP_HOURS must fit twice inside "
                "SHORT_BURST_LIVE_DURATION_HOURS"
            )
        if count == 0:
            raise ValueError(
                "SHORT_BURST_LIVE_AT requires NUM_SHORT_BURST to be greater "
                "than zero"
            )
    config["short_burst_live_start"] = live_start

    if count > 0:
        offset_days = config["short_burst_offset_days"]
        duration_hours = config["short_burst_duration_hours"]
        ramp_hours = config["short_burst_ramp_hours"]
        multiplier = config["short_burst_multiplier"]
        if offset_days <= 0:
            raise ValueError("SHORT_BURST_OFFSET_DAYS must be greater than zero")
        if duration_hours <= 0:
            raise ValueError("SHORT_BURST_DURATION_HOURS must be greater than zero")
        if ramp_hours < 0:
            raise ValueError("SHORT_BURST_RAMP_HOURS must be zero or greater")
        if ramp_hours * 2 > duration_hours:
            raise ValueError(
                "SHORT_BURST_RAMP_HOURS must fit twice inside "
                "SHORT_BURST_DURATION_HOURS"
            )
        if multiplier <= 1:
            raise ValueError("SHORT_BURST_MULTIPLIER must be greater than 1")
        # The whole pulse has to sit in the past and inside backfill. A 60-day
        # floor keeps the default spike inside a typical training window;
        # BACKFILL_DAYS defaults to 90.
        if config["backfill_days"] < 60:
            raise ValueError(
                "BACKFILL_DAYS must be at least 60 when NUM_SHORT_BURST is "
                "enabled so the spike lands inside the model training window"
            )
        half_days = duration_hours / 48.0
        earliest_days_ago = offset_days + half_days
        if earliest_days_ago > config["backfill_days"]:
            raise ValueError(
                "BACKFILL_DAYS must extend past the short burst "
                f"(it starts {earliest_days_ago:.2f} days before generation time)"
            )
        if offset_days <= half_days:
            raise ValueError(
                "SHORT_BURST_OFFSET_DAYS must keep the whole burst in the past"
            )

    profile = config["qualification_profile"]
    if profile == "off":
        config["qualification_profile"] = ""
        profile = ""
    if profile not in ("", "incremental_ab"):
        raise ValueError(
            "QUALIFICATION_PROFILE must be empty, off, or incremental_ab"
        )
    if not profile:
        return

    positive_values = (
        "qualification_window_minutes",
        "qualification_warmup_minutes",
        "qualification_new_regime_minutes",
        "qualification_return_minutes",
        "qualification_regime_a_pct",
        "qualification_regime_b_pct",
    )
    for key in positive_values:
        if config[key] <= 0:
            raise ValueError(f"{key.upper()} must be greater than zero")

    if not 0 <= config["qualification_noise_pct"] <= 25:
        raise ValueError("QUALIFICATION_NOISE_PCT must be between 0 and 25")
    if (
        config["qualification_new_regime_minutes"]
        <= config["qualification_window_minutes"]
    ):
        raise ValueError(
            "QUALIFICATION_NEW_REGIME_MINUTES must be greater than "
            "QUALIFICATION_WINDOW_MINUTES so a full model can forget regime A"
        )
    if config["qualification_start_time"]:
        parse_utc_datetime(config["qualification_start_time"])


def parse_utc_datetime(value: str, name: str = "QUALIFICATION_START_TIME") -> datetime:
    """Parse an ISO-8601 timestamp and normalize it to UTC."""
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def setup_logging(level: str):
    """Configure logging."""
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


# ---------------------------------------------------------------------------
# Entity profiles
# ---------------------------------------------------------------------------

# Each entity gets its own baseline ranges (randomized at startup) so that
# entities look distinct from each other in Splunk.

# Realistic entity names that look like real Splunk data sources (index:sourcetype)
# Each entity is paired with a baseline template for unique data profiles.
ENTITY_CATALOG = [
    # High-volume security feeds
    {"ref": "security:linux_secure", "dcount_hosts": (700, 800), "events_count": (5_000_000, 5_500_000)},
    {"ref": "security:WinEventLog:Security", "dcount_hosts": (800, 900), "events_count": (6_000_000, 6_500_000)},
    {"ref": "network:cisco:asa", "dcount_hosts": (350, 450), "events_count": (4_000_000, 4_500_000)},
    {"ref": "network:pan:traffic", "dcount_hosts": (250, 350), "events_count": (3_500_000, 4_000_000)},
    # Mid-volume infra feeds
    {"ref": "osnix:linux:audit", "dcount_hosts": (600, 700), "events_count": (4_500_000, 5_000_000)},
    {"ref": "web:access_combined", "dcount_hosts": (450, 550), "events_count": (3_000_000, 3_500_000)},
    {"ref": "infra:vmware:esxlog:hostd", "dcount_hosts": (150, 250), "events_count": (2_000_000, 2_500_000)},
    {"ref": "infra:syslog", "dcount_hosts": (550, 700), "events_count": (4_000_000, 4_500_000)},
    # Cloud & identity
    {"ref": "cloud:aws:cloudtrail", "dcount_hosts": (100, 200), "events_count": (2_500_000, 3_000_000)},
    {"ref": "cloud:mscs:azure:eventhub", "dcount_hosts": (200, 300), "events_count": (3_000_000, 3_500_000)},
    {"ref": "cloud:o365:management:activity", "dcount_hosts": (50, 120), "events_count": (1_500_000, 2_000_000)},
    {"ref": "identity:OktaIM2:log", "dcount_hosts": (30, 80), "events_count": (800_000, 1_200_000)},
    # Windows & endpoints
    {"ref": "wineventlog:WinEventLog:System", "dcount_hosts": (650, 750), "events_count": (4_500_000, 5_000_000)},
    {"ref": "wineventlog:WinEventLog:Application", "dcount_hosts": (500, 600), "events_count": (3_500_000, 4_000_000)},
    {"ref": "endpoint:XmlWinEventLog:Microsoft-Windows-Sysmon/Operational", "dcount_hosts": (400, 500), "events_count": (5_500_000, 6_000_000)},
    # Application & business
    {"ref": "applog:kafka:broker", "dcount_hosts": (20, 50), "events_count": (2_000_000, 2_500_000)},
    {"ref": "applog:docker:container:json", "dcount_hosts": (300, 400), "events_count": (3_000_000, 3_500_000)},
    {"ref": "database:oracle:audit", "dcount_hosts": (10, 30), "events_count": (500_000, 800_000)},
    {"ref": "proxy:zscalernss-web", "dcount_hosts": (200, 350), "events_count": (4_000_000, 4_500_000)},
    {"ref": "email:exchange:messagetracking", "dcount_hosts": (40, 80), "events_count": (1_000_000, 1_500_000)},
]

# Flat entities — IT ops / metrics collection with no seasonality.
# These represent infrastructure monitoring feeds that produce steady,
# near-constant volumes regardless of time of day or day of week.
# Narrow ranges = small natural variations (±5-10%).
FLAT_ENTITY_CATALOG = [
    {"ref": "metrics:collectd", "dcount_hosts": (480, 520), "events_count": (2_900_000, 3_100_000)},
    {"ref": "metrics:telegraf", "dcount_hosts": (380, 420), "events_count": (2_400_000, 2_600_000)},
    {"ref": "metrics:statsd", "dcount_hosts": (190, 210), "events_count": (1_400_000, 1_600_000)},
    {"ref": "metrics:prometheus:node_exporter", "dcount_hosts": (570, 630), "events_count": (3_800_000, 4_200_000)},
    {"ref": "metrics:splunk:otel:collector", "dcount_hosts": (290, 310), "events_count": (1_900_000, 2_100_000)},
    {"ref": "itops:snmp:traps", "dcount_hosts": (140, 160), "events_count": (900_000, 1_100_000)},
    {"ref": "itops:nmon:performance", "dcount_hosts": (95, 105), "events_count": (600_000, 700_000)},
    {"ref": "itops:perfmon:metrics", "dcount_hosts": (240, 260), "events_count": (1_500_000, 1_700_000)},
]

# Day-of-week multipliers (relative to Monday baseline)
DAY_MULTIPLIERS = {
    "Monday": 1.0,
    "Tuesday": 0.92,
    "Wednesday": 0.88,
    "Thursday": 0.94,
    "Friday": 0.85,
    "Saturday": 0.70,
    "Sunday": 0.60,
}

# Anomaly cycling durations (in hours)
# Outlier entities pick random durations from these lists to simulate
# realistic incident lifecycles: anomaly happens, gets fixed, normal for
# a while, then another anomaly occurs.
DEFAULT_ANOMALY_DURATIONS = [12, 24, 48]          # How long an anomaly lasts
DEFAULT_NORMAL_DURATIONS = [48, 72, 96, 168]     # How long normal lasts between anomalies

# Short-cycle anomaly entities — specific entities with short anomaly bursts
# that repeat once per day (anomaly_hours + normal_hours ≈ 24h).
# These are useful for live demos where you want to see anomaly/recovery cycles
# within a single day. All start in anomaly immediately after backfill.
SHORT_CYCLE_ENTITIES = [
    {"ref": "web:access_combined", "anomaly_hours": 2, "behavior": "lower_outlier"},
    {"ref": "cloud:mscs:azure:eventhub", "anomaly_hours": 1, "behavior": "lower_outlier"},
    {"ref": "endpoint:XmlWinEventLog:Microsoft-Windows-Sysmon/Operational", "anomaly_hours": 4, "behavior": "lower_outlier"},
]

# Behavior-change entities — simulate progressive data onboarding followed by
# a baseline shift. The ML model trains on the full history (including the ramp)
# and then flags the recent elevated volume as anomalous, demonstrating the need
# for model retraining / adaptation.
#
# Timeline (relative to BACKFILL_DAYS):
#   Phase 1 — Ramp-up:  days 1 to (BACKFILL_DAYS - change_days)
#                        Volume grows linearly from ramp_start_pct% to 100%
#   Phase 2 — Shift:    last change_days of backfill + all of continuous mode
#                        Volume stays at shift_pct% of baseline (e.g., 130% = +30%)
#
BEHAVIOR_CHANGE_CATALOG = [
    {
        "ref": "cloud:gcp:pubsub:audit",
        "dcount_hosts": (80, 120),
        "events_count": (1_800_000, 2_200_000),
        "ramp_start_pct": 30,    # Start at 30% of baseline
        "change_days": 30,       # Last 30 days at elevated volume
        "shift_pct": 130,        # 130% = +30% increase after change
    },
]

# Short-burst entity — a steady seasonal baseline with one historical spike.
# The spike is centered SHORT_BURST_OFFSET_DAYS before generation time, lasts
# SHORT_BURST_DURATION_HOURS (cosine ramps on each side, plateau at
# SHORT_BURST_MULTIPLIER), then the series returns to normal and stays there.
# SHORT_BURST_LIVE_AT can add one more window at an absolute UTC start time,
# using the same ramps, for a detection-time check. Empty means no second spike.
# Narrow ranges keep the noise small on top of the usual day/hour seasonality.
# Timing comes from config so the same shape can be shifted without a new ref.
SHORT_BURST_CATALOG = [
    {
        "ref": "metrics:short_burst:bounds_inflation",
        "dcount_hosts": (490, 510),
        "events_count": (1_960_000, 2_040_000),
    },
]

# Default-on qualification pair. Both entities deliberately share a baseline and
# deterministic sample stream. Their only intended difference is the training
# mode selected for their TrackMe models.
QUALIFICATION_PAIR_CATALOG = [
    {
        "pair_id": "recurring_regime_01",
        "full_ref": "qualification:recurring-regime:full",
        "incremental_ref": "qualification:recurring-regime:incremental",
        "dcount_hosts": 500,
        "events_count": 2_000_000,
    },
]


class EntityProfile:
    """Represents a single entity with its own baseline and behavior."""

    def __init__(self, ref: str, behavior: str, baseline: dict, scale_factor: float,
                 flat: bool = False, short_cycle_hours: int | None = None,
                 behavior_change: dict | None = None,
                 qualification: dict | None = None,
                 short_burst: dict | None = None):
        self.ref = ref
        self.behavior = behavior  # "normal", "lower_outlier", "upper_outlier"
        self.baseline = baseline  # {"dcount_hosts": (lo, hi), "events_count": (lo, hi)}
        self.scale_factor = scale_factor  # Unique per-entity multiplier (0.8 - 1.2)
        self.flat = flat  # True = no seasonality (IT ops / metrics collection)

        # Behavior change: progressive ramp-up then baseline shift.
        # Dict with keys: ramp_start_pct, change_days, shift_pct, backfill_start
        # Set by main() after backfill timeline is known.
        self.behavior_change = behavior_change
        self.qualification = qualification

        # Short burst: one historical spike, then a steady baseline.
        # Dict with keys: offset_days, duration_hours, ramp_hours, multiplier,
        # reference_time, live. reference_time is set by main() at generation
        # start. live is None, or a second window {start, duration_hours,
        # ramp_hours, multiplier} opened at an absolute UTC time.
        self.short_burst = short_burst

        # Short-cycle anomaly: fixed anomaly duration (hours), normal = 24 - anomaly
        # When set, this entity uses its own durations instead of the global lists.
        self.short_cycle_hours = short_cycle_hours

        # Anomaly cycling state (only used for outlier entities in continuous mode)
        self.is_in_anomaly = False
        self.phase_end_time: datetime | None = None  # When the current phase ends

    def is_outlier(self) -> bool:
        """Whether this entity is configured as an outlier (lower or upper)."""
        return self.behavior in ("lower_outlier", "upper_outlier")

    def get_effective_behavior(self) -> str:
        """Return the current effective behavior, accounting for anomaly cycling.

        Outlier entities alternate between anomaly and normal phases.
        Normal entities always return 'normal'.
        """
        if not self.is_outlier():
            return "normal"
        return self.behavior if self.is_in_anomaly else "normal"

    def _get_anomaly_duration(self, rng: random.Random, anomaly_durations: list[int]) -> int:
        """Get anomaly duration in hours (short-cycle or from global list)."""
        if self.short_cycle_hours is not None:
            return self.short_cycle_hours
        return rng.choice(anomaly_durations)

    def _get_normal_duration(self, rng: random.Random, normal_durations: list[int]) -> int:
        """Get normal duration in hours (short-cycle: 24-anomaly, or from global list)."""
        if self.short_cycle_hours is not None:
            return 24 - self.short_cycle_hours
        return rng.choice(normal_durations)

    def maybe_transition(self, now: datetime, rng: random.Random, logger: logging.Logger,
                         anomaly_durations: list[int], normal_durations: list[int],
                         start_in_anomaly: bool = False):
        """Check if it's time to transition between anomaly and normal phases."""
        if not self.is_outlier():
            return

        cycle_tag = " [short-cycle]" if self.short_cycle_hours is not None else ""

        # First call — initialize the phase
        if self.phase_end_time is None:
            if start_in_anomaly:
                # Start directly in anomaly phase (no waiting)
                duration_hours = self._get_anomaly_duration(rng, anomaly_durations)
                self.is_in_anomaly = True
                self.phase_end_time = now + timedelta(hours=duration_hours)
                logger.info(
                    "  Entity %s: starting immediately in %s anomaly for %dh%s",
                    self.ref, self.behavior, duration_hours, cycle_tag,
                )
            else:
                # Start in normal phase, anomaly comes later
                initial_hours = self._get_normal_duration(rng, normal_durations)
                self.phase_end_time = now + timedelta(hours=initial_hours)
                self.is_in_anomaly = False
                logger.info(
                    "  Entity %s: starting in normal phase, first anomaly in %dh%s",
                    self.ref, initial_hours, cycle_tag,
                )
            return

        if now < self.phase_end_time:
            return  # Still in current phase

        # Time to transition
        if self.is_in_anomaly:
            # Anomaly → Normal (issue was "fixed")
            duration_hours = self._get_normal_duration(rng, normal_durations)
            self.is_in_anomaly = False
            self.phase_end_time = now + timedelta(hours=duration_hours)
            logger.info(
                "  Entity %s: anomaly resolved — back to normal for %dh%s",
                self.ref, duration_hours, cycle_tag,
            )
        else:
            # Normal → Anomaly (new incident)
            duration_hours = self._get_anomaly_duration(rng, anomaly_durations)
            self.is_in_anomaly = True
            self.phase_end_time = now + timedelta(hours=duration_hours)
            logger.info(
                "  Entity %s: new %s anomaly started — will last %dh%s",
                self.ref, self.behavior, duration_hours, cycle_tag,
            )


def build_entity_profiles(config: dict, rng: random.Random) -> list[EntityProfile]:
    """Build entity profiles with assigned behaviors.

    Entities are picked from ENTITY_CATALOG (seasonal) or FLAT_ENTITY_CATALOG
    (no seasonality). Short-cycle entities are matched by exact ref name and
    removed from the seasonal pool to avoid duplicates. If more entities are
    needed than available in a catalog, extras are generated with a prefix.
    """
    # Build short-cycle entity lookup (ref → config)
    short_cycle_refs = {sc["ref"]: sc for sc in SHORT_CYCLE_ENTITIES}

    # Separate short-cycle entries from the seasonal catalog
    seasonal_catalog = [e for e in ENTITY_CATALOG if e["ref"] not in short_cycle_refs]
    rng.shuffle(seasonal_catalog)
    flat_catalog = list(FLAT_ENTITY_CATALOG)
    rng.shuffle(flat_catalog)

    profiles = []

    # 1. Short-cycle entities (exact ref match, specific anomaly durations)
    for sc in SHORT_CYCLE_ENTITIES:
        # Find matching entry in the full catalog
        entry = next((e for e in ENTITY_CATALOG if e["ref"] == sc["ref"]), None)
        if entry is None:
            continue
        scale_factor = rng.uniform(0.8, 1.2)
        profile = EntityProfile(
            ref=entry["ref"],
            behavior=sc["behavior"],
            baseline={
                "dcount_hosts": entry["dcount_hosts"],
                "events_count": entry["events_count"],
            },
            scale_factor=scale_factor,
            short_cycle_hours=sc["anomaly_hours"],
        )
        profiles.append(profile)

    # 2. Seasonal entities (with day/hour patterns)
    def pick_from_catalog(catalog, idx, flat_flag):
        if idx < len(catalog):
            entry = catalog[idx]
            ref = entry["ref"]
            baseline = {
                "dcount_hosts": entry["dcount_hosts"],
                "events_count": entry["events_count"],
            }
        else:
            ref = f"{config['entity_prefix']}_{idx + 1:03d}"
            baseline = rng.choice([
                {"dcount_hosts": e["dcount_hosts"], "events_count": e["events_count"]}
                for e in catalog
            ])
        scale_factor = rng.uniform(0.8, 1.2)
        return EntityProfile(ref, "", baseline, scale_factor, flat=flat_flag)

    seasonal_idx = 0
    for behavior, count in [
        ("normal", config["num_normal"]),
        ("lower_outlier", config["num_lower_outlier"]),
        ("upper_outlier", config["num_upper_outlier"]),
    ]:
        for _ in range(count):
            profile = pick_from_catalog(seasonal_catalog, seasonal_idx, flat_flag=False)
            profile.behavior = behavior
            profiles.append(profile)
            seasonal_idx += 1

    # 3. Flat entities (no seasonality — IT ops / metrics collection)
    flat_idx = 0
    for behavior, count in [
        ("normal", config["num_flat_normal"]),
        ("lower_outlier", config["num_flat_lower_outlier"]),
    ]:
        for _ in range(count):
            profile = pick_from_catalog(flat_catalog, flat_idx, flat_flag=True)
            profile.behavior = behavior
            profiles.append(profile)
            flat_idx += 1

    # 4. Behavior-change entities (progressive ramp-up → baseline shift)
    bc_catalog = list(BEHAVIOR_CHANGE_CATALOG)
    for i in range(config["num_behavior_change"]):
        if i < len(bc_catalog):
            entry = bc_catalog[i]
            ref = entry["ref"]
            baseline = {
                "dcount_hosts": entry["dcount_hosts"],
                "events_count": entry["events_count"],
            }
            bc_config = {
                "ramp_start_pct": entry["ramp_start_pct"],
                "change_days": entry["change_days"],
                "shift_pct": entry["shift_pct"],
                # backfill_start and backfill_days are set later in main()
                # once the backfill timeline is known
                "backfill_start": None,
                "backfill_days": None,
            }
        else:
            ref = f"{config['entity_prefix']}_bc_{i + 1:03d}"
            baseline = {
                "dcount_hosts": (80, 120),
                "events_count": (1_800_000, 2_200_000),
            }
            bc_config = {
                "ramp_start_pct": 30,
                "change_days": 30,
                "shift_pct": 130,
                "backfill_start": None,
                "backfill_days": None,
            }
        scale_factor = rng.uniform(0.8, 1.2)
        profile = EntityProfile(
            ref=ref,
            behavior="normal",
            baseline=baseline,
            scale_factor=scale_factor,
            behavior_change=bc_config,
        )
        profiles.append(profile)

    # 5. Paired full-versus-incremental qualification entities
    if config["qualification_profile"] == "incremental_ab":
        noise = config["qualification_noise_pct"] / 100.0
        for pair in QUALIFICATION_PAIR_CATALOG:
            baseline = {
                "dcount_hosts": (
                    round(pair["dcount_hosts"] * (1 - noise)),
                    round(pair["dcount_hosts"] * (1 + noise)),
                ),
                "events_count": (
                    round(pair["events_count"] * (1 - noise)),
                    round(pair["events_count"] * (1 + noise)),
                ),
            }
            common = {
                "profile": "incremental_ab",
                "scenario": "recurring_regime",
                "seasonality": "daily_hour",
                "pair_id": pair["pair_id"],
                "seed": config["qualification_seed"],
                "window_minutes": config["qualification_window_minutes"],
                "warmup_minutes": config["qualification_warmup_minutes"],
                "new_regime_minutes": config["qualification_new_regime_minutes"],
                "return_minutes": config["qualification_return_minutes"],
                "regime_a_pct": config["qualification_regime_a_pct"],
                "regime_b_pct": config["qualification_regime_b_pct"],
                "start_time": None,
            }
            for role, ref_key in (
                ("full", "full_ref"),
                ("incremental", "incremental_ref"),
            ):
                qualification = dict(common)
                qualification["role"] = role
                profiles.append(
                    EntityProfile(
                        ref=pair[ref_key],
                        behavior="normal",
                        baseline=dict(baseline),
                        scale_factor=1.0,
                        flat=False,
                        qualification=qualification,
                    )
                )

    # 6. Short-burst entities (one historical spike, then a steady baseline).
    # Appended last so the shared backfill RNG for earlier entities is unchanged.
    # scale_factor stays 1 so the configured multiplier is the spike ratio.
    burst_catalog = list(SHORT_BURST_CATALOG)
    for i in range(config["num_short_burst"]):
        if i < len(burst_catalog):
            entry = burst_catalog[i]
            ref = entry["ref"]
            baseline = {
                "dcount_hosts": entry["dcount_hosts"],
                "events_count": entry["events_count"],
            }
        else:
            ref = f"{config['entity_prefix']}_short_burst_{i + 1:03d}"
            baseline = {
                "dcount_hosts": (490, 510),
                "events_count": (1_960_000, 2_040_000),
            }
        profiles.append(
            EntityProfile(
                ref=ref,
                behavior="normal",
                baseline=baseline,
                scale_factor=1.0,
                flat=False,
                short_burst={
                    "offset_days": config["short_burst_offset_days"],
                    "duration_hours": config["short_burst_duration_hours"],
                    "ramp_hours": config["short_burst_ramp_hours"],
                    "multiplier": config["short_burst_multiplier"],
                    # Anchored in main() once generation time is known.
                    "reference_time": None,
                    "live": live_burst_window(config),
                },
            )
        )

    return profiles


# ---------------------------------------------------------------------------
# Metric generation
# ---------------------------------------------------------------------------


def hourly_multiplier(hour: int, mode: str = "curve") -> float:
    """
    Returns a time-of-day multiplier.
    - curve: sine wave peaking at noon
    - stdev: Gaussian peaking at 18h
    """
    if mode == "curve":
        multiplier = 1 + 0.5 * math.sin((hour - 12) * math.pi / 12)
    else:  # stdev
        mean = 18
        std_dev = 1.5
        multiplier = math.exp(-((hour - mean) ** 2) / (2 * std_dev ** 2))
        # Normalize so peak = 1
        peak = 1.0
        multiplier = multiplier / peak

    return max(multiplier, 0.5)


def qualification_phase_at(
    dt: datetime,
    qualification: dict,
) -> tuple[str, str, float, int | None]:
    """Return phase, regime, multiplier, and elapsed minutes for a scenario."""
    start_time = qualification["start_time"]
    regime_a = qualification["regime_a_pct"] / 100.0
    regime_b = qualification["regime_b_pct"] / 100.0
    if start_time is None or dt < start_time:
        return "bootstrap", "A", regime_a, None

    elapsed_seconds = (dt - start_time).total_seconds()
    elapsed_minutes = int(elapsed_seconds // 60)
    warmup_end = qualification["warmup_minutes"] * 60
    new_regime_end = warmup_end + qualification["new_regime_minutes"] * 60
    return_end = new_regime_end + qualification["return_minutes"] * 60

    if elapsed_seconds < warmup_end:
        return "warmup", "A", regime_a, elapsed_minutes
    if elapsed_seconds < new_regime_end:
        return "new_regime", "B", regime_b, elapsed_minutes
    if elapsed_seconds < return_end:
        return "return_regime", "A", regime_a, elapsed_minutes
    return "complete", "A", regime_a, elapsed_minutes


def qualification_sample_rng(dt: datetime, qualification: dict) -> random.Random:
    """Build a stable RNG shared by both members of a qualification pair."""
    material = (
        f"{qualification['seed']}|{qualification['pair_id']}|{int(dt.timestamp())}"
    ).encode("utf-8")
    digest = hashlib.sha256(material).digest()
    return random.Random(int.from_bytes(digest[:8], byteorder="big"))


def initialize_qualification_timeline(
    config: dict,
    entities: list[EntityProfile],
    logger: logging.Logger,
    now: datetime | None = None,
):
    """Set one shared scenario start time after bootstrap data is ready."""
    qualification_entities = [e for e in entities if e.qualification is not None]
    if not qualification_entities:
        return

    if config["qualification_start_time"]:
        start_time = parse_utc_datetime(config["qualification_start_time"])
        source = "configured"
    else:
        start_time = now or datetime.now(timezone.utc)
        source = "generated"

    for entity in qualification_entities:
        entity.qualification["start_time"] = start_time

    logger.info(
        "QUALIFICATION timeline initialized: profile=incremental_ab "
        "start=%s (%s)",
        start_time.isoformat(),
        source,
    )
    if not config["qualification_start_time"] and config["instance_id"]:
        logger.warning(
            "QUALIFICATION_START_TIME is not set; recreating this fixed-instance "
            "generator will restart the qualification timeline"
        )


QUALIFICATION_CHECKPOINT_MESSAGES = {
    "bootstrap": "bootstrap history is being generated; do not compare models yet",
    "warmup": "bootstrap is ready; configure and train both native KV models",
    "new_regime": "regime B started; allow it to outlive the full-model window",
    "return_regime": (
        "regime A returned; retrain both models and compare retained memory"
    ),
    "complete": "comparison window completed; results are ready for review",
}


def log_qualification_checkpoints(
    entities: list[EntityProfile],
    dt: datetime,
    previous_phases: dict[str, str],
    logger: logging.Logger,
):
    """Log each qualification phase transition once per pair."""
    for entity in entities:
        qualification = entity.qualification
        if qualification is None:
            continue
        pair_id = qualification["pair_id"]
        phase, regime, _, _ = qualification_phase_at(dt, qualification)
        if previous_phases.get(pair_id) == phase:
            continue
        previous_phases[pair_id] = phase
        logger.info(
            "QUALIFICATION CHECKPOINT pair=%s phase=%s regime=%s — %s",
            pair_id,
            phase,
            regime,
            QUALIFICATION_CHECKPOINT_MESSAGES[phase],
        )


def live_burst_window(config: dict) -> dict | None:
    """Return the optional live window, or None when it is disabled.

    ``short_burst_live_start`` is set by ``validate_config``. The ramp width
    is the historical ``SHORT_BURST_RAMP_HOURS`` so both spikes share a shape.
    """
    start = config.get("short_burst_live_start")
    if start is None:
        return None
    return {
        "start": start,
        "duration_hours": config["short_burst_live_duration_hours"],
        "ramp_hours": config["short_burst_ramp_hours"],
        "multiplier": config["short_burst_live_multiplier"],
    }


def burst_ramp_progress(
    elapsed_hours: float,
    duration_hours: float,
    ramp_hours: float,
) -> float:
    """Cosine rise, plateau, and cosine fall across one burst window.

    Returns 0 at the opening edge and 1 on the plateau. ``ramp_hours`` of 0
    is a flat pulse. The caller owns the window bounds.
    """
    if ramp_hours <= 0:
        return 1.0
    if elapsed_hours <= ramp_hours:
        return 0.5 * (1.0 - math.cos(math.pi * elapsed_hours / ramp_hours))
    if elapsed_hours >= duration_hours - ramp_hours:
        remaining = duration_hours - elapsed_hours
        return 0.5 * (1.0 - math.cos(math.pi * remaining / ramp_hours))
    return 1.0


def burst_window_multiplier(
    dt: datetime,
    start: datetime,
    duration_hours: float,
    ramp_hours: float,
    peak: float,
) -> float:
    """Volume multiplier on ``[start, start + duration)``. 1 outside it."""
    end = start + timedelta(hours=duration_hours)
    if dt < start or dt >= end:
        return 1.0
    elapsed_hours = (dt - start).total_seconds() / 3600.0
    progress = burst_ramp_progress(elapsed_hours, duration_hours, ramp_hours)
    return 1.0 + (peak - 1.0) * progress


def short_burst_multiplier(dt: datetime, burst: dict) -> float:
    """Return the volume multiplier for the historical burst and any live one.

    The historical window is centered ``offset_days`` before ``reference_time``
    and lasts ``duration_hours``. Cosine ramps of ``ramp_hours`` on each side
    rise from 1 to ``multiplier`` and fall back to 1. An optional ``live``
    window uses that same ramp and opens at its absolute ``start``. Where the
    windows overlap, the higher multiplier is used so the spikes do not stack.
    Every other timestamp returns 1.
    """
    reference = burst["reference_time"]
    if reference is None:
        raise ValueError("short burst reference_time is not initialized")

    duration_hours = float(burst["duration_hours"])
    ramp_hours = float(burst["ramp_hours"])
    peak = float(burst["multiplier"])
    center = reference - timedelta(days=burst["offset_days"])
    half = timedelta(hours=duration_hours) / 2
    historical = burst_window_multiplier(
        dt,
        center - half,
        duration_hours,
        ramp_hours,
        peak,
    )
    live = burst.get("live")
    if not live:
        return historical
    live_multiplier = burst_window_multiplier(
        dt,
        live["start"],
        float(live["duration_hours"]),
        float(live["ramp_hours"]),
        float(live["multiplier"]),
    )
    return max(historical, live_multiplier)


def initialize_short_burst_timeline(
    entities: list[EntityProfile],
    reference_time: datetime,
):
    """Anchor each short burst to generation time so the spike stays in the past."""
    for entity in entities:
        if entity.short_burst is not None:
            entity.short_burst["reference_time"] = reference_time


def log_short_burst_plan(
    entity: EntityProfile,
    config: dict,
    reference_time: datetime,
    logger: logging.Logger,
):
    """Log the historical spike and, when set, the one-off live window."""
    sb = entity.short_burst
    center = sb["reference_time"] - timedelta(days=sb["offset_days"])
    logger.info(
        "    %s: peak %.4gx, %dh wide (%dh ramps each side), "
        "centered %s (%d days before generation)",
        entity.ref,
        sb["multiplier"],
        sb["duration_hours"],
        sb["ramp_hours"],
        center.strftime("%Y-%m-%d %H:%M UTC"),
        sb["offset_days"],
    )
    live = sb.get("live")
    if not live:
        return

    duration_hours = float(live["duration_hours"])
    start = live["start"]
    end = start + timedelta(hours=duration_hours)
    logger.info(
        "    %s live burst: peak %.4gx, %dh wide (%dh ramps each side), "
        "from %s until %s",
        entity.ref,
        live["multiplier"],
        live["duration_hours"],
        live["ramp_hours"],
        start.strftime("%Y-%m-%d %H:%M UTC"),
        end.strftime("%Y-%m-%d %H:%M UTC"),
    )
    half = timedelta(hours=float(sb["duration_hours"])) / 2
    historical_start = center - half
    historical_end = center + half
    if start < historical_end and end > historical_start:
        logger.warning(
            "    %s live burst overlaps the historical spike; "
            "the higher multiplier is used",
            entity.ref,
        )
    backfill_start = reference_time - timedelta(days=config["backfill_days"])
    if end <= backfill_start:
        logger.warning(
            "    %s live burst ends before backfill starts, so it will not be written",
            entity.ref,
        )
    elif config["instance_id"] and end <= reference_time:
        logger.warning(
            "    %s live burst is already over and INSTANCE_ID skips backfill, "
            "so it will not be written",
            entity.ref,
        )
    elif config["instance_id"] and start < reference_time:
        logger.warning(
            "    %s live burst started before this run and INSTANCE_ID skips "
            "backfill, so only the part still ahead is written",
            entity.ref,
        )


def generate_metric(
    dt: datetime,
    entity: EntityProfile,
    variation_pct: int,
    instance_id: str,
    seasonality_mode: str,
    rng: random.Random,
) -> dict:
    """Generate a single metric data point for an entity at a given time."""
    weekday = dt.strftime("%A")
    hour = dt.hour

    # Base ranges from entity profile
    dcount_lo, dcount_hi = entity.baseline["dcount_hosts"]
    events_lo, events_hi = entity.baseline["events_count"]
    sample_rng = rng
    qualification_metadata = None

    # Apply entity-unique scale factor
    dcount_lo = int(dcount_lo * entity.scale_factor)
    dcount_hi = int(dcount_hi * entity.scale_factor)
    events_lo = int(events_lo * entity.scale_factor)
    events_hi = int(events_hi * entity.scale_factor)

    # Apply the paired qualification regime. A stable per-sample RNG makes
    # both entities exactly equal at a given timestamp regardless of iteration
    # order; only their refs and intended TrackMe modes differ.
    if entity.qualification is not None:
        phase, regime, regime_mult, elapsed_minutes = qualification_phase_at(
            dt, entity.qualification
        )
        dcount_lo = int(dcount_lo * regime_mult)
        dcount_hi = int(dcount_hi * regime_mult)
        events_lo = int(events_lo * regime_mult)
        events_hi = int(events_hi * regime_mult)
        sample_rng = qualification_sample_rng(dt, entity.qualification)
        qualification_metadata = {
            "qualification_profile": entity.qualification["profile"],
            "qualification_scenario": entity.qualification["scenario"],
            "qualification_seasonality": entity.qualification["seasonality"],
            "qualification_pair": entity.qualification["pair_id"],
            "qualification_trackme_mode": entity.qualification["role"],
            "qualification_phase": phase,
            "qualification_regime": regime,
            "qualification_elapsed_minutes": elapsed_minutes,
        }

    # Apply behavior-change time-dependent multiplier
    # Simulates progressive data onboarding → baseline shift
    if entity.behavior_change is not None:
        bc = entity.behavior_change
        backfill_start = bc["backfill_start"]
        backfill_days = bc["backfill_days"]
        change_days = bc["change_days"]
        ramp_start_pct = bc["ramp_start_pct"]
        shift_pct = bc["shift_pct"]

        days_elapsed = (dt - backfill_start).total_seconds() / 86400.0
        ramp_end_day = backfill_days - change_days  # Day when ramp ends and shift begins

        if days_elapsed < 0:
            # Before backfill start (shouldn't happen)
            bc_mult = ramp_start_pct / 100.0
        elif days_elapsed < ramp_end_day:
            # Phase 1: Ramp-up — linear interpolation from ramp_start_pct to 100%
            progress = days_elapsed / ramp_end_day
            bc_mult = (ramp_start_pct + progress * (100 - ramp_start_pct)) / 100.0
        else:
            # Phase 2: Shift — elevated baseline
            bc_mult = shift_pct / 100.0

        dcount_lo = int(dcount_lo * bc_mult)
        dcount_hi = int(dcount_hi * bc_mult)
        events_lo = int(events_lo * bc_mult)
        events_hi = int(events_hi * bc_mult)

    # One historical spike on an otherwise steady baseline, plus an optional
    # live window. Applied whenever the timestamp falls in a window, including
    # backfill. Outside both windows the multiplier is 1.
    if entity.short_burst is not None:
        burst_mult = short_burst_multiplier(dt, entity.short_burst)
        dcount_lo = int(dcount_lo * burst_mult)
        dcount_hi = int(dcount_hi * burst_mult)
        events_lo = int(events_lo * burst_mult)
        events_hi = int(events_hi * burst_mult)

    # Apply seasonality (skipped for flat entities like IT ops metrics).
    # Qualification entities use daily hour-of-day seasonality without a
    # weekday multiplier, matching TrackMe time_factor=%H exactly.
    if not entity.flat:
        # Day-of-week seasonality
        day_mult = (
            1.0
            if entity.qualification is not None
            else DAY_MULTIPLIERS.get(weekday, 1.0)
        )
        dcount_lo = int(dcount_lo * day_mult)
        dcount_hi = int(dcount_hi * day_mult)
        events_lo = int(events_lo * day_mult)
        events_hi = int(events_hi * day_mult)

    # Apply variation based on current effective behavior
    # (outlier entities cycle between anomaly and normal phases)
    effective_behavior = entity.get_effective_behavior()
    effective_variation = 0
    if effective_behavior == "lower_outlier":
        effective_variation = -abs(variation_pct)
    elif effective_behavior == "upper_outlier":
        effective_variation = abs(variation_pct)

    if effective_variation != 0:
        factor = 1 + effective_variation / 100.0
        dcount_lo = int(dcount_lo * factor)
        dcount_hi = int(dcount_hi * factor)
        events_lo = int(events_lo * factor)
        events_hi = int(events_hi * factor)

    # Apply hour-of-day multiplier (skipped for flat entities)
    if not entity.flat:
        h_mult = hourly_multiplier(hour, mode=seasonality_mode)
        dcount_lo = int(dcount_lo * h_mult)
        dcount_hi = int(dcount_hi * h_mult)
        events_lo = int(events_lo * h_mult)
        events_hi = int(events_hi * h_mult)

    # Ensure lo <= hi
    if dcount_lo > dcount_hi:
        dcount_lo, dcount_hi = dcount_hi, dcount_lo
    if events_lo > events_hi:
        events_lo, events_hi = events_hi, events_lo

    # Ensure positive
    dcount_lo = max(1, dcount_lo)
    dcount_hi = max(dcount_lo, dcount_hi)
    events_lo = max(1, events_lo)
    events_hi = max(events_lo, events_hi)

    dcount = sample_rng.randint(dcount_lo, dcount_hi)
    events = sample_rng.randint(events_lo, events_hi)

    metric = {
        "time": int(dt.timestamp()),
        "time_human": dt.strftime("%c"),
        "dcount_hosts": dcount,
        "events_count": events,
        "ref": entity.ref,
        "instance_id": instance_id,
    }
    if qualification_metadata is not None:
        metric.update(qualification_metadata)
    return metric


# ---------------------------------------------------------------------------
# HEC sender
# ---------------------------------------------------------------------------


class HECSender:
    """Batched HEC event sender with retry and exponential backoff.

    Designed to survive transient HEC failures (network issues, Splunk restarts,
    etc.) without crashing. Failed batches are retried with exponential backoff.
    If all retries are exhausted, events are dropped with a warning and the
    generator continues running.
    """

    MAX_RETRIES = 5
    INITIAL_BACKOFF = 2.0  # seconds
    BACKOFF_MULTIPLIER = 2.0
    MAX_BACKOFF = 60.0  # seconds

    def __init__(self, url: str, token: str, index: str, sourcetype: str,
                 batch_size: int, ssl_verify: bool, dry_run: bool):
        self.url = f"{url.rstrip('/')}/services/collector"
        self.token = token
        self.index = index
        self.sourcetype = sourcetype
        self.batch_size = batch_size
        self.ssl_verify = ssl_verify
        self.dry_run = dry_run
        self.session = requests.Session()
        self.queue: list[dict] = []
        self.total_sent = 0
        self.total_failed = 0
        self.total_retries = 0
        self.logger = logging.getLogger("hec")

    def enqueue(self, metric: dict):
        """Add a metric to the queue, flushing when batch size is reached."""
        self.queue.append(metric)
        if len(self.queue) >= self.batch_size:
            self.flush()

    def _send_with_retry(self, payload: str, event_count: int):
        """Send payload to HEC with exponential backoff retry."""
        headers = {"Authorization": f"Splunk {self.token}"}
        backoff = self.INITIAL_BACKOFF

        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                resp = self.session.post(
                    self.url, headers=headers, data=payload,
                    verify=self.ssl_verify, timeout=30,
                )
                if resp.status_code == 200:
                    self.total_sent += event_count
                    if attempt > 1:
                        self.logger.info(
                            "HEC send succeeded on attempt %d (%d events)", attempt, event_count,
                        )
                    return
                else:
                    self.logger.warning(
                        "HEC returned %d on attempt %d/%d: %s",
                        resp.status_code, attempt, self.MAX_RETRIES, resp.text,
                    )
            except requests.exceptions.RequestException as exc:
                self.logger.warning(
                    "HEC request failed on attempt %d/%d: %s",
                    attempt, self.MAX_RETRIES, exc,
                )

            # Don't sleep after the last attempt
            if attempt < self.MAX_RETRIES:
                self.total_retries += 1
                sleep_time = min(backoff, self.MAX_BACKOFF)
                self.logger.info("Retrying in %.1fs...", sleep_time)
                time.sleep(sleep_time)
                backoff *= self.BACKOFF_MULTIPLIER

        # All retries exhausted — drop events but keep running
        self.total_failed += event_count
        self.logger.error(
            "HEC send failed after %d attempts — dropping %d events. "
            "Generator will continue running.",
            self.MAX_RETRIES, event_count,
        )

    def flush(self):
        """Send all queued events to HEC."""
        if not self.queue:
            return

        event_count = len(self.queue)

        if self.dry_run:
            self.logger.debug("DRY RUN: would send %d events", event_count)
            self.total_sent += event_count
            self.queue = []
            return

        payload = "".join(
            json.dumps({
                "event": event,
                "index": self.index,
                "sourcetype": self.sourcetype,
                "source": "ml_gen.py",
                "time": event.get("time"),
            })
            for event in self.queue
        )

        self.queue = []
        self._send_with_retry(payload, event_count)


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------


def run_backfill(
    config: dict,
    entities: list[EntityProfile],
    instance_id: str,
    hec: HECSender,
    logger: logging.Logger,
):
    """Generate historical data for all entities."""
    days = config["backfill_days"]
    interval = config["backfill_interval"]
    seasonality_mode = config["seasonality_mode"]

    end_time = datetime.now(timezone.utc)
    start_time = end_time - timedelta(days=days)

    total_points = int((days * 86400) / interval)
    logger.info(
        "Starting backfill: %d days, %ds interval, ~%d points per entity, %d entities = ~%d total events",
        days, interval, total_points, len(entities), total_points * len(entities),
    )

    rng = random.Random(42)  # Deterministic for reproducible backfill
    current_time = start_time

    event_count = 0
    while current_time <= end_time:
        for entity in entities:
            # variation=0 keeps anomaly cycling off so history is a clean
            # baseline. Time-based shapes (behavior change, short burst) still
            # apply inside generate_metric. That places the historical spike,
            # and a live burst whose window falls in this range.
            metric = generate_metric(
                current_time, entity, 0, instance_id, seasonality_mode, rng,
            )
            hec.enqueue(metric)
            event_count += 1

        current_time += timedelta(seconds=interval)

        # Progress logging every 10k events
        if event_count % 10000 < len(entities):
            pct = ((current_time - start_time) / (end_time - start_time)) * 100
            logger.info(
                "Backfill progress: %.1f%% — %d events sent, %d failed",
                pct, hec.total_sent, hec.total_failed,
            )

    hec.flush()
    logger.info(
        "Backfill complete: %d events sent, %d failed",
        hec.total_sent, hec.total_failed,
    )
    return end_time  # Return the target end time so continuous mode can fill the gap


# ---------------------------------------------------------------------------
# Continuous generation
# ---------------------------------------------------------------------------

_running = True


def signal_handler(signum, frame):
    """Handle SIGTERM/SIGINT for graceful shutdown."""
    global _running
    sig_name = signal.Signals(signum).name
    logging.getLogger("ml_gen").info("Received %s — shutting down gracefully...", sig_name)
    _running = False


def run_continuous(
    config: dict,
    entities: list[EntityProfile],
    instance_id: str,
    hec: HECSender,
    logger: logging.Logger,
    backfill_end_time: datetime | None = None,
):
    """Generate metrics continuously at the configured interval.

    Outlier entities automatically cycle between anomaly and normal phases:
    - Anomaly phase: entity generates outlier data (lower or upper bound)
    - Normal phase: entity generates clean baseline data (issue "fixed")
    Durations are randomized from ANOMALY_DURATIONS / NORMAL_DURATIONS.
    """
    global _running

    interval = config["generation_interval"]
    variation_pct = config["variation_pct"]
    seasonality_mode = config["seasonality_mode"]
    anomaly_durations = config["anomaly_durations"]
    normal_durations = config["normal_durations"]
    rng = random.Random()
    qualification_phases: dict[str, str] = {}

    # Initialize anomaly cycling for outlier entities.
    # ALL outlier entities start immediately in anomaly right after backfill
    # so the effect is visible within minutes. After their first anomaly
    # window expires, each entity cycles independently (anomaly → normal → anomaly...).
    now = datetime.now(timezone.utc)
    logger.info("Initializing anomaly cycling for outlier entities...")
    for entity in entities:
        if entity.is_outlier():
            duration_hours = entity._get_anomaly_duration(rng, anomaly_durations)
            entity.is_in_anomaly = True
            entity.phase_end_time = now + timedelta(hours=duration_hours)
            cycle_tag = f" [short-cycle: {entity.short_cycle_hours}h anomaly / {24 - entity.short_cycle_hours}h normal]" if entity.short_cycle_hours is not None else ""
            logger.info(
                "  Entity %s: starting %s anomaly NOW — will last %dh%s",
                entity.ref, entity.behavior, duration_hours, cycle_tag,
            )

    # Fill the gap between backfill end and now.
    # Backfill records data up to the time it *started*, but by the time it
    # finishes (10-30 min for large datasets), there's a gap.  Fill it before
    # entering the real-time loop so metrics are continuous.
    if backfill_end_time is not None:
        gap_start = backfill_end_time + timedelta(seconds=interval)
        now = datetime.now(timezone.utc)
        if gap_start < now:
            gap_seconds = (now - gap_start).total_seconds()
            gap_points = int(gap_seconds / interval)
            if gap_points > 0:
                logger.info(
                    "Filling post-backfill gap: %.0fs (%d data points per entity)",
                    gap_seconds, gap_points,
                )
                current_time = gap_start
                while current_time <= now:
                    log_qualification_checkpoints(
                        entities, current_time, qualification_phases, logger
                    )
                    for entity in entities:
                        metric = generate_metric(
                            current_time, entity, variation_pct, instance_id,
                            seasonality_mode, rng,
                        )
                        hec.enqueue(metric)
                    current_time += timedelta(seconds=interval)
                hec.flush()
                logger.info("Gap filled — metrics are continuous")

    logger.info("Starting continuous generation (interval=%ds)...", interval)
    cycle = 0

    while _running:
        cycle_start = time.time()
        cycle += 1
        now = datetime.now(timezone.utc)
        log_qualification_checkpoints(
            entities, now, qualification_phases, logger
        )

        # Check for phase transitions on outlier entities
        for entity in entities:
            entity.maybe_transition(now, rng, logger, anomaly_durations, normal_durations)

        for entity in entities:
            metric = generate_metric(
                now, entity, variation_pct, instance_id, seasonality_mode, rng,
            )
            hec.enqueue(metric)

        hec.flush()

        # Log stats periodically
        if cycle % 10 == 0 or cycle == 1:
            day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
            time_tag = f"{day_names[now.weekday()]} {now.hour:02d}:{now.minute:02d} UTC"

            # Show current state of outlier entities
            anomaly_details = []
            for e in entities:
                if e.is_outlier():
                    state = "ANOMALY" if e.is_in_anomaly else "normal"
                    remaining = ""
                    if e.phase_end_time:
                        delta = e.phase_end_time - now
                        remaining = f" ({delta.total_seconds()/3600:.1f}h left)"
                    cycle_tag = " [short-cycle]" if e.short_cycle_hours is not None else ""
                    anomaly_details.append(f"{e.ref}={state}{remaining}{cycle_tag}")

            logger.info(
                "Cycle %d [%s]: %d entities | sent: %d | failed: %d",
                cycle, time_tag, len(entities), hec.total_sent, hec.total_failed,
            )
            for detail in anomaly_details:
                logger.info("  Outlier: %s", detail)

        # Sleep remainder of interval
        elapsed = time.time() - cycle_start
        sleep_time = max(0, interval - elapsed)
        if sleep_time > 0 and _running:
            sleep_end = time.time() + sleep_time
            while time.time() < sleep_end and _running:
                time.sleep(min(1.0, sleep_end - time.time()))


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    config = load_config()
    try:
        validate_config(config)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    setup_logging(config["log_level"])
    logger = logging.getLogger("ml_gen")

    # Instance ID: use configured value or generate a new UUID per run
    if config["instance_id"]:
        instance_id = config["instance_id"]
        logger.info("Using configured INSTANCE_ID: %s", instance_id)
    else:
        instance_id = str(uuid.uuid4())
        logger.info("Generated new instance_id: %s", instance_id)

    # Register signal handlers
    signal.signal(signal.SIGTERM, signal_handler)
    signal.signal(signal.SIGINT, signal_handler)

    # Build entity profiles
    rng = random.Random(42)
    entities = build_entity_profiles(config, rng)

    # Set behavior-change and short-burst timelines from the same generation
    # time. The burst is centered on this instant minus its offset, so it
    # stays in the past whichever day the generator starts.
    reference_time = datetime.now(timezone.utc)
    backfill_start = reference_time - timedelta(days=config["backfill_days"])
    for entity in entities:
        if entity.behavior_change is not None:
            entity.behavior_change["backfill_start"] = backfill_start
            entity.behavior_change["backfill_days"] = config["backfill_days"]
    initialize_short_burst_timeline(entities, reference_time)

    # DISABLE_ALL_ANOMALIES: override all outlier behaviors to normal,
    # except for any entities listed in KEEP_ANOMALIES_ENTITIES
    if config["disable_all_anomalies"]:
        keep = set(config["keep_anomalies_entities"])
        logger.info("DISABLE_ALL_ANOMALIES=1 — all entities forced to normal behavior")
        if keep:
            present_refs = {e.ref for e in entities}
            kept = sorted(r for r in keep if r in present_refs)
            missing = sorted(r for r in keep if r not in present_refs)
            if kept:
                logger.info("KEEP_ANOMALIES_ENTITIES — keeping anomalies for: %s",
                            ", ".join(kept))
            if missing:
                logger.warning("KEEP_ANOMALIES_ENTITIES — refs not found, ignored: %s",
                               ", ".join(missing))
        for entity in entities:
            if entity.ref in keep:
                continue
            entity.behavior = "normal"
            entity.short_cycle_hours = None

    total_entities = len(entities)
    short_cycle_count = sum(1 for e in entities if e.short_cycle_hours is not None)
    bc_count = sum(1 for e in entities if e.behavior_change is not None)
    burst_count = sum(1 for e in entities if e.short_burst is not None)
    seasonal_normal = sum(
        1
        for e in entities
        if (
            e.behavior == "normal"
            and not e.flat
            and e.short_cycle_hours is None
            and e.behavior_change is None
            and e.qualification is None
            and e.short_burst is None
        )
    )
    seasonal_lower = sum(1 for e in entities if e.behavior == "lower_outlier" and not e.flat and e.short_cycle_hours is None)
    seasonal_upper = sum(1 for e in entities if e.behavior == "upper_outlier" and not e.flat and e.short_cycle_hours is None)
    flat_normal = sum(
        1
        for e in entities
        if e.behavior == "normal" and e.flat and e.qualification is None
    )
    flat_lower = sum(1 for e in entities if e.behavior == "lower_outlier" and e.flat)

    logger.info("=" * 70)
    logger.info("ML Gen v%s — Synthetic Metrics Generator for TrackMe", __version__)
    logger.info("=" * 70)
    logger.info("  Instance ID:        %s%s", instance_id,
                " (configured)" if config["instance_id"] else " (auto-generated)")
    logger.info("  Disable anomalies:  %s", config["disable_all_anomalies"])
    if config["disable_all_anomalies"] and config["keep_anomalies_entities"]:
        logger.info("  Keep anomalies for: %s", ", ".join(config["keep_anomalies_entities"]))
    logger.info("  HEC URL:            %s", config["hec_url"])
    logger.info("  Index:              %s", config["index"])
    logger.info("  Sourcetype:         %s", config["sourcetype"])
    logger.info("  Backfill days:      %d", config["backfill_days"])
    logger.info("  Seasonality:        %s", config["seasonality_mode"])
    logger.info("  Entities:           %d total", total_entities)
    logger.info("  Seasonal entities:")
    logger.info("    Normal:           %d", seasonal_normal)
    logger.info("    Lower outlier:    %d (variation: -%d%%)", seasonal_lower, config["variation_pct"])
    logger.info("    Upper outlier:    %d (variation: +%d%%)", seasonal_upper, config["variation_pct"])
    logger.info("  Short-cycle entities (daily anomaly/recovery):")
    logger.info("    Count:            %d", short_cycle_count)
    for e in entities:
        if e.short_cycle_hours is not None:
            logger.info("    %s: %dh anomaly / %dh normal (%s)",
                        e.ref, e.short_cycle_hours, 24 - e.short_cycle_hours, e.behavior)
    logger.info("  Flat entities (no seasonality):")
    logger.info("    Normal:           %d", flat_normal)
    logger.info("    Lower outlier:    %d (variation: -%d%%)", flat_lower, config["variation_pct"])
    logger.info("  Behavior-change entities (ramp-up → baseline shift):")
    logger.info("    Count:            %d", bc_count)
    for e in entities:
        if e.behavior_change is not None:
            bc = e.behavior_change
            logger.info("    %s: ramp %d%%→100%% over %dd, then shift to %d%%",
                        e.ref, bc["ramp_start_pct"],
                        bc["backfill_days"] - bc["change_days"],
                        bc["shift_pct"])
    logger.info("  Short-burst entities (one historical spike, then normal):")
    logger.info("    Count:            %d", burst_count)
    if burst_count and config["short_burst_live_start"] is None:
        logger.info("    Live burst:       off")
    for e in entities:
        if e.short_burst is not None:
            log_short_burst_plan(e, config, reference_time, logger)
    qualification_entities = [e for e in entities if e.qualification is not None]
    logger.info("  Qualification profile: %s", config["qualification_profile"] or "off")
    if qualification_entities:
        qualification = qualification_entities[0].qualification
        logger.info(
            "    Recurring regime (daily %%H seasonality): A=%d%% for %dm "
            "warmup, B=%d%% for %dm, A return for %dm "
            "(model window=%dm, seed=%d)",
            qualification["regime_a_pct"],
            qualification["warmup_minutes"],
            qualification["regime_b_pct"],
            qualification["new_regime_minutes"],
            qualification["return_minutes"],
            qualification["window_minutes"],
            qualification["seed"],
        )
    logger.info("  Generation interval: %ds", config["generation_interval"])
    logger.info("  HEC batch size:     %d", config["hec_batch_size"])
    logger.info("  Dry run:            %s", config["dry_run"])
    logger.info("  SSL verify:         %s", config["ssl_verify"])
    logger.info("=" * 70)

    # Log entity details
    for entity in entities:
        if entity.short_burst is not None:
            entity_type = "short-burst"
        elif entity.behavior_change is not None:
            entity_type = "behavior-change"
        elif entity.qualification is not None:
            entity_type = f"qualification-{entity.qualification['role']}"
        elif entity.short_cycle_hours is not None:
            entity_type = f"short-cycle({entity.short_cycle_hours}h)"
        elif entity.flat:
            entity_type = "flat"
        else:
            entity_type = "seasonal"
        logger.info(
            "  Entity: ref=%s  behavior=%-14s  type=%-16s  scale=%.2f  baseline_hosts=%s  baseline_events=%s",
            entity.ref, entity.behavior, entity_type, entity.scale_factor,
            entity.baseline["dcount_hosts"], entity.baseline["events_count"],
        )

    # Initialize HEC sender
    hec = HECSender(
        url=config["hec_url"],
        token=config["hec_token"],
        index=config["index"],
        sourcetype=config["sourcetype"],
        batch_size=config["hec_batch_size"],
        ssl_verify=config["ssl_verify"],
        dry_run=config["dry_run"],
    )

    # Phase 1: Backfill historical data (all entities use normal behavior)
    # Skip backfill when using a configured instance_id — the data already exists in Splunk.
    backfill_end_time = None
    if config["instance_id"]:
        logger.info("Skipping backfill — using configured INSTANCE_ID (historical data already exists)")
    else:
        backfill_end_time = run_backfill(config, entities, instance_id, hec, logger)
        logger.info("Backfill complete. Transitioning to continuous generation...")

    # Start the A/B timeline only after historical bootstrap generation is
    # complete, so slow backfills cannot consume the live qualification phases.
    initialize_qualification_timeline(config, entities, logger)

    # Phase 2: Continuous generation (entities follow their assigned behaviors)
    run_continuous(config, entities, instance_id, hec, logger, backfill_end_time)

    # Final flush
    hec.flush()
    logger.info(
        "ML Gen stopped. Total sent: %d, Total failed: %d",
        hec.total_sent, hec.total_failed,
    )


if __name__ == "__main__":
    main()
