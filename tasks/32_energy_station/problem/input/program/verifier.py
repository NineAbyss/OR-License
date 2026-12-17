"""Feasibility of one annual energy-station dispatch."""

from __future__ import annotations

import json

from contract import (
    BOILER_HEAT_PER_KWH,
    ELECTROLYZER_KG_PER_KWH,
    FC_ELECTRIC_KWH_PER_KG,
    FC_HEAT_KWH_PER_KG,
    HP_COOL_COP,
    HP_HEAT_COP,
    TANK_KWH_PER_DEGREE,
    TANK_LOSS,
    TOLERANCE,
)

SERIES = (
    "p_fc",
    "g_fc",
    "h_fc",
    "p_hp",
    "p_hp_cool",
    "p_hp_heat",
    "g_hp",
    "q_hp",
    "p_el",
    "h_el",
    "p_eb",
    "g_eb",
    "p_pv",
    "p_export",
    "h_purchase",
    "h_storage",
    "t_hot",
    "t_cold",
)


def _fail(rule_id: str, text: str) -> tuple[bool, str]:
    return False, f"[{rule_id}] {text}"


def _load(path: str) -> dict | str:
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        return str(exc)


def verify(input_file: str, output_file: str) -> tuple[bool, str]:
    instance = _load(input_file)
    if isinstance(instance, str):
        return _fail("FORMAT", f"cannot read instance: {instance}")
    plan = _load(output_file)
    if isinstance(plan, str):
        return _fail("FORMAT", f"cannot read plan: {plan}")
    if not isinstance(plan, dict):
        return _fail("FORMAT", "plan must be a JSON object")

    hours = int(instance["hours"])
    electric = instance["electric_load_kw"]
    heat = instance["heat_load_kw"]
    cool = instance["cool_load_kw"]
    pv_available = instance["pv_available_kw"]
    caps = instance["nameplate"]
    tank = instance["tanks"]
    if not all(len(series) == hours for series in (electric, heat, cool, pv_available)):
        return _fail("FORMAT", "instance series length does not match hours")

    values = {}
    for name in SERIES:
        series = plan.get(name)
        if not isinstance(series, list) or len(series) != hours:
            return _fail("FORMAT", f"{name} must be a list of {hours} numbers")
        try:
            values[name] = [float(item) for item in series]
        except (TypeError, ValueError):
            return _fail("FORMAT", f"{name} contains a non-numeric value")

    hot_min = float(tank["hot_min_c"])
    hot_max = float(tank["hot_max_c"])
    cold_min = float(tank["cold_min_c"])
    cold_max = float(tank["cold_max_c"])
    fc_max = float(caps["fuel_cell_kw"])
    hp_max = float(caps["heat_pump_kw"])
    el_max = float(caps["electrolyzer_kw"])
    eb_max = float(caps["boiler_kw"])
    h2_max = float(caps["hydrogen_storage_kg"])

    for hour in range(hours):
        previous = hours - 1 if hour == 0 else hour - 1
        row = {name: values[name][hour] for name in SERIES}
        for name, value in row.items():
            if name == "t_hot":
                if value < hot_min - TOLERANCE or value > hot_max + TOLERANCE:
                    return _fail("TANK_HOT", f"hour {hour} hot tank {value} C is outside {hot_min}–{hot_max}")
            elif name == "t_cold":
                if value < cold_min - TOLERANCE or value > cold_max + TOLERANCE:
                    return _fail("TANK_COLD", f"hour {hour} cold tank {value} C is outside {cold_min}–{cold_max}")
            elif value < -TOLERANCE:
                return _fail("NONNEGATIVE", f"hour {hour} {name} is {value}")

        if row["p_fc"] > fc_max + TOLERANCE:
            return _fail("FC_CAP", f"hour {hour} fuel cell {row['p_fc']} kW exceeds {fc_max}")
        if row["p_hp"] > hp_max + TOLERANCE:
            return _fail("HP_CAP", f"hour {hour} heat pump {row['p_hp']} kW exceeds {hp_max}")
        if row["p_el"] > el_max + TOLERANCE:
            return _fail("EL_CAP", f"hour {hour} electrolyzer {row['p_el']} kW exceeds {el_max}")
        if row["p_eb"] > eb_max + TOLERANCE:
            return _fail("EB_CAP", f"hour {hour} boiler {row['p_eb']} kW exceeds {eb_max}")
        if row["h_storage"] > h2_max + TOLERANCE:
            return _fail("H2_CAP", f"hour {hour} hydrogen storage {row['h_storage']} kg exceeds {h2_max}")
        if row["p_pv"] > pv_available[hour] + TOLERANCE:
            return _fail("PV_CAP", f"hour {hour} PV {row['p_pv']} kW exceeds available {pv_available[hour]}")

        power_gap = (
            row["p_fc"] + row["p_pv"]
            - row["p_export"] - row["p_el"] - row["p_eb"] - row["p_hp"]
            - electric[hour]
        )
        if abs(power_gap) > TOLERANCE:
            return _fail("POWER_BALANCE", f"hour {hour} electricity imbalance {power_gap} kW")

        hot_previous = values["t_hot"][previous]
        stored_heat = TANK_KWH_PER_DEGREE * (
            row["t_hot"] - hot_previous + TANK_LOSS * (hot_previous - hot_min)
        )
        heat_gap = stored_heat + heat[hour] - row["g_fc"] - row["g_hp"] - row["g_eb"]
        if abs(heat_gap) > TOLERANCE:
            return _fail("HEAT_BALANCE", f"hour {hour} heat imbalance {heat_gap} kWh")

        cold_previous = values["t_cold"][previous]
        stored_cold = TANK_KWH_PER_DEGREE * (
            row["t_cold"] - cold_previous - TANK_LOSS * (cold_previous - cold_min)
        )
        cold_gap = stored_cold + row["q_hp"] - cool[hour]
        if abs(cold_gap) > TOLERANCE:
            return _fail("COLD_BALANCE", f"hour {hour} cooling imbalance {cold_gap} kWh")

        hydrogen_previous = values["h_storage"][previous]
        hydrogen_gap = (
            row["h_storage"] - hydrogen_previous
            - row["h_purchase"] - row["h_el"] + row["h_fc"]
        )
        if abs(hydrogen_gap) > TOLERANCE:
            return _fail("H2_BALANCE", f"hour {hour} hydrogen imbalance {hydrogen_gap} kg")

        if abs(row["p_fc"] - FC_ELECTRIC_KWH_PER_KG * row["h_fc"]) > TOLERANCE:
            return _fail("FC_ELECTRIC", f"hour {hour} fuel-cell electricity is not {FC_ELECTRIC_KWH_PER_KG} kWh per kg")
        if row["g_fc"] - FC_HEAT_KWH_PER_KG * row["h_fc"] > TOLERANCE:
            return _fail("FC_HEAT", f"hour {hour} fuel-cell heat exceeds {FC_HEAT_KWH_PER_KG} kWh per kg")
        if abs(row["q_hp"] - HP_COOL_COP * row["p_hp_cool"]) > TOLERANCE:
            return _fail("HP_COOL", f"hour {hour} cooling output does not match COP {HP_COOL_COP}")
        if abs(row["g_hp"] - HP_HEAT_COP * row["p_hp_heat"]) > TOLERANCE:
            return _fail("HP_HEAT", f"hour {hour} heating output does not match COP {HP_HEAT_COP}")
        if abs(row["p_hp"] - row["p_hp_cool"] - row["p_hp_heat"]) > TOLERANCE:
            return _fail("HP_SPLIT", f"hour {hour} heat-pump power split does not add up")
        if row["p_hp_cool"] > TOLERANCE and row["p_hp_heat"] > TOLERANCE:
            return _fail("HP_MODE", f"hour {hour} heat pump is heating and cooling at the same time")
        if abs(row["h_el"] - ELECTROLYZER_KG_PER_KWH * row["p_el"]) > TOLERANCE:
            return _fail("ELECTROLYZER", f"hour {hour} electrolyzer yield is wrong")
        if abs(row["g_eb"] - BOILER_HEAT_PER_KWH * row["p_eb"]) > TOLERANCE:
            return _fail("BOILER", f"hour {hour} boiler heat is wrong")

    return True, ""
