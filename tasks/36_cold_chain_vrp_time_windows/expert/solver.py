from __future__ import annotations

from typing import Any

import highspy


def solve(instance: dict[str, Any], time_limit: float = 120.0) -> dict[str, Any]:
    """Exact single-threaded HiGHS MILP for multi-depot cold-chain pharmaceutical VRPTW."""
    depots = instance["depots"]
    vehicles = instance["vehicles"]
    clinics = instance["clinics"]
    travel = instance["travel_time_min"]
    dist = instance["distance_km"]
    max_wait = int(instance["max_wait_min"])

    clin_by_id = {c["clinic_id"]: c for c in clinics}
    veh_by_id = {v["vehicle_id"]: v for v in vehicles}
    clinic_ids = [c["clinic_id"] for c in clinics]

    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("threads", 1)
    h.setOptionValue("mip_rel_gap", 1e-6)
    h.setOptionValue("mip_abs_gap", 1e-6)
    h.setOptionValue("time_limit", float(time_limit))

    inf = highspy.kHighsInf

    def add_var(
        lb: float,
        ub: float,
        obj: float = 0.0,
        integrality: highspy.HighsVarType = highspy.HighsVarType.kContinuous,
    ) -> int:
        idx = h.getNumCol()
        h.addCol(obj, lb, ub, 0, [], [])
        if integrality != highspy.HighsVarType.kContinuous:
            h.changeColIntegrality(idx, integrality)
        return idx

    def add_row(lb: float, ub: float, terms: list[tuple[int, float]]) -> None:
        acc: dict[int, float] = {}
        for c_idx, coef in terms:
            acc[c_idx] = acc.get(c_idx, 0.0) + coef
        indices = [i for i, v in acc.items() if abs(v) > 1e-12]
        values = [acc[i] for i in indices]
        h.addRow(lb, ub, len(indices), indices, values)

    # Compute eligible clinics and time-window/wait-pruned directed arcs per vehicle
    elig_clinics: dict[str, list[str]] = {}
    veh_arcs: dict[str, list[tuple[str, str]]] = {}

    for v in vehicles:
        vid = v["vehicle_id"]
        did = v["home_depot_id"]
        s_start = int(v["shift_start_min"])
        s_end = int(v["shift_end_min"])
        max_dur = int(v["max_shift_duration_min"])
        max_range = float(v["max_range_km"])
        t_rate = float(v["transit_heat_rate_per_min"])

        eligible: list[str] = []
        for c in clinics:
            cid = c["clinic_id"]
            if int(c["ultra_cold_boxes"]) > int(v["max_ultra_cold_boxes"]):
                continue
            if int(c["chilled_boxes"]) > int(v["max_chilled_boxes"]):
                continue
            d_to_c = int(travel[did][cid])
            c_to_d = int(travel[cid][did])
            svc = int(c["service_min"])
            if float(dist[did][cid]) + float(dist[cid][did]) > max_range + 1e-6:
                continue
            earliest_start = max(int(c["tw_open_min"]), s_start + d_to_c)
            if earliest_start > int(c["tw_close_min"]):
                continue
            if earliest_start + svc + c_to_d > s_end:
                continue
            if d_to_c + svc + c_to_d > max_dur:
                continue
            if t_rate * float(d_to_c) > float(c["max_thermal_exposure"]) + 1e-6:
                continue
            eligible.append(cid)

        elig_clinics[vid] = eligible
        arcs: list[tuple[str, str]] = []
        for cid in eligible:
            arcs.append((did, cid))
            arcs.append((cid, did))
        for i in eligible:
            ci = clin_by_id[i]
            si_open, si_close, si_svc = int(ci["tw_open_min"]), int(ci["tw_close_min"]), int(ci["service_min"])
            for j in eligible:
                if i == j:
                    continue
                cj = clin_by_id[j]
                sj_open, sj_close = int(cj["tw_open_min"]), int(cj["tw_close_min"])
                tij = int(travel[i][j])
                # Time-window feasibility: cannot arrive after tw_close(j)
                if si_open + si_svc + tij > sj_close:
                    continue
                # Wait-cap feasibility: even departing i as late as possible, wait <= max_wait
                if si_close + si_svc + tij + max_wait < sj_open:
                    continue
                # Combined capacity check for 2-stop feasibility
                if int(ci["ultra_cold_boxes"]) + int(cj["ultra_cold_boxes"]) > int(v["max_ultra_cold_boxes"]):
                    continue
                if int(ci["chilled_boxes"]) + int(cj["chilled_boxes"]) > int(v["max_chilled_boxes"]):
                    continue
                if float(dist[did][i]) + float(dist[i][j]) + float(dist[j][did]) > max_range + 1e-6:
                    continue
                arcs.append((i, j))
        veh_arcs[vid] = arcs

    # 1. Arc binaries x[vid, i, j], vehicle used[vid], visit y[vid, cid]
    x_var: dict[tuple[str, str, str], int] = {}
    used_var: dict[str, int] = {}
    y_var: dict[tuple[str, str], int] = {}
    dep_var: dict[str, int] = {}
    ret_var: dict[str, int] = {}

    for v in vehicles:
        vid = v["vehicle_id"]
        did = v["home_depot_id"]
        s_start = float(v["shift_start_min"])
        s_end = float(v["shift_end_min"])
        dist_rate = float(v["distance_cost_usd_per_km"])
        reefer_rate = float(v["reefer_cost_usd_per_min"])

        # Tight vehicle departure and return bounds from eligible clinics
        if elig_clinics[vid]:
            min_dep = max(
                s_start,
                min(float(clin_by_id[c]["tw_open_min"]) - float(travel[did][c]) - float(max_wait) for c in elig_clinics[vid]),
            )
            max_dep = min(
                s_end,
                max(float(clin_by_id[c]["tw_close_min"]) - float(travel[did][c]) for c in elig_clinics[vid]),
            )
            max_ret = min(
                s_end,
                max(
                    float(clin_by_id[c]["tw_close_min"]) + float(clin_by_id[c]["service_min"]) + float(travel[c][did])
                    for c in elig_clinics[vid]
                ),
            )
        else:
            min_dep, max_dep, max_ret = s_start, s_start, s_start

        used_var[vid] = add_var(
            0.0, 1.0, obj=float(v["fixed_dispatch_usd"]), integrality=highspy.HighsVarType.kInteger
        )
        dep_var[vid] = add_var(
            min_dep, max(min_dep, max_dep), obj=-reefer_rate, integrality=highspy.HighsVarType.kInteger
        )
        ret_var[vid] = add_var(
            min_dep, max(min_dep, max_ret), obj=reefer_rate, integrality=highspy.HighsVarType.kInteger
        )

        # Shift duration: 0 <= ret - dep <= max_shift_duration * used
        add_row(0.0, inf, [(ret_var[vid], 1.0), (dep_var[vid], -1.0)])
        add_row(
            -inf,
            0.0,
            [
                (ret_var[vid], 1.0),
                (dep_var[vid], -1.0),
                (used_var[vid], -float(v["max_shift_duration_min"])),
            ],
        )

        for i, j in veh_arcs[vid]:
            x_var[(vid, i, j)] = add_var(
                0.0,
                1.0,
                obj=dist_rate * float(dist[i][j]),
                integrality=highspy.HighsVarType.kInteger,
            )

        for cid in elig_clinics[vid]:
            y_var[(vid, cid)] = add_var(0.0, 1.0, obj=0.0, integrality=highspy.HighsVarType.kInteger)

        # Depot departure/return flow conservation
        out_depot = [(x_var[(vid, did, j)], 1.0) for i, j in veh_arcs[vid] if i == did]
        in_depot = [(x_var[(vid, i, did)], 1.0) for i, j in veh_arcs[vid] if j == did]
        add_row(0.0, 0.0, out_depot + [(used_var[vid], -1.0)])
        add_row(0.0, 0.0, in_depot + [(used_var[vid], -1.0)])

        # Clinic flow conservation per vehicle
        for cid in elig_clinics[vid]:
            in_c = [(x_var[(vid, i, cid)], 1.0) for i, j in veh_arcs[vid] if j == cid]
            out_c = [(x_var[(vid, cid, j)], 1.0) for i, j in veh_arcs[vid] if i == cid]
            add_row(0.0, 0.0, in_c + [(y_var[(vid, cid)], -1.0)])
            add_row(0.0, 0.0, out_c + [(y_var[(vid, cid)], -1.0)])

        # H3: Dual-zone compartment capacities
        if elig_clinics[vid]:
            add_row(
                -inf,
                float(v["max_ultra_cold_boxes"]),
                [(y_var[(vid, cid)], float(clin_by_id[cid]["ultra_cold_boxes"])) for cid in elig_clinics[vid]],
            )
            add_row(
                -inf,
                float(v["max_chilled_boxes"]),
                [(y_var[(vid, cid)], float(clin_by_id[cid]["chilled_boxes"])) for cid in elig_clinics[vid]],
            )
            # H7: Max stops per vehicle
            add_row(
                -inf,
                0.0,
                [(y_var[(vid, cid)], 1.0) for cid in elig_clinics[vid]]
                + [(used_var[vid], -float(v["max_stops"]))],
            )
            # H9: Max range km
            add_row(
                -inf,
                float(v["max_range_km"]),
                [(x_var[(vid, i, j)], float(dist[i][j])) for i, j in veh_arcs[vid]],
            )

    # H2: Every clinic visited exactly once across all vehicles
    for cid in clinic_ids:
        terms = [(y_var[(v["vehicle_id"], cid)], 1.0) for v in vehicles if (v["vehicle_id"], cid) in y_var]
        if not terms:
            raise RuntimeError(f"Clinic {cid} has no eligible vehicles")
        add_row(1.0, 1.0, terms)

    # H8: Depot loading bay & cold-room inventory limits
    for d in depots:
        did = d["depot_id"]
        d_vehs = [v for v in vehicles if v["home_depot_id"] == did]
        add_row(-inf, float(d["max_active_vehicles"]), [(used_var[v["vehicle_id"]], 1.0) for v in d_vehs])
        ultra_terms = [
            (y_var[(v["vehicle_id"], cid)], float(clin_by_id[cid]["ultra_cold_boxes"]))
            for v in d_vehs
            for cid in elig_clinics[v["vehicle_id"]]
        ]
        chill_terms = [
            (y_var[(v["vehicle_id"], cid)], float(clin_by_id[cid]["chilled_boxes"]))
            for v in d_vehs
            for cid in elig_clinics[v["vehicle_id"]]
        ]
        if ultra_terms:
            add_row(-inf, float(d["ultra_cold_stock"]), ultra_terms)
        if chill_terms:
            add_row(-inf, float(d["chilled_stock"]), chill_terms)

    # 2. Clinic service start time s[cid], prior door openings door[cid], and thermal exposure exp[cid]
    max_stops_global = max(int(v["max_stops"]) for v in vehicles)
    s_var: dict[str, int] = {}
    door_var: dict[str, int] = {}
    exp_var: dict[str, int] = {}

    for c in clinics:
        cid = c["clinic_id"]
        s_var[cid] = add_var(
            float(c["tw_open_min"]),
            float(c["tw_close_min"]),
            obj=0.0,
            integrality=highspy.HighsVarType.kInteger,
        )
        door_var[cid] = add_var(0.0, float(max_stops_global - 1), obj=0.0)
        exp_var[cid] = add_var(
            0.0,
            float(c["max_thermal_exposure"]),
            obj=float(c["thermal_decay_usd_per_unit"]),
        )

    # 3. Time propagation (H5, H6), door-open MTZ (H7), and thermal exposure linking (H7)
    for v in vehicles:
        vid = v["vehicle_id"]
        did = v["home_depot_id"]
        s_start = float(v["shift_start_min"])
        s_end = float(v["shift_end_min"])
        t_rate = float(v["transit_heat_rate_per_min"])
        door_heat = float(v["door_open_heat_units"])
        v_max_stops = int(v["max_stops"])

        for i, j in veh_arcs[vid]:
            x = x_var[(vid, i, j)]
            tij = float(travel[i][j])

            if i == did:
                # Depot -> first clinic j
                cj = clin_by_id[j]
                # s[j] >= dep[v] + t(d, j) - M1*(1 - x)
                m_lb = max(0.0, s_end + tij - float(cj["tw_open_min"]))
                add_row(
                    tij - m_lb,
                    inf,
                    [(s_var[j], 1.0), (dep_var[vid], -1.0), (x, -m_lb)],
                )
                # s[j] <= dep[v] + t(d, j) + max_wait + M2*(1 - x)
                m_ub = max(0.0, float(cj["tw_close_min"]) - (s_start + tij + float(max_wait)))
                add_row(
                    -inf,
                    tij + float(max_wait) + m_ub,
                    [(s_var[j], 1.0), (dep_var[vid], -1.0), (x, m_ub)],
                )
            elif j == did:
                # Last clinic i -> depot
                ci = clin_by_id[i]
                si_svc = float(ci["service_min"])
                # ret[v] >= s[i] + svc[i] + t(i, d) - M*(1 - x)
                m_ret = max(0.0, float(ci["tw_close_min"]) + si_svc + tij - s_start)
                add_row(
                    si_svc + tij - m_ret,
                    inf,
                    [(ret_var[vid], 1.0), (s_var[i], -1.0), (x, -m_ret)],
                )
            else:
                # Clinic i -> clinic j
                ci = clin_by_id[i]
                cj = clin_by_id[j]
                si_svc = float(ci["service_min"])
                # s[j] >= s[i] + svc[i] + t(i, j) - M1*(1 - x)
                m_lb = max(0.0, float(ci["tw_close_min"]) + si_svc + tij - float(cj["tw_open_min"]))
                add_row(
                    si_svc + tij - m_lb,
                    inf,
                    [(s_var[j], 1.0), (s_var[i], -1.0), (x, -m_lb)],
                )
                # s[j] <= s[i] + svc[i] + t(i, j) + max_wait + M2*(1 - x)
                m_ub = max(
                    0.0,
                    float(cj["tw_close_min"]) - (float(ci["tw_open_min"]) + si_svc + tij + float(max_wait)),
                )
                add_row(
                    -inf,
                    si_svc + tij + float(max_wait) + m_ub,
                    [(s_var[j], 1.0), (s_var[i], -1.0), (x, m_ub)],
                )
                # Door counter MTZ: door[j] >= door[i] + 1 - v_max_stops*(1 - x)
                m_door = float(v_max_stops)
                add_row(
                    1.0 - m_door,
                    inf,
                    [(door_var[j], 1.0), (door_var[i], -1.0), (x, -m_door)],
                )

        # Thermal exposure linking + valid lower bound per clinic
        # exp[c] >= t_rate * (s[c] - dep[v]) + door_heat * door[c] - M_exp * (1 - y[v, c])
        max_dur_v = float(v["max_shift_duration_min"])
        for cid in elig_clinics[vid]:
            c = clin_by_id[cid]
            max_elapsed = min(max_dur_v, max(0.0, float(c["tw_close_min"]) - s_start))
            max_possible_exp = t_rate * max_elapsed + door_heat * float(v_max_stops - 1)
            add_row(
                -max_possible_exp,
                inf,
                [
                    (exp_var[cid], 1.0),
                    (s_var[cid], -t_rate),
                    (dep_var[vid], t_rate),
                    (door_var[cid], -door_heat),
                    (y_var[(vid, cid)], -max_possible_exp),
                ],
            )
            # Valid 2-cycle elimination on symmetric clinic pairs
            for cid2 in elig_clinics[vid]:
                if cid < cid2 and (vid, cid, cid2) in x_var and (vid, cid2, cid) in x_var:
                    add_row(
                        -inf,
                        0.0,
                        [
                            (x_var[(vid, cid, cid2)], 1.0),
                            (x_var[(vid, cid2, cid)], 1.0),
                            (y_var[(vid, cid)], -1.0),
                        ],
                    )

    # Strong global lower bound on each clinic's thermal exposure from minimum direct transit time
    for c in clinics:
        cid = c["clinic_id"]
        lb_terms: list[tuple[int, float]] = [(exp_var[cid], 1.0)]
        for v in vehicles:
            vid = v["vehicle_id"]
            if (vid, cid) in y_var:
                did = v["home_depot_id"]
                min_exp_vc = float(v["transit_heat_rate_per_min"]) * float(travel[did][cid])
                lb_terms.append((y_var[(vid, cid)], -min_exp_vc))
        add_row(0.0, inf, lb_terms)

    # Ensure HiGHS proves global optimality (fail fast if time limit reached with nonzero gap)
    h.run()
    status = h.getModelStatus()
    if status != highspy.HighsModelStatus.kOptimal:
        raise RuntimeError(f"HiGHS did not reach global optimality: status={status}")

    sol = h.getSolution().col_value
    routes_out: list[dict[str, Any]] = []

    for v in vehicles:
        vid = v["vehicle_id"]
        did = v["home_depot_id"]
        if sol[used_var[vid]] < 0.5:
            routes_out.append({"vehicle_id": vid, "departure_min": 0, "stops": []})
            continue

        # Follow active arcs from home depot
        nxt: dict[str, str] = {}
        for i, j in veh_arcs[vid]:
            if sol[x_var[(vid, i, j)]] > 0.5:
                nxt[i] = j

        stops_out: list[dict[str, Any]] = []
        cur = nxt.get(did)
        while cur is not None and cur != did:
            stops_out.append(
                {"clinic_id": cur, "service_start_min": int(round(sol[s_var[cur]]))}
            )
            cur = nxt.get(cur)

        routes_out.append(
            {
                "vehicle_id": vid,
                "departure_min": int(round(sol[dep_var[vid]])),
                "stops": stops_out,
            }
        )

    return {"routes": routes_out}
