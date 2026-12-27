from __future__ import annotations

import math
from typing import Any

import highspy


def solve(instance: dict[str, Any], time_limit: float = 120.0, mip_rel_gap: float = 1e-6) -> dict[str, Any]:
    """Solve the multi-station EV battery-swap charging and rebalancing MILP to optimality with HiGHS."""
    T = int(instance["horizon_hours"])
    stations = instance["stations"]
    sids = [st["station_id"] for st in stations]
    routes = instance["routes"]
    route_keys = [(r["from_station"], r["to_station"]) for r in routes]
    route_by_key = {(r["from_station"], r["to_station"]): r for r in routes}

    std_mode = instance["charging_modes"]["standard"]
    fast_mode = instance["charging_modes"]["fast"]
    d_std = int(std_mode["duration_hours"])
    p_std = float(std_mode["power_kw"])
    deg_std = float(std_mode["degradation_cny_per_pack"])

    d_fast = int(fast_mode["duration_hours"])
    c_fast = int(fast_mode["cooldown_hours"])
    p_fast = float(fast_mode["power_kw"])
    deg_fast_base = float(fast_mode["base_degradation_cny_per_pack"])
    deg_fast_excess = float(fast_mode["excess_degradation_cny_per_pack"])

    fleet = instance["fleet"]
    num_vans = int(fleet["num_vans"])
    van_cap = int(fleet["van_capacity_packs"])
    van_fixed = float(fleet["fixed_dispatch_cny"])
    van_km = float(fleet["distance_cost_cny_per_km"])
    dispatch_hours = sorted(int(hr) for hr in fleet["dispatch_hours"])

    sla = instance["sla"]
    unmet_pen = float(sla["unmet_penalty_cny"])
    max_unmet_ratio = float(sla["max_network_unmet_ratio"])
    max_hourly_unmet = int(sla["max_station_hourly_unmet"])
    demand_charge = float(instance["demand_charge_cny_per_kw"])

    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("threads", 1)
    h.setOptionValue("random_seed", 42)
    h.setOptionValue("mip_rel_gap", float(mip_rel_gap))
    h.setOptionValue("time_limit", float(time_limit))

    inf = highspy.kHighsInf

    def add_var(lb: float, ub: float, cost: float, integer: bool = True) -> int:
        idx = h.getNumCol()
        h.addVar(float(lb), float(ub))
        h.changeColCost(idx, float(cost))
        if integer:
            h.changeColIntegrality(idx, highspy.HighsVarType.kInteger)
        return idx

    def add_row(lb: float, ub: float, terms: dict[int, float]) -> None:
        idxs = []
        vals = []
        for k, v in terms.items():
            if abs(v) > 1e-12:
                idxs.append(k)
                vals.append(float(v))
        h.addRow(float(lb), float(ub), len(idxs), idxs, vals)

    std_var: dict[tuple[str, int], int] = {}
    fast_var: dict[tuple[str, int], int] = {}
    fast_exc: dict[tuple[str, int], int] = {}
    srv_var: dict[tuple[str, int], int] = {}
    unmet_var: dict[tuple[str, int], int] = {}
    r_end_var: dict[tuple[str, int], int] = {}
    d_end_var: dict[tuple[str, int], int] = {}
    peak_var: dict[str, int] = {}

    for st in stations:
        sid = st["station_id"]
        bays = int(st["num_bays"])
        cap = int(st["cabinet_capacity"])
        tx = float(st["transformer_limit_kw"])
        min_res = int(st["min_ready_reserve"])
        prices = st["tou_price_cny_per_kwh"]
        demands = st["swap_demand"]

        peak_var[sid] = add_var(0.0, tx, demand_charge, integer=False)

        for t in range(T):
            if t <= T - d_std:
                std_e_cost = p_std * sum(float(prices[t + k]) for k in range(d_std))
                std_ub = bays
            else:
                std_e_cost = 0.0
                std_ub = 0
            std_var[(sid, t)] = add_var(0, std_ub, deg_std + std_e_cost, integer=True)

            if t <= T - (d_fast + c_fast):
                fast_e_cost = p_fast * sum(float(prices[t + k]) for k in range(d_fast))
                fast_ub = min(bays, int(tx // p_fast))
            else:
                fast_e_cost = 0.0
                fast_ub = 0
            fast_var[(sid, t)] = add_var(0, fast_ub, deg_fast_base + fast_e_cost, integer=True)
            fast_exc[(sid, t)] = add_var(0.0, float(fast_ub), deg_fast_excess, integer=False)

            dem = int(demands[t])
            unmet_var[(sid, t)] = add_var(0, min(dem, max_hourly_unmet), unmet_pen, integer=True)
            srv_var[(sid, t)] = add_var(max(0, dem - max_hourly_unmet), dem, 0.0, integer=False)
            r_end_var[(sid, t)] = add_var(min_res, cap, 0.0, integer=False)
            d_end_var[(sid, t)] = add_var(0, cap, 0.0, integer=False)

    van_var: dict[tuple[str, str, int], int] = {}
    ship_r: dict[tuple[str, str, int], int] = {}
    ship_d: dict[tuple[str, str, int], int] = {}

    for src, dst in route_keys:
        r = route_by_key[(src, dst)]
        tau = int(r["travel_hours"])
        dist_km = float(r["distance_km"])
        trip_cost = van_fixed + van_km * dist_km
        for t in dispatch_hours:
            if t + tau <= T:
                van_var[(src, dst, t)] = add_var(0, num_vans, trip_cost, integer=True)
                ship_r[(src, dst, t)] = add_var(0, num_vans * van_cap, 0.0, integer=True)
                ship_d[(src, dst, t)] = add_var(0, num_vans * van_cap, 0.0, integer=True)
                add_row(
                    -inf,
                    0.0,
                    {
                        ship_r[(src, dst, t)]: 1.0,
                        ship_d[(src, dst, t)]: 1.0,
                        van_var[(src, dst, t)]: -van_cap,
                    },
                )

    for t in range(T):
        terms: dict[int, float] = {}
        for src, dst in route_keys:
            tau = int(route_by_key[(src, dst)]["travel_hours"])
            for dep_t in range(max(0, t - tau + 1), t + 1):
                if (src, dst, dep_t) in van_var:
                    terms[van_var[(src, dst, dep_t)]] = terms.get(van_var[(src, dst, dep_t)], 0.0) + 1.0
        if terms:
            add_row(-inf, float(num_vans), terms)

    total_demand = sum(int(d) for st in stations for d in st["swap_demand"])
    max_total_unmet = math.floor(max_unmet_ratio * total_demand + 1e-9)
    add_row(-inf, float(max_total_unmet), {unmet_var[(st["station_id"], t)]: 1.0 for st in stations for t in range(T)})

    for st in stations:
        sid = st["station_id"]
        bays = int(st["num_bays"])
        cap = int(st["cabinet_capacity"])
        tx = float(st["transformer_limit_kw"])
        soft_cap = int(st["fast_soft_cap"])
        init_r = int(st["initial_ready"])
        init_d = int(st["initial_depleted"])
        init_c = int(st["initial_cooling"])
        demands = st["swap_demand"]

        for t in range(T):
            add_row(float(demands[t]), float(demands[t]), {srv_var[(sid, t)]: 1.0, unmet_var[(sid, t)]: 1.0})
            add_row(-inf, float(soft_cap), {fast_var[(sid, t)]: 1.0, fast_exc[(sid, t)]: -1.0})

            r_terms: dict[int, float] = {r_end_var[(sid, t)]: 1.0, srv_var[(sid, t)]: 1.0}
            r_rhs = float(init_r) if t == 0 else 0.0
            if t > 0:
                r_terms[r_end_var[(sid, t - 1)]] = -1.0
            if t >= d_std:
                r_terms[std_var[(sid, t - d_std)]] = r_terms.get(std_var[(sid, t - d_std)], 0.0) - 1.0
            if t == c_fast:
                r_rhs += init_c
            elif t >= d_fast + c_fast:
                r_terms[fast_var[(sid, t - (d_fast + c_fast))]] = (
                    r_terms.get(fast_var[(sid, t - (d_fast + c_fast))], 0.0) - 1.0
                )
            for other in sids:
                if other == sid:
                    continue
                if (other, sid) in route_by_key:
                    tau_in = int(route_by_key[(other, sid)]["travel_hours"])
                    if t - tau_in >= 0 and (other, sid, t - tau_in) in ship_r:
                        r_terms[ship_r[(other, sid, t - tau_in)]] = -1.0
                if (sid, other, t) in ship_r:
                    r_terms[ship_r[(sid, other, t)]] = 1.0
            add_row(r_rhs, r_rhs, r_terms)

            d_avail_terms: dict[int, float] = {std_var[(sid, t)]: 1.0, fast_var[(sid, t)]: 1.0}
            d_avail_ub = float(init_d) if t == 0 else 0.0
            if t > 0:
                d_avail_terms[d_end_var[(sid, t - 1)]] = -1.0
            for other in sids:
                if other == sid:
                    continue
                if (other, sid) in route_by_key:
                    tau_in = int(route_by_key[(other, sid)]["travel_hours"])
                    if t - tau_in >= 0 and (other, sid, t - tau_in) in ship_d:
                        d_avail_terms[ship_d[(other, sid, t - tau_in)]] = -1.0
                if (sid, other, t) in ship_d:
                    d_avail_terms[ship_d[(sid, other, t)]] = 1.0
            add_row(-inf, d_avail_ub, d_avail_terms)

            d_terms: dict[int, float] = {
                d_end_var[(sid, t)]: 1.0,
                std_var[(sid, t)]: 1.0,
                fast_var[(sid, t)]: 1.0,
                srv_var[(sid, t)]: -1.0,
            }
            d_rhs = float(init_d) if t == 0 else 0.0
            if t > 0:
                d_terms[d_end_var[(sid, t - 1)]] = -1.0
            for other in sids:
                if other == sid:
                    continue
                if (other, sid) in route_by_key:
                    tau_in = int(route_by_key[(other, sid)]["travel_hours"])
                    if t - tau_in >= 0 and (other, sid, t - tau_in) in ship_d:
                        d_terms[ship_d[(other, sid, t - tau_in)]] = -1.0
                if (sid, other, t) in ship_d:
                    d_terms[ship_d[(sid, other, t)]] = 1.0
            add_row(d_rhs, d_rhs, d_terms)

            bay_terms: dict[int, float] = {}
            pwr_terms: dict[int, float] = {}
            cab_terms: dict[int, float] = {r_end_var[(sid, t)]: 1.0, d_end_var[(sid, t)]: 1.0}
            for k in range(d_std):
                if t - k >= 0:
                    v = std_var[(sid, t - k)]
                    bay_terms[v] = bay_terms.get(v, 0.0) + 1.0
                    pwr_terms[v] = pwr_terms.get(v, 0.0) + p_std
                    cab_terms[v] = cab_terms.get(v, 0.0) + 1.0
            for k in range(d_fast):
                if t - k >= 0:
                    v = fast_var[(sid, t - k)]
                    bay_terms[v] = bay_terms.get(v, 0.0) + 1.0
                    pwr_terms[v] = pwr_terms.get(v, 0.0) + p_fast
                    cab_terms[v] = cab_terms.get(v, 0.0) + 1.0
            cab_rhs = float(cap) - (init_c if t == 0 else 0)
            if t > 0:
                for k in range(c_fast):
                    if t - d_fast - k >= 0:
                        v = fast_var[(sid, t - d_fast - k)]
                        cab_terms[v] = cab_terms.get(v, 0.0) + 1.0

            add_row(-inf, float(bays), bay_terms)
            add_row(-inf, tx, pwr_terms)
            peak_row = dict(pwr_terms)
            peak_row[peak_var[sid]] = -1.0
            add_row(-inf, 0.0, peak_row)
            add_row(-inf, cab_rhs, cab_terms)

        r_term_terms: dict[int, float] = {r_end_var[(sid, T - 1)]: 1.0}
        if T >= d_std:
            r_term_terms[std_var[(sid, T - d_std)]] = r_term_terms.get(std_var[(sid, T - d_std)], 0.0) + 1.0
        if T >= d_fast + c_fast:
            r_term_terms[fast_var[(sid, T - (d_fast + c_fast))]] = (
                r_term_terms.get(fast_var[(sid, T - (d_fast + c_fast))], 0.0) + 1.0
            )
        for other in sids:
            if other == sid or (other, sid) not in route_by_key:
                continue
            tau_in = int(route_by_key[(other, sid)]["travel_hours"])
            if T - tau_in >= 0 and (other, sid, T - tau_in) in ship_r:
                r_term_terms[ship_r[(other, sid, T - tau_in)]] = 1.0
        add_row(float(init_r), inf, r_term_terms)

        tot_term_terms = dict(r_term_terms)
        tot_term_terms[d_end_var[(sid, T - 1)]] = tot_term_terms.get(d_end_var[(sid, T - 1)], 0.0) + 1.0
        for other in sids:
            if other == sid or (other, sid) not in route_by_key:
                continue
            tau_in = int(route_by_key[(other, sid)]["travel_hours"])
            if T - tau_in >= 0 and (other, sid, T - tau_in) in ship_d:
                tot_term_terms[ship_d[(other, sid, T - tau_in)]] = 1.0
        init_total = float(init_r + init_d + init_c)
        add_row(init_total, init_total, tot_term_terms)

    status = h.run()
    info = h.getInfo()
    if status not in (highspy.HighsStatus.kOk, highspy.HighsStatus.kWarning) or (
        info.primal_solution_status != highspy.SolutionStatus.kSolutionStatusFeasible
    ):
        raise RuntimeError(f"HiGHS failed: status={status}, model_status={h.getModelStatus()}")

    col_val = h.getSolution().col_value

    def iv(idx: int) -> int:
        return int(round(col_val[idx]))

    station_schedules = []
    for st in stations:
        sid = st["station_id"]
        hourly = [
            {
                "hour": t,
                "std_start": iv(std_var[(sid, t)]),
                "fast_start": iv(fast_var[(sid, t)]),
                "served": iv(srv_var[(sid, t)]),
            }
            for t in range(T)
        ]
        station_schedules.append({"station_id": sid, "hourly": hourly})

    van_transfers = []
    for t in dispatch_hours:
        for src, dst in route_keys:
            if (src, dst, t) in van_var:
                vans = iv(van_var[(src, dst, t)])
                rp = iv(ship_r[(src, dst, t)])
                dp = iv(ship_d[(src, dst, t)])
                if vans > 0 and (rp + dp) > 0:
                    van_transfers.append(
                        {
                            "hour": t,
                            "from_station": src,
                            "to_station": dst,
                            "vans": vans,
                            "ready_packs": rp,
                            "depleted_packs": dp,
                        }
                    )

    return {
        "station_schedules": station_schedules,
        "van_transfers": van_transfers,
    }
