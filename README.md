# auto-ind-tariff-simulation
Simulate auto ind decisions with evolving tariffs and competitive responses
# 2025–2029 Auto Tariff & Supply Chain Executive Decision Lab

This Streamlit web app simulates a US automaker’s quarterly decisions starting in **Q1 2025** under an evolving tariff environment and competitive responses.

## Key features
### Horizon and timing
- **20 quarters (5 years):** Q1 2025 → Q4 2029

### Tariff dynamics (path-dependent)
- Q1 2025 tariffs are **deterministic** (set to start-of-2025 conditions).
- From Q2 onward, each tariff evolves as:
  - `tau_next = tau_prev × (1 + Δ)`
  - `Δ ∈ {-15%, -5%, +5%, +15%, +25%, +35%}`
- Tariffs are clamped to plausible bounds (floors/ceilings).

### Decision levers (each quarter)
1) Pricing strategy:
- 0 absorb all cost
- 1 pass 50% of tariff-induced cost increase
- 2 pass 100%
- 3 pass 100% + 20% buffer

2) Reshoring shift (persistent):
- Shifts 10 percentage points from Canada/Mexico value-added to US value-added.

3) Capacity investment:
- $2B capex
- Adds **+125,000 units/quarter** at full output
- **S-curve ramp to full capacity over 8 quarters (2 years)**
- **Operational drag during ramp:** +0.5% unit cost per ramping plant
- **Staged capex:** spent over 8 quarters; capital charge applied to cumulative spent capex.

### Competition and demand
- Competitor pass-through randomly drawn from {40%, 50%, 60%} each quarter.
- Competitor price and competitor sales are displayed.
- Demand responds to price via elasticity (default -0.6) and is capacity-constrained.
- Optional macro demand shocks from Q3 2025 onward.

## Run locally
1. Install dependencies:
   `pip install -r requirements.txt`
2. Start the app:
   `streamlit run streamlit_app.py`

## Deploy to Streamlit Community Cloud
1. Create a GitHub repo containing:
   - `streamlit_app.py`
   - `requirements.txt`
   - `README.md`
2. Deploy from Streamlit Community Cloud (connect to GitHub, select `streamlit_app.py`).
3. Share the URL with students/managers.

## Submissions
The app can generate a **submission ZIP** including:
- CSV of quarterly decisions/results
- Board memo (pasted text or uploaded file)
- Run metadata (seed, elasticity, macro shock toggle, team name)
