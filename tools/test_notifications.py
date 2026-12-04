"""Notification regressions with HA Core and local notify actions (no phone calls).

uv run --no-project --python 3.14 --with 'homeassistant==2026.12.0' python tools/test_notifications.py
uv run --no-project --python 3.13 --with 'homeassistant==2025.11.3' --with 'pycares<5' python tools/test_notifications.py
"""

import asyncio
import sys
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from homeassistant import loader

import voluptuous as vol
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import ConfigEntries, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_integration_options import make_entry, new_flow
from custom_components import renault_ev_center as integration
from custom_components.renault_ev_center.const import DOMAIN
from custom_components.renault_ev_center.coordinator import RenaultMateCoordinator
from custom_components.renault_ev_center.departures import DayStat
from custom_components.renault_ev_center.switch import async_setup_entry as setup_switches


async def test_notifications():
    with TemporaryDirectory() as tmp:
        hass = HomeAssistant(tmp)
        hass.config_entries = ConfigEntries(hass, {})
        loader.async_setup(hass)
        await async_load_base_functionality(hass)
        entry = make_entry('Mégane', {
            'name': 'Mégane', 'notify_service': '  notify.phone  ', 'geocode_enabled': False,
            'notify_summary_time': '18:00:30', 'notify_scadenze_time': '18:00:30',
            'notify_charge_end': False, 'create_dashboard': False,
            'scadenze_enabled': True, 'scadenza_assicurazione': '2026-01-20',
            'odometer_entity': 'sensor.odo', 'battery_level_entity': 'sensor.soc',
            'range_entity': 'sensor.range', 'location_entity': 'device_tracker.car',
            'plug_entity': 'binary_sensor.plug', 'charging_entity': 'binary_sensor.charging',
        })
        other = make_entry('R5', {'notify_service': 'other_phone', 'create_dashboard': False})
        with patch.object(hass.config_entries, 'async_setup', new_callable=AsyncMock):
            await hass.config_entries.async_add(entry)
            await hass.config_entries.async_add(other)
        for entity, state in {
            'sensor.odo': '12000', 'sensor.soc': '15', 'sensor.range': '80',
            'device_tracker.car': 'home', 'binary_sensor.plug': 'off', 'binary_sensor.charging': 'off',
        }.items():
            hass.states.async_set(entity, state)
        local = ZoneInfo('Europe/Paris')
        with (
            patch.object(dt_util, 'now', return_value=datetime(2026, 1, 5, 17, 59, tzinfo=local)) as clock,
            patch.object(hass.config_entries, 'async_forward_entry_setups', new_callable=AsyncMock),
            patch.object(integration, '_integration_version', new_callable=AsyncMock, return_value='test'),
            patch.object(integration, 'async_register_static', new_callable=AsyncMock),
            patch.object(integration, 'register_card_resource', new_callable=AsyncMock),
            patch.object(RenaultMateCoordinator, 'start_source_listeners', return_value=lambda: None),
        ):
            entry._async_set_state(hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
            assert await integration.async_setup_entry(hass, entry)
            entry._async_set_state(hass, ConfigEntryState.LOADED, None)
            coord = hass.data[DOMAIN][entry.entry_id]
            assert coord.notify_service == 'notify.phone'
            assert coord.notify_summary_time == '18:00:30'
            counters = coord.store.data['counters']

            empty = await new_flow(hass, entry).async_step_init({'notify': {}})
            assert empty['data']['notify_service'] == ''
            assert empty['data']['notify_charge_end'] is False  # preserve legacy switch default
            invalid = await new_flow(hass, entry).async_step_init({'notify': {'notify_service': 'light.turn_on'}})
            assert invalid['errors'] == {'base': 'invalid_notify_action'}

            entities = Mock()
            await setup_switches(hass, entry, entities)
            assert not next(sw for sw in entities.call_args.args[0] if sw._key == 'notify_end').is_on
            for key, state in {'notify_start': 'on', 'notify_end': 'on', 'notify_daily': 'on',
                               'low_soc': 'on', 'notify_ready': 'off'}.items():
                coord.register_setting('switch', key, f'switch.{key}')
                hass.states.async_set(f'switch.{key}', state)

            async def action(name, **data):
                await hass.services.async_call(DOMAIN, name, data, blocking=True)

            async def expect_error(expected, **data):
                try:
                    await action('test_notification', **data)
                except ServiceValidationError as err:
                    assert expected in str(err), err
                else:
                    raise AssertionError(f'Expected an action error containing {expected!r}')

            await expect_error('not registered')
            await expect_error('Unknown Renault EV Center notification type', tipo='fake')
            coord.notify_service = ''
            await expect_error('No notification action configured')
            coord.notify_service = 'notify.phone'
            received, other_received = [], []
            failing = False
            attempts = 0

            async def phone(call):
                nonlocal attempts
                attempts += 1
                if failing:
                    raise RuntimeError('phone offline')
                received.append(dict(call.data))

            async def other_phone(call):
                other_received.append(dict(call.data))

            hass.services.async_register('notify', 'phone', phone)
            hass.services.async_register('notify', 'other_phone', other_phone)
            await action('test_notification')  # single-entry backward compatibility
            assert 'Mégane' in received[-1]['message'] and '{' not in received[-1]['message']
            other._async_set_state(hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
            assert await integration.async_setup_entry(hass, other)
            other._async_set_state(hass, ConfigEntryState.LOADED, None)
            await expect_error('entry_id')
            await expect_error('not loaded', entry_id='missing')
            await action('test_notification', entry_id=other.entry_id, tipo='ready')
            assert len(received) == len(other_received) == 1
            assert '{' not in other_received[0]['message']
            received.clear()

            # A failed handler propagates to tests without a second, possibly duplicate call.
            failing = True
            before = attempts
            await expect_error('phone offline', entry_id=entry.entry_id)
            assert attempts == before + 1
            await coord.async_refresh()  # cache a quiet snapshot with switches registered
            clock.return_value = clock.return_value.replace(hour=18, minute=0, second=29)
            hass.states.async_set('sensor.soc', 'unavailable')
            await coord._check_low_battery(coord.data, clock.return_value)
            assert attempts == before + 1  # missing SoC is not a flat battery
            hass.states.async_set('sensor.soc', '15')
            hass.states.async_set('binary_sensor.plug', 'on')
            await coord.async_refresh()
            assert attempts == before + 1
            snapshot = coord.data
            clock.return_value = clock.return_value.replace(second=30)
            await coord.async_refresh()  # unchanged car; two timed reminders are now due
            assert coord.data is snapshot
            assert attempts == before + 3
            assert not counters.get('last_summary') and not counters.get('last_notify')
            await coord.async_refresh()  # retry is paced
            assert attempts == before + 3

            failing = False
            for key in coord._notify_retry_after:
                coord._notify_retry_after[key] = 0  # next eligible poll
            hass.states.async_set('binary_sensor.plug', 'off')
            await coord.async_refresh()
            assert coord.data is snapshot
            assert len(received) == 3
            assert all(counters[key] == '2026-01-05' for key in ('last_summary', 'last_notify', 'last_low_notify'))
            summary = next(item['message'] for item in received if 'Km today' in item['message'])
            assert '0.0 km' in summary and 'Cost/km: not available' in summary
            await coord.async_refresh()
            assert len(received) == 3

            # Real charge transitions still work after an idle day, and never replay on idle polls.
            hass.states.async_set('binary_sensor.charging', 'on')
            await coord.async_refresh()
            assert coord.data['events']['charge_started'] and len(received) == 4
            hass.states.async_set('sensor.soc', '25')
            await coord.async_refresh()
            hass.states.async_set('binary_sensor.charging', 'off')
            await coord.async_refresh()
            await coord.async_refresh()
            assert coord.data['events']['charge_finished'] and len(received) == 5
            await coord.async_refresh()
            assert len(received) == 5

            # A learned departure uses the same timezone as HA's clock.
            hass.states.async_set('switch.notify_ready', 'on')
            clock.return_value = datetime(2026, 1, 5, 19, 0, tzinfo=local)
            coord._dep_stats = {0: DayStat(0, 4, 150, 150, 20.5, 1, 1, .20)}
            await coord.async_refresh()
            assert counters['last_ready_now'] == '2026-01-05T19:00:00+01:00'
            assert len(received) == 6

            # A message-only action is retried only after schema rejection, and is awaited.
            hass.services.async_register('notify', 'phone', phone, schema=vol.Schema({vol.Required('message'): str}))
            await action('test_notification', entry_id=entry.entry_id, tipo='cc')
            assert list(received[-1]) == ['message'] and 'Charging Complete\n' in received[-1]['message']


if __name__ == '__main__':
    asyncio.run(test_notifications())
    print('Home Assistant notification routing, delivery errors, timed alerts and charge transitions passed.')
