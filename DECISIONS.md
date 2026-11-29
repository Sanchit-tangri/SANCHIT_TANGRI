# Engineering Decisions

## 1. The Visit
Send the volunteer technician to **S04 (Foothills Community Garden)** for the 1-hour slot next week.

- **What to check first (0–20 min):** Inspect the temperature radiation shield next to the fence and post repainted on 15 March. Check whether white paint sealed the louver vents, insects/debris blocked airflow, or glare from the newly painted white surfaces is heating the housing, and verify readings against a shaded handheld reference thermometer.
- **Second (20–40 min):** Fit a stainless mesh bird/leaf screen over the tipping-bucket rain funnel (cleared of a bird nest on 2 April) and pour a measured 10 mm test volume slowly to verify all 50 tips (0.2 mm/tip) register.
- **Third (40–60 min):** Check temperature probe cable seating, desiccant/enclosure seals, and battery voltage.
- **Why S04 over second-best (S06 or S07):** S04 is the only station with an active, ongoing fault that **cannot be repaired in software**—its daytime temperature warm bias (+3.3°C mean day-night excess, +8–10°C peak in bright sun) depends nonlinearly on solar irradiance and wind speed and will worsen as spring sun strengthens. By contrast, S06's `-6 h` MDT clock offset (43.6% of rows, 0% data lost), S07's `3.43x` anemometer scaling factor, and S02's `+6.69 hPa` barometer offset are all cleanly reversible in software, while S03 and S05 already self-recovered.

## 2. Your Least Certain Call
**Where the S04 `temp_c` daytime solar-heating exclusion begins (`2025-03-30` vs `2025-03-15`).**

- **Evidence for starting earlier (`2025-03-15`):** Volunteers repainted the fence and shield post white on `2025-03-15`, and S04 showed isolated daytime warm spikes on `2025-03-21..22` (`+2.4°C` to `+2.8°C` day-night excess).
- **Evidence for starting at `2025-03-30` (current `flags.csv` call):** From `2025-03-15` to `2025-03-27`, correlation between S04's elevation-adjusted temperature residual and `ghi_wm2` stayed noisy (`r = -0.52` to `+0.62`, median `< +0.49`), whereas from `2025-03-30` to `2025-04-11` it locked above `r = 0.74–0.93` almost every day (excluding April 2–3 storm overcast) with a `+3.3°C` mean day-night gap.
- **Single piece of information that settles it:** Physical inspection (or close-up photo) of the S04 shield louvers and post showing whether paint clogged the vents on 15 March or debris/webbing accumulated later, paired with a solar-noon aspirated reference reading.

## 3. Where the AI Was Wrong
1. **Index alignment bug in daytime GHI masking:** Initial code compared `g == 0.0` (a `RangeIndex` Series from the CSV) with `g_peers > 150.0` (`g_peers.reindex(ts)` retaining a `DatetimeIndex`). Pandas threw `RuntimeWarning: '<' not supported between instances of 'Timestamp' and 'int'` during window merging, which would silently misalign masked rows; converting aligned peer arrays with `.values` fixed it.
2. **Naive solar-noon centroid on UTC dates:** Grouping `ghi_wm2` by `00:00–23:50 UTC` placed S04's solar centroid at `18:38 UTC` on 20 March (`~30 min` early), because `00:00–01:30 UTC` in Colorado is still the *previous* local evening sunset (`18:00–19:30 MDT`). Grouping across local solar days (`06:00 UTC` to `06:00 UTC`) restored the true `~19:05 UTC` midpoint.

## 4. Next Year (Scaling to 500 Stations)
- **Change:** Replace single-network medians with distance- and elevation-weighted peer kriging (accounting for terrain aspect/valley inversions) and run automated hourly NMEA-vs-logger clock watchdogs plus rolling solar-noon checks.
- **Drop:** Free-text maintenance notebooks (`maintenance_log.md`) and manual inspection of isolated single-interval spikes; require structured mobile-form maintenance tickets (station, action, part swapped, UTC time).
- **Refuse to automate:** Overwriting raw archive telemetry with software-corrected values, or auto-decommissioning stations. Raw data must remain immutable with corrections applied in a versioned QC layer, and permanent exclusions/site visits require human sign-off.

## 5. By Hand: Solar Noon at S04 on 20 March 2025
- From `stations.csv`, S04 is at longitude `105.146° W` (`-105.146°`).
- Local Mean Time offset from UTC (`15°/hour`): `105.146 / 15 = 7.0097 h = 7 h 00.6 m` west of Greenwich, so mean solar noon is `12:00 + 7:00.6 = 19:00.6 UTC`.
- On **20 March 2025** (vernal equinox), the Equation of Time is roughly `EoT ≈ -7.5 min` (mean sun is ~7.5 min ahead of apparent sun, so true solar noon occurs ~7.5 min *after* mean noon).
- **UTC Solar Noon:** `19:00.6 + 0:07.5 ≈ 19:08 UTC` (matches `S04.csv`, where 20 March sunrise ~`12:40 UTC` and sunset ~`01:30 UTC` next day center at `19:05 UTC`).
- **Why it is useful:** Comparing observed GHI peak/midpoint against theoretical UTC solar noon immediately exposes UTC/local timezone shifts (like S06's `-6 h` jump to `~13:08 UTC`), clock drift when GPS NMEA is missing, or topographic/panel shading.
