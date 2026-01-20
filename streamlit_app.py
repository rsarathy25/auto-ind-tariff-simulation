# streamlit_app.py — 2025–2029 Auto Tariff & Supply Chain Executive Decision Lab
# Fixes: base-demand vs capacity separation, capacity constrained indicator, sales vs price chart.

import math
import random
import io
import zipfile
from dataclasses import dataclass, asdict
from typing import Optional, List, Dict

import pandas as pd
import streamlit as st


# ----------------------------
# Utilities
# ----------------------------
def clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


TARIFF_DELTAS = [-0.15, -0.05, 0.05, 0.15, 0.25, 0.35]
PASS_THROUGH_SET = [0.40, 0.50, 0.60]


def year_quarter_label(q_index: int) -> str:
    year = 2025 + (q_index - 1) // 4
    quarter = ((q_index - 1) % 4) + 1
    return f"{year}-Q{quarter}"


# ----------------------------
# Data Structures
# ----------------------------
@dataclass
class TariffState:
    tau_canmex_va: float
    tau_canmex_parts: float
    tau_eu_parts: float
    tau_china_parts: float
    tau_finished_imports: float
    tau_export_us: float


@dataclass
class TariffDeltasApplied:
    d_canmex_va: float = 0.0
    d_canmex_parts: float = 0.0
    d_eu_parts: float = 0.0
    d_china_parts: float = 0.0
    d_finished_imports: float = 0.0
    d_export_us: float = 0.0


@dataclass
class PlantProject:
    """
    Plant/line investment with:
      - S-curve ramp to full capacity over ramp_quarters
      - staged capex spend over ramp_quarters
    """
    start_quarter: int
    total_capex: float
    full_add_per_q: int
    ramp_quarters: int = 8
    k: float = 10.0
    spend_weights: tuple = (0.20, 0.15, 0.15, 0.10, 0.10, 0.10, 0.10, 0.10)

    def _logistic(self, u: float) -> float:
        return 1.0 / (1.0 + math.exp(-self.k * (u - 0.5)))

    def ramp_factor(self, current_quarter: int) -> float:
        elapsed = current_quarter - self.start_quarter + 1
        if elapsed <= 0:
            return 0.0
        u = elapsed / self.ramp_quarters
        u = max(0.0, min(u, 1.0))

        s0 = self._logistic(0.0)
        s1 = self._logistic(1.0)
        su = self._logistic(u)
        return (su - s0) / (s1 - s0)

    def capacity_add(self, current_quarter: int) -> float:
        return self.full_add_per_q * self.ramp_factor(current_quarter)

    def is_ramping(self, current_quarter: int) -> bool:
        elapsed = current_quarter - self.start_quarter + 1
        return 1 <= elapsed < self.ramp_quarters

    def capex_spent_to_date(self, current_quarter: int) -> float:
        elapsed = current_quarter - self.start_quarter + 1
        if elapsed <= 0:
            return 0.0
        elapsed = min(elapsed, self.ramp_quarters)

        weights = self.spend_weights
        if len(weights) != self.ramp_quarters or abs(sum(weights) - 1.0) > 1e-9:
            weights = tuple([1.0 / self.ramp_quarters] * self.ramp_quarters)

        spent_fraction = sum(weights[:elapsed])
        return self.total_capex * spent_fraction


# ----------------------------
# Simulation Model
# ----------------------------
class AutoSim2025to2029:
    """
    5-year (20-quarter) simulation starting Q1 2025 with:
      - path-dependent tariffs
      - S-curve plant ramp over 8 quarters
      - staged capex + capital charge on spent capex
      - operational drag during ramp (+0.5% unit cost per ramping plant)
      - demand responds to price via elasticity (visible via base-demand vs capacity separation)
    """

    def __init__(self, rng_seed: Optional[int] = None):
        self.rng = random.Random(rng_seed)

        # Base economics
        self.base_price = 44_000
        self.net_margin = 0.08
        self.base_cost = self.base_price * (1 - self.net_margin)  # 40,480
        self.base_comp_price = 50_000

        # Demand
        self.elasticity = -0.6

        # IMPORTANT FIX:
        # Base market demand for YOUR vehicles at base price is not equal to capacity.
        # It is a fraction of base capacity (utilization). This makes elasticity visible.
        self.base_demand_utilization = 0.90  # default 90% of base capacity at base price

        # Horizon
        self.total_quarters = 20

        # Capacity
        self.base_capacity_per_q = 375_000
        self.plant_total_capex = 2_000_000_000
        self.plant_full_add_per_q = 125_000
        self.plant_ramp_quarters = 8
        self.plants: List[PlantProject] = []

        # Finance
        self.wacc = 0.12

        # Operational drag
        self.drag_per_ramping_plant = 0.005

        # Cost structure shares
        self.share_domestic = 0.30
        self.share_canmex_va = 0.50
        self.share_imported_parts = 0.20

        # Imports split
        self.share_eu_within_imports = 0.50
        self.share_china_within_imports = 0.50

        # Tariff bounds
        self.bounds = {
            "tau_canmex_va": (0.00, 0.35),
            "tau_canmex_parts": (0.00, 0.35),
            "tau_eu_parts": (0.05, 0.40),
            "tau_china_parts": (0.10, 0.60),
            "tau_finished_imports": (0.025, 0.50),
            "tau_export_us": (0.00, 0.35),
        }

        # Deterministic start-of-2025 tariffs
        self.tariffs = TariffState(
            tau_canmex_va=0.00,
            tau_canmex_parts=0.05,
            tau_eu_parts=0.10,
            tau_china_parts=0.25,
            tau_finished_imports=0.025,
            tau_export_us=0.10,
        )

        self.last_deltas = TariffDeltasApplied()
        self.total_profit = 0.0
        self.history: List[Dict] = []

    # ---- Helpers ----
    def ramping_plants_count(self, quarter: int) -> int:
        return sum(1 for p in self.plants if p.is_ramping(quarter))

    def capacity_this_quarter(self, quarter: int) -> float:
        cap_add = sum(p.capacity_add(quarter) for p in self.plants)
        return self.base_capacity_per_q + cap_add

    def capex_spent_total(self, quarter: int) -> float:
        return sum(p.capex_spent_to_date(quarter) for p in self.plants)

    def capex_committed_total(self) -> float:
        return sum(p.total_capex for p in self.plants)

    def base_demand_this_quarter(self) -> float:
        # Base demand at base price (before elasticity and share effects).
        return self.base_capacity_per_q * self.base_demand_utilization

    # ---- Tariff evolution ----
    def update_tariffs_for_next_quarter(self) -> TariffDeltasApplied:
        deltas = TariffDeltasApplied(
            d_canmex_va=self.rng.choice(TARIFF_DELTAS),
            d_canmex_parts=self.rng.choice(TARIFF_DELTAS),
            d_eu_parts=self.rng.choice(TARIFF_DELTAS),
            d_china_parts=self.rng.choice(TARIFF_DELTAS),
            d_finished_imports=self.rng.choice(TARIFF_DELTAS),
            d_export_us=self.rng.choice(TARIFF_DELTAS),
        )

        mapping = [
            ("tau_canmex_va", "d_canmex_va"),
            ("tau_canmex_parts", "d_canmex_parts"),
            ("tau_eu_parts", "d_eu_parts"),
            ("tau_china_parts", "d_china_parts"),
            ("tau_finished_imports", "d_finished_imports"),
            ("tau_export_us", "d_export_us"),
        ]

        for tau_field, d_field in mapping:
            tau_prev = getattr(self.tariffs, tau_field)
            d = getattr(deltas, d_field)
            lo, hi = self.bounds[tau_field]
            tau_next = clamp(tau_prev * (1.0 + d), lo, hi)
            setattr(self.tariffs, tau_field, tau_next)

        self.last_deltas = deltas
        return deltas

    # ---- One quarter ----
    def step(
        self,
        quarter: int,
        pricing_strategy: int,
        shift_to_us: bool,
        invest: bool,
        enable_macro_shock: bool,
    ) -> Dict:

        # Structural decision: shift 10pp from Can/Mex VA to Domestic (persistent)
        if shift_to_us:
            shift = 0.10
            actual = min(shift, self.share_canmex_va)
            self.share_domestic += actual
            self.share_canmex_va -= actual

        # Investment decision: add ramping plant
        if invest:
            self.plants.append(
                PlantProject(
                    start_quarter=quarter,
                    total_capex=self.plant_total_capex,
                    full_add_per_q=self.plant_full_add_per_q,
                    ramp_quarters=self.plant_ramp_quarters,
                    k=10.0,
                    spend_weights=(0.20, 0.15, 0.15, 0.10, 0.10, 0.10, 0.10, 0.10),
                )
            )

        # Capacity this quarter
        capacity_q = self.capacity_this_quarter(quarter)

        # Weighted imported parts tariff
        tau_imports = (
            self.share_eu_within_imports * self.tariffs.tau_eu_parts
            + self.share_china_within_imports * self.tariffs.tau_china_parts
        )

        # Unit cost with tariff slices
        unit_cost = (
            self.base_cost * self.share_domestic
            + self.base_cost * self.share_canmex_va * (1.0 + self.tariffs.tau_canmex_va)
            + self.base_cost * self.share_imported_parts * (1.0 + tau_imports)
        )

        # Operational drag while ramping
        ramping_count = self.ramping_plants_count(quarter)
        drag_multiplier = 1.0 + self.drag_per_ramping_plant * ramping_count
        unit_cost *= drag_multiplier

        tariff_induced_cost_increase = unit_cost - self.base_cost

        # Price decision
        if pricing_strategy == 0:
            price = self.base_price
        elif pricing_strategy == 1:
            price = self.base_price + 0.50 * tariff_induced_cost_increase
        elif pricing_strategy == 2:
            price = self.base_price + 1.00 * tariff_induced_cost_increase
        elif pricing_strategy == 3:
            price = self.base_price + 1.20 * tariff_induced_cost_increase
        else:
            raise ValueError("pricing_strategy must be 0,1,2,3")

        # Competitor pricing: partial pass-through
        pass_through = self.rng.choice(PASS_THROUGH_SET)
        competitor_price = self.base_comp_price * (1.0 + pass_through * self.tariffs.tau_finished_imports)

        # Market share effect (bounded ±10%) based on relative price
        market_share_gain = clamp((competitor_price - price) / 10_000.0, -0.10, 0.10)

        # Elasticity demand factor
        demand_factor = (price / self.base_price) ** self.elasticity

        # Macro shock from Q3 2025 onward
        macro_shock = 1.0
        if enable_macro_shock and quarter >= 3:
            if self.rng.random() < 0.25:
                macro_shock = 0.97

        # ----------------------------
        # IMPORTANT FIX: base demand vs capacity separation
        # ----------------------------
        base_demand_q = self.base_demand_this_quarter()
        unconstrained_sales = base_demand_q * (1.0 + market_share_gain) * demand_factor * macro_shock

        capacity_constrained = unconstrained_sales > capacity_q
        your_sales = int(max(0, min(unconstrained_sales, capacity_q)))

        # Competitor sales proxy (still simplified, but now consistent with base demand)
        comp_demand_factor = (competitor_price / self.base_comp_price) ** self.elasticity
        competitor_unconstrained = base_demand_q * (1.0 - market_share_gain) * comp_demand_factor * macro_shock
        competitor_sales = int(max(0, competitor_unconstrained))

        # Profit accounting
        profit_per_car = price - unit_cost
        operating_profit = your_sales * profit_per_car

        # Staged capex: capital charge on cumulative spent capex
        spent_capex = self.capex_spent_total(quarter)
        capital_charge = spent_capex * (self.wacc / 4.0)

        quarterly_profit = operating_profit - capital_charge
        self.total_profit += quarterly_profit

        result = {
            "Quarter": quarter,
            "Year-Quarter": year_quarter_label(quarter),

            # Tariffs in force
            "tau_canmex_va": round(self.tariffs.tau_canmex_va, 4),
            "tau_eu_parts": round(self.tariffs.tau_eu_parts, 4),
            "tau_china_parts": round(self.tariffs.tau_china_parts, 4),
            "tau_finished_imports": round(self.tariffs.tau_finished_imports, 4),

            # Demand baseline
            "Base Demand/Q": int(round(base_demand_q, 0)),
            "Unconstrained Sales": int(round(max(0, unconstrained_sales), 0)),
            "Capacity constrained?": bool(capacity_constrained),

            # Decisions
            "Pricing Strategy": pricing_strategy,
            "Shift to US": shift_to_us,
            "Invest": invest,

            # Capacity / investment / drag
            "Capacity/Q": int(round(capacity_q, 0)),
            "Plants (count)": len(self.plants),
            "Ramping Plants": ramping_count,
            "Operational Drag Multiplier": round(drag_multiplier, 4),
            "Capex Committed ($B)": round(self.capex_committed_total() / 1e9, 2),
            "Capex Spent-to-date ($B)": round(spent_capex / 1e9, 2),

            # Prices and volumes
            "Your Price": round(price, 2),
            "Your Sales": your_sales,
            "Competitor Price": round(competitor_price, 2),
            "Competitor Sales": competitor_sales,
            "Competitor Pass-through": pass_through,

            # Economics
            "Unit Cost": round(unit_cost, 2),
            "Profit/Car": round(profit_per_car, 2),
            "Market Share Gain": round(market_share_gain, 4),
            "Macro Shock": macro_shock,

            "Operating Profit ($M)": round(operating_profit / 1e6, 2),
            "Capital Charge ($M)": round(capital_charge / 1e6, 2),
            "Quarter Profit ($M)": round(quarterly_profit / 1e6, 2),
            "Cumulative Profit ($M)": round(self.total_profit / 1e6, 2),
        }

        self.history.append(result)
        return result


# ----------------------------
# Streamlit UI
# ----------------------------
st.set_page_config(page_title="2025–2029 Auto Tariff Decision Lab", layout="wide")
st.title("2025–2029 Auto Tariff & Supply Chain Executive Decision Lab")

with st.sidebar:
    st.header("Run Controls")
    seed = st.number_input("Random seed (reproducible)", value=42, step=1)
    elasticity = st.number_input("Price elasticity (negative)", value=-0.6, step=0.1, format="%.1f")
    base_util = st.slider("Base demand utilization (at $44k)", min_value=0.60, max_value=1.10, value=0.90, step=0.01)
    enable_macro_shock = st.checkbox("Enable late-2025 macro demand shocks", value=True)

    st.divider()
    team_name = st.text_input("Team name (for submission files)", value="Team_1")
    run_id = st.text_input("Run ID (optional)", value="Run_A")

    st.divider()
    if st.button("Reset simulation"):
        st.session_state.clear()
        st.rerun()

# Initialize state
if "sim" not in st.session_state:
    st.session_state.sim = AutoSim2025to2029(rng_seed=int(seed))
    st.session_state.sim.elasticity = float(elasticity)
    st.session_state.sim.base_demand_utilization = float(base_util)
    st.session_state.q = 1

sim: AutoSim2025to2029 = st.session_state.sim
sim.elasticity = float(elasticity)
sim.base_demand_utilization = float(base_util)

q = st.session_state.q

# Current quarter header
st.subheader(f"Current Quarter: {q} ({year_quarter_label(q)})")

# Show current tariffs
tariff_cols = st.columns(4)
tariff_cols[0].metric("Can/Mex VA tariff", f"{sim.tariffs.tau_canmex_va*100:.1f}%")
tariff_cols[1].metric("EU parts tariff", f"{sim.tariffs.tau_eu_parts*100:.1f}%")
tariff_cols[2].metric("China parts tariff", f"{sim.tariffs.tau_china_parts*100:.1f}%")
tariff_cols[3].metric("Finished import tariff", f"{sim.tariffs.tau_finished_imports*100:.2f}%")

cap_now = sim.capacity_this_quarter(q)
base_dem = sim.base_demand_this_quarter()
st.caption(f"Base demand (at $44k) this quarter: {base_dem:,.0f} vehicles. Capacity this quarter: {cap_now:,.0f} vehicles.")

# Decision panel
st.markdown("## Executive Decisions (this quarter)")
strategy = st.radio(
    "Pricing strategy",
    options=[0, 1, 2, 3],
    format_func=lambda x: [
        "0 — Absorb all tariff cost (keep $44k)",
        "1 — Pass through 50% of tariff-induced cost increase",
        "2 — Pass through 100% of tariff-induced cost increase",
        "3 — Pass 100% + 20% buffer (umbrella pricing)",
    ][x],
)

c1, c2 = st.columns(2)
shift_to_us = c1.checkbox("Shift 10pp value-added from Canada/Mexico to US (persistent)", value=False)
invest = c2.checkbox("Invest $2B (S-curve ramp 8 quarters to +125k/Q; staged capex; drag during ramp)", value=False)

run_disabled = q > sim.total_quarters
if st.button("Run this quarter", disabled=run_disabled):
    result = sim.step(
        quarter=q,
        pricing_strategy=strategy,
        shift_to_us=shift_to_us,
        invest=invest,
        enable_macro_shock=enable_macro_shock,
    )

    # Quick KPI line including capacity constraint flag
    cap_flag = "YES" if result["Capacity constrained?"] else "NO"
    st.success(f"Quarter processed. Capacity constrained? {cap_flag}")

    st.dataframe(pd.DataFrame([result]), use_container_width=True)

    # Tariff update for next quarter
    if q < sim.total_quarters:
        deltas = sim.update_tariffs_for_next_quarter()
        st.info("Tariffs updated for next quarter via: tau_next = tau_prev × (1 + Δ).")
        st.write("Applied Δ for next quarter:", asdict(deltas))
    else:
        st.balloons()
        st.success("Simulation complete (20 quarters).")

    st.session_state.q += 1

# History + downloads + chart
if sim.history:
    st.markdown("## Run History")
    df = pd.DataFrame(sim.history)
    st.dataframe(df, use_container_width=True)

    # Summary KPIs
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Cumulative Profit ($M)", f"{sim.total_profit/1e6:,.1f}")
    k2.metric("Capex Committed ($B)", f"{sim.capex_committed_total()/1e9:,.2f}")
    k3.metric("Base demand utilization", f"{sim.base_demand_utilization:.2f}")
    k4.metric("Domestic share", f"{sim.share_domestic*100:.1f}%")

    # Capacity constrained count
    constrained_count = int(df["Capacity constrained?"].sum())
    st.caption(f"Capacity constrained quarters so far: {constrained_count} out of {len(df)}")

    # Chart: Sales vs Price (scatter + quarter path)
    st.markdown("### Sales vs. Price (Your vehicles)")
    chart_df = df[["Quarter", "Year-Quarter", "Your Price", "Your Sales", "Capacity/Q", "Capacity constrained?"]].copy()

    # Vega-Lite spec (no extra libraries required)
    vega_spec = {
        "width": "container",
        "height": 320,
        "data": {"values": chart_df.to_dict(orient="records")},
        "layer": [
            {
                "mark": {"type": "line", "point": True},
                "encoding": {
                    "x": {"field": "Your Price", "type": "quantitative", "title": "Your Price ($)"},
                    "y": {"field": "Your Sales", "type": "quantitative", "title": "Your Sales (units)"},
                    "order": {"field": "Quarter", "type": "quantitative"},
                    "tooltip": [
                        {"field": "Year-Quarter", "type": "nominal"},
                        {"field": "Your Price", "type": "quantitative"},
                        {"field": "Your Sales", "type": "quantitative"},
                        {"field": "Capacity/Q", "type": "quantitative"},
                        {"field": "Capacity constrained?", "type": "nominal"},
                    ],
                },
            }
        ],
    }
    st.vega_lite_chart(vega_spec, use_container_width=True)

    # Download CSV
    st.markdown("### Download CSV of quarterly decisions/results")
    csv_bytes = df.to_csv(index=False).encode("utf-8")
    st.download_button(
        "Download Decisions + Results (CSV)",
        data=csv_bytes,
        file_name=f"{team_name}_{run_id}_decisions_results.csv".replace(" ", "_"),
        mime="text/csv",
    )

    # Submission package: memo + CSV + metadata
    st.markdown("## Team Submission Package (Board Memo + CSV)")
    memo_text = st.text_area("Board memo (paste text here)", height=220, placeholder="Executive summary, strategy rationale, evidence, risks, recommendation...")
    memo_file = st.file_uploader("OR upload a board memo file (PDF/DOCX/TXT)", type=["pdf", "docx", "txt"])
    submission_note = st.text_input("Optional note to instructor", value="")

    if st.button("Create submission ZIP"):
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            # Add CSV
            zf.writestr(
                f"{team_name}_{run_id}_decisions_results.csv".replace(" ", "_"),
                df.to_csv(index=False)
            )

            # Add memo
            if memo_file is not None:
                zf.writestr(
                    f"{team_name}_{run_id}_board_memo_{memo_file.name}".replace(" ", "_"),
                    memo_file.getvalue()
                )
            else:
                zf.writestr(
                    f"{team_name}_{run_id}_board_memo.txt".replace(" ", "_"),
                    memo_text if memo_text.strip() else "(No memo text provided.)"
                )

            # Add metadata
            meta = {
                "team_name": team_name,
                "run_id": run_id,
                "seed": int(seed),
                "elasticity": float(elasticity),
                "base_demand_utilization": float(base_util),
                "macro_shock_enabled": bool(enable_macro_shock),
                "note": submission_note,
            }
            zf.writestr(
                f"{team_name}_{run_id}_run_metadata.json".replace(" ", "_"),
                pd.Series(meta).to_json()
            )

        zip_buffer.seek(0)
        st.download_button(
            "Download Submission ZIP",
            data=zip_buffer,
            file_name=f"{team_name}_{run_id}_submission.zip".replace(" ", "_"),
            mime="application/zip",
        )
else:
    st.info("Run at least one quarter to generate history, CSV, and the sales-vs-price chart.")

