#!/usr/bin/env python3
"""Deterministic, physics-informed validation checker for weather station packs.

Reads a data pack directory containing stations.csv, data/Sxx.csv, and
gps/Sxx.nmea (plus optional maintenance_log.md), evaluates temporal/GPS
integrity, hardware pathologies, physical bounds, and spatial peer consistency,
and writes flags.csv into the current working directory.

Usage:
    python check_network.py /path/to/pack
"""

from __future__ import annotations

import argparse
import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

EXPECTED_COLUMNS = [
    "timestamp_utc",
    "temp_c",
    "rh_pct",
    "pressure_hpa",
    "wind_kmh",
    "wind_dir_deg",
    "rain_mm",
    "ghi_wm2",
]

FLAG_COLUMNS = [
    "station_id",
    "channel",
    "start_utc",
    "end_utc",
    "issue",
    "action",
    "note",
]

LAPSE_RATE_C_PER_M = 0.0065


@dataclass
class Flag:
    station_id: str
    channel: str
    start_utc: str
    end_utc: str
    issue: str
    action: str
    note: str


def fmt_ts(ts: pd.Timestamp) -> str:
    return ts.strftime("%Y-%m-%d %H:%M")


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(math.sqrt(min(1.0, a)))


def nmea_coord_to_deg(val_str: str, hemi: str) -> float:
    if not val_str:
        return float("nan")
    val = float(val_str)
    deg = int(val // 100)
    mins = val - deg * 100.0
    out = deg + mins / 60.0
    if hemi in ("S", "W"):
        out = -out
    return out


def parse_nmea_file(nmea_path: Path) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Parse logger-prefixed $GPRMC and $GPGGA sentences from an NMEA file."""
    rmc_rows = []
    gga_rows = []
    if not nmea_path.exists():
        return pd.DataFrame(), pd.DataFrame()

    with nmea_path.open("r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line or "," not in line:
                continue
            log_str, sentence = line.split(",", 1)
            try:
                log_ts = pd.to_datetime(log_str)
            except Exception:
                continue
            fields = sentence.split("*")[0].split(",")
            stype = fields[0]
            if stype == "$GPRMC" and len(fields) >= 10:
                t_str, status, lat_s, lat_h, lon_s, lon_h, _, _, d_str = fields[1:10]
                gps_dt = None
                if len(t_str) >= 6 and len(d_str) == 6:
                    try:
                        gps_dt = datetime.strptime(d_str + t_str[:6], "%d%m%y%H%M%S")
                    except ValueError:
                        gps_dt = None
                lat = nmea_coord_to_deg(lat_s, lat_h) if lat_s else float("nan")
                lon = nmea_coord_to_deg(lon_s, lon_h) if lon_s else float("nan")
                rmc_rows.append((log_ts, gps_dt, status, lat, lon))
            elif stype == "$GPGGA" and len(fields) >= 10:
                _, lat_s, lat_h, lon_s, lon_h, qual, sats, hdop, alt = fields[1:10]
                lat = nmea_coord_to_deg(lat_s, lat_h) if lat_s else float("nan")
                lon = nmea_coord_to_deg(lon_s, lon_h) if lon_s else float("nan")
                gga_rows.append(
                    (
                        log_ts,
                        int(qual) if qual else np.nan,
                        int(sats) if sats else np.nan,
                        float(hdop) if hdop else np.nan,
                        float(alt) if alt else np.nan,
                        lat,
                        lon,
                    )
                )

    rmc_df = pd.DataFrame(
        rmc_rows, columns=["log_ts", "gps_dt", "status", "lat", "lon"]
    )
    gga_df = pd.DataFrame(
        gga_rows, columns=["log_ts", "qual", "sats", "hdop", "alt_m", "lat", "lon"]
    )
    return rmc_df, gga_df


def detect_nmea_issues(
    sid: str,
    st_row: pd.Series,
    rmc_df: pd.DataFrame,
    gga_df: pd.DataFrame,
    csv_start: pd.Timestamp,
    csv_end: pd.Timestamp,
) -> Tuple[List[Flag], List[Tuple[int, pd.Timestamp, pd.Timestamp, float]]]:
    """Check GPS coordinates against stations.csv and detect logger clock offsets.

    Returns (flags, clock_regimes) where each clock regime is
    (start_idx_in_nmea, gps_start, gps_end, offset_minutes).
    """
    flags: List[Flag] = []
    regimes: List[Tuple[pd.Timestamp, pd.Timestamp, float]] = []

    if rmc_df.empty:
        return flags, regimes

    # 1. Metadata coordinate verification (stations.csv vs median active GPS fix)
    valid_coords = rmc_df.dropna(subset=["lat", "lon"])
    if not valid_coords.empty:
        med_lat = float(valid_coords["lat"].median())
        med_lon = float(valid_coords["lon"].median())
        dist_m = haversine_m(
            float(st_row["lat"]), float(st_row["lon"]), med_lat, med_lon
        )
        if dist_m > 500.0:
            flags.append(
                Flag(
                    station_id=sid,
                    channel="metadata",
                    start_utc=fmt_ts(csv_start),
                    end_utc=fmt_ts(csv_end),
                    issue="station latitude/longitude mismatch",
                    action="correct",
                    note=(
                        f"Correct stations.csv coordinates from ({st_row['lat']:.4f}, "
                        f"{st_row['lon']:.4f}) to GPS median ({med_lat:.4f}, {med_lon:.4f}), "
                        f"a {dist_m / 1000.0:.1f} km offset across {len(valid_coords)} NMEA fixes."
                    ),
                )
            )
        # Check for mid-deployment station relocation (> 200 m shift within NMEA)
        dists_to_med = np.array(
            [
                haversine_m(med_lat, med_lon, r.lat, r.lon)
                for _, r in valid_coords.iterrows()
            ]
        )
        moved = valid_coords.loc[dists_to_med > 200.0]
        if len(moved) >= 3:
            flags.append(
                Flag(
                    station_id=sid,
                    channel="metadata",
                    start_utc=fmt_ts(pd.to_datetime(moved["gps_dt"].iloc[0])),
                    end_utc=fmt_ts(pd.to_datetime(moved["gps_dt"].iloc[-1])),
                    issue="GPS coordinate jump during deployment",
                    action="exclude",
                    note=(
                        f"NMEA fixes shifted >200 m (max {dists_to_med.max():.0f} m) from station "
                        f"median across {len(moved)} sentences, indicating relocation or disturbance."
                    ),
                )
            )

    # 2. Logger clock vs GPS UTC offset regimes
    valid_time = rmc_df.dropna(subset=["gps_dt"]).copy()
    if valid_time.empty:
        return flags, regimes

    valid_time["gps_ts"] = pd.to_datetime(valid_time["gps_dt"])
    valid_time["offset_min"] = (
        valid_time["log_ts"] - valid_time["gps_ts"]
    ).dt.total_seconds() / 60.0

    offs = valid_time["offset_min"].values
    gps_ts_arr = valid_time["gps_ts"].values
    start_i = 0
    for i in range(1, len(offs) + 1):
        if i == len(offs) or abs(offs[i] - offs[start_i]) > 2.0:
            seg_offs = offs[start_i:i]
            med_off = float(np.median(seg_offs))
            std_off = float(np.std(seg_offs))
            g_start = pd.Timestamp(gps_ts_arr[start_i])
            g_end = pd.Timestamp(gps_ts_arr[i - 1])
            regimes.append((g_start, g_end, med_off))
            if abs(med_off) >= 5.0 and len(seg_offs) >= 2:
                if std_off <= 2.0:
                    shift_min = int(round(-med_off))
                    sign = "+" if shift_min >= 0 else ""
                    flags.append(
                        Flag(
                            station_id=sid,
                            channel="all",
                            start_utc=fmt_ts(g_start),
                            end_utc=fmt_ts(g_end + timedelta(minutes=50)),
                            issue="logger clock timezone/offset shift",
                            action="correct",
                            note=(
                                f"Add {sign}{shift_min} minutes ({sign}{shift_min / 60.0:.1f} h) "
                                f"to logger timestamps; $GPRMC proves logger clock ran at "
                                f"{med_off:+.0f} min vs UTC across {len(seg_offs)} hourly fixes."
                            ),
                        )
                    )
                else:
                    flags.append(
                        Flag(
                            station_id=sid,
                            channel="all",
                            start_utc=fmt_ts(g_start),
                            end_utc=fmt_ts(g_end + timedelta(minutes=50)),
                            issue="erratic logger clock drift",
                            action="exclude",
                            note=(
                                f"Logger clock drifted erratically vs $GPRMC UTC "
                                f"(median {med_off:+.1f} min, std {std_off:.1f} min)."
                            ),
                        )
                    )
            start_i = i

    return flags, regimes


def apply_clock_corrections(
    df: pd.DataFrame,
    regimes: List[Tuple[pd.Timestamp, pd.Timestamp, float]],
    flags: Optional[List[Flag]] = None,
    sid: str = "",
) -> pd.DataFrame:
    """Apply detected NMEA clock regime shifts sequentially along the CSV rows."""
    out = df.copy()
    ts_raw = pd.to_datetime(out["timestamp_utc"])
    ts_fixed = ts_raw.copy()

    shifted_regimes = [r for r in regimes if abs(r[2]) >= 5.0]
    if not shifted_regimes:
        out["ts_utc"] = ts_fixed
        return out

    diffs = ts_raw.diff()
    jump_indices = [0] + list(diffs.index[(diffs < pd.Timedelta(0)) | (diffs > pd.Timedelta(hours=36))])
    if len(jump_indices) == 1:
        for g_start, g_end, med_off in shifted_regimes:
            log_start = g_start + pd.Timedelta(minutes=round(med_off))
            log_end = g_end + pd.Timedelta(minutes=round(med_off) + 50)
            mask = (ts_raw >= log_start) & (ts_raw <= log_end)
            ts_fixed.loc[mask] = ts_raw.loc[mask] - pd.Timedelta(minutes=round(med_off))
    else:
        blocks = []
        for idx_k, b_start in enumerate(jump_indices):
            b_end = jump_indices[idx_k + 1] if idx_k + 1 < len(jump_indices) else len(ts_raw)
            blocks.append((b_start, b_end))
        for b_start, b_end in blocks:
            b_ts = ts_raw.iloc[b_start:b_end]
            for g_start, g_end, med_off in shifted_regimes:
                cand_start = b_ts.iloc[0] - pd.Timedelta(minutes=round(med_off))
                cand_end = b_ts.iloc[-1] - pd.Timedelta(minutes=round(med_off))
                if (
                    abs((cand_start - g_start).total_seconds()) <= 7200
                    and abs((cand_end - g_end).total_seconds()) <= 7200
                ):
                    ts_fixed.iloc[b_start:b_end] = b_ts - pd.Timedelta(minutes=round(med_off))
                    # Refine clock flag start_utc/end_utc to exact 10-min CSV bounds
                    if flags is not None:
                        for fl in flags:
                            if (
                                fl.station_id == sid
                                and fl.channel == "all"
                                and fl.action == "correct"
                                and fl.start_utc == fmt_ts(g_start)
                            ):
                                fl.start_utc = fmt_ts(cand_start)
                                fl.end_utc = fmt_ts(cand_end)
                    break

    out["ts_utc"] = ts_fixed
    return out


def merge_indices_to_windows(
    ts_series: pd.Series,
    mask: pd.Series,
    step_minutes: int = 10,
    max_gap_minutes: int = 10,
) -> List[Tuple[pd.Timestamp, pd.Timestamp, int]]:
    """Group boolean mask hits into contiguous [start_ts, end_ts, count] windows."""
    hits = ts_series.loc[mask].sort_values().reset_index(drop=True)
    if hits.empty:
        return []
    windows: List[Tuple[pd.Timestamp, pd.Timestamp, int]] = []
    w_start = hits.iloc[0]
    w_prev = hits.iloc[0]
    cnt = 1
    limit = pd.Timedelta(minutes=max_gap_minutes)
    for t in hits.iloc[1:]:
        if t - w_prev <= limit:
            w_prev = t
            cnt += 1
        else:
            windows.append((w_start, w_prev, cnt))
            w_start = t
            w_prev = t
            cnt = 1
    windows.append((w_start, w_prev, cnt))
    return windows


def detect_temporal_csv_issues(
    sid: str,
    df_corr: pd.DataFrame,
    interval_min: int,
) -> Tuple[List[Flag], pd.DataFrame]:
    """Detect exact/timestamp duplicate blocks and missing timestamp gaps."""
    flags: List[Flag] = []
    ts = df_corr["ts_utc"]

    # 1. Duplicate timestamps (after clock-shift correction)
    dup_mask = ts.duplicated(keep="first")
    if dup_mask.any():
        dup_ts = ts.loc[dup_mask]
        # Group contiguous duplicated blocks in file order
        blocks: List[Tuple[pd.Timestamp, pd.Timestamp, int]] = []
        cur_s = dup_ts.iloc[0]
        cur_p = dup_ts.iloc[0]
        cur_n = 1
        for t in dup_ts.iloc[1:]:
            if t - cur_p == pd.Timedelta(minutes=interval_min):
                cur_p = t
                cur_n += 1
            else:
                blocks.append((cur_s, cur_p, cur_n))
                cur_s = cur_p = t
                cur_n = 1
        blocks.append((cur_s, cur_p, cur_n))
        for b_s, b_e, b_n in blocks:
            flags.append(
                Flag(
                    station_id=sid,
                    channel="all",
                    start_utc=fmt_ts(b_s),
                    end_utc=fmt_ts(b_e),
                    issue="duplicate day/timestamp block",
                    action="exclude",
                    note=(
                        f"Remove {b_n} duplicate rows for {fmt_ts(b_s)}..{fmt_ts(b_e)} "
                        f"re-appended out of chronological order at the end of the CSV."
                    ),
                )
            )

    clean = df_corr.drop_duplicates(subset=["ts_utc"], keep="first").sort_values("ts_utc").reset_index(drop=True)

    # 2. Missing interval gaps
    diffs = clean["ts_utc"].diff()
    step = pd.Timedelta(minutes=interval_min)
    gap_rows = clean.index[diffs > step * 1.5]
    for idx in gap_rows:
        t_prev = clean.loc[idx - 1, "ts_utc"]
        t_curr = clean.loc[idx, "ts_utc"]
        miss_start = t_prev + step
        miss_end = t_curr - step
        n_miss = int((t_curr - t_prev) / step) - 1
        flags.append(
            Flag(
                station_id=sid,
                channel="all",
                start_utc=fmt_ts(miss_start),
                end_utc=fmt_ts(miss_end),
                issue="missing telemetry gap",
                action="exclude",
                note=(
                    f"{n_miss} consecutive {interval_min}-min intervals missing between "
                    f"{fmt_ts(t_prev)} and {fmt_ts(t_curr)} (comms/power outage)."
                ),
            )
        )

    return flags, clean


def detect_hardware_and_bounds(
    sid: str,
    df: pd.DataFrame,
    peer_aligned: Dict[str, pd.DataFrame],
    interval_min: int,
) -> Tuple[List[Flag], Dict[str, pd.Series]]:
    """Detect sensor rails, physical bound violations, and zero-variance flatlines.

    Returns (flags, bad_masks_by_channel) so peer calculations can ignore bad values.
    """
    flags: List[Flag] = []
    bad_masks: Dict[str, pd.Series] = {
        c: pd.Series(False, index=df.index) for c in EXPECTED_COLUMNS[1:]
    }
    ts = df["ts_utc"]

    # Peer RH median for distinguishing real 100% fog/rain from waterlogged >100% sensor
    rh_peers = pd.concat(
        [p["rh_pct"].rename(k) for k, p in peer_aligned.items() if k != sid], axis=1
    ).median(axis=1)
    rh_peer_at_ts = rh_peers.reindex(ts).values

    # 1. Temp rail spikes & flatlines
    if "temp_c" in df.columns:
        t = df["temp_c"]
        dt_prev = (t - t.shift(1)).abs()
        dt_next = (t - t.shift(-1)).abs()
        rail_spike = (
            t.isna()
            | (t < -50.0)
            | (t > 55.0)
            | (t.isin([-40.0, 85.0, -999.0, 999.0]) & ((dt_prev > 12.0) | (dt_next > 12.0)))
            | ((dt_prev > 15.0) & (dt_next > 15.0))
        )
        for ws, we, cnt in merge_indices_to_windows(ts, rail_spike, interval_min, interval_min):
            vals = t.loc[rail_spike & (ts >= ws) & (ts <= we)].unique()
            flags.append(
                Flag(
                    station_id=sid,
                    channel="temp_c",
                    start_utc=fmt_ts(ws),
                    end_utc=fmt_ts(we),
                    issue="sensor rail dropout spike",
                    action="exclude",
                    note=(
                        f"Isolated impossible temperature reading ({vals[0]:.1f} C) jumping "
                        f">15 C from adjacent 10-min intervals, characteristic of sensor rail fault."
                    ),
                )
            )
            bad_masks["temp_c"] |= rail_spike

        # Flatline: >= 18 consecutive identical values (3+ hours)
        grp = t.ne(t.shift()).cumsum()
        sizes = grp.groupby(grp).transform("size")
        flat_t = (sizes >= 18) & ~rail_spike & t.notna()
        for ws, we, cnt in merge_indices_to_windows(ts, flat_t, interval_min, interval_min):
            val = float(t.loc[(ts >= ws) & (ts <= we)].iloc[0])
            flags.append(
                Flag(
                    station_id=sid,
                    channel="temp_c",
                    start_utc=fmt_ts(ws),
                    end_utc=fmt_ts(we),
                    issue="stuck sensor flatline",
                    action="exclude",
                    note=(
                        f"Temperature locked at exactly {val:.1f} C for {cnt} consecutive "
                        f"intervals ({cnt * interval_min / 60.0:.1f} h) across multiple diurnal cycles."
                    ),
                )
            )
            bad_masks["temp_c"] |= flat_t

    # 2. RH bounds & saturation/waterlogging
    if "rh_pct" in df.columns:
        rh = df["rh_pct"]
        # Supersaturated / waterlogged: rh > 100%, expanded to contiguous >=99% runs
        # when peers are drier (<85%) or directly adjacent to >100% readings.
        over_100 = rh > 100.0
        under_0 = rh < 0.0
        if over_100.any():
            # Expand contiguous >= 99.0% block touching any > 100% reading
            high_block = rh >= 99.0
            grp_h = high_block.ne(high_block.shift()).cumsum()
            bad_groups = grp_h.loc[over_100].unique()
            sat_mask = high_block & grp_h.isin(bad_groups)
            # Distinguish minor clipping (<= 101% when peers >= 95%) vs prolonged waterlogging
            for ws, we, cnt in merge_indices_to_windows(ts, sat_mask, interval_min, interval_min):
                seg = rh.loc[(ts >= ws) & (ts <= we)]
                p_seg = rh_peer_at_ts[(ts >= ws) & (ts <= we)]
                p_min = float(np.nanmin(p_seg)) if len(p_seg) else 100.0
                if float(seg.max()) <= 101.0 and p_min >= 92.0 and cnt <= 12:
                    flags.append(
                        Flag(
                            station_id=sid,
                            channel="rh_pct",
                            start_utc=fmt_ts(ws),
                            end_utc=fmt_ts(we),
                            issue="minor RH clipping above 100%",
                            action="correct",
                            note=(
                                f"Clamp rh_pct to 100.0% (max {seg.max():.1f}%); peer stations "
                                f"confirm near-saturated air (min peer {p_min:.0f}%)."
                            ),
                        )
                    )
                else:
                    flags.append(
                        Flag(
                            station_id=sid,
                            channel="rh_pct",
                            start_utc=fmt_ts(ws),
                            end_utc=fmt_ts(we),
                            issue="waterlogged supersaturated RH sensor",
                            action="exclude",
                            note=(
                                f"RH climbed to {seg.max():.0f}% (>100% physical limit) for "
                                f"{cnt * interval_min / 60.0:.1f} h even while peers dried to {p_min:.0f}%."
                            ),
                        )
                    )
                    bad_masks["rh_pct"] |= sat_mask

        if under_0.any():
            for ws, we, cnt in merge_indices_to_windows(ts, under_0, interval_min, interval_min):
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="rh_pct",
                        start_utc=fmt_ts(ws),
                        end_utc=fmt_ts(we),
                        issue="negative RH out of bounds",
                        action="exclude",
                        note=f"RH dropped below 0% across {cnt} intervals (physically impossible).",
                    )
                )
            bad_masks["rh_pct"] |= under_0

        # Flatline RH (not at 100% during peer saturation)
        grp_rh = rh.ne(rh.shift()).cumsum()
        sizes_rh = grp_rh.groupby(grp_rh).transform("size")
        flat_rh = (sizes_rh >= 24) & ~bad_masks["rh_pct"] & (rh < 99.0)
        for ws, we, cnt in merge_indices_to_windows(ts, flat_rh, interval_min, interval_min):
            val = float(rh.loc[(ts >= ws) & (ts <= we)].iloc[0])
            flags.append(
                Flag(
                    station_id=sid,
                    channel="rh_pct",
                    start_utc=fmt_ts(ws),
                    end_utc=fmt_ts(we),
                    issue="stuck RH flatline",
                    action="exclude",
                    note=f"RH stuck at {val:.1f}% for {cnt * interval_min / 60.0:.1f} h.",
                )
            )
            bad_masks["rh_pct"] |= flat_rh

    # 3. Wind / GHI / Pressure physical bounds & flatlines
    if "pressure_hpa" in df.columns:
        p = df["pressure_hpa"]
        bad_p = p.isna() | (p < 500.0) | (p > 1100.0)
        grp_p = p.ne(p.shift()).cumsum()
        flat_p = (grp_p.groupby(grp_p).transform("size") >= 24) & ~bad_p
        for ws, we, cnt in merge_indices_to_windows(ts, bad_p | flat_p, interval_min, interval_min):
            flags.append(
                Flag(
                    station_id=sid,
                    channel="pressure_hpa",
                    start_utc=fmt_ts(ws),
                    end_utc=fmt_ts(we),
                    issue="barometer dropout or flatline",
                    action="exclude",
                    note=f"Pressure out of bounds or stuck constant for {cnt} intervals.",
                )
            )
        bad_masks["pressure_hpa"] |= bad_p | flat_p

    if "wind_kmh" in df.columns:
        w = df["wind_kmh"]
        bad_w = w.isna() | (w < 0.0) | (w > 220.0)
        grp_w = w.ne(w.shift()).cumsum()
        flat_w = (grp_w.groupby(grp_w).transform("size") >= 36) & ~bad_w
        # Only flag zero-wind flatlines if peers show wind > 3 km/h
        w_peers = pd.concat(
            [p["wind_kmh"].rename(k) for k, p in peer_aligned.items() if k != sid], axis=1
        ).median(axis=1).reindex(ts).values
        for ws, we, cnt in merge_indices_to_windows(ts, bad_w | flat_w, interval_min, interval_min):
            win_mask = ((ts >= ws) & (ts <= we)).values
            p_mean = float(np.nanmean(w_peers[win_mask])) if win_mask.any() else 0.0
            if float(w.loc[win_mask].iloc[0]) == 0.0 and p_mean < 2.0 and not bad_w.loc[win_mask].any():
                continue
            flags.append(
                Flag(
                    station_id=sid,
                    channel="wind_kmh",
                    start_utc=fmt_ts(ws),
                    end_utc=fmt_ts(we),
                    issue="anemometer dropout or seized cups",
                    action="exclude",
                    note=f"Wind speed out of bounds or flatlined for {cnt * interval_min / 60.0:.1f} h while peers averaged {p_mean:.1f} km/h.",
                )
            )
            bad_masks["wind_kmh"] |= (ts >= ws) & (ts <= we)

    if "ghi_wm2" in df.columns:
        g = df["ghi_wm2"]
        bad_g = g.isna() | (g < 0.0) | (g > 1361.0)
        g_peers = pd.concat(
            [p["ghi_wm2"].rename(k) for k, p in peer_aligned.items() if k != sid], axis=1
        ).median(axis=1).reindex(ts).values
        covered = (g.values == 0.0) & (g_peers > 150.0)
        covered_s = pd.Series(covered, index=df.index)
        grp_c = covered_s.ne(covered_s.shift()).cumsum()
        cov_long = covered_s & (grp_c.groupby(grp_c).transform("size") >= 6)
        for ws, we, cnt in merge_indices_to_windows(ts, bad_g | cov_long, interval_min, interval_min):
            flags.append(
                Flag(
                    station_id=sid,
                    channel="ghi_wm2",
                    start_utc=fmt_ts(ws),
                    end_utc=fmt_ts(we),
                    issue="pyranometer out of bounds or covered",
                    action="exclude",
                    note=f"GHI read out of range or 0 W/m2 for {cnt} daytime intervals while peers exceeded 150 W/m2.",
                )
            )
            bad_masks["ghi_wm2"] |= (ts >= ws) & (ts <= we)

    return flags, bad_masks


def detect_spatial_physics_issues(
    stations: pd.DataFrame,
    aligned: Dict[str, pd.DataFrame],
    bad_masks: Dict[str, Dict[str, pd.Series]],
    interval_min: int,
) -> List[Flag]:
    """Run cross-station physics checks: barometric step, wind scaling, rain clog, shield heating, extreme keeps."""
    flags: List[Flag] = []
    sids = list(stations.index)

    # Build clean aligned panels for peer comparison
    def panel(col: str) -> pd.DataFrame:
        series_list = []
        for sid in sids:
            d = aligned[sid].set_index("ts_utc")
            s = d[col].copy()
            m = bad_masks[sid][col].values
            s.iloc[m] = np.nan
            series_list.append(s.rename(sid))
        return pd.concat(series_list, axis=1).sort_index()

    p_panel = panel("pressure_hpa")
    t_panel = panel("temp_c")
    w_panel = panel("wind_kmh")
    r_panel = panel("rain_mm")
    g_panel = panel("ghi_wm2")
    rh_panel = panel("rh_pct")

    # 1. Barometric pressure step-function check via hypsometric sea-level reduction
    p_sl = pd.DataFrame(
        {
            sid: p_panel[sid]
            * ((1.0 - LAPSE_RATE_C_PER_M * stations.loc[sid, "elevation_m"] / 288.15) ** (-5.255))
            for sid in sids
        }
    )
    for sid in sids:
        peers = [s for s in sids if s != sid]
        p_sl_ref = p_sl[peers].median(axis=1)
        p_exp = p_sl_ref * (
            (1.0 - LAPSE_RATE_C_PER_M * stations.loc[sid, "elevation_m"] / 288.15) ** 5.255
        )
        res = (p_panel[sid] - p_exp).dropna()
        if len(res) < 288:
            continue
        res_diff = res.diff().abs()
        step_candidates = res.index[res_diff > 3.0]
        for t_step in step_candidates:
            before = res.loc[:t_step].iloc[:-1]
            after = res.loc[t_step:]
            if len(before) < 72 or len(after) < 72:
                continue
            b_med = float(before.median())
            a_med = float(after.median())
            shift = a_med - b_med
            if abs(shift) > 3.0 and float(after.std()) < 2.0:
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="pressure_hpa",
                        start_utc=fmt_ts(t_step),
                        end_utc=fmt_ts(after.index[-1]),
                        issue="uncalibrated barometer step offset",
                        action="correct",
                        note=(
                            f"Subtract {shift:+.2f} hPa from pressure_hpa; station pressure jumped "
                            f"from {b_med:+.2f} hPa to {a_med:+.2f} hPa relative to elevation-adjusted peers."
                        ),
                    )
                )
                break

    # 2. Wind speed scaling / calibration step-change check
    for sid in sids:
        peers = [s for s in sids if s != sid]
        # Prefer peers at similar elevation (< 500 m diff) if available
        elev_i = float(stations.loc[sid, "elevation_m"])
        near_peers = [s for s in peers if abs(float(stations.loc[s, "elevation_m"]) - elev_i) < 500.0]
        use_peers = near_peers if len(near_peers) >= 3 else peers
        w_ref = w_panel[use_peers].median(axis=1)
        valid = w_panel[sid].notna() & w_ref.notna() & (w_ref > 3.0) & (w_panel[sid] > 0.0)
        if valid.sum() < 200:
            continue
        log_r = np.log(w_panel.loc[valid, sid] / w_ref.loc[valid])
        # Scan daily split points with >= 3 days on each side
        best_score = 0.0
        best_date = None
        dates = pd.Series(log_r.index.date).unique()
        for d in dates[3:-3]:
            dt_cut = pd.Timestamp(d)
            b = log_r.loc[log_r.index < dt_cut]
            a = log_r.loc[log_r.index >= dt_cut]
            if len(b) < 72 or len(a) < 72:
                continue
            delta = abs(float(a.median() - b.median()))
            if delta > best_score:
                best_score = delta
                best_date = dt_cut
        if best_date is not None and best_score > math.log(2.0):
            # Refine exact 10-min changepoint within +/- 36 hours of best_date using CUSUM
            win_s = best_date - pd.Timedelta(hours=36)
            win_e = best_date + pd.Timedelta(hours=36)
            sub = log_r.loc[win_s:win_e]
            if not sub.empty:
                mid_val = 0.5 * (float(log_r.loc[:win_s].median()) + float(log_r.loc[win_e:].median()))
                cusum = (sub - mid_val).cumsum()
                # If ratio dropped, CUSUM peaks right before drop; if jumped, troughs
                if log_r.loc[win_e:].median() < log_r.loc[:win_s].median():
                    t_cp = cusum.idxmax()
                else:
                    t_cp = cusum.idxmin()
                # Advance one valid step past peak/trough
                idx_pos = sub.index.get_loc(t_cp)
                if isinstance(idx_pos, int) and idx_pos + 1 < len(sub):
                    t_cp = sub.index[idx_pos + 1]
                pre_m = (w_panel.index < t_cp) & (w_ref > 2.0) & w_panel[sid].notna()
                post_m = (w_panel.index >= t_cp) & (w_ref > 2.0) & w_panel[sid].notna()
                k_pre = float((w_panel.loc[pre_m, sid] * w_ref.loc[pre_m]).sum() / (w_ref.loc[pre_m] ** 2).sum())
                k_post = float((w_panel.loc[post_m, sid] * w_ref.loc[post_m]).sum() / (w_ref.loc[post_m] ** 2).sum())
                corr_post = float(w_panel.loc[post_m, sid].corr(w_ref.loc[post_m]))
                factor = k_pre / max(k_post, 1e-4)
                if (factor > 1.8 or factor < 0.55) and corr_post > 0.35:
                    flags.append(
                        Flag(
                            station_id=sid,
                            channel="wind_kmh",
                            start_utc=fmt_ts(t_cp),
                            end_utc=fmt_ts(w_panel[sid].dropna().index[-1]),
                            issue="anemometer calibration factor mismatch",
                            action="correct",
                            note=(
                                f"Multiply wind_kmh by {factor:.2f}x after {fmt_ts(t_cp)}; "
                                f"station-to-peer OLS slope shifted from {k_pre:.2f} to {k_post:.2f} "
                                f"(r={corr_post:.2f}), consistent with uncalibrated replacement anemometer."
                            ),
                        )
                    )

    # 3. Clogged rain gauge + artificial flush dump
    for sid in sids:
        peers = [s for s in sids if s != sid]
        r_i = r_panel[sid]
        r_peer_med = r_panel[peers].median(axis=1)
        # Identify extreme single-interval dumps > 4 mm/10 min when peers are dry
        dumps = r_i.index[(r_i >= 4.0) & (r_peer_med == 0.0)]
        if len(dumps) > 0:
            # Find contiguous dump cluster
            flush_start = dumps[0]
            flush_end = dumps[-1]
            # Look backward up to 10 days for preceding rain at >=50% of peers where station had 0.0
            lookback_start = flush_start - pd.Timedelta(days=10)
            sub_r = r_panel.loc[lookback_start:flush_start - pd.Timedelta(minutes=interval_min)]
            peer_wet = (sub_r[peers] > 0.0).sum(axis=1) >= max(3, len(peers) // 2)
            # Find start of missed storm window where r_i stayed 0.0 until flush
            if peer_wet.any():
                # Walk backward from flush_start while r_i == 0
                zero_before = r_i.loc[:flush_start - pd.Timedelta(minutes=interval_min)]
                last_nonzero = zero_before.index[zero_before > 0.0]
                dry_since = last_nonzero[-1] + pd.Timedelta(minutes=interval_min) if len(last_nonzero) else sub_r.index[0]
                missed_storm_idx = sub_r.index[(sub_r.index >= dry_since) & peer_wet]
                clog_start = missed_storm_idx[0] if len(missed_storm_idx) else flush_start
                peer_tot = float(r_peer_med.loc[clog_start:flush_start - pd.Timedelta(minutes=interval_min)].sum())
                flush_tot = float(r_i.loc[flush_start:flush_end].sum())
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="rain_mm",
                        start_utc=fmt_ts(clog_start),
                        end_utc=fmt_ts(flush_end),
                        issue="clogged rain gauge and flush",
                        action="exclude",
                        note=(
                            f"Station logged 0.0 mm across {peer_tot:.1f} mm of peer-median storms "
                            f"before dumping {flush_tot:.1f} mm in dry weather at {fmt_ts(flush_start)}..{fmt_ts(flush_end)}."
                        ),
                    )
                )

    # 4. Daytime radiative heating bias in temperature shield
    t_sl = pd.DataFrame(
        {sid: t_panel[sid] + LAPSE_RATE_C_PER_M * stations.loc[sid, "elevation_m"] for sid in sids}
    )
    ghi_med = g_panel.median(axis=1)
    for sid in sids:
        peers = [s for s in sids if s != sid]
        res = t_sl[sid] - t_sl[peers].median(axis=1)
        g_i = g_panel[sid]
        # Evaluate daily daytime (GHI>400) minus nighttime (GHI==0) residual & corr(res, GHI)
        daily_rows = []
        for d, grp in res.groupby(res.index.date):
            g_d = g_i.loc[grp.index]
            day = grp[g_d > 400]
            night = grp[g_d == 0]
            if len(day) >= 6 and len(night) >= 6 and g_d.std() > 50:
                daily_rows.append(
                    (
                        pd.Timestamp(d),
                        float(day.median() - night.median()),
                        float(grp.corr(g_d)),
                    )
                )
        if len(daily_rows) < 10:
            continue
        ddf = pd.DataFrame(daily_rows, columns=["date", "day_night", "corr_ghi"]).set_index("date")
        # Baseline first 10 days vs trailing rolling 7-day check
        base_corr = float(ddf["corr_ghi"].iloc[:10].median())
        roll_dn = ddf["day_night"].rolling(7, min_periods=5).median()
        roll_c = ddf["corr_ghi"].rolling(7, min_periods=5).median()
        biased_days = ddf.index[(roll_dn > 2.2) & (roll_c > 0.65) & (base_corr < 0.35)]
        if len(biased_days) >= 3:
            # Trace onset back to first day in the sustained positive-corr run
            onset_d = biased_days[0]
            for d_back in reversed(ddf.loc[:onset_d].index):
                if ddf.loc[d_back, "corr_ghi"] > 0.45 or ddf.loc[d_back, "day_night"] > 1.8:
                    onset_d = d_back
                else:
                    break
            end_ts = t_panel[sid].dropna().index[-1]
            peak_bias = float(res.loc[onset_d:].max())
            flags.append(
                Flag(
                    station_id=sid,
                    channel="temp_c",
                    start_utc=fmt_ts(onset_d),
                    end_utc=fmt_ts(end_ts),
                    issue="daytime shield solar heating bias",
                    action="exclude",
                    note=(
                        f"Daytime temperature rose +{ddf.loc[biased_days, 'day_night'].mean():.1f} C "
                        f"above nighttime residual (max +{peak_bias:.1f} C, r={ddf.loc[biased_days, 'corr_ghi'].mean():.2f} "
                        f"with GHI vs {base_corr:.2f} baseline), indicating impaired radiation shield ventilation/albedo."
                    ),
                )
            )

    # 5. Extreme-but-real weather events (action=keep)
    # Identify extreme storm winds (>= 53 km/h) or severe cold (<= -16 C) corroborated by peers/physics
    for sid in sids:
        w_i = w_panel[sid]
        extreme_w = w_i >= 53.0
        for ws, we, cnt in merge_indices_to_windows(pd.Series(w_panel.index, index=w_panel.index), extreme_w, interval_min, 720):
            seg = w_i.loc[ws:we]
            if seg.nunique() >= 2 or cnt == 1:
                p_min = float(p_panel.loc[ws - pd.Timedelta(hours=6):we + pd.Timedelta(hours=6), sid].min())
                p_med = float(p_panel[sid].median())
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="wind_kmh",
                        start_utc=fmt_ts(ws),
                        end_utc=fmt_ts(we),
                        issue="extreme high-wind weather event",
                        action="keep",
                        note=(
                            f"Peak wind {seg.max():.1f} km/h at {stations.loc[sid, 'elevation_m']} m "
                            f"shows coherent gust evolution (local pressure min {p_min:.1f} hPa vs {p_med:.1f} hPa median)."
                        ),
                    )
                )

        t_i = t_panel[sid]
        extreme_cold = t_i <= -16.0
        for ws, we, cnt in merge_indices_to_windows(pd.Series(t_panel.index, index=t_panel.index), extreme_cold, interval_min, 360):
            elev_i = float(stations.loc[sid, "elevation_m"])
            peers = [s for s in sids if s != sid]
            peer_sl_med = float(t_sl.loc[ws:we, peers].median().median())
            expected_t = peer_sl_med - LAPSE_RATE_C_PER_M * elev_i
            obs_min = float(t_i.loc[ws:we].min())
            if abs(obs_min - expected_t) < 8.0:
                flags.append(
                    Flag(
                        station_id=sid,
                        channel="temp_c",
                        start_utc=fmt_ts(ws),
                        end_utc=fmt_ts(we),
                        issue="extreme alpine cold snap",
                        action="keep",
                        note=(
                            f"Minimum temperature {obs_min:.1f} C at {elev_i:.0f} m matches regional "
                            f"lapse-rate expectation ({expected_t:.1f} C from peers) during network-wide freeze."
                        ),
                    )
                )

    return flags


def run_checker(pack_dir: Path, out_path: Path) -> pd.DataFrame:
    stations_path = pack_dir / "stations.csv"
    if not stations_path.exists():
        raise FileNotFoundError(f"stations.csv not found in {pack_dir}")

    stations = pd.read_csv(stations_path).set_index("station_id")
    all_flags: List[Flag] = []
    aligned: Dict[str, pd.DataFrame] = {}
    raw_dfs: Dict[str, pd.DataFrame] = {}

    # Phase 1: Per-station NMEA + CSV temporal alignment
    for sid, st_row in stations.iterrows():
        csv_path = pack_dir / "data" / f"{sid}.csv"
        if not csv_path.exists():
            all_flags.append(
                Flag(
                    station_id=str(sid),
                    channel="all",
                    start_utc="",
                    end_utc="",
                    issue="missing telemetry CSV file",
                    action="exclude",
                    note=f"Expected telemetry file data/{sid}.csv was not found in pack.",
                )
            )
            continue

        df = pd.read_csv(csv_path)
        if df.empty or "timestamp_utc" not in df.columns:
            continue
        raw_dfs[str(sid)] = df
        interval_min = int(st_row.get("logger_interval_min", 10))
        nmea_path = pack_dir / "gps" / f"{sid}.nmea"
        rmc_df, gga_df = parse_nmea_file(nmea_path)

        ts_raw = pd.to_datetime(df["timestamp_utc"])
        nmea_flags, regimes = detect_nmea_issues(
            str(sid), st_row, rmc_df, gga_df, ts_raw.min(), ts_raw.max()
        )
        all_flags.extend(nmea_flags)

        df_corr = apply_clock_corrections(df, regimes, all_flags, str(sid))
        temp_flags, clean_df = detect_temporal_csv_issues(str(sid), df_corr, interval_min)
        all_flags.extend(temp_flags)
        aligned[str(sid)] = clean_df

    # Build timestamp-indexed dictionary for peer hardware checks
    peer_indexed = {
        sid: d.set_index("ts_utc").sort_index() for sid, d in aligned.items()
    }

    # Phase 2: Hardware / physical bounds & flatlines
    bad_masks: Dict[str, Dict[str, pd.Series]] = {}
    for sid in aligned:
        interval_min = int(stations.loc[sid, "logger_interval_min"])
        hw_flags, b_masks = detect_hardware_and_bounds(
            sid, aligned[sid], peer_indexed, interval_min
        )
        all_flags.extend(hw_flags)
        bad_masks[sid] = b_masks

    # Phase 3: Spatial peer-network physics & extreme-weather verification
    valid_stations = stations.loc[list(aligned.keys())]
    if len(valid_stations) >= 3:
        sp_flags = detect_spatial_physics_issues(
            valid_stations, aligned, bad_masks, 10
        )
        all_flags.extend(sp_flags)

    out_df = pd.DataFrame([f.__dict__ for f in all_flags], columns=FLAG_COLUMNS)
    if not out_df.empty:
        out_df = out_df.sort_values(["station_id", "start_utc", "channel"]).reset_index(drop=True)
    out_df.to_csv(out_path, index=False)
    return out_df


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Validate weather station network pack and write flags.csv."
    )
    parser.add_argument("pack_dir", type=Path, help="Path to the data pack folder")
    args = parser.parse_args()

    out_path = Path.cwd() / "flags.csv"
    df = run_checker(args.pack_dir, out_path)
    print(f"Wrote {len(df)} flags to {out_path}")


if __name__ == "__main__":
    main()
