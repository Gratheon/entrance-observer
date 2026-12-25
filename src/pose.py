"""Bee pose estimation and head-to-head contact detection on top of the bee detector."""
import os

import numpy as np

WEIGHTS_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "weights", "beepose.pt"))
HEAD, THORAX, ABDOMEN = 0, 1, 2
SKELETON = [(0, 1), (1, 2), (0, 3), (0, 4), (1, 5), (1, 6), (1, 7), (1, 8), (1, 9), (1, 10), (1, 11), (1, 12)]
MIN_KEYPOINT_CONFIDENCE = 0.3


class PoseEstimator:
    """Loads lazily, so a device with pose disabled spends no memory on it."""

    def __init__(self, weights_path=WEIGHTS_PATH):
        self.weights_path = weights_path
        self.model = None

    def _load(self):
        import torch

        from beepose_net import BeePoseNet

        if torch.cuda.is_available():
            self.device = "cuda"
        elif torch.backends.mps.is_available():
            self.device = "mps"
        else:
            self.device = "cpu"
        self.dtype = torch.float16 if self.device == "cuda" else torch.float32
        model = BeePoseNet()
        model.load_state_dict(torch.load(self.weights_path, map_location="cpu", weights_only=True))
        self.model = model.to(self.device, self.dtype).eval()

    def estimate(self, frame, boxes):
        """frame: BGR uint8 image. boxes: (N, 4) xyxy. Returns (N, 13, 3): x, y, confidence."""
        if len(boxes) == 0:
            return np.zeros((0, 13, 3), np.float32)
        if self.model is None:
            self._load()
        import torch

        from beepose_net import predict

        image = torch.from_numpy(frame).to(self.device).flip(-1).permute(2, 0, 1)[None].float() / 255
        box_tensor = torch.as_tensor(np.asarray(boxes, np.float32), device=self.device)
        return predict(self.model, image, box_tensor).cpu().numpy()


class HeadContactTracker:
    """Turns per-frame poses into head-to-head contact events between tracked bees.

    Trophallaxis (feeding) and antennation both look like two bees facing each
    other with touching heads. The model has no proboscis keypoint, so a long
    contact is only reported as a *possible* feeding.
    """

    def __init__(self, max_head_distance=0.45, min_contact_sec=0.5, feeding_sec=3.0, max_gap_sec=0.5):
        self.max_head_distance = max_head_distance  # in body lengths
        self.min_contact_sec = min_contact_sec
        self.feeding_sec = feeding_sec
        self.max_gap_sec = max_gap_sec
        self.active = {}  # (id, id) -> [first seen, last seen]
        self.finished = []

    def contacts(self, track_ids, poses):
        """Pairs of track IDs that are head to head in this frame."""
        poses = np.asarray(poses)
        if len(poses) < 2:
            return []
        visible = (poses[:, :3, 2] >= MIN_KEYPOINT_CONFIDENCE).all(1)
        head, thorax, abdomen = poses[:, HEAD, :2], poses[:, THORAX, :2], poses[:, ABDOMEN, :2]
        length = np.linalg.norm(head - abdomen, axis=1)
        pairs = []
        for i in range(len(poses)):
            for j in range(i + 1, len(poses)):
                if not (visible[i] and visible[j]):
                    continue
                if np.linalg.norm(head[i] - head[j]) > self.max_head_distance * (length[i] + length[j]) / 2:
                    continue
                # Both bees must look towards the other one, which rejects bees
                # walking side by side or following each other.
                between = thorax[j] - thorax[i]
                if (head[i] - thorax[i]) @ between > 0 and (head[j] - thorax[j]) @ between < 0:
                    pairs.append(tuple(sorted((int(track_ids[i]), int(track_ids[j])))))
        return pairs

    def update(self, timestamp, track_ids, poses):
        pairs = self.contacts(track_ids, poses)
        for pair in pairs:
            span = self.active.get(pair)
            if span and timestamp - span[1] <= self.max_gap_sec:
                span[1] = timestamp
            else:
                if span:
                    self._finish(pair, span)
                self.active[pair] = [timestamp, timestamp]
        for pair, span in list(self.active.items()):
            if timestamp - span[1] > self.max_gap_sec:
                self._finish(pair, self.active.pop(pair))
        return pairs

    def _finish(self, pair, span):
        duration = span[1] - span[0]
        if duration >= self.min_contact_sec:
            self.finished.append((pair, duration))

    def collect(self):
        """Metrics of contacts that ended since the last call. Ongoing contacts carry
        over, so a feeding that spans two video chunks is counted once."""
        finished, self.finished = self.finished, []
        return {
            "head_contacts": len(finished),
            "head_contact_seconds": round(sum(d for _, d in finished), 2),
            "possible_feedings": sum(d >= self.feeding_sec for _, d in finished),
        }


def draw_poses(frame, poses, highlighted=()):
    """Draw skeletons in place. highlighted: indices of bees in head-to-head contact."""
    import cv2

    for i, pose in enumerate(poses):
        color = (0, 0, 255) if i in highlighted else (0, 220, 255)
        points = [(int(x), int(y)) if c >= MIN_KEYPOINT_CONFIDENCE else None for x, y, c in pose]
        for a, b in SKELETON:
            if points[a] and points[b]:
                cv2.line(frame, points[a], points[b], color, 1, cv2.LINE_AA)
        for point in points[:3]:
            if point:
                cv2.circle(frame, point, 2, color, -1, cv2.LINE_AA)
