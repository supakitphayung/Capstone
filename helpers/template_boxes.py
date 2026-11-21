"""Align saved GT boxes to a new image and recognize only inside those boxes.

The template is one reference image plus its saved GroundTruth. Every GT box is
mapped with one affine transform (SIFT + RANSAC), so the runtime image never
needs text detection. Recognition runs on each mapped crop independently.
"""
import math
import re
import time

from .ocr_common import (
    read_image,
    read_json,
    save_framed,
    validate_annotations,
)
from .ocr_metrics import character_error_rate, normalize_text

MIN_INLIERS = 30
MIN_INLIER_RATIO = 0.12
REPROJECTION_THRESHOLD = 4.0
PADDING = 0.08


def position_key(key):
    match = re.fullmatch(r"pos([0-9]+)", key)

    if not match:
        raise ValueError(f"Invalid GT position: {key}")

    return int(match.group(1))


def ordered_positions(data):
    return sorted(data, key=position_key)


def load_template(image_path, gt_path):
    image = read_image(image_path)
    height, width = image.shape[:2]
    data = read_json(gt_path)
    validate_annotations(data, width, height)

    return {
        "image_path": image_path,
        "gt_path": gt_path,
        "image": image,
        "width": width,
        "height": height,
        "data": data,
        "positions": ordered_positions(data),
    }


def create_detector():
    """SIFT finds layout marks across different label text; ORB is the fallback."""
    import cv2

    try:
        return cv2.SIFT_create(nfeatures=8000, contrastThreshold=0.01), cv2.NORM_L2
    except AttributeError:
        return cv2.ORB_create(nfeatures=8000, fastThreshold=10), cv2.NORM_HAMMING


def align_template(
    template_image,
    target_image,
    min_inliers=MIN_INLIERS,
    min_inlier_ratio=MIN_INLIER_RATIO,
    reprojection_threshold=REPROJECTION_THRESHOLD,
):
    """Estimate template → target affine transform from layout features."""
    import cv2
    import numpy as np

    template_gray = cv2.cvtColor(template_image, cv2.COLOR_BGR2GRAY)
    target_gray = cv2.cvtColor(target_image, cv2.COLOR_BGR2GRAY)

    detector, norm = create_detector()
    template_points, template_descriptors = detector.detectAndCompute(template_gray, None)
    target_points, target_descriptors = detector.detectAndCompute(target_gray, None)

    result = {
        "valid": False,
        "method": "affine",
        "matrix": None,
        "template_keypoints": len(template_points),
        "target_keypoints": len(target_points),
        "matches": 0,
        "inliers": 0,
        "inlier_ratio": 0.0,
        "scale": None,
        "reason": None,
    }

    if template_descriptors is None or target_descriptors is None:
        result["reason"] = "no local features"
        return result

    matcher = cv2.BFMatcher(norm)
    pairs = matcher.knnMatch(template_descriptors, target_descriptors, k=2)

    # Lowe's ratio test removes ambiguous repeated text.
    matches = [
        first
        for first, second in pairs
        if first.distance < 0.72 * second.distance
    ]
    result["matches"] = len(matches)

    if len(matches) < 4:
        result["reason"] = "not enough reliable feature matches"
        return result

    source = np.float32(
        [template_points[match.queryIdx].pt for match in matches]
    )
    destination = np.float32(
        [target_points[match.trainIdx].pt for match in matches]
    )

    # Full affine (not only scale+rotation) also follows slight label stretching.
    matrix, inliers = cv2.estimateAffine2D(
        source,
        destination,
        method=cv2.RANSAC,
        ransacReprojThreshold=reprojection_threshold,
        maxIters=10000,
        confidence=0.999,
    )

    if matrix is None or inliers is None:
        result["reason"] = "affine estimation failed"
        return result

    inlier_count = int(inliers.sum())
    ratio = inlier_count / len(matches)
    matrix = [[float(value) for value in row] for row in matrix]
    determinant = matrix[0][0] * matrix[1][1] - matrix[0][1] * matrix[1][0]
    scale = math.sqrt(abs(determinant)) if determinant else 0.0

    result.update(
        inliers=inlier_count,
        inlier_ratio=ratio,
        matrix=matrix,
        scale=scale,
    )

    if inlier_count < min_inliers:
        result["reason"] = (
            f"only {inlier_count} inliers (minimum {min_inliers})"
        )
        return result

    if ratio < min_inlier_ratio:
        result["reason"] = (
            f"inlier ratio {ratio:.2f} below {min_inlier_ratio:.2f}"
        )
        return result

    if not 0.05 <= scale <= 20 or abs(determinant) < 1e-4:
        result["reason"] = f"implausible scale {scale:.3f}"
        return result

    result["valid"] = True
    return result


def transform_box(matrix, bbox, width, height, padding=PADDING):
    """Map a GT box to the target and return a padded, clipped box."""
    import cv2
    import numpy as np

    left, top, right, bottom = bbox
    corners = np.float32(
        [
            [left, top],
            [right, top],
            [right, bottom],
            [left, bottom],
        ]
    ).reshape(1, -1, 2)
    mapped = cv2.transform(corners, np.float32(matrix))[0]

    x1, y1 = mapped[:, 0].min(), mapped[:, 1].min()
    x2, y2 = mapped[:, 0].max(), mapped[:, 1].max()
    pad_x = (x2 - x1) * padding
    pad_y = (y2 - y1) * padding

    x1 = max(0, math.floor(x1 - pad_x))
    y1 = max(0, math.floor(y1 - pad_y))
    x2 = min(width, math.ceil(x2 + pad_x))
    y2 = min(height, math.ceil(y2 + pad_y))

    if x2 - x1 < 2 or y2 - y1 < 2:
        return None

    return [x1, y1, x2, y2]


def recognize_crop(recognizer, image, bbox):
    crop = image[bbox[1]:bbox[3], bbox[0]:bbox[2]]

    if crop.size == 0:
        raise ValueError("Empty crop")

    results = recognizer.predict(crop)

    if len(results) != 1:
        raise RuntimeError(f"Expected one recognition result, got {len(results)}")

    result = results[0]
    return {
        "text": str(result.get("rec_text", "")),
        "score": float(result.get("rec_score", 0.0)),
    }


def text_outcome(expected, got, cer_threshold):
    expected_text = normalize_text(expected)
    got_text = normalize_text(got)

    if not expected_text:
        return {"passed": got_text == "", "cer": 0.0 if not got_text else None}

    cer = character_error_rate(expected_text, got_text)
    passed = cer is not None and cer <= cer_threshold

    return {"passed": passed, "cer": cer}


def evaluate_template(
    template,
    image,
    recognizer,
    alignment,
    cer_threshold=0.1,
    padding=PADDING,
):
    """Recognize every active template box and compare with its GT text."""
    height, width = image.shape[:2]
    boxes = []
    counts = {
        "total": 0,
        "passed": 0,
        "failed": 0,
        "ignored": 0,
        "alignment_failed": 0,
    }
    started = time.perf_counter()

    for key in template["positions"]:
        expected = template["data"][key]
        counts["total"] += 1
        item = {
            "position": key,
            "expected": expected["text"],
            "bbox": None,
            "got": None,
            "score": None,
            "cer": None,
            "status": "failed",
        }

        if expected["ignore"]:
            counts["ignored"] += 1
            item["status"] = "ignored"
            boxes.append(item)
            continue

        if not alignment["valid"]:
            item["status"] = "alignment_failed"
            counts["alignment_failed"] += 1
            boxes.append(item)
            continue

        bbox = transform_box(alignment["matrix"], expected["bbox"], width, height, padding)

        if bbox is None:
            item["error"] = "box outside target image"
            counts["failed"] += 1
            boxes.append(item)
            continue

        item["bbox"] = bbox

        try:
            recognized = recognize_crop(recognizer, image, bbox)
        except Exception as error:
            item["error"] = str(error)
            counts["failed"] += 1
            boxes.append(item)
            continue

        outcome = text_outcome(expected["text"], recognized["text"], cer_threshold)
        item.update(
            got=recognized["text"],
            score=recognized["score"],
            cer=outcome["cer"],
            status="passed" if outcome["passed"] else "failed",
        )

        if outcome["passed"]:
            counts["passed"] += 1
        else:
            counts["failed"] += 1

        boxes.append(item)

    return {
        "counts": counts,
        "boxes": boxes,
        "recognition_seconds": time.perf_counter() - started,
    }


def annotations_for(alignment, result):
    from .ocr_common import GRAY, GREEN, RED

    if not alignment["valid"]:
        return []

    annotations = []

    for item in result["boxes"]:
        if item["bbox"] is None:
            continue

        if item["status"] == "ignored":
            color = GRAY
            label = f"{item['position']} ignore: {item['expected']}"
        elif item["status"] == "passed":
            color = GREEN
            label = f"{item['position']} ผ่าน: {item['got']}"
        else:
            color = RED
            cer = "n/a" if item["cer"] is None else f"{item['cer']:.2f}"
            label = (
                f"{item['position']} ไม่ผ่าน CER {cer} "
                f"ควรเป็น: {item['expected']} | อ่านได้: {item['got'] or '-'}"
            )

        annotations.append(
            {
                "bbox": item["bbox"],
                "color": color,
                "label": label,
            }
        )

    return annotations


def save_image_report(output, relative, image, alignment, result, font, font_size):
    from pathlib import Path

    annotations = annotations_for(alignment, result)
    framed = Path("framed") / Path(relative).with_suffix(".framed.png")
    save_framed(output / framed, image, annotations, font, font_size)
    return str(framed)
