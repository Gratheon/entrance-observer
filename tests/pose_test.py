import os
import sys

import numpy as np

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'src')))

from pose import HeadContactTracker


def bee(head, abdomen, confidence=0.9):
    """A straight bee; only head, thorax and abdomen matter for contacts."""
    head, abdomen = np.array(head, float), np.array(abdomen, float)
    pose = np.zeros((13, 3))
    pose[:3, 2] = confidence
    pose[0, :2], pose[1, :2], pose[2, :2] = head, head + (abdomen - head) * 0.35, abdomen
    return pose


FACING = [bee((100, 100), (40, 100)), bee((110, 100), (170, 100))]


def run(tracker, poses, seconds, start=0.0, fps=10):
    for i in range(int(seconds * fps) + 1):
        tracker.update(start + i / fps, [1, 2], poses)


def test_facing_bees_are_in_contact():
    assert HeadContactTracker().contacts([7, 3], FACING) == [(3, 7)]


def test_other_arrangements_are_not_contacts():
    tracker = HeadContactTracker()
    side_by_side = [bee((100, 100), (40, 100)), bee((100, 120), (40, 120))]
    following = [bee((100, 100), (40, 100)), bee((165, 100), (105, 100))]
    far_apart = [bee((100, 100), (40, 100)), bee((150, 100), (210, 100))]
    uncertain = [FACING[0], bee((110, 100), (170, 100), confidence=0.1)]
    for poses in (side_by_side, following, far_apart, uncertain, FACING[:1], []):
        assert tracker.contacts([1, 2], poses) == []


def test_duration_separates_touch_contact_and_possible_feeding():
    for seconds, contacts, feedings in ((0.2, 0, 0), (1.0, 1, 0), (4.0, 1, 1)):
        tracker = HeadContactTracker()
        run(tracker, FACING, seconds)
        tracker.update(seconds + 1, [], [])
        metrics = tracker.collect()
        assert (metrics["head_contacts"], metrics["possible_feedings"]) == (contacts, feedings)


def test_short_gap_does_not_split_contact():
    tracker = HeadContactTracker()
    run(tracker, FACING, 2)
    tracker.update(2.2, [], [])
    run(tracker, FACING, 2, start=2.4)
    tracker.update(10, [], [])
    assert tracker.collect() == {"head_contacts": 1, "head_contact_seconds": 4.4, "possible_feedings": 1}


def test_contact_across_chunks_is_counted_once():
    tracker = HeadContactTracker()
    run(tracker, FACING, 2)
    assert tracker.collect()["head_contacts"] == 0
    run(tracker, FACING, 2, start=2.1)
    tracker.update(10, [], [])
    assert tracker.collect()["possible_feedings"] == 1
    assert tracker.collect()["head_contacts"] == 0


def test_shipped_weights_find_a_plausible_bee_in_a_recorded_frame():
    import cv2

    from counter import model
    from pose import PoseEstimator

    capture = cv2.VideoCapture(os.path.join(os.path.dirname(__file__), 'videos', '314.mp4'))
    _, frame = capture.read()
    capture.release()
    boxes = model.predict(frame, conf=0.5, verbose=False)[0].boxes.xyxy.cpu().numpy()

    poses = PoseEstimator().estimate(frame, boxes)

    assert poses.shape == (len(boxes), 13, 3) and len(boxes) > 0
    # The thorax has to be on the bee, whatever the scene looks like.
    thorax = poses[:, 1, :2]
    inside = ((thorax >= boxes[:, :2] - 5) & (thorax <= boxes[:, 2:] + 5)).all(1)
    assert inside.mean() > 0.8
    assert PoseEstimator().estimate(frame, []).shape == (0, 13, 3)
