"""Streamlit UI for the radio ad monitoring tool.

Streamlit was chosen over Flask because this is a data-centric local app: it
needs file uploads, database-driven tables, a CSV download and an audio player
(st.audio) with almost no custom HTML/JS. A Flask version would require
templates, form handling, AJAX polling for the live table and a separate
background worker, so Streamlit keeps the code much smaller and easier to
maintain while running fully locally on Windows.
"""

import csv
import io
import json
import os
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import streamlit as st

from db import Database, utc_to_local
from fingerprint import SAMPLE_RATE, compute_hashes, read_audio_file
from monitor import StationMonitor

DB_PATH = "radio_monitor.db"
CLIPS_DIR = "clips"
LOG_FILE = "monitor.log"
DEFAULT_SENSITIVITY = 15


# --------------------------------------------------------------------------- app setup
st.set_page_config(page_title="Radio Ad Monitor", page_icon="\U0001F3A7", layout="wide")

if "db" not in st.session_state:
    st.session_state.db = Database(DB_PATH)
if "monitors" not in st.session_state:
    st.session_state.monitors = {}  # station_id -> StationMonitor (daemon thread)
if "recording" not in st.session_state:
    st.session_state.recording = {}  # station_id -> {"proc": Popen, "path": str, "thread": Thread}

db: Database = st.session_state.db
monitors = st.session_state.monitors
recording_state = st.session_state.recording

os.makedirs(CLIPS_DIR, exist_ok=True)


def test_stream(url, seconds=5):
    """Connect to a stream URL for `seconds` and confirm audio is received."""
    import subprocess
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error",
        "-t", str(seconds),
        "-i", url,
        "-f", "s16le", "-acodec", "pcm_s16le",
        "-ar", str(SAMPLE_RATE), "-ac", "1", "-",
    ]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        total = 0
        peak = 0.0
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            total += len(chunk)
            arr = np.frombuffer(chunk, dtype=np.int16).astype(np.float64)
            if arr.size:
                peak = max(peak, float(np.max(np.abs(arr))))
        proc.wait(timeout=15)
        if total > 8000 and peak > 50:
            return True, "received audio (%d bytes, peak %d)" % (total, int(peak))
        return True, "connected, but very quiet audio (%d bytes, peak %d)" % (total, int(peak))
    except Exception as exc:
        return False, str(exc)


st.title("\U0001F3A7 Radio Ad Monitoring Tool")
st.caption(
    "Bank media team - detect paid radio ads on live sound streams "
    "(detection is based on sound, not language)."
)

PAGES = ["Add ad", "Add station", "Monitor", "Detections"]
if "page" not in st.session_state:
    st.session_state.page = "Add ad"
st.session_state.page = st.sidebar.radio(
    "Go to", PAGES, index=PAGES.index(st.session_state.page)
)
page = st.session_state.page


def _ad_label(ad):
    return "%s (%.1f s, %d hashes)" % (ad["name"], ad["duration_seconds"], ad["hash_count"])


def _station_label(s):
    return s["name"]


# =============================================================== 1. ADD AD
if page == "Add ad":
    st.header("1. Add ad")
    st.write(
        "Upload an ad audio file (mp3, wav, m4a, aac). The tool decodes it with "
        "ffmpeg to 8 kHz mono PCM, builds a Shazam-style fingerprint and stores "
        "it in SQLite."
    )

    col1, col2 = st.columns([2, 1])
    with col1:
        name = st.text_input("Ad name", placeholder="e.g. Savings Campaign 30s")
    with col2:
        uploaded = st.file_uploader("Ad audio file", type=["mp3", "wav", "m4a", "aac"])

    if st.button("Add ad fingerprint", type="primary", use_container_width=True):
        if not name.strip():
            st.error("Please enter an ad name.")
        elif uploaded is None:
            st.error("Please upload an audio file.")
        else:
            suffix = os.path.splitext(uploaded.name)[1] or ".mp3"
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(uploaded.read())
                tmp_path = tmp.name
            try:
                with st.spinner("Decoding audio and building fingerprint..."):
                    samples, sr = read_audio_file(tmp_path)
                    duration = len(samples) / sr
                    hashes = compute_hashes(samples)
                    ad_id = db.add_ad(
                        name.strip(), duration, len(hashes),
                        source_file=uploaded.name,
                    )
                    db.add_ad_hashes(ad_id, hashes)
                st.success(
                    "Ad added: '%s' - %.2f s, %d hashes" % (name.strip(), duration, len(hashes))
                )
            except Exception as exc:
                st.error("Failed to fingerprint ad: %s" % exc)
            finally:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    st.divider()
    st.subheader("Import / export fingerprint (.fp)")
    st.caption(
        ".fp is the tool's own JSON export format: {\"name\", \"duration_seconds\", "
        "\"hashes\": [[hash_value, offset_frame], ...]}"
    )

    imp_col, exp_col = st.columns(2)
    with imp_col:
        st.write("Import a previously exported fingerprint file:")
        fp_file = st.file_uploader("Fingerprint file (.fp)", type=["fp"], key="fp_import")
        fp_name = st.text_input("Ad name (for import)", placeholder="e.g. Imported Campaign")
        if st.button("Import fingerprint", use_container_width=True):
            if fp_file is None or not fp_name.strip():
                st.error("Provide both a .fp file and an ad name.")
            else:
                try:
                    data = json.loads(fp_file.read().decode("utf-8"))
                    hashes = [(int(h), int(o)) for h, o in data["hashes"]]
                    duration = float(data.get("duration_seconds", 0))
                    ad_id = db.add_ad(
                        fp_name.strip(), duration, len(hashes),
                        source_file="imported.fp",
                    )
                    db.add_ad_hashes(ad_id, hashes)
                    st.success(
                        "Imported '%s' - %.2f s, %d hashes"
                        % (fp_name.strip(), duration, len(hashes))
                    )
                except Exception as exc:
                    st.error("Import failed: %s" % exc)

    with exp_col:
        st.write("Export an existing ad's fingerprint to a .fp file:")
        ads = db.get_ads()
        exp_ad = st.selectbox(
            "Ad to export",
            options=[None] + [a["id"] for a in ads],
            format_func=lambda x: "Choose an ad" if x is None else _ad_label(db.get_ad(x)),
        )
        if exp_ad is not None:
            try:
                ad = db.get_ad(exp_ad)
                rows = db.conn.execute(
                    "SELECT hash_value, offset_frames FROM ad_hashes WHERE ad_id=?",
                    (exp_ad,),
                ).fetchall()
                payload = {
                    "name": ad["name"],
                    "duration_seconds": float(ad["duration_seconds"]),
                    "sample_rate": SAMPLE_RATE,
                    "hashes": [[int(r["hash_value"]), int(r["offset_frames"])] for r in rows],
                }
                blob = json.dumps(payload).encode("utf-8")
                safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in ad["name"])
                st.download_button(
                    "Download .fp",
                    data=blob,
                    file_name="%s.fp" % safe,
                    mime="application/json",
                    use_container_width=True,
                )
            except Exception as exc:
                st.error("Export failed: %s" % exc)

    st.divider()
    st.subheader("Registered ads")
    ads = db.get_ads()
    if ads:
        df = pd.DataFrame([dict(a) for a in ads])
        df = df[["id", "name", "duration_seconds", "hash_count", "source_file", "created_at"]]
        st.dataframe(df, use_container_width=True, hide_index=True)
        del_ad = st.selectbox(
            "Delete ad",
            options=[None] + [a["id"] for a in ads],
            format_func=lambda x: "Choose an ad" if x is None else _ad_label(db.get_ad(x)),
        )
        if st.button("Delete selected ad", type="secondary", disabled=(del_ad is None)):
            db.delete_ad(del_ad)
            st.success("Ad deleted.")
            st.rerun()
    else:
        st.info("No ads registered yet.")


# ============================================================= 2. ADD STATION
elif page == "Add station":
    st.header("2. Add station")
    st.write(
        "Register a radio station and its stream URL. "
        "Example: `https://stream.zeno.fm/y91n1vtbaw5tv`"
    )

    c1, c2 = st.columns([2, 3])
    with c1:
        s_name = st.text_input("Station name", placeholder="e.g. Sheger FM 102.1")
    with c2:
        s_url = st.text_input("Stream URL", placeholder="https://stream.zeno.fm/...")

    if st.button("Add station", type="primary", use_container_width=True):
        if not s_name.strip() or not s_url.strip():
            st.error("Please enter both station name and stream URL.")
        else:
            try:
                db.add_station(s_name.strip(), s_url.strip())
                st.success("Station added: %s" % s_name.strip())
            except sqlite3.IntegrityError:
                st.error("A station with that name already exists.")

    st.divider()
    st.subheader("Test / listen to a stream")
    stations = db.get_stations()
    test_station = st.selectbox(
        "Station",
        options=[None] + [s["id"] for s in stations],
        format_func=lambda x: "Choose a station" if x is None else _station_label(db.get_station(x)),
    )
    t1, t2 = st.columns(2)
    with t1:
        if st.button("Test stream (5 seconds)", use_container_width=True, disabled=(test_station is None)):
            station = db.get_station(test_station)
            with st.spinner("Connecting for 5 seconds..."):
                ok, info = test_stream(station["stream_url"])
            if ok:
                st.success("Stream OK - %s" % info)
            else:
                st.error("Stream test failed: %s" % info)
        if st.button("Listen to live", use_container_width=True, disabled=(test_station is None)):
            station = db.get_station(test_station)
            st.audio(station["stream_url"])
            st.caption("Live stream: %s" % station["name"])
    with t2:
        is_recording = recording_state.get(test_station, {}).get("recording", False) if test_station else False

        if not is_recording:
            if st.button("Record live stream", use_container_width=True, disabled=(test_station is None)):
                station = db.get_station(test_station)
                os.makedirs(CLIPS_DIR, exist_ok=True)
                safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in station["name"])
                path = os.path.join(CLIPS_DIR, "record_%s.mp3" % safe)
                log_path = os.path.join(CLIPS_DIR, "record_%s.log" % safe)
                cmd = [
                    "ffmpeg", "-nostdin", "-v", "info",
                    "-reconnect", "1", "-reconnect_on_network_error", "1",
                    "-reconnect_streamed", "1", "-reconnect_delay_max", "30",
                    "-i", station["stream_url"],
                    "-codec:a", "libmp3lame", "-b:a", "64k", "-y", path,
                ]
                log_file = open(log_path, "wb")
                proc = subprocess.Popen(cmd, stdout=log_file, stderr=log_file)
                # Brief check that ffmpeg didn't exit immediately
                import time as _time
                _time.sleep(0.5)
                if proc.poll() is not None:
                    log_file.close()
                    try:
                        log_text = open(log_path, "r", errors="replace").read()
                    except Exception:
                        log_text = "(could not read log)"
                    st.error("ffmpeg exited immediately. See log: %s" % log_path)
                    st.code(log_text[-1000:])
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                    recording_state.pop(test_station, None)
                else:
                    recording_state[test_station] = {
                        "recording": True, "proc": proc, "path": path,
                        "log_file": log_file, "log_path": log_path,
                    }
                    st.success("Recording started: %s" % station["name"])
                    st.rerun()
        else:
            rec_info = recording_state.get(test_station)
            if rec_info:
                st.info("\U0001F3A7 Recording is active... click Stop to finish")
                path = rec_info["path"]
                if os.path.exists(path):
                    size_kb = os.path.getsize(path) / 1024.0
                    st.caption("File growing: %.1f KB" % size_kb)
            if st.button("Stop recording", use_container_width=True, type="secondary"):
                proc = rec_info["proc"]
                path = rec_info["path"]
                log_file = rec_info.get("log_file")
                try:
                    proc.terminate()
                    proc.wait(timeout=10)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    if log_file:
                        log_file.close()
                except Exception:
                    pass
                if os.path.exists(path) and os.path.getsize(path) > 2000:
                    st.audio(path)
                    st.caption("Recorded clip: %s" % os.path.basename(path))
                    with open(path, "rb") as fh:
                        st.download_button(
                            "Download recording",
                            data=fh.read(),
                            file_name=os.path.basename(path),
                            mime="audio/mpeg",
                            use_container_width=True,
                        )
                else:
                    st.warning("Recording file is empty or missing. Check %s for errors." % rec_info.get("log_path", "log"))
                recording_state.pop(test_station, None)
                st.rerun()

    st.divider()
    st.subheader("Registered stations")
    stations = db.get_stations()
    if stations:
        df = pd.DataFrame([dict(s) for s in stations])
        st.dataframe(df[["id", "name", "stream_url", "created_at"]],
                     use_container_width=True, hide_index=True)
        del_s = st.selectbox(
            "Delete station",
            options=[None] + [s["id"] for s in stations],
            format_func=lambda x: "Choose a station" if x is None else _station_label(db.get_station(x)),
        )
        if st.button("Delete selected station", type="secondary", disabled=(del_s is None)):
            m = monitors.pop(del_s, None)
            if m:
                m.request_stop()
            db.clear_status(del_s)
            db.delete_station(del_s)
            st.success("Station deleted.")
            st.rerun()
    else:
        st.info("No stations registered yet.")


# =================================================================== 3. MONITOR
elif page == "Monitor":
    st.header("3. Monitor")
    st.write(
        "Select one or more stations and one or more ads, then start "
        "monitoring. Detections are written to SQLite and appear below."
    )

    stations = db.get_stations()
    ads = db.get_ads()

    c1, c2, c3 = st.columns([2, 2, 1])
    with c1:
        sel_stations = st.multiselect(
            "Stations",
            options=[s["id"] for s in stations],
            format_func=lambda x: _station_label(db.get_station(x)),
        )
    with c2:
        sel_ads = st.multiselect(
            "Ads to look for",
            options=[a["id"] for a in ads],
            format_func=lambda x: _ad_label(db.get_ad(x)),
        )
    with c3:
        sensitivity = st.number_input(
            "Sensitivity (min matched hashes)",
            min_value=1, max_value=500, value=DEFAULT_SENSITIVITY, step=1,
            help="Higher = fewer false detections but may miss quiet ads.",
        )

    run_cols = st.columns(2)
    with run_cols[0]:
        start_btn = st.button(
            "Start monitoring", type="primary", use_container_width=True,
            disabled=(not sel_stations or not sel_ads),
        )
    with run_cols[1]:
        stop_btn = st.button("Stop selected stations", use_container_width=True, disabled=not sel_stations)

    if st.button("Stop all monitoring", type="secondary"):
        for sid, m in list(monitors.items()):
            m.request_stop()
            db.clear_status(sid)
        monitors.clear()
        st.success("All monitors stopped.")

    if start_btn:
        for sid in sel_stations:
            if sid in monitors and monitors[sid].is_alive():
                continue
            station = db.get_station(sid)
            ad_rows = [db.get_ad(aid) for aid in sel_ads]
            m = StationMonitor(
                station, ad_rows, db, sensitivity=int(sensitivity),
                clips_dir=CLIPS_DIR, log_file=LOG_FILE,
            )
            m.start()
            monitors[sid] = m
            db.set_status(sid, 1, 0, 0, datetime.now(timezone.utc).isoformat())
        st.success("Monitoring started for %d station(s)." % len(sel_stations))

    if stop_btn:
        for sid in sel_stations:
            m = monitors.pop(sid, None)
            if m:
                m.request_stop()
            db.clear_status(sid)
        st.success("Stopped %d station(s)." % len(sel_stations))

    any_running = any(m.is_alive() for m in monitors.values())
    active_stations = [
        s for s in stations
        if monitors.get(int(s["id"])) and monitors[int(s["id"])].is_alive()
    ]

    st.subheader("Live stream and fingerprint check")
    if active_stations:
        live_station = st.selectbox(
            "Station to listen to and inspect",
            options=[int(s["id"]) for s in active_stations],
            format_func=lambda x: _station_label(db.get_station(x)),
            key="live_monitor_station",
        )
        selected_station = db.get_station(live_station)
        st.audio(selected_station["stream_url"])
        st.caption(
            "Browser playback connects to the station stream separately; "
            "fingerprint checks use the monitor's own rolling audio buffer."
        )
    else:
        live_station = None
        st.info("Start monitoring a station to listen and inspect its checks.")

    @st.fragment(run_every="3s" if any_running else None)
    def render_live_monitor():
        st.subheader("Live status")
        status_rows = []
        for station_row in stations:
            sid = int(station_row["id"])
            monitor = monitors.get(sid)
            status = db.get_status(sid)
            alive = monitor is not None and monitor.is_alive()
            connected = alive and bool(status["connected"]) if status else False
            check = monitor.get_latest_check() if monitor else None
            configured_ads = (
                ", ".join(ad["name"] for ad in monitor.ads)
                if monitor else "-"
            )
            status_rows.append({
                "Station": station_row["name"],
                "Stream URL": station_row["stream_url"],
                "Running": "Yes" if alive else "No",
                "Connected": "Yes" if connected else "No",
                "Ads to look for": configured_ads,
                "Sensitivity (active)": (
                    monitor.matcher.sensitivity if monitor else "-"
                ),
                "Seconds processed": round(
                    float(status["seconds_processed"]) if status else 0.0, 1
                ),
                "Last check (UTC)": (
                    check["checked_at_utc"] if check else
                    (status["last_check_utc"] or "-") if status else "-"
                ),
                "Audio window (s)": (
                    round(check["buffer_seconds"], 1) if check else "-"
                ),
                "Fingerprint hashes": (
                    check["fingerprint_hash_count"] if check else "-"
                ),
                "Candidate ads": (
                    check["candidate_count"] if check else "-"
                ),
            })
        if status_rows:
            st.dataframe(pd.DataFrame(status_rows), use_container_width=True, hide_index=True)
        else:
            st.info("No stations registered.")

        st.subheader("Station details")
        if not stations:
            st.info("Add a station to see its monitoring details.")
        for station_row in stations:
            sid = int(station_row["id"])
            monitor = monitors.get(sid)
            status = db.get_status(sid)
            alive = monitor is not None and monitor.is_alive()
            connected = alive and bool(status["connected"]) if status else False
            state_label = "Running" if alive else "Stopped"
            connection_label = "Connected" if connected else "Disconnected"
            with st.expander(
                "%s — %s / %s" % (
                    station_row["name"], state_label, connection_label
                ),
                expanded=(sid == live_station),
            ):
                st.write("**Stream URL:** %s" % station_row["stream_url"])
                if monitor:
                    configured_ads = [ad["name"] for ad in monitor.ads]
                    st.write(
                        "**Ads to look for:** %s"
                        % (", ".join(configured_ads) if configured_ads else "None")
                    )
                    st.write(
                        "**Sensitivity active:** %d minimum matched hashes"
                        % monitor.matcher.sensitivity
                    )
                else:
                    st.write("**Ads to look for:** Not currently monitored")
                    st.write("**Sensitivity active:** Not currently monitored")

                if status:
                    st.write(
                        "**Total audio processed:** %.1f seconds"
                        % float(status["seconds_processed"])
                    )
                    st.write(
                        "**Last check (UTC):** %s"
                        % (status["last_check_utc"] or "Not checked yet")
                    )

                check = monitor.get_latest_check() if monitor else None
                if not check:
                    st.info("No fingerprint check is available yet.")
                    continue

                metrics = st.columns(4)
                metrics[0].metric(
                    "Audio window", "%.1f s" % check["buffer_seconds"]
                )
                metrics[1].metric(
                    "Fingerprint hashes",
                    format(check["fingerprint_hash_count"], ","),
                )
                metrics[2].metric("Candidate ads", check["candidate_count"])
                metrics[3].metric("Sensitivity", check["sensitivity"])

                if check["candidates"]:
                    candidate_rows = [{
                        "Ad": candidate["ad_name"],
                        "Reference hashes": candidate["reference_hashes"],
                        "Matched hashes": candidate["matched_hashes"],
                        "Confidence": round(candidate["confidence"], 3),
                        "Offset (s)": round(candidate["offset_seconds"], 2),
                        "Threshold": (
                            "Met" if candidate["threshold_met"] else "Not met"
                        ),
                    } for candidate in check["candidates"]]
                    st.dataframe(
                        pd.DataFrame(candidate_rows),
                        use_container_width=True,
                        hide_index=True,
                    )
                else:
                    st.info("No ad candidates matched this station's latest audio window.")

        st.subheader("Latest fingerprint check")
        if live_station is not None:
            monitor = monitors.get(live_station)
            check = monitor.get_latest_check() if monitor else None
            if check is None:
                st.info("Waiting for the first fingerprint check.")
            else:
                details = st.columns(4)
                details[0].metric("Audio window", "%.1f s" % check["buffer_seconds"])
                details[1].metric(
                    "Fingerprint hashes",
                    format(check["fingerprint_hash_count"], ","),
                )
                details[2].metric("Candidate ads", check["candidate_count"])
                details[3].metric("Sensitivity", check["sensitivity"])
                st.caption(
                    "Last checked (UTC): %s" % check["checked_at_utc"]
                )

                candidates = check["candidates"]
                if candidates:
                    candidate_rows = [{
                        "Ad": candidate["ad_name"],
                        "Reference hashes": candidate["reference_hashes"],
                        "Matched hashes": candidate["matched_hashes"],
                        "Confidence": round(candidate["confidence"], 3),
                        "Offset (s)": round(candidate["offset_seconds"], 2),
                        "Threshold": (
                            "Met" if candidate["threshold_met"] else "Not met"
                        ),
                    } for candidate in candidates]
                    st.dataframe(
                        pd.DataFrame(candidate_rows),
                        use_container_width=True,
                        hide_index=True,
                    )
                    if check["candidate_count"] > len(candidates):
                        st.caption(
                            "Showing the top %d of %d candidate ads."
                            % (len(candidates), check["candidate_count"])
                        )
                else:
                    st.info("No registered ad fingerprints matched this audio window.")

        st.subheader("Live detections (latest 50)")
        recent = db.get_detections(limit=50)
        if recent:
            rows = []
            for detection in recent:
                local = utc_to_local(detection["detected_at_utc"])
                rows.append({
                    "id": detection["id"],
                    "Station": detection["station_name"],
                    "Ad": detection["ad_name"],
                    "Detected (local)": local.strftime("%Y-%m-%d %H:%M:%S"),
                    "Confidence": round(float(detection["confidence"]), 3),
                    "Matched hashes": detection["matched_hash_count"],
                    "Clip": (
                        os.path.basename(detection["clip_path"])
                        if detection["clip_path"] else ""
                    ),
                })
            st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
            play_opts = [
                detection for detection in recent
                if detection["clip_path"] and os.path.exists(detection["clip_path"])
            ]
            if play_opts:
                sel_play = st.selectbox(
                    "Play clip for detection",
                    options=[None] + [detection["id"] for detection in play_opts],
                    format_func=lambda x: "Choose a detection" if x is None else (
                        "#%d %s on %s" % (
                            x,
                            next(d["ad_name"] for d in play_opts if d["id"] == x),
                            next(d["station_name"] for d in play_opts if d["id"] == x),
                        )
                    ),
                )
                if st.button(
                    "Play selected clip",
                    use_container_width=True,
                    disabled=(sel_play is None),
                ):
                    path = next(
                        d["clip_path"] for d in play_opts if d["id"] == sel_play
                    )
                    st.audio(path)
        else:
            st.info("No detections yet.")

    render_live_monitor()


# ============================================================== 4. DETECTIONS
elif page == "Detections":
    st.header("4. Detections")
    st.write(
        "Search, filter and export detection history. Detection times are stored "
        "in UTC and shown in local time (Ethiopia, Africa/Addis_Ababa, UTC+3)."
    )

    stations = db.get_stations()
    ads = db.get_ads()

    f1, f2, f3, f4 = st.columns([2, 2, 1, 1])
    with f1:
        f_station = st.selectbox(
            "Station",
            options=[None] + [s["id"] for s in stations],
            format_func=lambda x: "All stations" if x is None else _station_label(db.get_station(x)),
        )
    with f2:
        f_ad = st.selectbox(
            "Ad",
            options=[None] + [a["id"] for a in ads],
            format_func=lambda x: "All ads" if x is None else _ad_label(db.get_ad(x)),
        )
    with f3:
        f_from = st.date_input("From", value=None)
    with f4:
        f_to = st.date_input("To", value=None)

    detections = db.get_detections(
        station_id=f_station, ad_id=f_ad,
        date_from=(f_from.isoformat() if f_from else None),
        date_to=(f_to.isoformat() if f_to else None),
        limit=1000,
    )

    st.write("%d detection(s) found." % len(detections))
    if detections:
        rows = []
        for r in detections:
            local = utc_to_local(r["detected_at_utc"])
            rows.append({
                "id": r["id"],
                "Station": r["station_name"],
                "Ad": r["ad_name"],
                "Detected (UTC)": r["detected_at_utc"],
                "Detected (local)": local.strftime("%Y-%m-%d %H:%M:%S"),
                "Confidence": round(float(r["confidence"]), 3),
                "Matched hashes": r["matched_hash_count"],
                "Clip": r["clip_path"] or "",
            })
        df = pd.DataFrame(rows)
        st.dataframe(df.drop(columns=["id", "Clip"]), use_container_width=True, hide_index=True)

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["id", "station", "ad", "detected_utc", "detected_local",
                         "confidence", "matched_hash_count", "clip_path"])
        for r in detections:
            local = utc_to_local(r["detected_at_utc"])
            writer.writerow([
                r["id"], r["station_name"], r["ad_name"],
                r["detected_at_utc"], local.strftime("%Y-%m-%d %H:%M:%S"),
                round(float(r["confidence"]), 3), r["matched_hash_count"],
                r["clip_path"] or "",
            ])
        st.download_button(
            "Export to CSV",
            data=buf.getvalue(),
            file_name="detections.csv",
            mime="text/csv",
            use_container_width=True,
        )

        st.subheader("Play detection clip")
        play_opts = [r for r in detections if r["clip_path"] and os.path.exists(r["clip_path"])]
        if play_opts:
            sel_play = st.selectbox(
                "Detection",
                options=[None] + [r["id"] for r in play_opts],
                format_func=lambda x: "Choose a detection" if x is None else (
                    "#%d %s on %s" % (
                        x,
                        next(r["ad_name"] for r in play_opts if r["id"] == x),
                        next(r["station_name"] for r in play_opts if r["id"] == x),
                    )
                ),
            )
            if st.button("Play clip", use_container_width=True, disabled=(sel_play is None)):
                path = next(r["clip_path"] for r in play_opts if r["id"] == sel_play)
                st.audio(path)
        else:
            st.info("No clips available for the filtered detections.")

    st.divider()
    st.subheader("Stream gaps (disconnects / reconnects)")
    st.caption("Gaps are logged but never treated as 'ad missing'.")
    gaps = db.get_stream_gaps(limit=100)
    if gaps:
        grows = []
        for g in gaps:
            grows.append({
                "Station": g["station_name"],
                "Gap start (UTC)": g["gap_start_utc"],
                "Gap end (UTC)": g["gap_end_utc"] or "-",
                "Duration (s)": round(float(g["duration_seconds"]) if g["duration_seconds"] else 0, 1),
                "Reason": g["reason"],
            })
        st.dataframe(pd.DataFrame(grows), use_container_width=True, hide_index=True)
    else:
        st.info("No stream gaps logged.")


# --------------------------------------------------------------------------- helpers
