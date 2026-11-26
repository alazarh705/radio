"""Self-contained test for the radio ad monitoring tool.

No internet required. It:
  1. Generates a 120 s test audio file with a distinctive 15 s "ad" segment
     at 90-105 s.
  2. Serves it as a looping ffmpeg HTTP stream (localhost).
  3. Records 3 minutes from that stream URL.
  4. Fingerprints the 90-105 s piece as a fake ad.
  5. Runs the matcher over the full recording with a rolling 60 s buffer and
     confirms the ad is detected starting at about the 90 second mark.
  6. Confirms a 15 s piece from a *different* recording produces no match.
  7. Robustness: halves the ad volume, re-encodes as 64 kbps mp3, and confirms
     it is still detected.

Run:  python test_radio_monitor.py
"""

import os
import sys
import socket
import subprocess
import tempfile
import time

import numpy as np
from scipy.io import wavfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from db import Database
from fingerprint import SAMPLE_RATE, HOP, compute_hashes
from matcher import Matcher

SR = SAMPLE_RATE
HOP_FRAME = HOP
FRAME_SEC = HOP_FRAME / SR


# ------------------------------------------------------------------ audio gen
def gen_audio(duration_sec, seed, ad_start=None, ad_dur=15.0):
    """Deterministic audio whose tonal content varies with `seed` so different
    seeds sound different (important for the negative-control test)."""
    rng = np.random.RandomState(seed)
    n = int(duration_sec * SR)
    t = np.arange(n) / SR
    base_freq = 200 + (seed % 17) * 30
    chirp = 10 + (seed % 5) * 5
    audio = 0.08 * rng.randn(n)
    audio += 0.25 * np.sin(2 * np.pi * base_freq * t)
    audio += 0.15 * np.sin(2 * np.pi * (base_freq + 100 + chirp * t) * t)
    audio = audio / np.max(np.abs(audio)) * 0.6

    if ad_start is not None:
        i0 = int(ad_start * SR)
        i1 = int((ad_start + ad_dur) * SR)
        seg_t = np.arange(i1 - i0) / SR
        ad = 0.7 * np.sin(2 * np.pi * 700 * seg_t) + 0.5 * np.sin(
            2 * np.pi * 1400 * seg_t
        )
        ad *= 0.5 + 0.5 * np.sin(2 * np.pi * 4 * seg_t)  # amplitude modulation
        audio[i0:i1] = ad
        audio = audio / np.max(np.abs(audio)) * 0.9
    return audio


def write_wav(path, audio):
    pcm = np.clip(audio, -1.0, 1.0)
    wavfile.write(path, SR, (pcm * 32767).astype(np.int16))


def decode_to_samples(path):
    """Decode any ffmpeg file to float64 mono 8 kHz PCM (same as fingerprint)."""
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error", "-i", path,
        "-f", "s16le", "-acodec", "pcm_s16le",
        "-ar", str(SR), "-ac", "1", "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=True)
    return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float64)


def find_free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_stream_server(source_wav, port):
    """ffmpeg HTTP server looping source_wav forever."""
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error",
        "-stream_loop", "-1", "-i", source_wav,
        "-f", "mp3", "-listen", "1", "-b:a", "128k",
        "http://127.0.0.1:%d/" % port,
    ]
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def record_stream(url, duration_sec, out_raw):
    """Record `duration_sec` from the stream URL into raw s16le 8 kHz mono."""
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error",
        "-reconnect", "1", "-reconnect_on_network_error", "1",
        "-reconnect_delay_max", "5",
        "-t", str(duration_sec), "-i", url,
        "-f", "s16le", "-acodec", "pcm_s16le",
        "-ar", str(SR), "-ac", "1", "-",
    ]
    with open(out_raw, "wb") as fh:
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.DEVNULL)
        proc.wait(timeout=duration_sec + 60)


# ------------------------------------------------------- rolling-match sim
def simulate_monitoring(samples, matcher, sensitivity, buffer_sec=60,
                        interval_sec=5.0, max_now_sec=None):
    """Mimic the monitor: every `interval_sec` seconds, fingerprint the rolling
    `buffer_sec` buffer and match. Returns list of
    (detected_start_sec, ad_id, matched_count, confidence)."""
    matcher.sensitivity = sensitivity
    n = len(samples)
    buf_len = int(buffer_sec * SR)
    detections = []
    now = interval_sec
    limit = n / SR if max_now_sec is None else min(max_now_sec, n / SR)
    while now <= limit + 1e-6:
        end = int(now * SR)
        start = max(0, end - buf_len)
        buf = samples[start:end]
        if len(buf) < SR:
            now += interval_sec
            continue
        hashes = compute_hashes(buf)
        for r in matcher.match(hashes):
            if r.matched_count < sensitivity:
                continue
            det_start = now - (len(buf) / SR) - r.offset_diff_seconds
            detections.append((det_start, r.ad_id, r.matched_count, r.confidence))
        now += interval_sec
    return detections


def first_detection(detections, ad_id, lo=0.0, hi=1e9):
    cand = [d for d in detections if d[1] == ad_id and lo <= d[0] <= hi]
    cand.sort()
    return cand[0] if cand else None


def best_detection(detections, ad_id):
    """Detection with the highest matched-hash count (ties: earliest start)."""
    cand = [d for d in detections if d[1] == ad_id]
    if not cand:
        return None
    return max(cand, key=lambda d: (d[2], -d[0]))


def main():
    tmp = tempfile.mkdtemp(prefix="radiotest_")
    print("work dir:", tmp)

    source_wav = os.path.join(tmp, "source.wav")
    # 120 s audio with a distinctive ad segment at 90-105 s (unique in file).
    write_wav(source_wav, gen_audio(120, seed=1, ad_start=90, ad_dur=15.0))

    port = find_free_port()
    url = "http://127.0.0.1:%d/" % port
    server = start_stream_server(source_wav, port)
    time.sleep(1.5)

    try:
        rec_raw = os.path.join(tmp, "recording.raw")
        print("recording 3 minutes from %s ..." % url)
        record_stream(url, 180, rec_raw)
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except Exception:
            server.kill()

    with open(rec_raw, "rb") as fh:
        raw_bytes = fh.read()
    samples = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float64)
    print("recording length: %.1f s (%d bytes)" % (len(samples) / SR, len(raw_bytes)))

    db_path = os.path.join(tmp, "test.db")
    db = Database(db_path)
    matcher = Matcher(db, sensitivity=12)

    # ---- 4. Fingerprint the 90-105 s piece as the fake ad ------------------
    ad_piece = samples[90 * SR:105 * SR]
    ad_hashes = compute_hashes(ad_piece)
    ad_id = db.add_ad("Fake Ad 90-105s", 15.0, len(ad_hashes),
                      source_file="recording 90-105s")
    db.add_ad_hashes(ad_id, ad_hashes)
    matcher.refresh()
    print("ad hashes: %d" % len(ad_hashes))

    # ---- 5. Match over the full recording; expect detection ~90 s ---------
    dets = simulate_monitoring(samples, matcher, 12, max_now_sec=120)
    first = first_detection(dets, ad_id)
    print("detections for the ad (start, count, conf):")
    for d in sorted([x for x in dets if x[1] == ad_id])[:6]:
        print("   start=%.2f s  count=%d  conf=%.3f" % (d[0], d[2], d[3]))

    assert first is not None, "FAIL: the ad was not detected at all"
    best = best_detection(dets, ad_id)
    assert best is not None and abs(best[0] - 90.0) < 6.0, (
        "FAIL: best ad detection at %.1f s, expected ~90 s" % best[0]
    )
    print("PASS: ad detected starting at %.1f s (best-score estimate %.1f s, expected ~90 s)"
          % (first[0], best[0]))

    # ---- 6. Negative control: different recording -> no match --------------
    rec2 = gen_audio(60, seed=999)  # genuinely different audio
    ad2_piece = rec2[10 * SR:25 * SR]  # 15 s piece from a different recording
    ad2_hashes = compute_hashes(ad2_piece)
    ad2_id = db.add_ad("Different recording piece", 15.0, len(ad2_hashes))
    db.add_ad_hashes(ad2_id, ad2_hashes)
    matcher.refresh()

    dets2 = simulate_monitoring(samples, matcher, 12, max_now_sec=120)
    bad = [d for d in dets2 if d[1] == ad2_id]
    print("detections for the different-recording piece: %d" % len(bad))
    assert not bad, "FAIL: false positive on different recording"
    print("PASS: different recording produced no match")

    # ---- 7. Robustness: half volume + 64 kbps mp3 -> still detected --------
    rob_piece = ad_piece * 0.5
    rob_wav = os.path.join(tmp, "rob.wav")
    rob_mp3 = os.path.join(tmp, "rob.mp3")
    write_wav(rob_wav, rob_piece)
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", rob_wav,
         "-codec:a", "libmp3lame", "-b:a", "64k", "-y", rob_mp3],
        check=True, capture_output=True,
    )
    rob_decoded = decode_to_samples(rob_mp3)
    rob_hashes = compute_hashes(rob_decoded)
    rob_id = db.add_ad(
        "Robustness ad (half volume, 64 kbps mp3)", 15.0, len(rob_hashes),
    )
    db.add_ad_hashes(rob_id, rob_hashes)
    matcher.refresh()

    dets3 = simulate_monitoring(samples, matcher, 12, max_now_sec=120)
    rob_first = first_detection(dets3, rob_id)
    print("robustness detections:")
    for d in sorted([x for x in dets3 if x[1] == rob_id])[:6]:
        print("   start=%.2f s  count=%d  conf=%.3f" % (d[0], d[2], d[3]))

    assert rob_first is not None, "FAIL: robustness ad not detected"
    rob_best = best_detection(dets3, rob_id)
    assert rob_best is not None and abs(rob_best[0] - 90.0) < 6.0, (
        "FAIL: robustness ad best detection at %.1f s, expected ~90 s" % rob_best[0]
    )
    print("PASS: half-volume 64 kbps mp3 ad still detected at %.1f s (best-score estimate %.1f s)"
          % (rob_first[0], rob_best[0]))

    print("\nALL TESTS PASSED")


if __name__ == "__main__":
    main()
