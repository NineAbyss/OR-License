from __future__ import annotations

from typing import Any, Dict, List, Tuple

import highspy


def solve(instance: dict[str, Any]) -> dict[str, Any]:
    T = int(instance["num_hours"])
    areas = instance["areas"]
    gens = instance["generators"]
    winds = instance["wind_farms"]
    hydros = instance["hydro_units"]
    lines = instance["hvdc_lines"]

    base_res = float(instance["base_reserve_mw"])
    wind_unc = float(instance["wind_uncertainty_frac"])
    n1_hvdc_frac = float(instance["n1_hvdc_cover_frac"])
    max_curt_frac = float(instance["max_curtailment_fraction"])
    max_co2 = float(instance["max_total_co2_tons"])

    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("threads", 1)
    h.setOptionValue("mip_rel_gap", 1e-7)
    h.setOptionValue("mip_abs_gap", 1e-6)
    h.setOptionValue("time_limit", 120.0)
    inf = highspy.kHighsInf

    def add_var(lb: float, ub: float, cost: float, is_int: bool) -> int:
        idx = h.getNumCol()
        h.addVar(lb, ub)
        h.changeColCost(idx, cost)
        if is_int:
            h.changeColIntegrality(idx, highspy.HighsVarType.kInteger)
        return idx

    def add_row(lb: float, ub: float, terms: List[Tuple[int, float]]) -> None:
        if not terms:
            return
        cols = [c for c, _ in terms]
        vals = [float(v) for _, v in terms]
        h.addRow(lb, ub, len(cols), cols, vals)

    # Thermal variables
    v_u: Dict[Tuple[int, int], int] = {}
    v_v: Dict[Tuple[int, int], int] = {}
    v_w: Dict[Tuple[int, int], int] = {}
    v_cold: Dict[Tuple[int, int], int] = {}
    v_p: Dict[Tuple[int, int], int] = {}
    v_r: Dict[Tuple[int, int], int] = {}

    for gi, g in enumerate(gens):
        p_max = float(g["p_max_mw"])
        r_max = float(g["max_reserve_mw"])
        no_load = float(g["no_load_usd_per_h"])
        fuel = float(g["fuel_usd_per_mwh"])
        hot_su = float(g["hot_startup_usd"])
        cold_su = float(g["cold_startup_usd"])
        sd_cost = float(g["shutdown_usd"])
        res_rate = float(g["reserve_usd_per_mw"])
        cold_extra = cold_su - hot_su

        for t in range(T):
            v_u[(gi, t)] = add_var(0.0, 1.0, no_load, True)
            v_v[(gi, t)] = add_var(0.0, 1.0, hot_su, False)
            v_w[(gi, t)] = add_var(0.0, 1.0, sd_cost, False)
            v_cold[(gi, t)] = add_var(0.0, 1.0, cold_extra, False)
            v_p[(gi, t)] = add_var(0.0, p_max, fuel, False)
            v_r[(gi, t)] = add_var(0.0, r_max, res_rate, False)

    # Wind variables
    v_wind: Dict[Tuple[int, int], int] = {}
    for fi, wf in enumerate(winds):
        pen = float(wf["curtailment_usd_per_mwh"])
        avail = [float(x) for x in wf["avail_mw"]]
        for t in range(T):
            # Constant pen * avail[t] dropped from LP objective; minimizing -pen * w_disp
            v_wind[(fi, t)] = add_var(0.0, avail[t], -pen, False)

    # Pumped-hydro variables
    v_yg: Dict[Tuple[int, int], int] = {}
    v_yp: Dict[Tuple[int, int], int] = {}
    v_hg: Dict[Tuple[int, int], int] = {}
    v_hp: Dict[Tuple[int, int], int] = {}
    v_hr: Dict[Tuple[int, int], int] = {}
    v_soc: Dict[Tuple[int, int], int] = {}

    for hi, hu in enumerate(hydros):
        max_g = float(hu["max_gen_mw"])
        max_p = float(hu["max_pump_mw"])
        max_r = float(hu["max_reserve_mw"])
        min_s = float(hu["min_soc_mwh"])
        max_s = float(hu["max_soc_mwh"])
        fin_s = float(hu["final_min_soc_mwh"])
        cyc = float(hu["cycle_usd_per_mwh"])
        res_rate = float(hu["reserve_usd_per_mw"])
        for t in range(T):
            v_yg[(hi, t)] = add_var(0.0, 1.0, 0.0, True)
            v_yp[(hi, t)] = add_var(0.0, 1.0, 0.0, True)
            v_hg[(hi, t)] = add_var(0.0, max_g, cyc, False)
            v_hp[(hi, t)] = add_var(0.0, max_p, cyc, False)
            v_hr[(hi, t)] = add_var(0.0, max_r, res_rate, False)
            s_lb = fin_s if t == T - 1 else min_s
            v_soc[(hi, t)] = add_var(s_lb, max_s, 0.0, False)

    # HVDC variables
    v_fpos: Dict[Tuple[int, int], int] = {}
    v_fneg: Dict[Tuple[int, int], int] = {}
    v_zdir: Dict[Tuple[int, int], int] = {}

    for li, line in enumerate(lines):
        cap = float(line["max_flow_mw"])
        wheel = float(line["wheeling_usd_per_mwh"])
        for t in range(T):
            v_fpos[(li, t)] = add_var(0.0, cap, wheel, False)
            v_fneg[(li, t)] = add_var(0.0, cap, wheel, False)
            v_zdir[(li, t)] = add_var(0.0, 1.0, 0.0, True)

    # Thermal constraints
    for gi, g in enumerate(gens):
        p_min = float(g["p_min_mw"])
        p_max = float(g["p_max_mw"])
        r_max = float(g["max_reserve_mw"])
        ru = float(g["ramp_up_mw"])
        rd = float(g["ramp_down_mw"])
        su_ramp = float(g["startup_ramp_mw"])
        sd_ramp = float(g["shutdown_ramp_mw"])
        min_up = int(g["min_up_hours"])
        min_down = int(g["min_down_hours"])
        init_on = int(g["init_on"])
        init_hrs = int(g["init_hours_in_state"])
        init_p = float(g["init_output_mw"])
        hot_max = int(g["hot_start_max_off_hours"])

        # Initial carry-over min up / min down
        if init_on == 1:
            req_up = max(0, min_up - init_hrs)
            for t in range(min(T, req_up)):
                add_row(1.0, 1.0, [(v_u[(gi, t)], 1.0)])
        else:
            req_dn = max(0, min_down - init_hrs)
            for t in range(min(T, req_dn)):
                add_row(0.0, 0.0, [(v_u[(gi, t)], 1.0)])

        for t in range(T):
            # u[t] - u[t-1] = v[t] - w[t]
            if t == 0:
                add_row(
                    float(init_on),
                    float(init_on),
                    [(v_u[(gi, 0)], 1.0), (v_v[(gi, 0)], -1.0), (v_w[(gi, 0)], 1.0)],
                )
            else:
                add_row(
                    0.0,
                    0.0,
                    [
                        (v_u[(gi, t)], 1.0),
                        (v_u[(gi, t - 1)], -1.0),
                        (v_v[(gi, t)], -1.0),
                        (v_w[(gi, t)], 1.0),
                    ],
                )
            add_row(-inf, 1.0, [(v_v[(gi, t)], 1.0), (v_w[(gi, t)], 1.0)])

            # Capacity and reserve
            add_row(0.0, inf, [(v_p[(gi, t)], 1.0), (v_u[(gi, t)], -p_min)])
            add_row(-inf, 0.0, [(v_p[(gi, t)], 1.0), (v_r[(gi, t)], 1.0), (v_u[(gi, t)], -p_max)])
            add_row(-inf, 0.0, [(v_r[(gi, t)], 1.0), (v_u[(gi, t)], -r_max)])

            # Min up time: sum_{tau=max(0, t-min_up+1)..t} v[tau] <= u[t]
            up_terms = [(v_u[(gi, t)], -1.0)]
            for tau in range(max(0, t - min_up + 1), t + 1):
                up_terms.append((v_v[(gi, tau)], 1.0))
            add_row(-inf, 0.0, up_terms)

            # Min down time: sum_{tau=max(0, t-min_down+1)..t} w[tau] <= 1 - u[t]
            dn_terms = [(v_u[(gi, t)], 1.0)]
            for tau in range(max(0, t - min_down + 1), t + 1):
                dn_terms.append((v_w[(gi, tau)], 1.0))
            add_row(-inf, 1.0, dn_terms)

            # Startup/shutdown-aware ramps
            if t == 0:
                if init_on == 1:
                    # Staying on: p[0] - init_p <= ru; init_p - p[0] <= rd * u[0] + sd_ramp * w[0]
                    add_row(-inf, init_p + ru, [(v_p[(gi, 0)], 1.0)])
                    add_row(init_p, inf, [(v_p[(gi, 0)], 1.0), (v_u[(gi, 0)], rd), (v_w[(gi, 0)], sd_ramp)])
                else:
                    # Starting up: p[0] <= su_ramp * v[0]
                    add_row(-inf, 0.0, [(v_p[(gi, 0)], 1.0), (v_v[(gi, 0)], -su_ramp)])
            else:
                add_row(
                    -inf,
                    0.0,
                    [
                        (v_p[(gi, t)], 1.0),
                        (v_p[(gi, t - 1)], -1.0),
                        (v_u[(gi, t - 1)], -ru),
                        (v_v[(gi, t)], -su_ramp),
                    ],
                )
                add_row(
                    -inf,
                    0.0,
                    [
                        (v_p[(gi, t - 1)], 1.0),
                        (v_p[(gi, t)], -1.0),
                        (v_u[(gi, t)], -rd),
                        (v_w[(gi, t)], -sd_ramp),
                    ],
                )

            # Cold-start indicator: cold_start[t] >= v[t] - sum_{tau in window} u[tau]
            if t > hot_max:
                cs_terms = [(v_cold[(gi, t)], 1.0), (v_v[(gi, t)], -1.0)]
                for tau in range(t - hot_max - 1, t):
                    cs_terms.append((v_u[(gi, tau)], 1.0))
                add_row(0.0, inf, cs_terms)
            elif init_on == 0 and (init_hrs + t) > hot_max:
                cs_terms = [(v_cold[(gi, t)], 1.0), (v_v[(gi, t)], -1.0)]
                for tau in range(0, t):
                    cs_terms.append((v_u[(gi, tau)], 1.0))
                add_row(0.0, inf, cs_terms)

    # HVDC constraints
    for li, line in enumerate(lines):
        cap = float(line["max_flow_mw"])
        ramp = float(line["max_ramp_mw"])
        init_f = float(line["init_flow_mw"])
        for t in range(T):
            add_row(-inf, 0.0, [(v_fpos[(li, t)], 1.0), (v_zdir[(li, t)], -cap)])
            add_row(-inf, cap, [(v_fneg[(li, t)], 1.0), (v_zdir[(li, t)], cap)])
            if t == 0:
                add_row(init_f - ramp, init_f + ramp, [(v_fpos[(li, 0)], 1.0), (v_fneg[(li, 0)], -1.0)])
            else:
                add_row(
                    -ramp,
                    ramp,
                    [
                        (v_fpos[(li, t)], 1.0),
                        (v_fneg[(li, t)], -1.0),
                        (v_fpos[(li, t - 1)], -1.0),
                        (v_fneg[(li, t - 1)], 1.0),
                    ],
                )

    # Pumped-hydro constraints
    for hi, hu in enumerate(hydros):
        max_g = float(hu["max_gen_mw"])
        max_p = float(hu["max_pump_mw"])
        eta_g = float(hu["eta_gen"])
        eta_p = float(hu["eta_pump"])
        min_s = float(hu["min_soc_mwh"])
        init_s = float(hu["init_soc_mwh"])
        inflows = [float(x) for x in hu["natural_inflow_mwh"]]

        for t in range(T):
            add_row(-inf, 1.0, [(v_yg[(hi, t)], 1.0), (v_yp[(hi, t)], 1.0)])
            add_row(-inf, 0.0, [(v_hg[(hi, t)], 1.0), (v_yg[(hi, t)], -max_g)])
            add_row(-inf, 0.0, [(v_hp[(hi, t)], 1.0), (v_yp[(hi, t)], -max_p)])
            # Reserve allowed only when not pumping: hr + hg <= max_g * (1 - yp)
            add_row(-inf, max_g, [(v_hg[(hi, t)], 1.0), (v_hr[(hi, t)], 1.0), (v_yp[(hi, t)], max_g)])
            # Energy backing: hr <= (soc[t] - min_s) * eta_g  =>  hr - eta_g * soc[t] <= -eta_g * min_s
            add_row(-inf, -eta_g * min_s, [(v_hr[(hi, t)], 1.0), (v_soc[(hi, t)], -eta_g)])

            # Reservoir balance
            soc_terms = [
                (v_soc[(hi, t)], 1.0),
                (v_hp[(hi, t)], -eta_p),
                (v_hg[(hi, t)], 1.0 / eta_g),
            ]
            if t == 0:
                rhs = init_s + inflows[0]
            else:
                soc_terms.append((v_soc[(hi, t - 1)], -1.0))
                rhs = inflows[t]
            add_row(rhs, rhs, soc_terms)

    # Wind curtailment cap: sum w_disp >= (1 - max_curt_frac) * total_avail
    total_avail = sum(float(x) for wf in winds for x in wf["avail_mw"])
    add_row(
        (1.0 - max_curt_frac) * total_avail,
        inf,
        [(v_wind[(fi, t)], 1.0) for fi in range(len(winds)) for t in range(T)],
    )

    # CO2 emissions cap
    co2_terms = [
        (v_p[(gi, t)], float(g["co2_tons_per_mwh"]))
        for gi, g in enumerate(gens)
        for t in range(T)
    ]
    add_row(-inf, max_co2, co2_terms)

    # Hourly coupled constraints: spinning reserve, N-1 thermal, N-1 HVDC, zonal balance
    for t in range(T):
        all_res_terms = [(v_r[(gi, t)], 1.0) for gi in range(len(gens))] + [
            (v_hr[(hi, t)], 1.0) for hi in range(len(hydros))
        ]
        # Base + wind uncertainty reserve
        res_wind_terms = list(all_res_terms) + [(v_wind[(fi, t)], -wind_unc) for fi in range(len(winds))]
        add_row(base_res, inf, res_wind_terms)

        # N-1 largest online thermal generator
        for gi in range(len(gens)):
            n1_terms = [(v_p[(gi, t)], -1.0)]
            for gj in range(len(gens)):
                if gj != gi:
                    n1_terms.append((v_r[(gj, t)], 1.0))
            for hi in range(len(hydros)):
                n1_terms.append((v_hr[(hi, t)], 1.0))
            add_row(0.0, inf, n1_terms)

        # Area-level local reserve terms
        area_res_terms: Dict[str, List[Tuple[int, float]]] = {a["area_id"]: [] for a in areas}
        for gi, g in enumerate(gens):
            area_res_terms[g["area_id"]].append((v_r[(gi, t)], 1.0))
        for hi, hu in enumerate(hydros):
            area_res_terms[hu["area_id"]].append((v_hr[(hi, t)], 1.0))

        # N-1 HVDC interconnector trip contingency
        for li, line in enumerate(lines):
            loss = float(line["loss_rate"])
            coeff = n1_hvdc_frac * (1.0 - loss)
            fa, ta = line["from_area"], line["to_area"]
            add_row(0.0, inf, list(area_res_terms[ta]) + [(v_fpos[(li, t)], -coeff)])
            add_row(0.0, inf, list(area_res_terms[fa]) + [(v_fneg[(li, t)], -coeff)])

        # Zonal power balance
        for area in areas:
            aid = area["area_id"]
            load = float(area["load_mw"][t])
            bal_terms: List[Tuple[int, float]] = []
            for gi, g in enumerate(gens):
                if g["area_id"] == aid:
                    bal_terms.append((v_p[(gi, t)], 1.0))
            for fi, wf in enumerate(winds):
                if wf["area_id"] == aid:
                    bal_terms.append((v_wind[(fi, t)], 1.0))
            for hi, hu in enumerate(hydros):
                if hu["area_id"] == aid:
                    bal_terms.append((v_hg[(hi, t)], 1.0))
                    bal_terms.append((v_hp[(hi, t)], -1.0))
            for li, line in enumerate(lines):
                loss = float(line["loss_rate"])
                if line["from_area"] == aid:
                    bal_terms.append((v_fpos[(li, t)], -1.0))
                    bal_terms.append((v_fneg[(li, t)], 1.0 - loss))
                elif line["to_area"] == aid:
                    bal_terms.append((v_fpos[(li, t)], 1.0 - loss))
                    bal_terms.append((v_fneg[(li, t)], -1.0))
            add_row(load, load, bal_terms)

    h.run()
    status = h.getModelStatus()
    if status != highspy.HighsModelStatus.kOptimal:
        raise RuntimeError(f"HiGHS did not reach optimality: {status}")

    sol = h.getSolution().col_value

    def clean(val: float) -> float:
        return 0.0 if abs(val) < 1e-8 else round(float(val), 6)

    thermal_dispatch = []
    for gi, g in enumerate(gens):
        thermal_dispatch.append(
            {
                "gen_id": g["gen_id"],
                "commit": [int(round(sol[v_u[(gi, t)]])) for t in range(T)],
                "output_mw": [clean(sol[v_p[(gi, t)]]) for t in range(T)],
                "reserve_mw": [clean(sol[v_r[(gi, t)]]) for t in range(T)],
            }
        )

    wind_dispatch = []
    for fi, wf in enumerate(winds):
        wind_dispatch.append(
            {
                "farm_id": wf["farm_id"],
                "dispatch_mw": [clean(sol[v_wind[(fi, t)]]) for t in range(T)],
            }
        )

    hydro_dispatch = []
    for hi, hu in enumerate(hydros):
        hydro_dispatch.append(
            {
                "hydro_id": hu["hydro_id"],
                "gen_mw": [clean(sol[v_hg[(hi, t)]]) for t in range(T)],
                "pump_mw": [clean(sol[v_hp[(hi, t)]]) for t in range(T)],
                "reserve_mw": [clean(sol[v_hr[(hi, t)]]) for t in range(T)],
            }
        )

    hvdc_flows = []
    for li, line in enumerate(lines):
        hvdc_flows.append(
            {
                "line_id": line["line_id"],
                "flow_mw": [clean(sol[v_fpos[(li, t)]] - sol[v_fneg[(li, t)]]) for t in range(T)],
            }
        )

    return {
        "thermal_dispatch": thermal_dispatch,
        "wind_dispatch": wind_dispatch,
        "hydro_dispatch": hydro_dispatch,
        "hvdc_flows": hvdc_flows,
    }
