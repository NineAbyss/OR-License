from __future__ import annotations

from typing import Any, Dict, List, Tuple

import highspy


def solve(instance: dict[str, Any]) -> dict[str, Any]:
    T = int(instance["num_shifts"])
    qual_expiry = int(instance["qual_expiry_shifts"])
    max_concurrent_pm = int(instance["max_concurrent_pm"])
    max_stocker = int(instance["max_stocker_wafers"])
    peak_surcharge = [float(x) for x in instance["peak_shift_surcharge_usd"]]

    tools = instance["tools"]
    products = instance["products"]
    prod_ids = [p["product_id"] for p in products]
    prod_map = {p["product_id"]: p for p in products}

    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("threads", 1)
    h.setOptionValue("mip_rel_gap", 1e-7)
    h.setOptionValue("mip_abs_gap", 1e-6)
    h.setOptionValue("time_limit", 120.0)

    inf = highspy.kHighsInf
    v_run: Dict[Tuple[int, str, int], int] = {}
    v_q: Dict[Tuple[int, str, int], int] = {}
    v_qual: Dict[Tuple[int, str, int], int] = {}
    v_qstate: Dict[Tuple[int, str, int], int] = {}
    v_pm_start: Dict[Tuple[int, int], int] = {}
    v_pm_act: Dict[Tuple[int, int], int] = {}
    v_wear: Dict[Tuple[int, int], int] = {}
    v_stocker: Dict[Tuple[str, int], int] = {}
    v_fg: Dict[Tuple[str, int], int] = {}

    def add_var(lb: float, ub: float, cost: float, is_int: bool) -> int:
        idx = h.getNumCol()
        h.addVar(lb, ub)
        h.changeColCost(idx, cost)
        if is_int:
            h.changeColIntegrality(idx, highspy.HighsVarType.kInteger)
        return idx

    # Create tool variables
    for m, tool in enumerate(tools):
        eligible = tool["eligible_products"]
        init_qual = set(tool["initial_qualified_products"])
        cap = int(tool["wafers_per_shift_cap"])
        pm_limit = int(tool["pm_wear_limit_wafers"])
        pm_dur = int(tool["pm_duration_shifts"])
        op_rate = float(tool["operating_cost_usd_per_wafer"])
        q_cost = float(tool["qual_cost_usd"])
        p_cost = float(tool["pm_cost_usd"])
        is_litho = tool["stage"] == "LITHO"

        # Last useful shift for RUN (LITHO output at T-1 cannot be etched due to 1-shift FOUP lead time)
        last_run_t = T - 2 if is_litho else T - 1
        # Last useful shift for QUAL (needs at least 1 shift afterward to RUN)
        last_qual_t = last_run_t - 1
        # Last useful shift to start PM (needs pm_dur + 1 QUAL + 1 RUN shifts)
        last_pm_start_t = last_run_t - pm_dur - 1

        for t in range(T):
            for p in eligible:
                run_ub = 1.0 if t <= last_run_t else 0.0
                qual_ub = 1.0 if t <= last_qual_t else 0.0
                v_run[(m, p, t)] = add_var(0.0, run_ub, peak_surcharge[t], True)
                v_q[(m, p, t)] = add_var(0.0, float(cap) if run_ub > 0.5 else 0.0, op_rate, True)
                v_qual[(m, p, t)] = add_var(0.0, qual_ub, q_cost, True)
                if t == 0:
                    init_val = 1.0 if p in init_qual else 0.0
                    v_qstate[(m, p, 0)] = add_var(init_val, init_val, 0.0, False)
                else:
                    v_qstate[(m, p, t)] = add_var(0.0, 1.0, 0.0, False)

            pm_start_ub = 1.0 if t <= last_pm_start_t else 0.0
            v_pm_start[(m, t)] = add_var(0.0, pm_start_ub, p_cost, True)
            v_pm_act[(m, t)] = add_var(0.0, 1.0, 0.0, False)

        # wear[m, t] is wear at END of shift t (for t=0..T-1)
        for t in range(T):
            v_wear[(m, t)] = add_var(0.0, float(pm_limit), 0.0, False)

    # Create product inventory variables
    for p in products:
        pid = p["product_id"]
        wip_h = float(p["wip_holding_usd_per_wafer_shift"])
        fg_h = float(p["fg_holding_usd_per_wafer_shift"])
        safety = int(p["end_safety_stock_wafers"])
        for t in range(T):
            v_stocker[(pid, t)] = add_var(0.0, float(max_stocker), wip_h, False)
            fg_lb = float(safety) if t == T - 1 else 0.0
            v_fg[(pid, t)] = add_var(fg_lb, inf, fg_h, False)

    def add_row(lb: float, ub: float, terms: List[Tuple[int, float]]) -> None:
        if not terms:
            return
        cols = [c for c, _ in terms]
        vals = [float(v) for _, v in terms]
        h.addRow(lb, ub, len(cols), cols, vals)

    # Tool-level constraints
    for m, tool in enumerate(tools):
        eligible = tool["eligible_products"]
        min_lot = int(tool["min_lot_wafers"])
        cap = int(tool["wafers_per_shift_cap"])
        pm_limit = float(tool["pm_wear_limit_wafers"])
        pm_dur = int(tool["pm_duration_shifts"])
        init_wear = float(tool["initial_wear_wafers"])

        for t in range(T):
            # PM active definition: pm_act[m, t] = sum_{tau=max(0, t-pm_dur+1)..t} pm_start[m, tau]
            pm_terms = [(v_pm_act[(m, t)], 1.0)]
            for tau in range(max(0, t - pm_dur + 1), t + 1):
                pm_terms.append((v_pm_start[(m, tau)], -1.0))
            add_row(0.0, 0.0, pm_terms)

            # Mutual exclusivity of modes: sum_p run + sum_p qual + pm_act <= 1
            excl_terms = [(v_pm_act[(m, t)], 1.0)]
            for p in eligible:
                excl_terms.append((v_run[(m, p, t)], 1.0))
                excl_terms.append((v_qual[(m, p, t)], 1.0))
            add_row(-inf, 1.0, excl_terms)

            # Semi-continuous lot sizing & qualification requirement
            for p in eligible:
                add_row(-inf, 0.0, [(v_q[(m, p, t)], 1.0), (v_run[(m, p, t)], -float(cap))])
                add_row(0.0, inf, [(v_q[(m, p, t)], 1.0), (v_run[(m, p, t)], -float(min_lot))])
                add_row(-inf, 0.0, [(v_run[(m, p, t)], 1.0), (v_qstate[(m, p, t)], -1.0)])

            # Qualification transition to t+1
            if t + 1 < T:
                for p in eligible:
                    # 1. qstate[t+1] <= qstate[t] + qual[t]
                    add_row(
                        -inf,
                        0.0,
                        [
                            (v_qstate[(m, p, t + 1)], 1.0),
                            (v_qstate[(m, p, t)], -1.0),
                            (v_qual[(m, p, t)], -1.0),
                        ],
                    )
                    # 2. qstate[t+1] <= 1 - pm_act[t]
                    add_row(
                        -inf,
                        1.0,
                        [(v_qstate[(m, p, t + 1)], 1.0), (v_pm_act[(m, t)], 1.0)],
                    )
                    # 3. Expiry window
                    if t + 1 >= qual_expiry:
                        exp_terms = [(v_qstate[(m, p, t + 1)], 1.0)]
                        for tau in range(t + 1 - qual_expiry, t + 1):
                            exp_terms.append((v_run[(m, p, tau)], -1.0))
                            exp_terms.append((v_qual[(m, p, tau)], -1.0))
                        add_row(-inf, 0.0, exp_terms)

            # Wear dynamics (reset big-M only on pm_start, since subsequent PM shifts already have wear=0):
            # If pm_act[m, t] == 1: wear[m, t] <= 0
            add_row(-inf, pm_limit, [(v_wear[(m, t)], 1.0), (v_pm_act[(m, t)], pm_limit)])
            if t == 0:
                # wear[m, 0] + M * pm_start[m, 0] - sum_p q[m, p, 0] >= init_wear
                w_terms = [(v_wear[(m, 0)], 1.0), (v_pm_start[(m, 0)], pm_limit)]
                for p in eligible:
                    w_terms.append((v_q[(m, p, 0)], -1.0))
                add_row(init_wear, inf, w_terms)
            else:
                # wear[m, t] - wear[m, t-1] + M * pm_start[m, t] - sum_p q[m, p, t] >= 0
                w_terms = [
                    (v_wear[(m, t)], 1.0),
                    (v_wear[(m, t - 1)], -1.0),
                    (v_pm_start[(m, t)], pm_limit),
                ]
                for p in eligible:
                    w_terms.append((v_q[(m, p, t)], -1.0))
                add_row(0.0, inf, w_terms)

        # Valid cumulative wear cover inequalities:
        # Prefix [0..b]: init_wear + sum_{tau=0..b} sum_p q <= pm_limit * (1 + sum_{tau=0..b} pm_start[m, tau])
        for b in range(T):
            cov_terms = [(v_pm_start[(m, tau)], -pm_limit) for tau in range(b + 1)]
            for tau in range(b + 1):
                for p in eligible:
                    cov_terms.append((v_q[(m, p, tau)], 1.0))
            add_row(-inf, pm_limit - init_wear, cov_terms)

        # Post-PM mandatory re-qualification cuts (only up to last_pm_start_t):
        is_litho = tool["stage"] == "LITHO"
        last_run_t = T - 2 if is_litho else T - 1
        last_pm_start_t = last_run_t - pm_dur - 1
        for tau in range(max(0, last_pm_start_t + 1)):
            for t in range(tau + pm_dur, last_run_t + 1):
                for p in eligible:
                    rq_terms = [(v_run[(m, p, t)], 1.0), (v_pm_start[(m, tau)], 1.0)]
                    for s in range(tau + pm_dur, t):
                        rq_terms.append((v_qual[(m, p, s)], -1.0))
                    add_row(-inf, 1.0, rq_terms)

        # 4) Initially unqualified products require at least one QUAL before running
        init_qual_set = set(tool["initial_qualified_products"])
        for p in eligible:
            if p not in init_qual_set:
                for t in range(T):
                    iq_terms = [(v_run[(m, p, t)], 1.0)]
                    for s in range(t):
                        iq_terms.append((v_qual[(m, p, s)], -1.0))
                    add_row(-inf, 0.0, iq_terms)

    # Stage-level integer PM lower bound cuts
    import math
    for stage in ("LITHO", "ETCH"):
        stage_tools = [(m, t) for m, t in enumerate(tools) if t["stage"] == stage]
        if stage == "ETCH":
            need = sum(
                max(0, sum(int(d) for d in p["demand_wafers"]) + int(p["end_safety_stock_wafers"]) - int(p["initial_fg_wafers"]))
                for p in products
            )
        else:
            need = sum(
                max(0, sum(int(d) for d in p["demand_wafers"]) + int(p["end_safety_stock_wafers"]) - int(p["initial_fg_wafers"]) - int(p["initial_wip_wafers"]))
                for p in products
            )
        pre_pm_slack = sum(int(t["pm_wear_limit_wafers"]) - int(t["initial_wear_wafers"]) for _, t in stage_tools)
        max_lim = max(int(t["pm_wear_limit_wafers"]) for _, t in stage_tools)
        if need > pre_pm_slack:
            min_pms = math.ceil((need - pre_pm_slack) / max_lim)
            add_row(
                float(min_pms),
                inf,
                [(v_pm_start[(m, tau)], 1.0) for m, _ in stage_tools for tau in range(T)],
            )

    # Shift-level coupled constraints
    reticles: Dict[str, List[str]] = {}
    for p in products:
        reticles.setdefault(p["reticle_id"], []).append(p["product_id"])

    for t in range(T):
        # H6: Fab-wide concurrent PM crew cap
        add_row(-inf, float(max_concurrent_pm), [(v_pm_act[(m, t)], 1.0) for m in range(len(tools))])

        # H7: Shared lithography reticle exclusivity (RUN + QUAL on LITHO tools)
        for ret_id, ret_prods in reticles.items():
            ret_terms: List[Tuple[int, float]] = []
            for m, tool in enumerate(tools):
                if tool["stage"] != "LITHO":
                    continue
                for pid in ret_prods:
                    if (m, pid, t) in v_run:
                        ret_terms.append((v_run[(m, pid, t)], 1.0))
                        ret_terms.append((v_qual[(m, pid, t)], 1.0))
            if ret_terms:
                add_row(-inf, 1.0, ret_terms)

        # H8: Stocker capacity
        add_row(-inf, float(max_stocker), [(v_stocker[(pid, t)], 1.0) for pid in prod_ids])

        # H8 & H9: Flow conservation & 1-shift FOUP lead time
        for p in products:
            pid = p["product_id"]
            init_wip = float(p["initial_wip_wafers"])
            init_fg = float(p["initial_fg_wafers"])
            dem = float(p["demand_wafers"][t])

            litho_terms = [
                (v_q[(m, pid, t)], 1.0)
                for m, tool in enumerate(tools)
                if tool["stage"] == "LITHO" and (m, pid, t) in v_q
            ]
            etch_terms = [
                (v_q[(m, pid, t)], 1.0)
                for m, tool in enumerate(tools)
                if tool["stage"] == "ETCH" and (m, pid, t) in v_q
            ]

            # 1-shift FOUP lead time: etch_in[p, t] <= stocker_start[p, t]
            if t == 0:
                if etch_terms:
                    add_row(-inf, init_wip, etch_terms)
            else:
                lead_terms = list(etch_terms) + [(v_stocker[(pid, t - 1)], -1.0)]
                add_row(-inf, 0.0, lead_terms)

            # Stocker balance: stocker[t] - stocker[t-1] - litho[t] + etch[t] == 0
            st_terms = [(v_stocker[(pid, t)], 1.0)]
            if t > 0:
                st_terms.append((v_stocker[(pid, t - 1)], -1.0))
            for c, val in litho_terms:
                st_terms.append((c, -val))
            for c, val in etch_terms:
                st_terms.append((c, val))
            rhs_st = init_wip if t == 0 else 0.0
            add_row(rhs_st, rhs_st, st_terms)

            # FG balance: fg[t] - fg[t-1] - etch[t] == -demand[t]
            fg_terms = [(v_fg[(pid, t)], 1.0)]
            if t > 0:
                fg_terms.append((v_fg[(pid, t - 1)], -1.0))
            for c, val in etch_terms:
                fg_terms.append((c, -val))
            rhs_fg = (init_fg - dem) if t == 0 else (-dem)
            add_row(rhs_fg, rhs_fg, fg_terms)

    h.run()
    status = h.getModelStatus()
    if status != highspy.HighsModelStatus.kOptimal:
        raise RuntimeError(f"HiGHS did not reach optimality: {status}")

    sol = h.getSolution().col_value
    schedule = []
    for m, tool in enumerate(tools):
        eligible = tool["eligible_products"]
        shifts_out = []
        for t in range(T):
            if sol[v_pm_act[(m, t)]] > 0.5:
                shifts_out.append({"shift": t, "mode": "PM", "product_id": None, "wafers": 0})
                continue
            chosen_run = None
            for p in eligible:
                if sol[v_run[(m, p, t)]] > 0.5:
                    chosen_run = p
                    break
            if chosen_run is not None:
                waf = int(round(sol[v_q[(m, chosen_run, t)]]))
                shifts_out.append({"shift": t, "mode": "RUN", "product_id": chosen_run, "wafers": waf})
                continue
            chosen_qual = None
            for p in eligible:
                if sol[v_qual[(m, p, t)]] > 0.5:
                    chosen_qual = p
                    break
            if chosen_qual is not None:
                shifts_out.append({"shift": t, "mode": "QUAL", "product_id": chosen_qual, "wafers": 0})
                continue
            shifts_out.append({"shift": t, "mode": "IDLE", "product_id": None, "wafers": 0})
        schedule.append({"tool_id": tool["tool_id"], "shifts": shifts_out})

    return {"schedule": schedule}
