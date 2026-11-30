Sanchit Tangri
sanchittangri@gmail.com
[https://www.youtube.com/watch?v=Whztq5KHme8]
Run: python check_network.py ridgeline_data_pack

# Ridgeline Weather Network — Telemetry Validation Pipeline

Deterministic, physics-informed validation checker and coordinator health report for the 8-station Ridgeline Schools weather network (`S01`–`S08`, 1 Mar – 11 Apr 2025).

## Repository Contents

- [`check_network.py`](check_network.py) — Standalone CLI checker that reads any data pack directory matching the schema and writes `flags.csv` to the current working directory.
- [`flags.csv`](flags.csv) — Validation flags generated from `ridgeline_data_pack` (26 merged windows across `exclude`, `correct`, and `keep`).
- [`report.pdf`](report.pdf) / [`report.html`](report.html) — Single-page A4-printable coordinator brief summarizing climate-summary readiness, fleet health matrix (W1–W6), and the Monday technician dispatch checklist.
- [`DECISIONS.md`](DECISIONS.md) — Engineering rationale, least-certain call, AI error audit, 500-station scaling plan, and hand solar-noon calculation.
- [`ai_logs/`](ai_logs/) — Complete AI conversation audit logs.

## How to Run

Requires Python 3.10+ with `pandas` and `numpy`:

```bash
python check_network.py /path/to/data_pack
```

This writes `flags.csv` into the directory you run the command from, with columns:
`station_id,channel,start_utc,end_utc,issue,action,note`

## What Each Check Does

1. **NMEA GPS & Metadata Reconciliation (`$GPRMC` / `$GPGGA`)**
   - Compares `stations.csv` coordinates against median valid GPS fixes (`>500 m` triggers `metadata` correction, catching `S05`'s `39.57` vs `39.75` latitude transposition; `>200 m` intra-file shift catches physical relocation).
   - Tracks hourly logger-timestamp vs GPS UTC offsets to detect timezone/reboot shifts (`S06`'s `-360 min` MDT jump after battery replacement) and applies exact 10-min CSV jump alignment before downstream checks.
2. **CSV Temporal Integrity**
   - Flags out-of-order duplicate timestamp blocks (`S08`'s duplicated `2025-04-05` block) and missing cadence gaps (`S08`'s 35.7 h SIM outage) without imputing missing climate records.
3. **Hardware & Physical Bounds**
   - Flags isolated sensor-rail dropouts (`-40.0°C` / `+85.0°C` spikes on `S03`), zero-variance stuck flatlines (`S03`'s 80.2 h `6.5°C` lock), waterlogged `rh_pct > 100%` periods (`S05`'s 84.2 h climb to `105%`), and covered pyranometers (`ghi_wm2 == 0` during sunny peer hours).
4. **Cross-Station Physics & Real-Extreme Verification**
   - **Barometric hypsometry:** Reduces station pressures to sea level using `elevation_m` and detects abrupt step offsets (`S02`'s `+6.69 hPa` uncalibrated spare board).
   - **Anemometer scaling:** Uses log-ratio changepoint detection + CUSUM refinement against same-elevation peers to detect replacement-sensor calibration mismatches (`S07`'s `~3.43x` drop after 26 Mar).
   - **Rain clog & flush:** Flags prolonged `0.0 mm` periods during multi-station storms followed by isolated dry-weather dumps (`S04`'s `33.4 mm` bird-nest flush).
   - **Radiation-shield solar heating:** Detects sustained emergence of daytime-only temperature excess strongly correlated with `ghi_wm2` (`S04` from 30 Mar onward).
   - **Extreme-but-real events (`keep`):** Confirms high-alpine cold snaps (`-18.7°C`) via lapse-rate checks and storm/ridge gales (`53–61 km/h`) via coherent gust/pressure behavior.

## What I Did Not Get To

- Automated `wind_dir_deg` magnetic-declination or vane-orientation cross-checks across stations (beyond bounds/flatline screening).
- Parsing unstructured prose inside `maintenance_log.md` directly inside the CLI (kept the checker purely telemetry- and NMEA-driven so it generalizes to unseen packs without relying on volunteer notes).


the walkthrough video is a bit long than expected cause of going though the stations CSV files for cross checking.
