"""Shazam-style audio fingerprinting.

Resamples to 8 kHz mono, computes an STFT spectrogram, finds local maxima
(peaks) in the time-frequency plane, and hashes anchor/target peak pairs.
No third-party fingerprinting library is used; decoding is done by ffmpeg via
subprocess.
"""

import bisect
import subprocess
from collections import defaultdict

import numpy as np
from scipy import signal
from scipy.ndimage import maximum_filter

# ------------------------------------------------------------------ constants
SAMPLE_RATE = 8000          # Hz, mono
N_FFT = 1024                # STFT window size (samples)
HOP = 256                   # STFT hop size (samples) -> 32 ms per frame
FRAME_SEC = HOP / SAMPLE_RATE   # 0.032 s

MAX_DT_FRAMES_HARD = 255    # time delta must fit in 8 bits
N_FREQ_BINS = N_FFT // 2    # 512 frequency bins (0..511), 9 bits each
FREQ_BITS = 9
DT_BITS = 8

# Target zone: pair an anchor with peaks 0..5 seconds ahead.
MAX_DT_SECONDS = 5.0
# Frequency band around the anchor frequency for target peaks (bins).
FREQ_BAND_BINS = 6
# Max number of target peaks paired with a single anchor.
TARGETS_PER_ANCHOR = 6

# Peak picking.
PEAK_FILTER_SIZE = 5        # maximum filter size (freq, time)
PEAK_THRESHOLD_REL = 0.20   # keep peaks above 20% of the max magnitude
# Budget of strongest peaks kept per second of audio (bounds hash count and CPU).
PEAKS_PER_SECOND = 40


def pack_hash(f1, f2, dt):
    """Pack (freq_anchor, freq_target, time_delta_frames) into one int."""
    return (int(f1) << (FREQ_BITS + DT_BITS)) | (int(f2) << DT_BITS) | int(dt)


def unpack_hash(h):
    """Inverse of pack_hash. Returns (f1, f2, dt)."""
    h = int(h)
    dt_mask = (1 << DT_BITS) - 1
    freq_mask = (1 << FREQ_BITS) - 1
    dt = h & dt_mask
    f2 = (h >> DT_BITS) & freq_mask
    f1 = (h >> (DT_BITS + FREQ_BITS)) & freq_mask
    return f1, f2, dt


# ------------------------------------------------------------------ decoding
def read_audio_file(path):
    """Decode any ffmpeg-supported file to mono float64 PCM at 8000 Hz.

    Returns (samples, sample_rate).
    """
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error",
        "-analyzeduration", "10M", "-probesize", "10M",
        "-i", path,
        "-f", "s16le", "-acodec", "pcm_s16le",
        "-ar", str(SAMPLE_RATE), "-ac", "1", "-",
    ]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            "ffmpeg failed to decode '%s' (exit %d): %s"
            % (path, proc.returncode, err or "(no ffmpeg error output)")
        )
    samples = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float64)
    return samples, SAMPLE_RATE


# ------------------------------------------------------------------ spectrogram
def spectrogram(samples, sr=SAMPLE_RATE, n_fft=N_FFT, hop=HOP):
    """Magnitude STFT. Returns freqs, times, magnitude (freq_bins x n_frames)."""
    f, t, Z = signal.stft(
        samples, fs=sr, nperseg=n_fft, noverlap=n_fft - hop,
        boundary=None, padded=False,
    )
    return f, t, np.abs(Z)


def find_peaks(mag, threshold_rel=PEAK_THRESHOLD_REL,
               filter_size=PEAK_FILTER_SIZE):
    """Local maxima in the time-frequency plane above an amplitude threshold."""
    if mag.size == 0:
        return []
    filtered = maximum_filter(
        mag, size=filter_size, mode="constant", cval=0.0
    )
    is_peak = (mag == filtered)
    abs_thresh = threshold_rel * mag.max() if mag.max() > 0 else 0.0
    is_peak &= mag > abs_thresh
    freq_bins, time_frames = np.nonzero(is_peak)
    return list(zip(freq_bins.tolist(), time_frames.tolist()))


# ------------------------------------------------------------------ hashing
def compute_hashes(samples, sr=SAMPLE_RATE, n_fft=N_FFT, hop=HOP,
                   threshold_rel=PEAK_THRESHOLD_REL, filter_size=PEAK_FILTER_SIZE,
                   max_dt_seconds=MAX_DT_SECONDS, targets_per_anchor=TARGETS_PER_ANCHOR):
    """Fingerprint audio samples -> list of (hash_int, anchor_offset_frame)."""
    _, _, mag = spectrogram(samples, sr, n_fft, hop)
    peaks = find_peaks(mag, threshold_rel=threshold_rel, filter_size=filter_size)
    if not peaks:
        return []

    # Keep only the strongest peaks up to a per-second budget. This bounds the
    # hash count and CPU while preserving the strong, reliable tonal peaks that
    # make fingerprinting robust.
    duration_sec = mag.shape[1] * hop / sr
    peak_budget = max(1, int(PEAKS_PER_SECOND * duration_sec))
    if len(peaks) > peak_budget:
        pvals = np.array([mag[f, t] for f, t in peaks])
        keep = np.argsort(pvals)[::-1][:peak_budget]
        peaks = [peaks[i] for i in keep]

    peaks.sort(key=lambda p: (p[1], p[0]))  # sort by time, then freq

    n_frames = mag.shape[1]
    max_dt_frames = int(max_dt_seconds * sr / hop)
    max_dt_frames = min(max(max_dt_frames, 1), MAX_DT_FRAMES_HARD)

    # Index peaks by time frame for fast target-zone lookup.
    by_time = defaultdict(list)
    for fb, tf in peaks:
        by_time[tf].append(fb)
    peak_times = sorted(by_time)

    hashes = []
    for f1, t1 in peaks:
        targets = []
        # Only inspect time frames that actually contain peaks and lie in the
        # target zone (t1, t1 + max_dt_frames]. Take targets in order of
        # increasing time delta and stop once we have enough for this anchor.
        lo = bisect.bisect_right(peak_times, t1)
        hi = bisect.bisect_right(peak_times, t1 + max_dt_frames)
        for t2 in peak_times[lo:hi]:
            dt = t2 - t1
            for f2 in by_time[t2]:
                # Limited frequency range around the anchor frequency.
                if abs(f2 - f1) <= FREQ_BAND_BINS:
                    targets.append((f2, dt))
                    if len(targets) >= targets_per_anchor:
                        break
            if len(targets) >= targets_per_anchor:
                break
        # Prefer targets close in time, then close in frequency.
        targets.sort(key=lambda x: (x[1], abs(x[0] - f1)))
        for f2, dt in targets:
            if f1 >= N_FREQ_BINS or f2 >= N_FREQ_BINS:
                continue
            hashes.append((pack_hash(f1, f2, dt), t1))
    return hashes


def fingerprint_samples(samples, **kwargs):
    return compute_hashes(samples, **kwargs)


def fingerprint_file(path):
    """Fingerprint an audio file. Returns (hashes, duration_seconds, sr)."""
    samples, sr = read_audio_file(path)
    duration = len(samples) / sr
    hashes = compute_hashes(samples)
    return hashes, duration, sr
