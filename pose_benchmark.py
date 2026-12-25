"""Time the detector and the pose model on a video, and optionally save an annotated copy.

python3 pose_benchmark.py tests/videos/314.mp4 [annotated.mp4]
"""
import os
import sys
import time

import cv2
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from ultralytics import YOLO

from pose import HeadContactTracker, PoseEstimator, draw_poses


def main(video_path, output_path=None):
    detector = YOLO(os.path.join(os.path.dirname(os.path.abspath(__file__)), "weights", "best.pt"))
    estimator, tracker = PoseEstimator(), HeadContactTracker()
    capture = cv2.VideoCapture(video_path)
    fps = capture.get(cv2.CAP_PROP_FPS)
    writer, detect_ms, pose_ms, bees = None, [], [], []
    index = 0
    while True:
        ok, frame = capture.read()
        if not ok:
            break
        started = time.perf_counter()
        boxes = detector.track(frame, persist=True, conf=0.5, max_det=1000, verbose=False)[0].boxes
        ids = boxes.id.int().cpu().tolist() if boxes.is_track else []
        xyxy = boxes.xyxy.cpu().numpy() if ids else []
        detected = time.perf_counter()
        poses = estimator.estimate(frame, xyxy)
        pairs = tracker.update(index / fps, ids, poses)
        finished = time.perf_counter()
        detect_ms.append((detected - started) * 1000)
        pose_ms.append((finished - detected) * 1000)
        bees.append(len(ids))
        if output_path:
            if writer is None:
                writer = cv2.VideoWriter(output_path, cv2.VideoWriter_fourcc(*"mp4v"), fps, frame.shape[1::-1])
            touching = {track_id for pair in pairs for track_id in pair}
            draw_poses(frame, poses, {i for i, track_id in enumerate(ids) if track_id in touching})
            writer.write(frame)
        index += 1
    tracker.update(index / fps + 60, [], [])
    if writer:
        writer.release()
    skip = min(10, index // 2)  # model loading and warm-up
    detect, pose = np.array(detect_ms[skip:]), np.array(pose_ms[skip:])
    print(f"{index} frames, {np.mean(bees):.1f} bees per frame (max {max(bees)}), device {getattr(estimator, 'device', '-')}")
    print(f"detector + tracker: {detect.mean():.1f} ms (p95 {np.percentile(detect, 95):.1f})")
    print(f"pose:               {pose.mean():.1f} ms (p95 {np.percentile(pose, 95):.1f})")
    print(f"together:           {1000 / (detect + pose).mean():.1f} FPS")
    print(tracker.collect())


if __name__ == "__main__":
    main(*sys.argv[1:3])
