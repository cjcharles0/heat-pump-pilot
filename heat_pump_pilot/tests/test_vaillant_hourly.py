"""myVAILLANT energy: match sensors by what they report, and read the integration's hourly statistics.

Modelled on an aroTHERM plus where Vaillant's list gained cooling entries: entity ids kept their old words while
the readings moved, so heating electricity sat in "earned_environment_energy_domestic_hot_water"."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from heat_pump_pilot.analytics import counter_to_intervals, energy_balance
from heat_pump_pilot.config import DataMode, Settings
from heat_pump_pilot.db import models as mdl
from heat_pump_pilot.db import session_scope
from heat_pump_pilot.domain import Measurement, Provenance, Quality, Signal
from heat_pump_pilot.integrations.homeassistant.client import HAState
from heat_pump_pilot.integrations.homeassistant.discovery import discover_capabilities, match_id
from heat_pump_pilot.integrations.homeassistant.providers import HATelemetryProvider, mapping_from_report
from heat_pump_pilot.service import build_platform
from heat_pump_pilot.service import repository as repo

UTC = timezone.utc
PRE = "sensor.home_device_0_arotherm_plus_"
# position in Vaillant's list -> (words in the entity id, what it reports now, average kW)
LAYOUT = [
    ("consumed_electrical_energy_domestic_hot_water", "Consumed Electrical Energy Cooling", 0.0),
    ("consumed_electrical_energy_heating", "Consumed Electrical Energy Domestic Hot Water", 0.4),
    ("earned_environment_energy_domestic_hot_water", "Consumed Electrical Energy Heating", 1.0),
    ("earned_environment_energy_heating", "Earned Environment Energy Domestic Hot Water", 0.8),
    ("heat_generated_domestic_hot_water", "Earned Environment Energy Heating", 3.0),
    ("heat_generated_heating", "Heat Generated Cooling", 0.0),
    ("heat_generated_domestic_hot_water_2", "Heat Generated Domestic Hot Water", 1.2),
    ("heat_generated_heating_2", "Heat Generated Heating", 4.0),
]
EXPECTED = {
    Signal.HP_ELEC_HEATING_KWH: "earned_environment_energy_domestic_hot_water",
    Signal.HP_ELEC_DHW_KWH: "consumed_electrical_energy_heating",
    Signal.HP_ENV_HEATING_KWH: "heat_generated_domestic_hot_water",
    Signal.HP_ENV_DHW_KWH: "earned_environment_energy_heating",
    Signal.HP_HEAT_HEATING_KWH: "heat_generated_heating_2",
    Signal.HP_HEAT_DHW_KWH: "heat_generated_domestic_hot_water_2",
}


def _states(value: str = "100") -> list[HAState]:
    return [HAState(PRE + words, value, {"unit_of_measurement": "Wh", "device_class": "energy",
                                         "friendly_name": f"Home Device 0 aroTHERM plus {name}"},
                    platform="mypyllant", original_name=name, unique_id=f"mypyllant_SYS-1_dev-1_{i}_0")
            for i, (words, name, _) in enumerate(LAYOUT)]


class Client:
    def __init__(self, states, now, hourly=True, missing=()):
        self.s, self.now, self.hourly, self.missing, self.fail = states, now, hourly, set(missing), False
        self.bump: dict[datetime, float] = {}

    async def states(self):
        return [HAState(x.entity_id, x.state, x.attributes, last_updated=self.now) for x in self.s]  # as the REST API: no registry fields

    async def states_with_registry(self):
        return list(self.s)

    async def config_entries(self):
        return []

    async def ping(self):
        return {}

    async def statistic_ids(self):
        return [{"statistic_id": f"mypyllant:mypyllant_sys_1_dev_1_{i}_0", "source": "mypyllant"} for i in range(8)] if self.hourly else []

    async def statistics(self, ids, start, end, period="hour", types=(), units=None):
        if self.fail:
            raise RuntimeError("recorder busy")
        out = {}
        first = self.now.replace(minute=0, second=0, microsecond=0) - timedelta(days=5)
        for sid in ids:
            if not sid.startswith("mypyllant:"):
                out[sid] = [{"start": (start + timedelta(hours=h)).timestamp() * 1000, "sum": 9e6} for h in range(3)]  # must not be used
                continue
            assert units == {"energy": "kWh"}
            kw, total, t, rows = LAYOUT[int(sid.split("_")[-2])][2], 500.0, first, []
            while t < self.now:
                if t not in self.missing:
                    total += kw + self.bump.get(t, 0.0) * (kw > 0)
                    if start <= t < end:
                        rows.append({"start": t.timestamp() * 1000, "sum": total})
                t += timedelta(hours=1)
            out[sid] = rows
        return out


@pytest.mark.parametrize("source", ["original_name", "friendly_name"])
def test_sensors_are_matched_by_what_they_report(source):
    states = _states()
    for s in states:
        if source == "original_name":
            s.attributes["friendly_name"] = "My own name"
        else:
            s.original_name = None
    mapped = {m.signal: m.entity_id.removeprefix(PRE) for m in mapping_from_report(discover_capabilities(states))}
    assert {k: mapped.get(k) for k in EXPECTED} == EXPECTED


def test_matching_ids_and_other_integrations_are_left_alone():
    ok = HAState(PRE + "heat_generated_heating", "1", {}, platform="mypyllant", original_name="Heat Generated Heating")
    assert match_id(ok) == ok.entity_id
    other = HAState("sensor.x_heat_generated_heating", "1", {"friendly_name": "Consumed Electrical Energy Heating"}, platform="template")
    assert match_id(other) == other.entity_id


def _row(ts, value, ref="sensor.a#hourly"):
    return Measurement(signal=Signal.HP_HEAT_HEATING_KWH, ts=ts, value=value, quality=Quality.MANUFACTURER_ESTIMATED,
                       provenance=Provenance.VAILLANT_MYPYLLANT, source_ref=ref)


def test_hourly_energy_stays_in_its_hour_and_gaps_stay_unknown():
    t = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    rows = [_row(t, 100.0), _row(t + timedelta(hours=1), 103.0), _row(t + timedelta(hours=10), 105.0)]
    ints = counter_to_intervals(rows, "h")
    assert {i.start: i.kwh for i in ints} == {t: 1.5, t + timedelta(minutes=30): 1.5,
                                              t + timedelta(hours=9): 1.0, t + timedelta(hours=9, minutes=30): 1.0}
    # the sensor's own readings of the same energy are not added on top
    both = rows + [_row(t + timedelta(hours=2), 0.0, "sensor.a"), _row(t + timedelta(hours=3), 5.0, "sensor.a")]
    assert sum(i.kwh for i in counter_to_intervals(both, "h")) == pytest.approx(5.0)


def test_standby_electricity_with_no_heat_is_idle():
    assert energy_balance(0.2, 0.0, 0.0)["status"] == "idle"
    assert energy_balance(3.3, 13.9, 10.9)["status"] == "ok"


def _platform(tmp_path, client):
    p = build_platform(Settings(data_mode=DataMode.SIMULATED, database_url=f"sqlite:///{tmp_path / 'h.sqlite'}", sim_days=1))
    p.settings.data_mode = DataMode.HOME_ASSISTANT  # start-up paths for a real install, with the stub client
    p.telemetry, p.octopus_api = HATelemetryProvider(client), None
    p.clock = type("C", (), {"now": lambda self: client.now})()
    return p


def _total(p, sig, start, end):
    with session_scope(p.settings.database_url) as s:
        return sum(i.kwh for i in counter_to_intervals(p._counter_measurements(s, sig, start, end), "x"))


def test_start_up_replaces_mislabelled_history_and_follows_corrections(tmp_path):
    now = datetime(2026, 12, 22, 9, 10, tzinfo=UTC)
    client = Client(_states(), now, missing=[datetime(2026, 12, 21, 3, tzinfo=UTC)])
    p = _platform(tmp_path, client)
    wrong = PRE + "heat_generated_domestic_hot_water"  # outside-air heat, once filed as hot water heat
    old = now - timedelta(days=40)
    asyncio.run(p.bootstrap())
    with session_scope(p.settings.database_url) as s:
        repo.upsert_measurements(s, p.property_id, [Measurement(signal=Signal.HP_HEAT_DHW_KWH, ts=old + timedelta(hours=h), value=float(h),
            quality=Quality.MANUFACTURER_ESTIMATED, provenance=Provenance.VAILLANT_MYPYLLANT, source_ref=wrong + "#statistics_sum") for h in range(5)])
    p.telemetry = HATelemetryProvider(client)  # the add-on restarts
    p._hourly_sync = (None, None)
    asyncio.run(p.bootstrap())
    with session_scope(p.settings.database_url) as s:
        refs = {r[0] for r in s.query(mdl.SensorMeasurement.source_ref).filter(mdl.SensorMeasurement.signal.like("hp_%_kwh")).distinct()}
    assert refs == {f"{PRE}{w}#hourly" for w in EXPECTED.values()}  # nothing from the sensors, nothing mislabelled
    day = datetime(2026, 12, 21, tzinfo=UTC)
    assert _total(p, Signal.HP_HEAT_HEATING_KWH, day, day + timedelta(days=1)) == pytest.approx(23 * 4.0)  # one hour unknown
    assert _total(p, Signal.HP_ELEC_HEATING_KWH, day, day + timedelta(days=1)) == pytest.approx(23 * 1.0)
    # the missing hour arrives and another is revised: the next collection picks both up, once
    client.missing.clear()
    client.bump[datetime(2026, 12, 21, 12, tzinfo=UTC)] = 0.5
    for _ in range(2):
        asyncio.run(p.poll_once())
    assert _total(p, Signal.HP_HEAT_HEATING_KWH, day, day + timedelta(days=1)) == pytest.approx(24 * 4.0 + 0.5)


def test_failed_hourly_read_is_logged_and_retried(tmp_path):
    client = Client(_states(), datetime(2026, 12, 22, 9, 10, tzinfo=UTC))
    p = _platform(tmp_path, client)
    client.fail = True
    asyncio.run(p.bootstrap())
    client.fail = False
    asyncio.run(p.poll_once())
    day = datetime(2026, 12, 20, tzinfo=UTC)
    assert _total(p, Signal.HP_HEAT_DHW_KWH, day, day + timedelta(days=1)) == pytest.approx(24 * 1.2)


def test_without_hourly_statistics_the_sensors_are_still_used():
    prov = HATelemetryProvider(Client(_states("2500"), datetime(2026, 12, 22, 9, 10, tzinfo=UTC), hourly=False))
    asyncio.run(prov.discover())
    got = {m.signal: m.value for m in asyncio.run(prov.read_measurements())}
    assert got[Signal.HP_HEAT_HEATING_KWH] == 2.5


def test_unavailable_sensor_is_not_mistaken_for_a_mislabelled_one():
    states = _states("unavailable")
    for s in states:
        s.attributes.pop("unit_of_measurement")
    prov = HATelemetryProvider(Client(states, datetime(2026, 12, 22, 9, 10, tzinfo=UTC)))
    asyncio.run(prov.discover())
    prov.mapping = []
    assert not prov.mislabelled(Signal.HP_HEAT_HEATING_KWH, PRE + "heat_generated_heating_2")
    assert prov.mislabelled(Signal.HP_HEAT_HEATING_KWH, PRE + "heat_generated_heating#statistics_sum")


def test_a_sensor_that_changes_reading_while_running_is_noticed():
    client = Client(_states(), datetime(2026, 12, 22, 9, 10, tzinfo=UTC))
    prov = HATelemetryProvider(client)
    asyncio.run(prov.discover())
    asyncio.run(prov.read_measurements())
    assert not prov.labels_changed()
    client.s[2] = replace(client.s[2], attributes={**client.s[2].attributes, "friendly_name": "Home Device 0 aroTHERM plus Heat Generated Heating"})
    asyncio.run(prov.read_measurements())
    assert prov.labels_changed()
