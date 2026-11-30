# Radio Ad Monitoring Tool

A local Windows web app that listens to a live radio stream, detects when a
specific ad is played (sound-based fingerprinting, language-independent - works
for Amharic or any other language), and records the exact time it was heard.

## Tech stack

- Python 3.10+
- [Streamlit] 1.37+ web UI (chosen over Flask: file uploads, tables, CSV download and
  the audio player come built-in; a Flask version would need templates, form
  handling, AJAX polling and a separate background worker)
- ffmpeg (already on PATH) - decodes streams/files to raw mono 16-bit PCM at
  8 kHz via subprocess
- numpy + scipy - spectrogram (STFT), peak finding, hashing
- SQLite - storage (no MySQL/Postgres, no dejavu; fingerprinting is implemented
  from scratch in `fingerprint.py` / `matcher.py`)

## Files

| File | Purpose |
|------|---------|
| `app.py` | Streamlit UI (4 sections: Add ad, Add station, Monitor, Detections) |
| `fingerprint.py` | STFT spectrogram, peak picking, Shazam-style hashing |
| `matcher.py` | Hash lookup + offset-difference histogram |
| `monitor.py` | ffmpeg stream reader, rolling 60s buffer, every-5s matching, reconnect, evidence clips |
| `db.py` | SQLite schema & queries |
| `requirements.txt` | Python dependencies |
| `test_radio_monitor.py` | Self-contained test (uses a local ffmpeg HTTP stream, no internet needed) |
| `radio_monitor.db` | Created automatically on first run |
| `clips/` | Saved 30 s evidence audio clips (mp3) |
| `monitor.log` | Per-station error / gap log |

## Windows setup

1. **Install ffmpeg** (if not already on PATH) and confirm it works:

   ```powershell
   ffmpeg -version
   ```

   Option A: `winget install ffmpeg` then restart the terminal.
   Option B: download a build (e.g. https://www.gyan.dev/ffmpeg/builds/),
   extract it, and add the `bin` folder to your system PATH.

2. **Install Python dependencies:**

   ```powershell
   cd "C:\Users\AlazarHailu\Desktop\new phishing project"
   python -m pip install -r requirements.txt
   ```

3. **Run the app:**

   ```powershell
   streamlit run app.py
   ```

   Streamlit opens `http://localhost:8501` in your browser.

## How to use

### 1. Add ad
Upload an ad audio file (mp3/wav/m4a/aac), give it a name (e.g. "Savings
Campaign 30s"), and click **Add ad fingerprint**. The tool decodes the file
with ffmpeg, fingerprints it, and shows the duration and number of hashes.

You can also **export** an ad's fingerprint to a `.fp` file (the tool's own
JSON format) and **import** a `.fp` file later - useful for sharing fingerprints
without re-uploading audio.

### 2. Add station
Enter the station name and stream URL (e.g.
`https://stream.zeno.fm/y91n1vtbaw5tv`) and click **Add station**. Use
**Test stream (5 seconds)** to confirm audio is received before monitoring.

### 3. Monitor
Pick one or more stations and one or more ads, set the **sensitivity** (minimum
matched hashes to declare a detection, default 15), and click **Start
monitoring**.

Each station runs in its own background daemon thread so the UI stays
responsive and several stations can be monitored at once. The live status table
shows every registered station, its stream URL, running/connection state,
configured ads, active sensitivity, processed audio duration, latest check,
and fingerprint/candidate counts. Expand a station under **Station details**
to see its full configuration and latest candidate matches.
The Monitor page includes a browser player for a selected active station and
the latest fingerprint check: rolling audio-window duration, generated hash
count, candidate ad match counts/confidence, and whether each candidate meets
the sensitivity threshold. The browser player opens its own connection to the
station stream; fingerprint checks use the monitor's separate audio buffer.
Status, fingerprint checks, and live detections refresh every 3 seconds while
monitoring without restarting the player.

### 4. Detections
Table of all detections: station, ad name, detected date/time (shown in local
time - Ethiopia is UTC+3 / Africa_Addis_Ababa), confidence score and matched
hash count. Filter by date/station/ad, export to CSV, and play the saved
evidence clip for each detection.

The **Stream gaps** table logs every disconnect/reconnect with timestamps. A
gap is never treated as "ad missing" - matching only runs while audio is
present.

## Fingerprinting method (Shazam-style)

1. Decode to 8 kHz mono PCM (ffmpeg).
2. STFT spectrogram: window 1024 samples, hop 256 (32 ms/frame).
3. Local maxima in the time-frequency plane via a maximum filter, kept above an
   amplitude threshold.
4. Each peak (anchor) is paired with up to 8 peaks in a target zone 0-5 seconds
   ahead and within a limited frequency band.
5. Hash = `(freq_anchor, freq_target, time_delta_frames)` packed into one
   integer. Stored in SQLite with the anchor time offset; index on `hash_value`.

## Live matching

- ffmpeg reads the stream continuously into a rolling 60-second buffer.
- Every 5 seconds the buffer is fingerprinted and its hashes are looked up.
- For each candidate ad, `offset_difference = db_offset - buffer_offset` is
  computed for every matching hash and a histogram is built.
- If the largest histogram bin has at least `sensitivity` matching hashes
  (default 15), it is a detection.
- Detection time = wall-clock time minus the buffer time elapsed since the
  match start point (stored in UTC, shown in local time).
- Duplicate detections for the same ad within its duration are merged, keeping
  the best confidence and earliest start.
- On detection, a ~30 s evidence clip (~10 s before, the ad, ~20 s after) is
  saved to `clips/` as mp3.

## Reliability

- Stream drops reconnect automatically (`-reconnect` options + exponential
  backoff retry loop). Disconnects/reconnects are logged with timestamps.
- Errors are logged to `monitor.log`.
- Monitoring runs in background threads; the Streamlit UI stays responsive.

## Tuning sensitivity

The sensitivity setting is the minimum number of matching hashes that must fall
in the same offset-difference histogram bin to declare a detection (default
15).

- **Missing ads (too few detections):** lower sensitivity (e.g. 8-12). This
  helps with quiet ads, heavy compression or noisy streams, but raises the
  false-detection risk.
- **False detections (ads detected that weren't played):** raise sensitivity
  (e.g. 20-30). This requires more hash agreement, which random noise is
  unlikely to produce.

A good way to tune: add a known ad, play it through the stream, and check the
"Matched hashes" value of the real detection. Set sensitivity a bit below that
value. Check the Detections page and `monitor.log` to confirm no spurious
detections appear during silence/music-only periods.

## Running the self-contained test

The test creates a local ffmpeg HTTP stream (no internet required), records 3
minutes, uses a 15 s piece from the middle as a fake ad, and verifies:

1. The ad is detected at about the 90-second mark.
2. A 15 s piece from a different recording produces no match.
3. The ad at half volume, re-encoded as 64 kbps mp3, is still detected.

```powershell
python test_radio_monitor.py
```

[Streamlit]: https://streamlit.io
