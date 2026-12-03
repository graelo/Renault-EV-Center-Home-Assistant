"""Exercise tariff settings with HA Core, without booting a full installation.

Run from the repo root (current release and minimum supported release):
uv run --no-project --python 3.14 --with 'homeassistant==2026.12.0' python tools/test_tariff_settings.py
uv run --no-project --python 3.13 --with 'homeassistant==2025.11.3' --with 'pycares<5' python tools/test_tariff_settings.py
"""

import asyncio
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock, patch

from homeassistant import loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.restore_state import async_get as async_get_restore_state
from homeassistant.util.dt import utcnow

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from custom_components.renault_ev_center import _async_update_listener, async_migrate_entry
from custom_components.renault_ev_center.config_flow import RenaultMateOptionsFlow
from custom_components.renault_ev_center.const import (
    CONF_HOME_TARIFF_ENTITY as SENSOR,
    CONF_PRICE_HOME as HP,
    CONF_PRICE_HOME_OFF_PEAK as HC,
    CONF_ZONE_PRICES,
    DOMAIN,
)
from custom_components.renault_ev_center.coordinator import RenaultMateCoordinator
from custom_components.renault_ev_center.number import HomeTariffNumber


def make_entry(title, data, minor_version=2):
    return ConfigEntry(title=title, data=data, options={}, minor_version=minor_version, domain=DOMAIN,
                       version=1, unique_id=None, source='user', subentries_data=None,
                       discovery_keys=MappingProxyType({}))


def new_flow(hass, entry):
    flow = RenaultMateOptionsFlow()
    flow.hass = hass
    flow.handler = entry.entry_id
    flow.flow_id = 'tariff-settings-test'
    flow.context = {}
    return flow


def assert_form_rates(result, expected_hp, expected_hc):
    settings = next(v for k, v in result['data_schema'].schema.items() if k.schema == 'prices')
    rates = {k.schema: k for k in settings.schema.schema}
    assert rates[HP].default() == expected_hp
    assert rates[HC].description['suggested_value'] == expected_hc


async def test_settings():
    with TemporaryDirectory() as tmp:
        hass = HomeAssistant(tmp)
        hass.config_entries = ConfigEntries(hass, {})
        loader.async_setup(hass)
        await async_load_base_functionality(hass)
        tariff_entity = 'sensor.zlinky_tariff'
        megane = make_entry('Mégane', {HP: 0.25, HC: 0.13, SENSOR: tariff_entity, CONF_ZONE_PRICES: {}}, 1)
        r5 = make_entry('R5', {HP: 0.21})
        # Skip starting the actual integration, but keep the real entry manager and update listener.
        with patch.object(hass.config_entries, 'async_setup', new_callable=AsyncMock):
            await hass.config_entries.async_add(megane)
            await hass.config_entries.async_add(r5)

        old_hp = er.async_get(hass).async_get_or_create(
            'number', DOMAIN, f'{megane.entry_id}_num_{HP}', suggested_object_id='tarif_maison_renomme',
        )
        restore_state = async_get_restore_state(hass)
        await restore_state.store.async_save([{
            'state': State(old_hp.entity_id, '0.18').as_dict(),
            'extra_data': None,
            'last_seen': utcnow().isoformat(),
        }])
        await restore_state.async_load()
        assert await async_migrate_entry(hass, megane)
        assert megane.options[HP] == 0.18 and megane.minor_version == 2

        coordinator = RenaultMateCoordinator(hass, megane)
        coordinator.async_request_refresh = AsyncMock()
        hass.data[DOMAIN] = {megane.entry_id: coordinator}
        unsubscribe = megane.add_update_listener(_async_update_listener)
        remove = coordinator.start_source_listeners()
        hp, hc = HomeTariffNumber(coordinator, HP), HomeTariffNumber(coordinator, HC)
        hp.hass = hc.hass = hass
        hp.entity_id, hc.entity_id = old_hp.entity_id, 'number.tarif_hc_megane'
        hp.async_write_ha_state = Mock()
        hc.async_write_ha_state = Mock()
        await hp.async_added_to_hass()
        assert hp.native_value == 0.18 and hc.native_value == 0.13
        assert HomeTariffNumber(RenaultMateCoordinator(hass, r5), HC).native_value is None

        with patch.object(hass.config_entries, 'async_reload', new_callable=AsyncMock) as reload:
            # Same write path as the dashboard's number.set_value call.
            await hp.async_set_native_value(0.239)
            await hc.async_set_native_value(0.145)
            await hass.async_block_till_done()
            assert megane.options[HP] == 0.239 and megane.options[HC] == 0.145
            assert r5.data[HP] == 0.21 and not coordinator.config_requires_reload()
            reload.assert_not_awaited()
            assert_form_rates(await new_flow(hass, megane).async_step_init(), 0.239, 0.145)

            result = await new_flow(hass, megane).async_step_init({'prices': {
                HP: 0.30, HC: 0.20, SENSOR: tariff_entity,
            }})
            hass.config_entries.async_update_entry(megane, options=result['data'])
            await hass.async_block_till_done()
            assert hp.native_value == 0.30 and hc.native_value == 0.20
            # A stale legacy restore record can never overwrite a later edit.
            assert await async_migrate_entry(hass, megane) and hp.native_value == 0.30
            reload.assert_not_awaited()

            for state, period, rate in [('HEURES CREUSES', 'off_peak', 0.20),
                                        ('HEURES PLEINES', 'peak', 0.30),
                                        ('unavailable', 'fallback', 0.30)]:
                hp.async_write_ha_state.reset_mock()
                hass.states.async_set(tariff_entity, state)
                await hass.async_block_till_done()
                hp.async_write_ha_state.assert_called_once()
                assert hp.extra_state_attributes == {'home_tariff_period': period, 'home_tariff_price': rate}

            # Rate edits don't rewrite an in-flight session's snapshot or past records.
            coordinator._wb_counter = lambda: 10
            coordinator.persist = lambda **kwargs: None
            coordinator._queue_geocode_charge = lambda _: None
            coordinator.charge_session = dict(id=1, start_ts=time.time() - 1800, soc_start=50,
                                              counter_start=0, zone='home', plug_ok=True,
                                              prezzo=0.30, price_off_peak=0.20, wb_accum=10, wb_hc=4)
            await hc.async_set_native_value(0.10)
            assert coordinator._finalize_charge('home', 60)['costo'] == 2.60
            assert coordinator.store.data['charges'][-1]['costo'] == 2.60

            flat = await new_flow(hass, megane).async_step_init({'prices': {HP: 0.29}})
            hass.config_entries.async_update_entry(megane, options=flat['data'])
            await hass.async_block_till_done()
            reload.assert_awaited_once_with(megane.entry_id)
            rebuilt = RenaultMateCoordinator(hass, megane)
            assert rebuilt.price_home == 0.29 and rebuilt.price_home_off_peak is None
            assert rebuilt.home_tariff_status() == {}
        unsubscribe()
        remove()


if __name__ == '__main__':
    asyncio.run(test_settings())
    print('Home Assistant tariff settings, migration, and charge accounting passed.')
