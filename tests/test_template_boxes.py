"""Template-box flow tests that do not load OCR weights."""
from pathlib import Path
import tempfile
import unittest

import numpy as np

from helpers.ocr_common import write_json
from helpers.template_boxes import (
    align_template,
    evaluate_template,
    load_template,
    text_outcome,
    transform_box,
)


class FakeRecognizer:
    def __init__(self, texts):
        self.texts = list(texts)
        self.crops = []

    def predict(self, crop):
        self.crops.append(crop)
        return [{"rec_text": self.texts.pop(0), "rec_score": 0.9}]


def template(data):
    return {
        "data": data,
        "positions": sorted(data, key=lambda key: int(key[3:])),
    }


class TextOutcomeTests(unittest.TestCase):
    def test_exact_and_within_threshold_pass(self):
        self.assertEqual(text_outcome("ขนาดบรรจุ : 1,000 ml", "ขนาดบรรจุ : 1,000 ml", 0.0)["passed"], True)
        self.assertEqual(text_outcome("abcdefghij", "abcdefghiX", 0.1)["passed"], True)

    def test_above_threshold_fails(self):
        result = text_outcome("abcdefghij", "abcdeXXXXX", 0.1)
        self.assertFalse(result["passed"])
        self.assertAlmostEqual(result["cer"], 0.5)

    def test_empty_expected_only_passes_when_nothing_is_read(self):
        self.assertTrue(text_outcome("", "  ", 0.1)["passed"])
        self.assertFalse(text_outcome("", "extra", 0.1)["passed"])


class BoxTransformTests(unittest.TestCase):
    def test_identity_with_padding_is_clipped_to_image(self):
        matrix = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]

        self.assertEqual(transform_box(matrix, [10, 20, 50, 60], 80, 70, 0), [10, 20, 50, 60])
        self.assertEqual(transform_box(matrix, [0, 0, 20, 20], 80, 70, 0.25), [0, 0, 25, 25])
        self.assertEqual(transform_box(matrix, [70, 60, 90, 90], 80, 70, 0), [70, 60, 80, 70])

    def test_box_outside_target_returns_none(self):
        matrix = [[1.0, 0.0, 500.0], [0.0, 1.0, 500.0]]
        self.assertIsNone(transform_box(matrix, [0, 0, 20, 20], 100, 100, 0))


class AlignmentTests(unittest.TestCase):
    def test_blank_images_report_no_features_instead_of_crashing(self):
        image = np.zeros((100, 100, 3), dtype=np.uint8)
        result = align_template(image, image)

        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "no local features")


class TemplateEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.image = np.full((50, 80, 3), 255, dtype=np.uint8)
        self.alignment = {
            "valid": True,
            "matrix": [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]],
        }
        self.data = {
            "pos1": {"text": "alpha", "bbox": [5, 5, 40, 20], "ignore": False},
            "pos2": {"text": "beta", "bbox": [5, 25, 40, 40], "ignore": False},
            "pos3": {"text": "ignored", "bbox": [40, 5, 70, 20], "ignore": True},
        }

    def test_pass_fail_and_ignore_counts(self):
        recognizer = FakeRecognizer(["alpha", "betax"])
        result = evaluate_template(
            template(self.data),
            self.image,
            recognizer,
            self.alignment,
            cer_threshold=0.1,
            padding=0,
        )

        self.assertEqual(
            result["counts"],
            {"total": 3, "passed": 1, "failed": 1, "ignored": 1, "alignment_failed": 0},
        )
        self.assertEqual([box["status"] for box in result["boxes"]], ["passed", "failed", "ignored"])
        self.assertEqual(len(recognizer.crops), 2)

    def test_failed_alignment_skips_recognition(self):
        recognizer = FakeRecognizer([])
        result = evaluate_template(
            template(self.data),
            self.image,
            recognizer,
            {"valid": False, "reason": "test"},
            cer_threshold=0.1,
        )

        self.assertEqual(
            result["counts"],
            {"total": 3, "passed": 0, "failed": 0, "ignored": 1, "alignment_failed": 2},
        )
        self.assertEqual(len(recognizer.crops), 0)
        self.assertEqual(result["boxes"][0]["status"], "alignment_failed")


class TemplateLoadingTests(unittest.TestCase):
    def test_saved_gt_boxes_keep_position_order(self):
        from PIL import Image

        with tempfile.TemporaryDirectory(prefix="template-boxes-test-") as folder:
            folder = Path(folder)
            image_path = folder / "1.png"
            gt_path = folder / "1_gt.json"
            Image.new("RGB", (100, 80), "white").save(image_path)
            write_json(
                gt_path,
                {
                    "pos10": {"text": "b", "bbox": [10, 10, 40, 30], "ignore": False},
                    "pos2": {"text": "a", "bbox": [5, 5, 20, 20], "ignore": False},
                },
            )

            loaded = load_template(image_path, gt_path)

            self.assertEqual(loaded["positions"], ["pos2", "pos10"])
            self.assertEqual(loaded["data"]["pos10"]["text"], "b")


if __name__ == "__main__":
    unittest.main()
