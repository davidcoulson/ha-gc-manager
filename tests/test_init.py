# Copyright (c) 2026 Kenneth Baker <bakerkj@umich.edu>
# All rights reserved.

"""Tests for GC Manager setup: schedule arming, services, unload, teardown."""

import asyncio
import importlib
import json
import sys
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.config_entries import (
    ConfigEntries,
    ConfigEntryDisabler,
    ConfigEntryState,
    OperationNotAllowed,
)
from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.gc_manager import (
    _parse_hms,
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.gc_manager.const import (
    CONF_DAILY_MAINTENANCE,
    CONF_FREEZE_ON_START,
    CONF_REFREEZE_INTERVAL_HOURS,
    CONF_REFREEZE_PAUSE_MS,
    CONF_SAMPLE_INTERVAL_MINUTES,
    CONF_SET_THRESHOLDS,
    CONF_STARTUP_DELAY_SECONDS,
    CONF_THRESHOLD_GEN0,
    CONF_THRESHOLD_GEN1,
    CONF_THRESHOLD_GEN2,
    DEFAULT_DAILY_TIME,
    DOMAIN,
    SERVICE_FREEZE,
    SERVICE_MAINTAIN,
    SERVICE_UNFREEZE,
    refreeze_min_gap,
    refreeze_slots,
    round_refreeze_interval,
)

_ALL_SERVICES = (SERVICE_FREEZE, SERVICE_UNFREEZE, SERVICE_MAINTAIN)

# ── pure helpers ──────────────────────────────────────────────────────────────


def test_parse_hms():
    assert _parse_hms("04:00:00") == (4, 0, 0)
    assert _parse_hms("23:30") == (23, 30, 0)
    assert _parse_hms("") == (4, 0, 0)  # default fallback
    # malformed / out-of-range falls back to the default, never raises
    assert _parse_hms("12:xx") == (4, 0, 0)
    assert _parse_hms(":30") == (4, 0, 0)
    assert _parse_hms("25:00") == (4, 0, 0)


def test_round_refreeze_interval():
    assert round_refreeze_interval(6) == 6
    assert round_refreeze_interval(0) == 0
    assert round_refreeze_interval(-3) == 0
    assert round_refreeze_interval(5) == 4  # nearest, ties round down
    assert round_refreeze_interval(7) == 6
    assert round_refreeze_interval(10) == 8
    assert round_refreeze_interval(24) == 24
    assert round_refreeze_interval(100) == 24  # clamp to once-daily


def test_refreeze_slots_phased_off_maintenance():
    assert refreeze_slots((4, 0, 0), 6, maintenance_enabled=True) == [
        (10, 0, 0),
        (16, 0, 0),
        (22, 0, 0),
    ]
    assert refreeze_slots((4, 0, 0), 6, maintenance_enabled=False) == [
        (4, 0, 0),
        (10, 0, 0),
        (16, 0, 0),
        (22, 0, 0),
    ]
    assert refreeze_slots((4, 30, 0), 5, maintenance_enabled=True) == [
        (8, 30, 0),
        (12, 30, 0),
        (16, 30, 0),
        (20, 30, 0),
        (0, 30, 0),
    ]
    assert refreeze_slots((4, 0, 0), 0, maintenance_enabled=True) == []
    assert refreeze_slots((4, 0, 0), 24, maintenance_enabled=True) == []


def test_refreeze_min_gap():
    assert refreeze_min_gap(6) == timedelta(hours=3)
    assert refreeze_min_gap(1) == timedelta(minutes=30)
    assert refreeze_min_gap(5) == timedelta(hours=2)  # rounds 5→4, then /2
    assert refreeze_min_gap(0) == timedelta(0)


# ── setup harness ─────────────────────────────────────────────────────────────


def _entry(hass, **opts):
    data = {
        CONF_FREEZE_ON_START: True,
        CONF_REFREEZE_INTERVAL_HOURS: 6,
        CONF_DAILY_MAINTENANCE: True,
        "daily_time": DEFAULT_DAILY_TIME,
        **opts,
    }
    entry = MockConfigEntry(domain=DOMAIN, data=data, entry_id="gcm")
    entry.add_to_hass(hass)
    return entry


def _fake_gc():
    g = MagicMock()
    g.get_freeze_count.return_value = 5000
    g.collect.return_value = 1
    g.get_threshold.return_value = (2000, 10, 10)
    g.get_objects.return_value = []  # tracked-count sampler
    g.callbacks = []
    return g


def _patches(fake_gc, hass):
    return (
        patch("custom_components.gc_manager.gc_controller.gc", fake_gc),
        patch(
            "custom_components.gc_manager.async_track_time_change",
            return_value=MagicMock(name="timechange_unsub"),
        ),
        patch(
            "custom_components.gc_manager.async_track_time_interval",
            return_value=MagicMock(name="interval_unsub"),
        ),
        patch(
            "custom_components.gc_manager.async_call_later",
            return_value=MagicMock(name="call_later_unsub"),
        ),
        patch(
            "custom_components.gc_manager.async_at_started",
            return_value=MagicMock(name="at_started_unsub"),
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
    )


async def _setup(hass, entry, *, running=True):
    """Set up the entry with gc + schedulers patched, and simulate the
    async_at_started callback firing (immediately if running, else at startup)."""
    fake_gc = _fake_gc()
    hass.set_state(CoreState.running if running else CoreState.starting)
    p_gc, p_change, p_interval, p_call_later, p_started, p_fwd = _patches(fake_gc, hass)
    with (
        p_gc,
        p_change as m_change,
        p_interval,
        p_call_later as m_cl,
        p_started as m_started,
        p_fwd,
    ):
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        if m_started.call_args is not None:  # freeze_on_start armed it
            m_started.call_args.args[1](hass)  # invoke the at-started callback
            await hass.async_block_till_done(wait_background_tasks=True)
        return fake_gc, m_change, m_cl, m_started


async def test_setup_arms_everything(hass):
    entry = _entry(hass)
    fake_gc, m_change, _cl, _started = await _setup(hass, entry)

    fake_gc.freeze.assert_called()  # startup freeze ran (install/reload path)
    hours = sorted(c.kwargs["hour"] for c in m_change.call_args_list)
    assert hours == [4, 10, 16, 22]  # daily 04:00 + re-freezes 10/16/22
    for svc in _ALL_SERVICES:
        assert hass.services.has_service(DOMAIN, svc)


async def test_setup_respects_disabled_options(hass):
    entry = _entry(
        hass, freeze_on_start=False, refreeze_interval_hours=0, daily_maintenance=False
    )
    fake_gc, m_change, m_cl, m_started = await _setup(hass, entry)

    fake_gc.freeze.assert_not_called()
    m_change.assert_not_called()  # no re-freeze slots, no daily
    m_cl.assert_not_called()
    m_started.assert_not_called()  # freeze_on_start off → no startup hook


async def test_thresholds_applied_when_enabled(hass):
    entry = _entry(
        hass,
        **{
            CONF_SET_THRESHOLDS: True,
            CONF_THRESHOLD_GEN0: 5000,
            CONF_THRESHOLD_GEN1: 20,
            CONF_THRESHOLD_GEN2: 20,
        },
    )
    fake_gc, *_ = await _setup(hass, entry)
    fake_gc.set_threshold.assert_called_with(5000, 20, 20)


async def test_thresholds_not_applied_by_default(hass):
    entry = _entry(hass)
    fake_gc, *_ = await _setup(hass, entry)
    fake_gc.set_threshold.assert_not_called()


async def test_unload_restores_overridden_thresholds(hass):
    """An overridden gc threshold is reverted through the unload path.

    Inline so gc stays patched while async_unload_entry runs restore_thresholds."""
    entry = _entry(
        hass,
        **{
            CONF_SET_THRESHOLDS: True,
            CONF_THRESHOLD_GEN0: 5000,
            CONF_THRESHOLD_GEN1: 20,
            CONF_THRESHOLD_GEN2: 20,
        },
    )
    fake_gc = _fake_gc()  # get_threshold → (2000, 10, 10)
    hass.set_state(CoreState.running)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval, p_cl, p_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        fake_gc.set_threshold.assert_called_with(5000, 20, 20)  # override applied
        fake_gc.set_threshold.reset_mock()
        with patch.object(
            hass.config_entries,
            "async_unload_platforms",
            AsyncMock(return_value=True),
        ):
            assert await async_unload_entry(hass, entry)
        fake_gc.set_threshold.assert_called_once_with(2000, 10, 10)  # reverted


async def test_count_sampler_wired_at_default_interval_and_runs_initial_sample(hass):
    """The frozen+tracked count sampler is scheduled at the default sample
    interval (5 min) and its initial background run populates the counts."""
    entry = _entry(hass, freeze_on_start=False)
    fake_gc = _fake_gc()
    fake_gc.get_freeze_count.return_value = 1234
    fake_gc.get_objects.return_value = [1, 2, 3]
    hass.set_state(CoreState.running)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval as m_interval, p_cl, p_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert m_interval.call_args.args[2] == timedelta(minutes=5)
        controller = hass.data[DOMAIN][entry.entry_id].controller
        assert controller.frozen_count == 1234  # initial sample ran off the loop
        assert controller.tracked_count == 3


async def test_automatic_gc_is_off_from_setup_until_the_startup_freeze(hass):
    """On a real start with pause_gc_until_freeze, automatic collection is
    turned off at setup and back on once the startup freeze has run."""
    entry = _entry(hass, pause_gc_until_freeze=True, startup_delay_seconds=120)
    fake_gc = _fake_gc()
    fake_gc.isenabled.return_value = True
    hass.set_state(CoreState.starting)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval, p_cl as m_cl, p_started as m_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        fake_gc.disable.assert_called_once()
        fake_gc.enable.assert_not_called()
        m_started.call_args.args[1](hass)  # Home Assistant has started
        freeze = next(c for c in m_cl.call_args_list if c.args[1] == 120).args[2]
        fake_gc.enable.assert_not_called()  # still settling
        await freeze(None)
        fake_gc.freeze.assert_called_once()
        fake_gc.enable.assert_called_once()


async def test_the_watchdog_turns_automatic_gc_back_on(hass):
    """A start that never reaches its freeze must not leave the collector off."""
    from custom_components.gc_manager.const import PAUSE_GC_WATCHDOG_SECONDS

    entry = _entry(hass, pause_gc_until_freeze=True)
    fake_gc = _fake_gc()
    fake_gc.isenabled.return_value = True
    hass.set_state(CoreState.starting)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval, p_cl as m_cl, p_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        watchdog = next(
            c for c in m_cl.call_args_list if c.args[1] == PAUSE_GC_WATCHDOG_SECONDS
        ).args[2]
        watchdog(None)
        fake_gc.enable.assert_called_once()
        watchdog(None)
        fake_gc.enable.assert_called_once()  # only ever undoes its own pause


async def test_unload_turns_automatic_gc_back_on(hass):
    entry = _entry(hass, pause_gc_until_freeze=True)
    fake_gc = _fake_gc()
    fake_gc.isenabled.return_value = True
    hass.set_state(CoreState.starting)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with (
        p_gc,
        p_change,
        p_interval,
        p_cl,
        p_started,
        p_fwd,
        patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        ),
    ):
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        fake_gc.disable.assert_called_once()
        assert await async_unload_entry(hass, entry)
        fake_gc.enable.assert_called_once()


async def test_automatic_gc_is_left_alone_by_default_and_on_a_reload(hass):
    for opts, state in (
        ({}, CoreState.starting),
        ({"pause_gc_until_freeze": True}, CoreState.running),
    ):
        entry = _entry(hass, **opts)
        fake_gc = _fake_gc()
        fake_gc.isenabled.return_value = True
        hass.set_state(state)
        p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
        with p_gc, p_change, p_interval, p_cl, p_started, p_fwd:
            assert await async_setup_entry(hass, entry)
            await hass.async_block_till_done(wait_background_tasks=True)
            fake_gc.disable.assert_not_called()
        hass.data.pop(DOMAIN, None)
        await hass.config_entries.async_remove(entry.entry_id)


async def test_count_sampler_honors_configured_interval(hass):
    """A user-supplied sample_interval_minutes replaces the 5-min default."""
    entry = _entry(hass, freeze_on_start=False, **{CONF_SAMPLE_INTERVAL_MINUTES: 15})
    fake_gc = _fake_gc()
    hass.set_state(CoreState.running)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval as m_interval, p_cl, p_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert m_interval.call_args.args[2] == timedelta(minutes=15)


async def test_count_sampler_skips_while_both_count_sensors_are_disabled(hass):
    """The frozen/tracked walks hold the GIL for their whole length, so with
    both count sensors disabled there is nothing to sample for: no walk runs.
    Re-enabling one walks only that set on the next tick."""
    from homeassistant.helpers import entity_registry as er

    entry = _entry(hass, freeze_on_start=False)
    reg = er.async_get(hass)
    for key in ("frozen_objects", "tracked_objects"):
        reg.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}_{key}",
            config_entry=entry,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
    fake_gc = _fake_gc()
    hass.set_state(CoreState.running)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval as m_interval, p_cl, p_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        controller = hass.data[DOMAIN][entry.entry_id].controller
        fake_gc.get_freeze_count.assert_not_called()
        fake_gc.get_objects.assert_not_called()
        assert controller.frozen_count is None
        # enable tracked only: the next tick walks only the tracked set
        eid = reg.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_tracked_objects"
        )
        reg.async_update_entity(eid, disabled_by=None)
        await m_interval.call_args.args[1]()
        fake_gc.get_objects.assert_called_once()
        fake_gc.get_freeze_count.assert_not_called()
        assert controller.tracked_count == 0
        assert controller.frozen_count is None


async def test_count_sampler_walks_only_the_enabled_sensor(hass):
    """Frozen on, tracked off: only the frozen set is walked."""
    from homeassistant.helpers import entity_registry as er

    entry = _entry(hass, freeze_on_start=False)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_tracked_objects",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    fake_gc = _fake_gc()
    hass.set_state(CoreState.running)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval, p_cl, p_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        controller = hass.data[DOMAIN][entry.entry_id].controller
    fake_gc.get_freeze_count.assert_called_once()
    fake_gc.get_objects.assert_not_called()
    assert controller.frozen_count == 5000
    assert controller.tracked_count is None


async def test_install_reload_freezes_immediately_no_delay(hass):
    entry = _entry(hass)
    fake_gc, _change, m_cl, _started = await _setup(hass, entry, running=True)
    fake_gc.freeze.assert_called()
    m_cl.assert_not_called()  # no settle delay on the running path


async def test_maintenance_off_periodic_does_full_maintenance(hass):
    """With daily maintenance off, the periodic pass is a full unfreeze+collect+
    freeze (so frozen-then-dead cycles don't accumulate), not a bare re-freeze.

    Inline so the captured slot action runs while gc is still patched."""
    entry = _entry(hass, daily_maintenance=False, freeze_on_start=False)
    fake_gc = _fake_gc()
    hass.set_state(CoreState.running)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change as m_change, p_interval, p_cl, p_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        action = m_change.call_args_list[0].args[1]  # any slot is a re-freeze
        fake_gc.unfreeze.reset_mock()
        await action(None)
        await hass.async_block_till_done(wait_background_tasks=True)
        fake_gc.unfreeze.assert_called()  # maintenance path, not plain re-freeze
        last = hass.data[DOMAIN][entry.entry_id].controller.last_result
        assert last.action == "periodic maintenance (unfreeze+collect+freeze)"


async def test_maintain_service_is_labelled_manual(hass):
    entry = _entry(hass, freeze_on_start=False)
    fake_gc = _fake_gc()
    hass.set_state(CoreState.running)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval, p_cl, p_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        await hass.services.async_call(DOMAIN, SERVICE_MAINTAIN, blocking=True)
        last = hass.data[DOMAIN][entry.entry_id].controller.last_result
        assert last.action == "manual maintenance (service)"


async def test_restart_schedules_freeze_via_settle_timer(hass):
    entry = _entry(hass)  # default 120s delay
    fake_gc = _fake_gc()
    hass.set_state(CoreState.starting)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval, p_cl as m_cl, p_started as m_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        fake_gc.freeze.assert_not_called()
        m_cl.assert_not_called()

        m_started.call_args.args[1](hass)  # started fires
        await hass.async_block_till_done(wait_background_tasks=True)
        fake_gc.freeze.assert_not_called()  # deferred to the settle timer
        m_cl.assert_called_once()
        assert m_cl.call_args.args[1] == 120

        await m_cl.call_args.args[2](None)  # fire the settle timer
        await hass.async_block_till_done(wait_background_tasks=True)
        fake_gc.freeze.assert_called()


async def test_restart_zero_delay_freezes_at_startup(hass):
    entry = _entry(hass, **{CONF_STARTUP_DELAY_SECONDS: 0})
    fake_gc = _fake_gc()
    hass.set_state(CoreState.starting)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval, p_cl as m_cl, p_started as m_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        m_started.call_args.args[1](hass)  # started fires
        await hass.async_block_till_done(wait_background_tasks=True)
        # delay 0 → freeze on the next tick (background task), not a settle timer
        m_cl.assert_not_called()
        fake_gc.freeze.assert_called()


async def test_partial_setup_failure_tears_down(hass):
    """If platform setup raises, undo the probe/thresholds/timers (no leak)."""
    entry = _entry(hass)
    fake_gc = _fake_gc()
    hass.set_state(CoreState.running)
    p_gc, p_change, p_interval, p_cl, p_started, _ = _patches(fake_gc, hass)
    with (
        p_gc,
        p_change,
        p_interval,
        p_cl,
        p_started as m_started,
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        with pytest.raises(RuntimeError):
            await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert fake_gc.callbacks == []  # controller.stop() removed the probe
    # Freeze arming (async_at_started) runs only after a successful forward, so a
    # failing one never reaches it — pins the ordering (arm before forward → this
    # fails). Matters because on the running path async_at_started freezes inline.
    m_started.assert_not_called()
    assert DOMAIN not in hass.data  # shared state dropped
    for svc in _ALL_SERVICES:
        assert not hass.services.has_service(DOMAIN, svc)


async def test_remove_entry_unfreezes(hass):
    entry = _entry(hass)
    fake_gc = _fake_gc()
    with patch("custom_components.gc_manager.gc", fake_gc):
        await async_remove_entry(hass, entry)
    fake_gc.unfreeze.assert_called_once()  # restore default gc state on uninstall


async def test_unload_cancels_and_removes(hass):
    entry = _entry(hass)  # 3 re-freeze slots + 1 daily = 4 time-change unsubs
    _fg, m_change, _cl, _started = await _setup(hass, entry)

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await async_unload_entry(hass, entry)

    assert m_change.return_value.call_count == 4  # all time-changes cancelled
    assert not hass.services.has_service(DOMAIN, SERVICE_FREEZE)
    assert DOMAIN not in hass.data


async def _fire_first_refreeze_slot(hass, entry, fake_gc, m_change):
    action = m_change.call_args_list[0].args[1]  # slots come before the daily job
    with patch("custom_components.gc_manager.gc_controller.gc", fake_gc):
        await action(None)
        await hass.async_block_till_done(wait_background_tasks=True)


async def test_refreeze_waits_for_a_gen2_pause_at_the_target(hass):
    """With a pause target set, the slot re-freezes only once an automatic gen-2
    pause since the last freeze reached it; the unfrozen heap has to hurt first."""
    entry = _entry(hass, freeze_on_start=False, **{CONF_REFREEZE_PAUSE_MS: 200})
    fake_gc, m_change, *_ = await _setup(hass, entry)
    controller = hass.data[DOMAIN][entry.entry_id].controller

    await _fire_first_refreeze_slot(hass, entry, fake_gc, m_change)
    fake_gc.freeze.assert_not_called()  # nothing measured yet

    controller.peak_pause_ms = 199.0
    await _fire_first_refreeze_slot(hass, entry, fake_gc, m_change)
    fake_gc.freeze.assert_not_called()  # below target

    controller.peak_pause_ms = 200.0
    await _fire_first_refreeze_slot(hass, entry, fake_gc, m_change)
    fake_gc.freeze.assert_called_once()


async def test_refreeze_target_zero_keeps_the_unconditional_schedule(hass):
    entry = _entry(hass, freeze_on_start=False, **{CONF_REFREEZE_PAUSE_MS: 0})
    fake_gc, m_change, *_ = await _setup(hass, entry)
    await _fire_first_refreeze_slot(hass, entry, fake_gc, m_change)
    fake_gc.freeze.assert_called_once()


async def test_refreeze_target_does_not_gate_the_maintenance_substitute(hass):
    """With daily maintenance off the periodic pass is the only full reset, which
    is about memory rather than pauses, so it keeps running on schedule."""
    entry = _entry(
        hass,
        freeze_on_start=False,
        **{CONF_DAILY_MAINTENANCE: False, CONF_REFREEZE_PAUSE_MS: 200},
    )
    fake_gc, m_change, *_ = await _setup(hass, entry)
    await _fire_first_refreeze_slot(hass, entry, fake_gc, m_change)
    fake_gc.unfreeze.assert_called_once()
    fake_gc.freeze.assert_called_once()


async def test_cancelled_setup_cleans_up_and_can_retry(hass):
    entry = _entry(hass, set_thresholds=True)
    fake_gc = _fake_gc()
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with (
        p_gc,
        p_change as change,
        p_interval as interval,
        p_cl,
        p_started as started,
        p_fwd as forward,
    ):
        forward.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert fake_gc.callbacks == []
        assert DOMAIN not in hass.data
        fake_gc.set_threshold.assert_called_with(2000, 10, 10)
        assert change.return_value.call_count == 4
        interval.return_value.assert_called_once()
        started.assert_not_called()
        for service in _ALL_SERVICES:
            assert not hass.services.has_service(DOMAIN, service)

        forward.side_effect = None
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert len(fake_gc.callbacks) == 1
        for service in _ALL_SERVICES:
            assert hass.services.has_service(DOMAIN, service)
        with patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        ):
            assert await async_unload_entry(hass, entry)
        assert fake_gc.callbacks == []


@pytest.mark.parametrize("origin", ["schedule", "service", "startup"])
@pytest.mark.parametrize("remove_directly", [False, True])
async def test_teardown_drains_dispatched_work(hass, origin, remove_directly):
    entry = _entry(hass, freeze_on_start=origin == "startup")
    fake_gc = _fake_gc()
    entered, release = threading.Event(), threading.Event()

    def _collect():
        entered.set()
        assert release.wait(5)
        return 1

    fake_gc.collect.side_effect = _collect
    hass.set_state(CoreState.starting)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with (
        p_gc,
        p_change as change,
        p_interval,
        p_cl as later,
        p_started as started,
        p_fwd,
        patch("custom_components.gc_manager.gc", fake_gc),
        patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        ),
    ):
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        controller = hass.data[DOMAIN][entry.entry_id].controller
        stale_schedule = change.call_args_list[0].args[1]
        if origin == "schedule":
            operation = stale_schedule(None)
        elif origin == "service":
            operation = hass.services.async_call(DOMAIN, SERVICE_FREEZE, blocking=True)
        else:
            started.call_args.args[1](hass)
            operation = later.call_args.args[2](None)
        task = asyncio.create_task(operation)
        teardown = None
        try:
            assert await hass.async_add_executor_job(entered.wait, 2)
            teardown = asyncio.create_task(
                async_remove_entry(hass, entry)
                if remove_directly
                else async_unload_entry(hass, entry)
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert controller._closing
            assert not teardown.done()
            assert DOMAIN in hass.data  # retained until the old worker drains
        finally:
            release.set()
            await task
            if teardown is not None:
                await teardown
        if not remove_directly:
            fake_gc.unfreeze.assert_not_called()  # reload continuity is deliberate
            await async_remove_entry(hass, entry)
        names = [call[0] for call in fake_gc.method_calls]
        assert names.index("freeze") < names.index("unfreeze")
        assert DOMAIN not in hass.data
        fake_gc.reset_mock()
        # Already dispatched callbacks/service handlers cannot restart a closed controller.
        await stale_schedule(None)
        await controller.async_collect_and_freeze("late startup/service")
        await controller.async_maintenance()
        await controller.async_unfreeze()
        await controller.async_refresh_counts()
        fake_gc.freeze.assert_not_called()
        fake_gc.collect.assert_not_called()
        fake_gc.unfreeze.assert_not_called()
        fake_gc.get_objects.assert_not_called()
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.data[DOMAIN][entry.entry_id].controller is not controller
        assert await async_unload_entry(hass, entry)


async def test_replacement_setup_waits_for_previous_controller(hass):
    entry = _entry(hass, freeze_on_start=False)
    fake_gc = _fake_gc()
    entered, release = threading.Event(), threading.Event()

    def _collect():
        entered.set()
        assert release.wait(5)
        return 1

    fake_gc.collect.side_effect = _collect
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with p_gc, p_change, p_interval, p_cl, p_started, p_fwd:
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        previous = hass.data[DOMAIN][entry.entry_id].controller
        task = asyncio.create_task(previous.async_collect_and_freeze("old controller"))
        replacement = None
        try:
            assert await hass.async_add_executor_job(entered.wait, 2)
            replacement = asyncio.create_task(async_setup_entry(hass, entry))
            await asyncio.sleep(0)
            assert not replacement.done()
            assert hass.data[DOMAIN][entry.entry_id].controller is previous
            assert len(fake_gc.callbacks) == 1
        finally:
            release.set()
            await task
            if replacement is not None:
                assert await replacement
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.data[DOMAIN][entry.entry_id].controller is not previous
        assert len(fake_gc.callbacks) == 1
        assert await previous.async_collect_and_freeze("late") is None
        with patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        ):
            assert await async_unload_entry(hass, entry)


async def test_unload_on_disable_unfreezes(hass):
    """Disabling the entry is indefinite (unlike a reload), so the heap is thawed
    rather than left frozen with no maintenance to reclaim it."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_FREEZE_ON_START: True},
        entry_id="gcm",
        disabled_by=ConfigEntryDisabler.USER,
    )
    entry.add_to_hass(hass)
    await _setup(hass, entry)
    fake_gc = MagicMock()
    with (
        patch("custom_components.gc_manager.gc", fake_gc),
        patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        ),
    ):
        assert await async_unload_entry(hass, entry)
    fake_gc.unfreeze.assert_called_once()


async def test_unload_for_reload_keeps_the_heap_frozen(hass):
    entry = _entry(hass)
    await _setup(hass, entry)
    fake_gc = MagicMock()
    with (
        patch("custom_components.gc_manager.gc", fake_gc),
        patch.object(
            hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
        ),
    ):
        assert await async_unload_entry(hass, entry)
    fake_gc.unfreeze.assert_not_called()


async def test_disable_through_ha_unfreezes_but_reload_does_not(hass):
    entry = _entry(hass, freeze_on_start=False)
    fake_gc = _fake_gc()
    p_gc, p_change, p_interval, p_cl, p_started, _ = _patches(fake_gc, hass)
    with (
        p_gc,
        p_change,
        p_interval,
        p_cl,
        p_started,
        patch("custom_components.gc_manager.gc", fake_gc),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        fake_gc.unfreeze.assert_not_called()

        await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.NOT_LOADED
    fake_gc.unfreeze.assert_called_once()


async def test_scheduled_ops_wait_for_the_startup_freeze(hass):
    """A re-freeze or daily slot that fires while the startup freeze is still
    pending must not run: it would freeze startup-transient objects."""
    entry = _entry(hass, startup_delay_seconds=120)
    fake_gc = _fake_gc()
    hass.set_state(CoreState.starting)
    p_gc, p_change, p_interval, p_cl, p_started, p_fwd = _patches(fake_gc, hass)
    with (
        p_gc,
        p_change as m_change,
        p_interval,
        p_cl as m_cl,
        p_started as m_started,
        p_fwd,
    ):
        assert await async_setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        refreeze = m_change.call_args_list[0].args[1]
        daily = m_change.call_args_list[-1].args[1]
        await refreeze(None)
        await daily(None)
        fake_gc.freeze.assert_not_called()

        m_started.call_args.args[1](hass)
        await next(c for c in m_cl.call_args_list if c.args[1] == 120).args[2](None)
        assert fake_gc.freeze.call_count == 1  # the startup freeze itself

        await daily(None)
        assert fake_gc.freeze.call_count == 2


async def test_reload_startup_freeze_opens_the_gate(hass):
    """Already running (install/reload): the immediate startup freeze opens it."""
    entry = _entry(hass)
    fake_gc, m_change, *_ = await _setup(hass, entry)
    assert hass.data[DOMAIN][entry.entry_id].startup_ready
    assert fake_gc.freeze.call_count == 1
    daily = m_change.call_args_list[-1].args[1]
    with patch("custom_components.gc_manager.gc_controller.gc", fake_gc):
        await daily(None)
    assert fake_gc.freeze.call_count == 2


async def test_maintenance_substitute_waits_for_the_startup_freeze(hass):
    """With daily off, the periodic maintenance slot is gated too."""
    entry = _entry(hass, **{CONF_DAILY_MAINTENANCE: False}, startup_delay_seconds=120)
    fake_gc, m_change, m_cl, _ = await _setup(hass, entry, running=False)
    await _fire_first_refreeze_slot(hass, entry, fake_gc, m_change)
    fake_gc.unfreeze.assert_not_called()
    fake_gc.freeze.assert_not_called()

    startup = next(c for c in m_cl.call_args_list if c.args[1] == 120).args[2]
    with patch("custom_components.gc_manager.gc_controller.gc", fake_gc):
        await startup(None)
    controller = hass.data[DOMAIN][entry.entry_id].controller
    controller.last_freeze_at -= timedelta(hours=4)  # past the debounce
    await _fire_first_refreeze_slot(hass, entry, fake_gc, m_change)
    fake_gc.unfreeze.assert_called_once()


@pytest.fixture
def keep_modules():
    """Put the originally imported modules back so other tests' patches still hit them."""
    saved = {
        n: m
        for n, m in sys.modules.items()
        if n.startswith("custom_components.gc_manager")
    }
    yield
    for name in [
        n for n in sys.modules if n.startswith("custom_components.gc_manager")
    ]:
        del sys.modules[name]
    sys.modules.update(saved)


async def test_reload_code_replaces_the_modules(hass, keep_modules):
    """gc_manager.reload_code re-imports the package and sets the entry up again."""
    entry = _entry(hass, **{CONF_FREEZE_ON_START: False, CONF_SET_THRESHOLDS: False})
    hass.set_state(CoreState.running)
    with patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.state is ConfigEntryState.LOADED
        old = sys.modules["custom_components.gc_manager"]
        old_data = hass.data[DOMAIN][entry.entry_id]

        await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.LOADED
    assert sys.modules["custom_components.gc_manager"] is not old
    assert hass.data[DOMAIN][entry.entry_id] is not old_data
    assert hass.services.has_service(DOMAIN, "reload_code")
    assert hass.services.has_service(DOMAIN, SERVICE_FREEZE)
    # unloading the last entry removes the gc services but never reload_code
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass.services.has_service(DOMAIN, "reload_code")
    assert not hass.services.has_service(DOMAIN, SERVICE_FREEZE)


PKG = "custom_components.gc_manager"


@pytest.fixture
async def loaded_entry(hass):
    entry = _entry(hass, **{CONF_FREEZE_ON_START: False, CONF_SET_THRESHOLDS: False})
    hass.set_state(CoreState.running)
    with patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        yield entry


# reload_code: rollback, refusing overlaps, the restart guard (the behaviour of ha-hot-reload).


@pytest.fixture
def keep_code():
    """Put the original modules and config flow handler back after a test that swaps them."""
    saved = {n: m for n, m in sys.modules.items() if n.startswith(PKG)}
    flow = config_entries.HANDLERS.get(DOMAIN)
    yield
    for name in [n for n in sys.modules if n.startswith(PKG)]:
        del sys.modules[name]
    sys.modules.update(saved)
    setattr(sys.modules[PKG.rpartition(".")[0]], PKG.rpartition(".")[2], saved[PKG])
    config_entries.HANDLERS[DOMAIN] = flow


async def _call(hass) -> None:
    await hass.services.async_call(DOMAIN, "reload_code", {}, blocking=True)
    await hass.async_block_till_done()


def _events(hass) -> list[dict]:
    events: list[dict] = []
    hass.bus.async_listen("hot_reload", lambda e: events.append(e.data))
    return events


def _refuse_unload(hass, entry_id: str, when=lambda: True, failure=False):
    """Make async_unload return False (or raise `failure`) for one entry."""
    real = hass.config_entries.async_unload

    async def unload(eid, *args, **kwargs):
        if eid == entry_id and when():
            if isinstance(failure, Exception):
                raise failure
            return failure
        return await real(eid, *args, **kwargs)

    return patch.object(hass.config_entries, "async_unload", unload)


def _fail_setup_once(hass):
    """Make the first async_setup fail the way a new code's broken setup does."""
    real_setup = ConfigEntries.async_setup
    calls = []

    async def setup(self, entry_id, *args, **kwargs):
        calls.append(entry_id)
        if len(calls) == 1:
            self.async_get_entry(entry_id)._async_set_state(
                hass, ConfigEntryState.SETUP_ERROR, "boom"
            )
            return False
        return await real_setup(self, entry_id, *args, **kwargs)

    return patch.object(ConfigEntries, "async_setup", setup)


def _fail_import_after_flow(*_args) -> None:
    """A new code whose config_flow imports (and registers its handler) and then fails."""
    importlib.import_module(f"{PKG}.config_flow")
    raise ImportError("boom")


async def test_reload_code_refreshes_the_integration_record(
    hass, loaded_entry, keep_code
):
    """reload_code swaps Home Assistant's cached Integration and drops cached translations."""
    from homeassistant.loader import DATA_INTEGRATIONS

    old = hass.data[DATA_INTEGRATIONS][DOMAIN]
    with patch(f"{PKG}.async_invalidate_translations") as invalidate:
        await _call(hass)
    assert hass.data[DATA_INTEGRATIONS][DOMAIN] is not old
    invalidate.assert_called_once_with(hass, {DOMAIN})


async def test_reload_code_refuses_when_home_assistant_rejects_the_files(
    hass, loaded_entry, keep_code
):
    from homeassistant.loader import DATA_INTEGRATIONS

    old = hass.data[DATA_INTEGRATIONS][DOMAIN]
    with (
        patch(f"{PKG}.async_get_custom_components", AsyncMock(return_value={})),
        pytest.raises(HomeAssistantError, match="does not accept the files"),
    ):
        await _call(hass)
    assert hass.data[DATA_INTEGRATIONS][DOMAIN] is old
    assert loaded_entry.state is ConfigEntryState.LOADED


async def test_reload_code_rollback_restores_the_integration_record(
    hass, loaded_entry, keep_code
):
    from homeassistant.loader import DATA_INTEGRATIONS

    old = hass.data[DATA_INTEGRATIONS][DOMAIN]
    with (
        patch(f"{PKG}._import_code", _fail_import_after_flow),
        pytest.raises(HomeAssistantError, match="previous code is running"),
    ):
        await _call(hass)
    assert hass.data[DATA_INTEGRATIONS][DOMAIN] is old


async def test_reload_code_fires_an_event_with_both_versions(
    hass, loaded_entry, keep_code
):
    events = _events(hass)
    await _call(hass)
    version = sys.modules[PKG]._CODE_VERSION
    assert events == [
        {
            "domain": DOMAIN,
            "ok": True,
            "version": version,
            "previous_version": version,
            "error": None,
        }
    ]


async def test_an_import_error_puts_the_previous_code_back(
    hass, loaded_entry, keep_code
):
    old = sys.modules[PKG]
    old_flow = config_entries.HANDLERS[DOMAIN]
    events = _events(hass)
    with (
        patch.object(old, "_import_code", _fail_import_after_flow),
        pytest.raises(HomeAssistantError, match="previous code is running again"),
    ):
        await _call(hass)
    await hass.async_block_till_done()

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old
    assert (
        config_entries.HANDLERS[DOMAIN] is old_flow
    )  # the new flow class was swapped out again
    assert [(e["ok"], e["version"] == e["previous_version"]) for e in events] == [
        (False, True)
    ]
    assert hass.services.has_service(DOMAIN, "reload_code")
    await _call(hass)  # not latched: the action works again


async def test_a_rollback_removes_a_handler_that_was_not_registered(
    hass, loaded_entry, keep_code
):
    real_get = config_entries.HANDLERS.get
    with (  # the snapshot sees none, so the rollback removes the class the import registered
        patch.object(
            config_entries.HANDLERS,
            "get",
            lambda k, d=None: None if k == DOMAIN else real_get(k, d),
        ),
        patch.object(sys.modules[PKG], "_import_code", _fail_import_after_flow),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass)
    assert DOMAIN not in config_entries.HANDLERS


async def test_a_setup_error_puts_the_previous_code_back(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    with (
        _fail_setup_once(hass),
        pytest.raises(HomeAssistantError, match="did not set up"),
    ):
        await _call(hass)

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old


def test_syntax_error_names_the_file_and_line(tmp_path):
    module = sys.modules[PKG]
    (tmp_path / "__init__.py").write_text("x = 1\n")
    with patch.object(module, "__file__", str(tmp_path / "__init__.py")):
        assert module._syntax_error() is None
        (tmp_path / "bad.py").write_text("x = 1\ndef (:\n")
        assert module._syntax_error().startswith("bad.py line 2: ")


async def test_a_syntax_error_unloads_nothing(hass, loaded_entry, keep_code):
    old = sys.modules[PKG]
    events = _events(hass)
    with (
        patch.object(old, "_syntax_error", lambda: "x.py line 3: bad"),
        pytest.raises(HomeAssistantError, match=r"not reloaded: x.py line 3"),
    ):
        await _call(hass)
    await hass.async_block_till_done()

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old
    assert [e["ok"] for e in events] == [False]


async def test_overlapping_reloads_are_refused(hass, loaded_entry):
    hass.data[f"{DOMAIN}_reloading"] = True  # as while another call imports
    with pytest.raises(HomeAssistantError, match="already reloading"):
        await _call(hass)
    assert loaded_entry.state is ConfigEntryState.LOADED


async def test_a_refused_unload_sets_the_earlier_entries_up_again(
    hass, loaded_entry, keep_code
):
    second = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    second.add_to_hass(hass)
    old = sys.modules[PKG]
    with (
        _refuse_unload(hass, second.entry_id),
        pytest.raises(HomeAssistantError, match="Second did not unload"),
    ):
        await _call(hass)

    assert loaded_entry.state is ConfigEntryState.LOADED
    assert sys.modules[PKG] is old
    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)  # latched: the stuck entry may be partly torn down


async def test_a_refused_unload_names_entries_that_stay_down(
    hass, loaded_entry, keep_code
):
    second = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    second.add_to_hass(hass)
    real_setup = hass.config_entries.async_setup

    async def setup(eid, *args, **kwargs):
        if eid == loaded_entry.entry_id:
            raise RuntimeError("boom")
        return await real_setup(eid, *args, **kwargs)

    with (
        _refuse_unload(hass, second.entry_id),
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match="did not set up again either"),
    ):
        await _call(hass)


async def test_entities_left_after_an_unload_block_the_swap(
    hass, loaded_entry, keep_code
):
    old = sys.modules[PKG]
    leftover = SimpleNamespace(
        config_entry=loaded_entry, entities={"sensor.x": object()}
    )
    with (
        patch.object(old, "async_get_platforms", lambda *a: [leftover]),
        pytest.raises(HomeAssistantError, match="left entities behind"),
    ):
        await _call(hass)

    assert sys.modules[PKG] is old
    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)


@pytest.mark.parametrize("failure", [False, OperationNotAllowed("nope")])
async def test_a_refused_unload_in_the_rollback_keeps_the_new_code_and_guards(
    hass, loaded_entry, keep_code, failure
):
    old = sys.modules[PKG]
    swapped = []

    def fail(*_args) -> None:
        swapped.append(True)
        raise ImportError("boom")

    with (
        patch.object(old, "_import_code", fail),
        _refuse_unload(hass, loaded_entry.entry_id, lambda: bool(swapped), failure),
        pytest.raises(
            HomeAssistantError, match="did not unload, so the previous code was not"
        ),
    ):
        await _call(hass)

    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)  # the guard replaced the candidate's handler


async def test_failed_platform_cleanup_in_the_rollback_keeps_the_new_code(
    hass, loaded_entry, keep_code
):
    old = sys.modules[PKG]
    leftover = SimpleNamespace(
        config_entry=loaded_entry, domain="sensor", entities={"sensor.x": object()}
    )

    real_unload = hass.config_entries.async_forward_entry_unload

    async def forward_unload(*args):
        if (
            loaded_entry.state is ConfigEntryState.SETUP_ERROR
        ):  # the rollback's own cleanup
            raise RuntimeError("cannot unload")
        return await real_unload(*args)

    def platforms(*_args):  # the new code's platform is up once its setup has failed
        return [leftover] if loaded_entry.state is ConfigEntryState.SETUP_ERROR else []

    with (
        _fail_setup_once(hass),
        patch.object(old, "async_get_platforms", platforms),
        patch.object(hass.config_entries, "async_forward_entry_unload", forward_unload),
        pytest.raises(HomeAssistantError, match="did not unload"),
    ):
        await _call(hass)

    with pytest.raises(HomeAssistantError, match="last rollback left"):
        await _call(hass)


async def test_an_entry_removed_during_the_reload_is_skipped(
    hass, loaded_entry, keep_code
):
    other = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    other.add_to_hass(hass)
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id, *args, **kwargs):
        if (
            entry_id == loaded_entry.entry_id
        ):  # first to be set up: the other goes away meanwhile
            await hass.config_entries.async_remove(other.entry_id)
        return await real_setup(entry_id, *args, **kwargs)

    with patch.object(hass.config_entries, "async_setup", setup):
        await _call(hass)

    assert hass.config_entries.async_get_entry(other.entry_id) is None
    assert loaded_entry.state is ConfigEntryState.LOADED


async def test_a_setup_that_raises_after_the_swap_puts_the_previous_code_back(
    hass, loaded_entry, keep_code
):
    old = sys.modules[PKG]
    real_setup = hass.config_entries.async_setup
    raised = []

    async def setup(entry_id, *args, **kwargs):
        if not raised:  # the new code's setup call
            raised.append(True)
            raise OperationNotAllowed("state changed")
        return await real_setup(entry_id, *args, **kwargs)

    with (
        patch.object(hass.config_entries, "async_setup", setup),
        pytest.raises(HomeAssistantError, match="previous code is running again"),
    ):
        await _call(hass)

    assert sys.modules[PKG] is old
    assert loaded_entry.state is ConfigEntryState.LOADED


# The Marketplace's "Restart required" repair.


def _repair(hass, version: str, issue_domain: str = DOMAIN) -> str:
    issue_id = f"restart_required_{issue_domain}/{version}"
    ir.async_create_issue(
        hass,
        "marketplace",
        issue_id,
        is_fixable=True,
        issue_domain=issue_domain,
        severity=ir.IssueSeverity.WARNING,
        translation_key="restart_required",
    )
    return issue_id


def _repairs(hass) -> set[str]:
    return {i for (d, i) in ir.async_get(hass).issues if d == "marketplace"}


async def test_an_update_with_no_python_change_clears_its_repair(hass, loaded_entry):
    other = _repair(hass, "9.9.9", issue_domain="someone_else")
    issue = _repair(hass, "9.9.9")
    await hass.async_block_till_done()
    assert _repairs(hass) == {other}  # another integration's repair is left alone
    assert issue not in _repairs(hass)


async def test_a_repair_for_changed_code_waits(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):
        issue = _repair(hass, "9.9.9")
        await hass.async_block_till_done()
    assert issue in _repairs(hass)


async def test_a_repair_is_left_when_the_code_cannot_be_hashed(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", None):
        issue = _repair(hass, "9.9.9")
        await hass.async_block_till_done()
    assert issue in _repairs(hass)


def test_code_signature_is_none_when_a_file_cannot_be_read():
    with patch.object(Path, "read_bytes", side_effect=OSError):
        assert sys.modules[PKG]._code_signature() is None


async def test_one_listener_and_it_goes_with_the_last_entry(hass, loaded_entry):
    data = hass.data[f"{DOMAIN}_hot_reload"]
    assert "unsub" in data
    other = MockConfigEntry(domain=DOMAIN, title="Second", entry_id="second_entry_id")
    sys.modules[PKG]._unload_entry_done(hass, other)  # the loaded entry is still there
    assert "unsub" in data
    assert await hass.config_entries.async_unload(loaded_entry.entry_id)
    await hass.async_block_till_done()
    assert "unsub" not in data


async def test_a_second_entry_setup_keeps_the_one_listener(hass, loaded_entry):
    data = hass.data[f"{DOMAIN}_hot_reload"]
    unsub = data["unsub"]
    await sys.modules[PKG]._async_setup_entry_done(hass)
    assert data["unsub"] is unsub


async def test_a_failed_unload_keeps_listening(hass, loaded_entry):
    async def refuse(*_args):
        return False

    with patch.object(hass.config_entries, "async_unload_platforms", refuse):
        assert not await sys.modules[PKG].async_unload_entry(hass, loaded_entry)
    assert "unsub" in hass.data[f"{DOMAIN}_hot_reload"]


def _manifest(**changes):
    """Make the package's manifest.json read back with `changes`, as an update would leave it."""
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        text = real(self, *args, **kwargs)
        if self.name == "manifest.json" and self.parent.name == PKG.rpartition(".")[2]:
            return json.dumps(json.loads(text) | changes)
        return text

    return patch.object(Path, "read_text", read_text)


async def test_a_rollback_leaves_the_restart_repair(hass, loaded_entry, keep_code):
    MockConfigEntry(
        domain=DOMAIN, title="Second", entry_id="second_entry_id"
    ).add_to_hass(hass)
    with patch.object(
        sys.modules[PKG], "_RUNNING_CODE", "changed"
    ):  # so it is not cleared at once
        waiting = _repair(hass, sys.modules[PKG]._CODE_VERSION)
        await hass.async_block_till_done()
    real_setup = ConfigEntries.async_setup

    async def setup(self, entry_id, *args, **kwargs):
        if (
            entry_id == "second_entry_id"
        ):  # the second entry's setup fails on the new code
            self.async_get_entry(entry_id)._async_set_state(
                hass, ConfigEntryState.SETUP_ERROR, "boom"
            )
            return False
        return await real_setup(self, entry_id, *args, **kwargs)

    with (
        patch.object(ConfigEntries, "async_setup", setup),
        pytest.raises(HomeAssistantError),
    ):
        await _call(hass)
    assert waiting in _repairs(hass)


@pytest.mark.parametrize("text", ["{", "[]"])
def test_an_unreadable_manifest_gives_no_signature(text):
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        return text if self.name == "manifest.json" else real(self, *args, **kwargs)

    with patch.object(Path, "read_text", read_text):
        assert sys.modules[PKG]._code_signature() is None
        assert sys.modules[PKG]._requirements() is None


async def test_a_repair_raised_during_the_check_is_not_cleared(hass, loaded_entry):
    with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):
        first = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    late: list[str] = []
    real = hass.async_add_executor_job

    def job(func, *args):  # a future, as the real one returns
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        late.append(_repair(hass, "9.9.9"))  # raised while the check ran
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await sys.modules[PKG]._async_clear_if_same_code(hass)

    assert _repairs(hass) == set(late)
    assert first not in _repairs(hass)


async def test_changed_requirements_leave_the_restart_repair(hass, loaded_entry):
    with patch.object(
        sys.modules[PKG], "_requirements", lambda: ["some-new-package==1.0"]
    ):
        waiting = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    assert waiting in _repairs(hass)


async def test_a_reload_with_new_requirements_leaves_the_restart_repair(
    hass, loaded_entry, keep_code
):
    with _manifest(version="2.0.0", requirements=["some-new-package==1.0"]):
        with patch.object(sys.modules[PKG], "_RUNNING_CODE", "changed"):
            waiting = _repair(hass, "v2.0.0")
            await hass.async_block_till_done()
        await _call(hass)
        assert loaded_entry.state is ConfigEntryState.LOADED
        assert waiting in _repairs(
            hass
        )  # the new package is installed only by a restart
        # A later entry setup (a retrying one that finally loads) keeps it too.
        await sys.modules[PKG]._async_setup_entry_done(hass)
        assert waiting in _repairs(hass)


async def test_a_reload_sweeps_a_frontend_only_repair_raised_during_it(
    hass, loaded_entry, keep_code
):
    real_setup = hass.config_entries.async_setup

    async def setup(entry_id, *args, **kwargs):
        _repair(hass, "1.0.1")  # raised while the new code is being set up
        return await real_setup(entry_id, *args, **kwargs)

    with patch.object(hass.config_entries, "async_setup", setup):
        await _call(hass)

    assert _repairs(hass) == set()


async def test_a_check_started_before_a_reload_does_not_clear_during_it(
    hass, loaded_entry
):
    module = sys.modules[PKG]
    with patch.object(module, "_RUNNING_CODE", "changed"):
        waiting = _repair(hass, "1.0.1")
        await hass.async_block_till_done()
    real = hass.async_add_executor_job

    def job(func, *args):  # a future, as the real one returns
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        hass.data[f"{DOMAIN}_reloading"] = True  # a reload begins while the check runs
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await module._async_clear_if_same_code(hass)
    hass.data.pop(f"{DOMAIN}_reloading", None)

    assert waiting in _repairs(hass)
    assert hass.data[f"{DOMAIN}_hot_reload"].pop("recheck")


async def test_a_repair_raised_during_the_reload_is_checked_again(hass, loaded_entry):
    hass.data[f"{DOMAIN}_reloading"] = True  # as while a reload runs
    waiting = _repair(hass, "1.0.1")
    await hass.async_block_till_done()
    assert waiting in _repairs(hass)  # left to the reload's own check
    hass.data.pop(f"{DOMAIN}_reloading")


async def test_a_repair_raised_during_the_final_check_is_checked_again(
    hass, loaded_entry, keep_code
):
    real = hass.async_add_executor_job
    late: list[str] = []

    def job(func, *args):  # a future, as the real one returns
        return asyncio.ensure_future(run(func, *args))

    async def run(func, *args):
        result = await real(func, *args)
        if getattr(func, "__name__", "") == "read" and not late:
            late.append(_repair(hass, "1.0.1"))  # during the reload's own check
        return result

    with patch.object(hass, "async_add_executor_job", job):
        await _call(hass)

    assert _repairs(hass) == set()


async def test_a_reload_with_no_entries_to_set_up_still_succeeds(
    hass, loaded_entry, keep_code
):
    await hass.config_entries.async_set_disabled_by(
        loaded_entry.entry_id, config_entries.ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    await _call(hass)
    assert loaded_entry.state is ConfigEntryState.NOT_LOADED
