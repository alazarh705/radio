"""Stream reading, rolling buffer, live matching and automatic reconnect.

Each StationMonitor runs as a daemon thread. It feeds ffmpeg-decoded PCM audio
into a rolling 60-second buffer, re-fingerprints the buffer every 5 seconds,
looks up hashes in SQLite, and records detections + evidence clips.
"""

import os
import queue
import subprocess
import threading
import time
from datetime import datetime, timezone

import numpy as np

from fingerprint import SAMPLE_RATE, compute_hashes
from matcher import Matcher

BUFFER_SECONDS = 60
MATCH_INTERVAL = 5.0
CHUNK_SAMPLES = 4096            # ~0.5 s of audio per read
CHUNK_BYTES = CHUNK_SAMPLES * 2  # 16-bit = 2 bytes/sample

# Evidence clip: ~10 s before the ad start and ~20 s after (~30 s total).
CLIP_SECONDS_BEFORE = 10.0
CLIP_SECONDS_AFTER = 20.0
MAX_DIAGNOSTIC_MATCHES = 10


class StationMonitor(threading.Thread):
    def __init__(self, station, ads, db, sensitivity=15,
                 clips_dir="clips", log_file="monitor.log"):
        super().__init__(daemon=True)
        self.station = station            # sqlite Row
        self.ads = ads                    # list of sqlite Row
        self.db = db
        self.clips_dir = clips_dir
        self.log_file = log_file

        self.stop = threading.Event()
        self.connected = False
        self.seconds_processed = 0.0
        self.last_check_utc = None
        self.last_match_time = 0.0
        self.ffmpeg_proc = None
        self._lock = threading.Lock()
        self._check_lock = threading.Lock()
        self.latest_check = None

        self.buffer_samples = np.zeros(0, dtype=np.float64)
        # det_id -> {"target_end", "chunks": [bytes], "path", "start_utc"}
        self.pending_clips = {}

        self.matcher = Matcher(db, sensitivity=sensitivity)
        self.matcher.refresh()

        self._gap_start = None
        self._gap_reason = None

    # ------------------------------------------------------------------ logging
    def log(self, msg):
        line = "[%s] [%s] %s\n" % (
            datetime.now(timezone.utc).isoformat(), self.station["name"], msg
        )
        with open(self.log_file, "a", encoding="utf-8") as fh:
            fh.write(line)
        print(line, end="")

    # ------------------------------------------------------------------ thread
    def run(self):
        backoff = 1.0
        while not self.stop.is_set():
            try:
                self._run_stream()
            except Exception as exc:  # pragma: no cover - defensive
                self.log("stream loop error: %s" % exc)
            if self.stop.is_set():
                break
            self._mark_disconnected()
            wait = min(backoff, 60.0)
            self.log("disconnected; reconnecting in %.1fs (backoff)" % wait)
            if self.stop.wait(wait):
                break
            backoff = min(backoff * 2, 60.0)

    def _run_stream(self):
        url = self.station["stream_url"]
        self.log("connecting to %s" % url)
        cmd = [
            "ffmpeg", "-nostdin", "-v", "error",
            "-reconnect", "1",
            "-reconnect_on_network_error", "1",
            "-reconnect_on_http_error", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "30",
            "-i", url,
            "-f", "s16le", "-acodec", "pcm_s16le",
            "-ar", str(SAMPLE_RATE), "-ac", "1",
            "-",
        ]
        self.ffmpeg_proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )

        q = queue.Queue()
        reader_done = threading.Event()

        def reader():
            try:
                while True:
                    chunk = self.ffmpeg_proc.stdout.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    q.put(chunk)
            except Exception:
                pass
            finally:
                reader_done.set()

        rt = threading.Thread(target=reader, daemon=True)
        rt.start()

        self.connected = True
        self._clear_gap()
        self._save_status()

        last_match = time.time()
        while not self.stop.is_set():
            try:
                chunk = q.get(timeout=1.0)
            except queue.Empty:
                if reader_done.is_set() and q.empty():
                    break  # stream ended
                if self.ffmpeg_proc.poll() is not None:
                    break  # ffmpeg exited
                continue  # stall while ffmpeg reconnects internally
            if not chunk:
                break
            self._ingest(chunk)
            now = time.time()
            if now - last_match >= MATCH_INTERVAL:
                self._do_matching(now)
                last_match = now

        self.connected = False
        self._save_status()
        self._finish_all_clips()
        try:
            self.ffmpeg_proc.terminate()
            self.ffmpeg_proc.wait(timeout=5)
        except Exception:
            try:
                self.ffmpeg_proc.kill()
            except Exception:
                pass
        self.ffmpeg_proc = None
        rt.join(timeout=5)

    # ----------------------------------------------------------- audio ingest
    def _ingest(self, chunk):
        samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float64)
        now = time.time()
        with self._lock:
            self.buffer_samples = np.concatenate([self.buffer_samples, samples])
            max_samples = BUFFER_SECONDS * SAMPLE_RATE
            if len(self.buffer_samples) > max_samples:
                self.buffer_samples = self.buffer_samples[-max_samples:]
            self.seconds_processed += len(samples) / SAMPLE_RATE
            complete = []
            for det_id, pc in list(self.pending_clips.items()):
                pc["chunks"].append(chunk)
                if now >= pc["target_end"]:
                    complete.append(det_id)
            for det_id in complete:
                self._finish_clip(det_id)

    # ----------------------------------------------------------- matching
    def _do_matching(self, now):
        with self._lock:
            buf = self.buffer_samples.copy()
        if len(buf) < SAMPLE_RATE:  # need at least ~1 second
            return

        buffer_hashes = compute_hashes(buf)
        self.matcher.refresh()  # pick up newly added/removed ads
        results = self.matcher.match(buffer_hashes)

        buffer_duration = len(buf) / SAMPLE_RATE
        station_id = int(self.station["id"])
        checked_at_utc = datetime.now(timezone.utc).isoformat()
        candidates = []
        for res in results[:MAX_DIAGNOSTIC_MATCHES]:
            ad = self.db.get_ad(res.ad_id)
            if not ad:
                continue
            candidates.append({
                "ad_name": ad["name"],
                "reference_hashes": self.matcher.ad_hash_count.get(res.ad_id, 0),
                "matched_hashes": res.matched_count,
                "confidence": res.confidence,
                "offset_seconds": res.offset_diff_seconds,
                "threshold_met": self.matcher.is_detection(res.matched_count),
            })
        check_details = {
            "checked_at_utc": checked_at_utc,
            "buffer_seconds": buffer_duration,
            "fingerprint_hash_count": len(buffer_hashes),
            "sensitivity": self.matcher.sensitivity,
            "candidate_count": len(results),
            "candidates": candidates,
        }
        with self._check_lock:
            self.latest_check = check_details

        for res in results:
            if not self.matcher.is_detection(res.matched_count):
                continue
            ad = self.db.get_ad(res.ad_id)
            if not ad:
                continue

            # Estimated absolute start time of the ad:
            #   ad_start = now - buffer_duration - offset_diff_seconds
            detected_at_utc = now - buffer_duration - res.offset_diff_seconds
            detected_at_utc = max(detected_at_utc, now - buffer_duration - 60.0)

            within = float(ad["duration_seconds"]) if ad["duration_seconds"] else 15.0
            within = max(within, 5.0)
            recent = self.db.find_recent_detection(station_id, int(ad["id"]), within)

            recent_time = None
            if recent:
                recent_time = datetime.fromisoformat(recent["detected_at_utc"]).timestamp()

            earliest_ts = detected_at_utc if recent_time is None else min(
                detected_at_utc, recent_time
            )
            earliest_iso = datetime.fromtimestamp(earliest_ts, tz=timezone.utc).isoformat()

            if recent:
                det_id = int(recent["id"])
                self.db.merge_detection(
                    det_id, res.confidence, res.matched_count, earliest_iso
                )
            else:
                det_id = self.db.add_detection(
                    station_id, int(ad["id"]), earliest_iso,
                    res.confidence, res.matched_count,
                )

            self._schedule_clip(det_id, detected_at_utc, ad)
            self.log(
                "DETECTION ad=%s count=%d conf=%.2f at=%s"
                % (ad["name"], res.matched_count, res.confidence, earliest_iso)
            )

        self.last_check_utc = checked_at_utc
        self._save_status()

    def get_latest_check(self):
        with self._check_lock:
            if self.latest_check is None:
                return None
            details = self.latest_check.copy()
            details["candidates"] = [
                candidate.copy() for candidate in self.latest_check["candidates"]
            ]
            return details

    # ------------------------------------------------------------ evidence clip
    def _schedule_clip(self, det_id, detected_at_utc, ad):
        """Begin collecting a ~30s mp3 clip around the detection start.

        The part before `now` is taken from the rolling buffer; the part after
        is collected as the stream keeps arriving, until target_end.
        """
        os.makedirs(self.clips_dir, exist_ok=True)
        start_utc = detected_at_utc - CLIP_SECONDS_BEFORE
        target_end = detected_at_utc + CLIP_SECONDS_AFTER

        safe = "".join(
            c if (c.isalnum() or c in "-_ ") else "_" for c in str(ad["name"])
        )
        path = os.path.join(
            self.clips_dir,
            "det_%d_%d_%s.mp3" % (det_id, int(detected_at_utc), safe),
        )

        with self._lock:
            buf = self.buffer_samples.copy()
        now = time.time()
        buffer_duration = len(buf) / SAMPLE_RATE
        buf_start_utc = now - buffer_duration

        start_idx = int((start_utc - buf_start_utc) * SAMPLE_RATE)
        end_idx = int((now - buf_start_utc) * SAMPLE_RATE)
        start_idx = max(0, min(start_idx, len(buf)))
        end_idx = max(start_idx, min(end_idx, len(buf)))

        chunks = []
        if end_idx > start_idx:
            seed = buf[start_idx:end_idx]
            raw = np.clip(seed, -32768, 32767).astype(np.int16).tobytes()
            chunks.append(raw)

        self.pending_clips[det_id] = {
            "target_end": target_end,
            "chunks": chunks,
            "path": path,
            "start_utc": start_utc,
        }
        if now >= target_end:
            self._finish_clip(det_id)

    def _finish_clip(self, det_id):
        pc = self.pending_clips.pop(det_id, None)
        if not pc:
            return
        path = pc["path"]
        chunks = pc["chunks"]
        if not chunks:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            raw_path = path + ".raw"
            with open(raw_path, "wb") as fh:
                for c in chunks:
                    fh.write(c)
            cmd = [
                "ffmpeg", "-nostdin", "-v", "error",
                "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
                "-i", raw_path,
                "-codec:a", "libmp3lame", "-b:a", "64k", "-y", path,
            ]
            subprocess.run(cmd, capture_output=True, check=True)
            try:
                os.remove(raw_path)
            except OSError:
                pass
            self.db.conn.execute(
                "UPDATE detections SET clip_path=? WHERE id=?", (path, det_id)
            )
            self.db.conn.commit()
            self.log("clip saved %s" % path)
        except Exception as exc:  # pragma: no cover - defensive
            self.log("clip save failed: %s" % exc)

    def _finish_all_clips(self):
        for det_id in list(self.pending_clips.keys()):
            self._finish_clip(det_id)

    # ------------------------------------------------------ status / gaps
    def _mark_disconnected(self):
        self.connected = False
        if self._gap_start is None:
            self._gap_start = time.time()
            self._gap_reason = "stream disconnected"
        self._save_status()

    def _clear_gap(self):
        if self._gap_start is not None:
            gap_end = time.time()
            self.db.add_stream_gap(
                int(self.station["id"]),
                datetime.fromtimestamp(self._gap_start, tz=timezone.utc).isoformat(),
                datetime.fromtimestamp(gap_end, tz=timezone.utc).isoformat(),
                gap_end - self._gap_start,
                self._gap_reason,
            )
            self.log("stream gap logged: %.1fs (%s)" % (
                gap_end - self._gap_start, self._gap_reason
            ))
            self._gap_start = None
            self._gap_reason = None

    def _save_status(self):
        self.db.set_status(
            int(self.station["id"]),
            0 if self.stop.is_set() else 1,
            1 if self.connected else 0,
            self.seconds_processed,
            self.last_check_utc or datetime.now(timezone.utc).isoformat(),
        )

    def request_stop(self):
        self.stop.set()
