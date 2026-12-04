import os
import random
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import ml_gen


class ShortBurstProfileTests(unittest.TestCase):
    """A single historical spike on an otherwise steady seasonal baseline."""

    def load_config(self, **overrides):
        environment = {"DRY_RUN": "true"}
        environment.update(overrides)
        with patch.dict(os.environ, environment, clear=True):
            config = ml_gen.load_config()
        ml_gen.validate_config(config)
        return config

    def burst_entities(self, **overrides):
        config = self.load_config(**overrides)
        profiles = ml_gen.build_entity_profiles(config, random.Random(42))
        bursts = [profile for profile in profiles if profile.short_burst is not None]
        return config, bursts

    def anchored_entity(self, reference=None, **overrides):
        _, bursts = self.burst_entities(**overrides)
        self.assertEqual(1, len(bursts))
        entity = bursts[0]
        if reference is None:
            reference = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)
        ml_gen.initialize_short_burst_timeline([entity], reference)
        return entity, reference

    def test_entity_is_enabled_by_default(self):
        config, bursts = self.burst_entities()
        self.assertEqual(1, len(bursts))
        entity = bursts[0]
        self.assertEqual("metrics:short_burst:bounds_inflation", entity.ref)
        self.assertEqual("normal", entity.behavior)
        self.assertFalse(entity.is_outlier())
        self.assertFalse(entity.flat)
        self.assertIsNone(entity.short_cycle_hours)
        self.assertIsNone(entity.behavior_change)
        self.assertIsNone(entity.qualification)
        self.assertEqual(1.0, entity.scale_factor)
        self.assertEqual(37, entity.short_burst["offset_days"])
        self.assertEqual(24, entity.short_burst["duration_hours"])
        self.assertEqual(2, entity.short_burst["ramp_hours"])
        self.assertEqual(5.0, entity.short_burst["multiplier"])
        self.assertIsNone(entity.short_burst["reference_time"])
        self.assertIsNone(entity.short_burst["live"])
        self.assertGreaterEqual(config["backfill_days"], 90)
        # Default placement is inside both the 90-day history and a 60-day view.
        self.assertLess(
            config["short_burst_offset_days"]
            + config["short_burst_duration_hours"] / 48.0,
            60,
        )

    def test_entity_can_be_omitted(self):
        config = self.load_config(NUM_SHORT_BURST="0", BACKFILL_DAYS="7")
        profiles = ml_gen.build_entity_profiles(config, random.Random(42))
        self.assertFalse(any(profile.short_burst for profile in profiles))

    def test_extra_entities_use_the_configured_shape(self):
        _, bursts = self.burst_entities(
            NUM_SHORT_BURST="2",
            SHORT_BURST_OFFSET_DAYS="40",
            SHORT_BURST_DURATION_HOURS="24",
            SHORT_BURST_RAMP_HOURS="3",
            SHORT_BURST_MULTIPLIER="6.5",
            ENTITY_PREFIX="custom",
        )
        self.assertEqual(
            [
                "metrics:short_burst:bounds_inflation",
                "custom_short_burst_002",
            ],
            [entity.ref for entity in bursts],
        )
        for entity in bursts:
            self.assertEqual(40, entity.short_burst["offset_days"])
            self.assertEqual(24, entity.short_burst["duration_hours"])
            self.assertEqual(3, entity.short_burst["ramp_hours"])
            self.assertEqual(6.5, entity.short_burst["multiplier"])
            self.assertEqual(1.0, entity.scale_factor)

    def test_invalid_config_is_rejected(self):
        cases = (
            ({"SHORT_BURST_MULTIPLIER": "1"}, "SHORT_BURST_MULTIPLIER"),
            ({"SHORT_BURST_OFFSET_DAYS": "0"}, "SHORT_BURST_OFFSET_DAYS"),
            ({"SHORT_BURST_DURATION_HOURS": "0"}, "SHORT_BURST_DURATION_HOURS"),
            ({"SHORT_BURST_RAMP_HOURS": "13"}, "SHORT_BURST_RAMP_HOURS"),
            ({"BACKFILL_DAYS": "59"}, "BACKFILL_DAYS"),
            (
                {"BACKFILL_DAYS": "60", "SHORT_BURST_OFFSET_DAYS": "70"},
                "BACKFILL_DAYS",
            ),
            (
                {"SHORT_BURST_OFFSET_DAYS": "1", "SHORT_BURST_DURATION_HOURS": "48"},
                "SHORT_BURST_OFFSET_DAYS",
            ),
        )
        for overrides, message in cases:
            with self.subTest(overrides=overrides):
                environment = {"DRY_RUN": "true"}
                environment.update(overrides)
                with patch.dict(os.environ, environment, clear=True):
                    config = ml_gen.load_config()
                with self.assertRaisesRegex(ValueError, message):
                    ml_gen.validate_config(config)

        environment = {"DRY_RUN": "true"}
        with patch.dict(os.environ, environment, clear=True):
            config = ml_gen.load_config()
        config["num_short_burst"] = -1
        with self.assertRaisesRegex(ValueError, "NUM_SHORT_BURST"):
            ml_gen.validate_config(config)

    def test_live_burst_stays_off_when_unset(self):
        # A bad live duration is ignored until a timestamp turns the burst on.
        entity, reference = self.anchored_entity(SHORT_BURST_LIVE_DURATION_HOURS="0")
        self.assertIsNone(entity.short_burst["live"])
        self.assertEqual(
            1.0,
            ml_gen.short_burst_multiplier(reference, entity.short_burst),
        )

    def test_invalid_live_burst_is_rejected(self):
        cases = (
            ({"SHORT_BURST_LIVE_AT": "tomorrow"}, "SHORT_BURST_LIVE_AT"),
            (
                {
                    "SHORT_BURST_LIVE_AT": "2026-12-05T14:00:00Z",
                    "SHORT_BURST_LIVE_DURATION_HOURS": "0",
                },
                "SHORT_BURST_LIVE_DURATION_HOURS",
            ),
            (
                {
                    "SHORT_BURST_LIVE_AT": "2026-12-05T14:00:00Z",
                    "SHORT_BURST_LIVE_MULTIPLIER": "1",
                },
                "SHORT_BURST_LIVE_MULTIPLIER",
            ),
            (
                {
                    "SHORT_BURST_LIVE_AT": "2026-12-05T14:00:00Z",
                    "SHORT_BURST_LIVE_DURATION_HOURS": "2",
                },
                "SHORT_BURST_LIVE_DURATION_HOURS",
            ),
            (
                {
                    "NUM_SHORT_BURST": "0",
                    "BACKFILL_DAYS": "7",
                    "SHORT_BURST_LIVE_AT": "2026-12-05T14:00:00Z",
                },
                "NUM_SHORT_BURST",
            ),
        )
        for overrides, message in cases:
            with self.subTest(overrides=overrides):
                environment = {"DRY_RUN": "true"}
                environment.update(overrides)
                with patch.dict(os.environ, environment, clear=True):
                    config = ml_gen.load_config()
                with self.assertRaisesRegex(ValueError, message):
                    ml_gen.validate_config(config)

    def test_live_burst_reuses_the_ramp_and_keeps_the_historical_spike(self):
        reference = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)
        live_start = datetime(2026, 8, 3, 18, 0, tzinfo=timezone.utc)
        entity, _ = self.anchored_entity(
            reference=reference,
            SHORT_BURST_LIVE_AT="2026-08-03T20:00:00+02:00",
            SHORT_BURST_LIVE_DURATION_HOURS="4",
            SHORT_BURST_LIVE_MULTIPLIER="3",
            SHORT_BURST_RAMP_HOURS="1",
        )
        burst = entity.short_burst
        self.assertEqual(live_start, burst["live"]["start"])
        self.assertEqual(4, burst["live"]["duration_hours"])
        self.assertEqual(1, burst["live"]["ramp_hours"])
        self.assertEqual(3.0, burst["live"]["multiplier"])

        def multiplier_at(timestamp):
            return ml_gen.short_burst_multiplier(timestamp, burst)

        center = reference - timedelta(days=37)
        self.assertEqual(5.0, multiplier_at(center))
        self.assertEqual(1.0, multiplier_at(center + timedelta(hours=12)))
        self.assertEqual(1.0, multiplier_at(live_start - timedelta(seconds=1)))
        # Opening edge of the cosine ramp is still 1x.
        self.assertEqual(1.0, multiplier_at(live_start))
        self.assertAlmostEqual(
            2.0, multiplier_at(live_start + timedelta(minutes=30)), places=6
        )
        self.assertEqual(3.0, multiplier_at(live_start + timedelta(hours=2)))
        self.assertAlmostEqual(
            2.0,
            multiplier_at(live_start + timedelta(hours=3, minutes=30)),
            places=6,
        )
        # The end is exclusive, then the series is back to the baseline.
        self.assertEqual(1.0, multiplier_at(live_start + timedelta(hours=4)))
        self.assertEqual(1.0, multiplier_at(reference))

    def test_live_defaults_match_the_historical_shape(self):
        entity, _ = self.anchored_entity(
            SHORT_BURST_LIVE_AT="2026-12-05T14:00:00"
        )
        live = entity.short_burst["live"]
        self.assertEqual(
            datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc),
            live["start"],
        )
        self.assertEqual(24, live["duration_hours"])
        self.assertEqual(2, live["ramp_hours"])
        self.assertEqual(5.0, live["multiplier"])

    def test_overlapping_bursts_use_the_higher_multiplier(self):
        reference = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)
        center = reference - timedelta(days=37)
        live_start = center - timedelta(hours=12)
        entity, _ = self.anchored_entity(
            reference=reference,
            SHORT_BURST_LIVE_AT=live_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            SHORT_BURST_LIVE_DURATION_HOURS="24",
            SHORT_BURST_LIVE_MULTIPLIER="8",
        )
        burst = entity.short_burst
        # Same window: historical peak 5, live peak 8. Ramps must not stack.
        self.assertEqual(8.0, ml_gen.short_burst_multiplier(center, burst))
        self.assertAlmostEqual(
            4.5,
            ml_gen.short_burst_multiplier(center - timedelta(hours=11), burst),
            places=6,
        )
        self.assertEqual(
            1.0,
            ml_gen.short_burst_multiplier(center + timedelta(hours=12), burst),
        )

    def test_flat_live_pulse_holds_the_plateau_for_the_whole_window(self):
        live_start = datetime(2026, 8, 4, 0, 0, tzinfo=timezone.utc)
        entity, _ = self.anchored_entity(
            SHORT_BURST_LIVE_AT="2026-08-04T00:00:00Z",
            SHORT_BURST_LIVE_DURATION_HOURS="4",
            SHORT_BURST_LIVE_MULTIPLIER="5",
            SHORT_BURST_RAMP_HOURS="0",
        )
        burst = entity.short_burst
        self.assertEqual(5.0, ml_gen.short_burst_multiplier(live_start, burst))
        self.assertEqual(
            5.0,
            ml_gen.short_burst_multiplier(live_start + timedelta(hours=3), burst),
        )
        self.assertEqual(
            1.0,
            ml_gen.short_burst_multiplier(live_start + timedelta(hours=4), burst),
        )

    def test_live_burst_is_emitted_without_replacing_the_historical_spike(self):
        reference = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)
        live_start = reference + timedelta(hours=6)
        entity, _ = self.anchored_entity(
            reference=reference,
            SHORT_BURST_LIVE_AT="2026-08-03T18:00:00Z",
            SHORT_BURST_LIVE_DURATION_HOURS="6",
            SHORT_BURST_LIVE_MULTIPLIER="5",
            SHORT_BURST_RAMP_HOURS="1",
        )
        historical = ml_gen.generate_metric(
            reference - timedelta(days=37),
            entity,
            0,
            "test",
            "curve",
            random.Random(1),
        )
        normal = ml_gen.generate_metric(
            reference - timedelta(days=44),
            entity,
            0,
            "test",
            "curve",
            random.Random(2),
        )
        live_at = live_start + timedelta(hours=3)
        live = ml_gen.generate_metric(
            live_at, entity, 0, "test", "curve", random.Random(3)
        )
        live_baseline = ml_gen.generate_metric(
            live_at - timedelta(days=7),
            entity,
            0,
            "test",
            "curve",
            random.Random(4),
        )
        self.assertGreater(historical["events_count"], normal["events_count"] * 4.7)
        self.assertGreater(live["events_count"], live_baseline["events_count"] * 4.7)
        self.assertLess(live["events_count"], live_baseline["events_count"] * 5.3)
        self.assertGreater(live["dcount_hosts"], live_baseline["dcount_hosts"] * 4.7)
        self.assertEqual("metrics:short_burst:bounds_inflation", live["ref"])

    def test_live_window_is_shared_by_extra_entities(self):
        _, bursts = self.burst_entities(
            NUM_SHORT_BURST="2",
            SHORT_BURST_LIVE_AT="2026-12-05T14:00:00Z",
            SHORT_BURST_LIVE_DURATION_HOURS="6",
            SHORT_BURST_LIVE_MULTIPLIER="4",
        )
        starts = [entity.short_burst["live"]["start"] for entity in bursts]
        self.assertEqual(
            [
                datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc),
            ],
            starts,
        )
        self.assertTrue(
            all(entity.short_burst["live"]["multiplier"] == 4.0 for entity in bursts)
        )

    def test_multiplier_ramps_inside_one_day_and_nowhere_else(self):
        entity, reference = self.anchored_entity()
        burst = entity.short_burst
        center = reference - timedelta(days=37)

        def multiplier_at(timestamp):
            return ml_gen.short_burst_multiplier(timestamp, burst)

        self.assertEqual(5.0, multiplier_at(center))
        self.assertEqual(5.0, multiplier_at(center - timedelta(hours=10)))
        self.assertEqual(5.0, multiplier_at(center + timedelta(hours=10)))
        # One hour into the two-hour cosine ramp: halfway from 1x to 5x.
        self.assertAlmostEqual(
            3.0, multiplier_at(center - timedelta(hours=11)), places=6
        )
        self.assertAlmostEqual(
            3.0, multiplier_at(center + timedelta(hours=11)), places=6
        )
        self.assertEqual(1.0, multiplier_at(center - timedelta(hours=12)))
        self.assertEqual(1.0, multiplier_at(center + timedelta(hours=12)))
        self.assertEqual(1.0, multiplier_at(reference))
        self.assertEqual(1.0, multiplier_at(reference + timedelta(days=1)))
        self.assertEqual(1.0, multiplier_at(reference - timedelta(days=30)))

        elevated = []
        timestamp = reference - timedelta(days=90)
        while timestamp <= reference + timedelta(days=2):
            if multiplier_at(timestamp) > 1.01:
                elevated.append(timestamp)
            timestamp += timedelta(hours=1)
        self.assertTrue(elevated)
        self.assertLessEqual(elevated[-1] - elevated[0], timedelta(hours=23))
        for earlier, later in zip(elevated, elevated[1:]):
            self.assertEqual(timedelta(hours=1), later - earlier)
        self.assertLess(abs((elevated[len(elevated) // 2] - center).total_seconds()), 3600)

    def test_uninitialized_reference_is_rejected(self):
        _, bursts = self.burst_entities()
        with self.assertRaisesRegex(ValueError, "reference_time"):
            ml_gen.short_burst_multiplier(
                datetime(2026, 8, 3, tzinfo=timezone.utc),
                bursts[0].short_burst,
            )

    def test_backfill_variation_zero_still_emits_the_burst(self):
        entity, reference = self.anchored_entity()
        center = reference - timedelta(days=37)
        baseline_time = center - timedelta(days=7)

        peak = ml_gen.generate_metric(
            center, entity, 0, "test", "curve", random.Random(1)
        )
        normal = ml_gen.generate_metric(
            baseline_time, entity, 0, "test", "curve", random.Random(2)
        )
        self.assertGreater(peak["events_count"], normal["events_count"] * 4.7)
        self.assertLess(peak["events_count"], normal["events_count"] * 5.3)
        self.assertGreater(peak["dcount_hosts"], normal["dcount_hosts"] * 4.7)
        self.assertLess(peak["dcount_hosts"], normal["dcount_hosts"] * 5.3)
        self.assertEqual("metrics:short_burst:bounds_inflation", peak["ref"])

    def test_burst_day_average_is_several_times_baseline(self):
        entity, reference = self.anchored_entity()
        center = reference - timedelta(days=37)
        peak_total = 0
        normal_total = 0
        samples = 0
        for hour in range(24):
            peak_total += ml_gen.generate_metric(
                center - timedelta(hours=12) + timedelta(hours=hour),
                entity,
                0,
                "test",
                "curve",
                random.Random(hour),
            )["events_count"]
            normal_total += ml_gen.generate_metric(
                center - timedelta(days=7, hours=12) + timedelta(hours=hour),
                entity,
                0,
                "test",
                "curve",
                random.Random(100 + hour),
            )["events_count"]
            samples += 1
        ratio = peak_total / normal_total
        self.assertGreater(ratio, 4.2)
        self.assertLess(ratio, 5.2)
        self.assertEqual(24, samples)

    def test_signal_returns_to_normal_and_stays_there(self):
        entity, reference = self.anchored_entity()
        center = reference - timedelta(days=37)
        after = ml_gen.generate_metric(
            center + timedelta(hours=13),
            entity,
            75,
            "test",
            "curve",
            random.Random(3),
        )
        later = ml_gen.generate_metric(
            center + timedelta(days=7, hours=13),
            entity,
            75,
            "test",
            "curve",
            random.Random(4),
        )
        now = ml_gen.generate_metric(
            reference, entity, 75, "test", "curve", random.Random(5)
        )
        week_before_now = ml_gen.generate_metric(
            reference - timedelta(days=7),
            entity,
            75,
            "test",
            "curve",
            random.Random(6),
        )
        for left, right in ((after, later), (now, week_before_now)):
            ratio = left["events_count"] / right["events_count"]
            self.assertGreater(ratio, 0.95)
            self.assertLess(ratio, 1.05)

        logger = Mock()
        entity.maybe_transition(
            reference, random.Random(1), logger, [12, 24, 48], [48, 72]
        )
        self.assertFalse(entity.is_in_anomaly)
        self.assertIsNone(entity.phase_end_time)
        logger.info.assert_not_called()

    def test_baseline_keeps_daily_and_weekly_seasonality(self):
        entity, reference = self.anchored_entity()
        self.assertEqual("Monday", reference.strftime("%A"))
        monday_noon = ml_gen.generate_metric(
            reference, entity, 0, "test", "curve", random.Random(1)
        )
        monday_morning = ml_gen.generate_metric(
            reference.replace(hour=6),
            entity,
            0,
            "test",
            "curve",
            random.Random(2),
        )
        sunday_noon = ml_gen.generate_metric(
            reference - timedelta(days=1),
            entity,
            0,
            "test",
            "curve",
            random.Random(3),
        )
        self.assertGreater(
            monday_noon["events_count"], monday_morning["events_count"] * 1.8
        )
        self.assertGreater(
            monday_noon["events_count"], sunday_noon["events_count"] * 1.5
        )

    def test_timeline_anchor_is_shared(self):
        _, bursts = self.burst_entities(NUM_SHORT_BURST="2")
        reference = datetime(2026, 8, 3, 15, 30, tzinfo=timezone.utc)
        ml_gen.initialize_short_burst_timeline(bursts, reference)
        self.assertTrue(
            all(entity.short_burst["reference_time"] == reference for entity in bursts)
        )


if __name__ == "__main__":
    unittest.main()
