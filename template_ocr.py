#!/usr/bin/env python3
"""Read text only inside saved GT template boxes and write a pass/fail report.

Flow:
  1. create_gt.py creates OCR drafts.
  2. gt_editor.py saves GroundTruth (text + boxes).
  3. This script aligns one template image/GT to every input image, reads each
     box with the recognition model only (no text detection), and writes
     report.json / report.csv / report.md.

Parameters come from the shared baseline in helpers/ocr_common.py; there is no
parameter sweep in this flow.
"""
import argparse
import csv
import math
import sys
import time
from datetime import datetime
from pathlib import Path

from helpers.ocr_common import (
    ROOT,
    build_recognizer,
    find_images,
    find_thai_font,
    read_image,
    sha256_file,
    utc_now,
    validate_config,
    write_json,
)
from helpers.template_boxes import (
    MIN_INLIER_RATIO,
    MIN_INLIERS,
    PADDING,
    REPROJECTION_THRESHOLD,
    align_template,
    evaluate_template,
    load_template,
    save_image_report,
)


RECOGNITION_KEYS = (
    "text_recognition_model_name",
    "device",
    "cpu_threads",
    "enable_mkldnn",
)


def print_settings(config):
    print("Recognition settings (baseline):", flush=True)

    for key in RECOGNITION_KEYS:
        print(f"  {key} = {config[key]!r}", flush=True)


def select_images(images, ids):
    if not ids:
        return images

    missing = set(ids) - {path.stem for path in images}

    if missing:
        raise ValueError(f"Unknown image IDs: {sorted(missing)}")

    return [path for path in images if path.stem in ids]


def image_entry(path, source_root, output, recognition, alignment, result):
    relative = str(path.relative_to(source_root))
    counts = result["counts"]
    aligned = alignment["valid"]
    passed = aligned and counts["failed"] == 0

    if aligned:
        status = "pass" if passed else "fail"
    else:
        status = "alignment_failed"

    entry = {
        "id": path.stem,
        "filename": relative,
        "status": status,
        "passed": passed,
        "alignment": alignment,
        "counts": counts,
        "recognition_seconds": result["recognition_seconds"],
        "boxes": result["boxes"],
    }

    if aligned:
        entry["framed_image"] = recognition["framed_image"]

    write_json(output / "images" / Path(relative).with_suffix(".json"), entry)
    return entry


def write_csv(path, images):
    columns = [
        "image",
        "position",
        "result",
        "cer",
        "expected",
        "got",
        "score",
        "x1",
        "y1",
        "x2",
        "y2",
    ]
    results = {
        "passed": "PASS",
        "failed": "FAIL",
        "ignored": "IGNORE",
        "alignment_failed": "ALIGN_FAIL",
    }

    with Path(path).open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)

        for image in images:
            for box in image["boxes"]:
                bbox = box["bbox"] or [None, None, None, None]
                writer.writerow(
                    [
                        image["filename"],
                        box["position"],
                        results.get(box["status"], box["status"].upper()),
                        "" if box["cer"] is None else f"{box['cer']:.4f}",
                        box["expected"],
                        "" if box["got"] is None else box["got"],
                        "" if box["score"] is None else f"{box['score']:.4f}",
                        *bbox,
                    ]
                )


def write_markdown(path, report):
    lines = [
        "# Template OCR report",
        "",
        f"- Template image: `{report['template']['image']}`",
        f"- Template GT: `{report['template']['gt']}`",
        f"- CER threshold: {report['cer_threshold']}",
        f"- Box padding: {report['padding']}",
        f"- Device: {report['config']['device']}",
        "",
        "## Images",
        "",
        "| Image | Alignment | Pass | Fail | Ignore | Result |",
        "|---|---|---:|---:|---:|---|",
    ]

    for image in report["images"]:
        counts = image["counts"]

        if image["alignment"]["valid"]:
            alignment = f"ok ({image['alignment']['inliers']} inliers)"
        else:
            alignment = f"failed: {image['alignment']['reason']}"

        result = {
            "pass": "PASS",
            "fail": "FAIL",
            "alignment_failed": "ALIGN FAILED",
            "error": "ERROR",
        }.get(image["status"], image["status"].upper())

        lines.append(
            f"| {image['filename']} | {alignment} | {counts['passed']} | "
            f"{counts['failed']} | {counts['ignored']} | {result} |"
        )

    failures = [
        (image, box)
        for image in report["images"]
        for box in image["boxes"]
        if box["status"] == "failed"
    ]
    alignment_failures = [
        image
        for image in report["images"]
        if image["status"] == "alignment_failed"
    ]

    lines.extend(
        [
            "",
            "## Failures",
            "",
        ]
    )

    if not failures:
        lines.append("No failed boxes among aligned images.")
    else:
        lines.extend(
            [
                "| Image | Position | CER | Expected | Got |",
                "|---|---|---:|---|---|",
            ]
        )

        for image, box in failures:
            cer = "n/a" if box["cer"] is None else f"{box['cer']:.3f}"
            got = box["got"] if box["got"] is not None else "-"
            lines.append(
                f"| {image['filename']} | {box['position']} | {cer} | "
                f"{box['expected']} | {got} |"
            )

    if alignment_failures:
        lines.extend(
            [
                "",
                "## Alignment failures",
                "",
                "| Image | Reason |",
                "|---|---|",
            ]
        )

        for image in alignment_failures:
            lines.append(
                f"| {image['filename']} | {image['alignment']['reason']} |"
            )

    lines.extend(
        [
            "",
            "## Totals",
            "",
            f"- Images: {report['totals']['images']}",
            f"- Passed images: {report['totals']['passed_images']}",
            f"- Failed images: {report['totals']['failed_images']}",
            f"- Alignment failures: {report['totals']['alignment_failed_images']}",
            f"- Boxes: {report['totals']['boxes']}",
            f"- Passed boxes: {report['totals']['passed_boxes']}",
            f"- Failed boxes: {report['totals']['failed_boxes']}",
            f"- Alignment-failed boxes: {report['totals']['alignment_failed_boxes']}",
            f"- Ignored boxes: {report['totals']['ignored_boxes']}",
            "",
        ]
    )

    Path(path).write_text("\n".join(lines), encoding="utf-8")


def aggregate(images):
    totals = {
        "images": len(images),
        "passed_images": sum(1 for image in images if image["status"] == "pass"),
        "failed_images": sum(1 for image in images if image["status"] == "fail"),
        "alignment_failed_images": sum(
            1 for image in images if image["status"] == "alignment_failed"
        ),
        "error_images": sum(1 for image in images if image["status"] == "error"),
        "boxes": 0,
        "passed_boxes": 0,
        "failed_boxes": 0,
        "ignored_boxes": 0,
        "alignment_failed_boxes": 0,
    }

    for image in images:
        counts = image["counts"]
        totals["boxes"] += counts["total"]
        totals["passed_boxes"] += counts["passed"]
        totals["failed_boxes"] += counts["failed"]
        totals["ignored_boxes"] += counts["ignored"]
        totals["alignment_failed_boxes"] += counts["alignment_failed"]

    return totals


def parse_arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "images")
    parser.add_argument(
        "--template-image",
        type=Path,
        default=ROOT / "images" / "1.png",
        help="Reference image that the template GT boxes were drawn on",
    )
    parser.add_argument(
        "--template-gt",
        type=Path,
        default=ROOT / "GroundTruth" / "1_gt.json",
        help="Saved GroundTruth used as the template",
    )
    parser.add_argument("--output", type=Path, default=ROOT / "template_output")
    parser.add_argument(
        "--ids",
        nargs="+",
        help="Optional image stems (e.g. 1 3 5 8)",
    )
    parser.add_argument("--recursive", action="store_true")
    parser.add_argument(
        "--cer-threshold",
        type=float,
        default=0.1,
        help="Maximum character error rate accepted as pass (default: 0.1)",
    )
    parser.add_argument(
        "--padding",
        type=float,
        default=PADDING,
        help="Extra crop margin as a fraction of box size (default: 0.08)",
    )
    parser.add_argument(
        "--min-inliers",
        type=int,
        default=MIN_INLIERS,
        help="Minimum feature inliers for a valid alignment (default: 30)",
    )
    parser.add_argument(
        "--min-inlier-ratio",
        type=float,
        default=MIN_INLIER_RATIO,
        help="Minimum inlier/match ratio for a valid alignment (default: 0.12)",
    )
    parser.add_argument(
        "--reprojection-threshold",
        type=float,
        default=REPROJECTION_THRESHOLD,
        help="RANSAC reprojection threshold in pixels (default: 4.0)",
    )
    parser.add_argument(
        "--device",
        help="cpu (default), gpu, or gpu:N; needs a GPU build of paddlepaddle",
    )
    parser.add_argument("--font", type=Path)
    parser.add_argument("--font-size", type=int)
    return parser.parse_args()


def validate_arguments(args):
    if not math.isfinite(args.cer_threshold) or not 0 <= args.cer_threshold <= 1:
        raise ValueError("--cer-threshold must be between 0 and 1")

    if not math.isfinite(args.padding) or not 0 <= args.padding <= 0.5:
        raise ValueError("--padding must be between 0 and 0.5")

    if args.min_inliers < 4:
        raise ValueError("--min-inliers must be at least 4")

    if not 0 <= args.min_inlier_ratio <= 1:
        raise ValueError("--min-inlier-ratio must be between 0 and 1")

    if not math.isfinite(args.reprojection_threshold) or args.reprojection_threshold <= 0:
        raise ValueError("--reprojection-threshold must be positive")

    if args.font_size is not None and args.font_size <= 0:
        raise ValueError("--font-size must be positive")


def main():
    args = parse_arguments()
    validate_arguments(args)

    config = validate_config(
        {} if args.device is None else {"device": args.device}
    )
    template_image_path = args.template_image.expanduser().resolve()
    template_gt_path = args.template_gt.expanduser().resolve()
    source = args.input.expanduser().resolve()

    images = select_images(find_images(source, args.output, recursive=args.recursive), args.ids)

    if not images:
        raise ValueError("No input images found")

    template = load_template(template_image_path, template_gt_path)
    source_root = source if source.is_dir() else source.parent
    run_dir = args.output.resolve() / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    run_dir.mkdir(parents=True, exist_ok=True)

    write_json(
        run_dir / "template.json",
        {
            "image": str(template_image_path),
            "gt": str(template_gt_path),
            "image_sha256": sha256_file(template_image_path),
            "gt_sha256": sha256_file(template_gt_path),
            "positions": template["positions"],
        },
    )
    write_json(run_dir / "config.json", config)

    print_settings(config)
    print(f"Template: {template_image_path} + {template_gt_path}", flush=True)

    font = find_thai_font(args.font)
    recognizer, load_seconds = build_recognizer(config)

    report = {
        "status": "running",
        "created_utc": utc_now(),
        "template": {
            "image": str(template_image_path),
            "gt": str(template_gt_path),
            "image_sha256": sha256_file(template_image_path),
            "gt_sha256": sha256_file(template_gt_path),
        },
        "config": config,
        "note": (
            "Recognition-only flow: text detection is not run. Detector baseline "
            "values are kept in config for traceability."
        ),
        "cer_threshold": args.cer_threshold,
        "padding": args.padding,
        "alignment": {
            "min_inliers": args.min_inliers,
            "min_inlier_ratio": args.min_inlier_ratio,
            "reprojection_threshold": args.reprojection_threshold,
        },
        "model_load_seconds": load_seconds,
        "images": [],
        "totals": None,
        "elapsed_seconds": None,
    }

    started = time.perf_counter()

    print(f"Input images: {len(images)}", flush=True)

    for path in images:
        relative = str(path.relative_to(source_root))
        image_started = time.perf_counter()

        try:
            image = read_image(path)
            alignment = align_template(
                template["image"],
                image,
                min_inliers=args.min_inliers,
                min_inlier_ratio=args.min_inlier_ratio,
                reprojection_threshold=args.reprojection_threshold,
            )
            result = evaluate_template(
                template,
                image,
                recognizer,
                alignment,
                cer_threshold=args.cer_threshold,
                padding=args.padding,
            )
            recognition_details = {}

            if alignment["valid"]:
                framed = save_image_report(
                    run_dir,
                    relative,
                    image,
                    alignment,
                    result,
                    font,
                    args.font_size,
                )
                recognition_details["framed_image"] = framed

            entry = image_entry(
                path,
                source_root,
                run_dir,
                recognition_details,
                alignment,
                result,
            )

            entry["elapsed_seconds"] = time.perf_counter() - image_started
            print(
                f"{relative}: {entry['status']} "
                f"({entry['counts']['passed']}/{entry['counts']['total'] - entry['counts']['ignored']} boxes passed)",
                flush=True,
            )
        except Exception as error:
            entry = {
                "id": path.stem,
                "filename": relative,
                "status": "error",
                "passed": False,
                "alignment": None,
                "counts": {"total": 0, "passed": 0, "failed": 0, "ignored": 0, "alignment_failed": 0},
                "boxes": [],
                "error": str(error),
                "elapsed_seconds": time.perf_counter() - image_started,
            }
            write_json(run_dir / "images" / Path(relative).with_suffix(".json"), entry)
            print(f"{relative}: error: {error}", file=sys.stderr, flush=True)

        report["images"].append(entry)
        report["totals"] = aggregate(report["images"])
        report["elapsed_seconds"] = time.perf_counter() - started
        write_json(run_dir / "report.json", report)
        write_csv(run_dir / "report.csv", report["images"])
        write_markdown(run_dir / "report.md", report)

    totals = aggregate(report["images"])
    report["totals"] = totals

    if totals["error_images"]:
        report["status"] = "error"
    elif totals["failed_images"] or totals["alignment_failed_images"]:
        report["status"] = "fail"
    else:
        report["status"] = "pass"

    report["elapsed_seconds"] = time.perf_counter() - started
    write_json(run_dir / "report.json", report)
    write_csv(run_dir / "report.csv", report["images"])
    write_markdown(run_dir / "report.md", report)

    print(
        f"Result: {report['status']}; passed images {totals['passed_images']}/"
        f"{totals['images']}; report: {run_dir}",
        flush=True,
    )

    if report["status"] == "error":
        return 1

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, KeyError) as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(2)
