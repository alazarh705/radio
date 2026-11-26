"""Live matching: look up buffer hashes in the database and build an
offset-difference histogram per candidate ad. A detection occurs when the
largest histogram bin reaches the sensitivity threshold.
"""

from collections import Counter, defaultdict

from fingerprint import SAMPLE_RATE, HOP

FRAME_SEC = HOP / SAMPLE_RATE  # seconds per spectrogram frame


class MatchResult:
    __slots__ = ("ad_id", "matched_count", "offset_diff_frames",
                 "confidence", "offset_diff_seconds")

    def __init__(self, ad_id, matched_count, offset_diff_frames,
                 confidence, total_hashes):
        self.ad_id = int(ad_id)
        self.matched_count = int(matched_count)
        self.offset_diff_frames = int(offset_diff_frames)
        self.confidence = float(confidence)
        self.offset_diff_seconds = self.offset_diff_frames * FRAME_SEC


class Matcher:
    def __init__(self, db, sensitivity=15, sample_rate=SAMPLE_RATE, hop=HOP):
        self.db = db
        self.sensitivity = int(sensitivity)
        self.sample_rate = sample_rate
        self.hop = hop
        # hash_value -> list of (ad_id, offset_frames)
        self.hash_map = {}
        # ad_id -> total number of hashes for that ad (for confidence)
        self.ad_hash_count = {}
        self.refresh()

    def refresh(self):
        """Reload the hash index from SQLite (picks up newly added ads)."""
        self.hash_map = self.db.get_all_hashes()
        self.ad_hash_count = {}
        for row in self.db.get_ads():
            self.ad_hash_count[int(row["id"])] = int(row["hash_count"])

    def match(self, buffer_hashes):
        """buffer_hashes: list of (hash_value, offset_frame).

        Returns a list of MatchResult sorted by matched count descending.
        """
        per_ad = defaultdict(Counter)
        for h_val, off_buf in buffer_hashes:
            for ad_id, off_db in self.hash_map.get(int(h_val), []):
                diff = int(off_db) - int(off_buf)
                per_ad[ad_id][diff] += 1

        results = []
        for ad_id, counter in per_ad.items():
            if not counter:
                continue
            diff, count = counter.most_common(1)[0]
            total = self.ad_hash_count.get(ad_id, 1)
            confidence = min(1.0, count / max(1, total))
            results.append(
                MatchResult(ad_id, count, diff, confidence, total)
            )
        results.sort(key=lambda r: r.matched_count, reverse=True)
        return results

    def is_detection(self, matched_count):
        return matched_count >= self.sensitivity
