# Power BI Build Guide — Project-AEGIS (Click-by-Click)

You already loaded the 4 `gold_marts` views. Do the steps below in order.

---

## A. Create measures (do this once)

1. In the right **Data** pane, right-click **`vw_plant_performance`** → **New measure**.
2. Paste this in the formula bar and press Enter:

```dax
Total Net Generation MWh = SUM(vw_plant_performance[net_generation_mwh])
```

3. Right-click **`vw_emissions_intensity`** → **New measure** → paste:

```dax
Total CO2 Tons = SUM(vw_emissions_intensity[total_co2_tons])
```

4. New measure on `vw_plant_performance`:

```dax
Active Plants = DISTINCTCOUNT(vw_plant_performance[orispl_code])
```

5. New measure on `vw_plant_performance`:

```dax
Fleet Heat Rate = DIVIDE(SUM(vw_plant_performance[total_fuel_mmbtu]) * 1000000, SUM(vw_plant_performance[net_generation_mwh]) * 1000)
```

6. New measure on `vw_emissions_intensity`:

```dax
CO2 Intensity = DIVIDE(SUM(vw_emissions_intensity[total_co2_tons]), SUM(vw_emissions_intensity[total_gross_mw]))
```

7. New measure on `vw_grid_stress`:

```dax
Avg Renewable Penetration % = AVERAGE(vw_grid_stress[renewable_penetration_pct])
```

8. New measure on `vw_grid_stress`:

```dax
Peak Demand MW = MAX(vw_grid_stress[demand_mw])
```

Optional formatting: select each measure → **Measure tools** → format as Decimal / Whole number as needed. Set **CO2 Intensity** to 4 decimal places.

---

## B. Page 1 — Executive Overview

1. At the bottom, rename **Page 1** → right-click tab → **Rename** → `Executive Overview`.
2. Add **4 Card** visuals (Visualizations → Card). Place them in a row across the top.
3. Assign fields (drag measure onto each card):
   - Card 1: `Total Net Generation MWh`
   - Card 2: `Total CO2 Tons`
   - Card 3: `Active Plants`
   - Card 4: `Fleet Heat Rate`
4. Add a **Line chart**:
   - X-axis: `vw_plant_performance[calendar_year]`
   - Y-axis: `Total Net Generation MWh`
   - Title: `Annual Net Generation Trend`
5. Add a **Donut chart** (or Pie):
   - Legend: `vw_monthly_generation_mix[energy_source_code]`
   - Values: `vw_monthly_generation_mix[total_net_generation_mwh]`
   - Title: `Generation Mix by Fuel`

---

## C. Page 2 — Detailed Analysis

1. Click **+** at bottom to add a page → rename to `Detailed Analysis`.
2. **Clustered bar chart** (horizontal):
   - Y-axis: `vw_plant_performance[prime_mover_code]`
   - X-axis: Average of `vw_plant_performance[avg_heat_rate_btu_kwh]`  
     (click the chevron on the field → **Average**)
   - Title: `Avg Heat Rate by Prime Mover`
3. **Clustered column chart**:
   - X-axis: `vw_emissions_intensity[state_code]`
   - Y-axis: Sum of `vw_emissions_intensity[total_co2_tons]`
   - Title: `CO2 by State`
4. **Table** visual:
   - Columns: `plant_name`, `state_code`, `net_generation_mwh`, `avg_heat_rate_btu_kwh` from `vw_plant_performance`
   - Sort by `net_generation_mwh` descending (click column header)
   - Title: `Top Plants`
5. **Clustered column chart** (weather proxy):
   - X-axis: `vw_emissions_intensity[calendar_month]`
   - Y-axis: Average of `vw_emissions_intensity[co2_intensity_tons_per_mw]`
   - Legend (optional): `vw_emissions_intensity[state_code]` — skip if too busy
   - Title: `CO2 Intensity by Month`

---

## D. Page 3 — Decision Support

1. Add page → rename to `Decision Support`.
2. **Clustered column chart**:
   - X-axis: `vw_grid_stress[ba_code]`
   - Y-axis: Average of `vw_grid_stress[demand_mw]`
   - Title: `Avg Demand by Balancing Authority`
3. **Line chart** (or second column chart):
   - X-axis: `vw_grid_stress[ba_code]`
   - Y-axis: `Avg Renewable Penetration %`
   - Title: `Renewable Penetration by BA`
4. **Card**: `Peak Demand MW`
5. **Card**: `CO2 Intensity`
6. Insert a **Text box** (Insert → Text box) and paste this decision text:

```text
MANAGEMENT DECISION
Increase predictive maintenance / heat-rate remediation on elevated-Btu thermal units
(fleet heat rate ~7,595 Btu/kWh). Expand flexible capacity near the highest-demand BA
with renewable variability. Fund winter readiness — freeze-band hours sustain high gross
load and CO2 intensity. Use 2023 peak generation (~5.78M MWh) as the resource-adequacy baseline.
```

---

## E. Polish + save

1. Optional: View → Theme → choose a clean theme (not purple).
2. **File → Save As**
3. Folder: `C:\Users\OMEN\Documents\dw_lab_proj\05_Analytics\powerbi\`
4. Name: `Project_AEGIS_Phase3_Dashboard.pbix`
5. Take screenshots of the 3 pages for submission (or re-use `Dashboard_Screenshots.pdf` already generated).

---

## Quick field cheat-sheet

| Visual goal | Table | Field / Measure |
|---|---|---|
| Net gen KPI | measure | `Total Net Generation MWh` |
| CO2 KPI | measure | `Total CO2 Tons` |
| Plants KPI | measure | `Active Plants` |
| Heat rate KPI | measure | `Fleet Heat Rate` |
| Year trend | `vw_plant_performance` | `calendar_year` + measure |
| Fuel mix | `vw_monthly_generation_mix` | `energy_source_code` + `total_net_generation_mwh` |
| Heat by tech | `vw_plant_performance` | `prime_mover_code` + Avg `avg_heat_rate_btu_kwh` |
| State CO2 | `vw_emissions_intensity` | `state_code` + Sum `total_co2_tons` |
| BA demand | `vw_grid_stress` | `ba_code` + Avg `demand_mw` |
| Renew % | measure | `Avg Renewable Penetration %` |
