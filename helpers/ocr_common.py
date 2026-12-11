"""Shared OCR settings, original-image coordinates, annotations and rendering.

Imports PaddleOCR only inside build_engine(), so the GT editor never loads it.
"""
import hashlib
import json
import math
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".ocr_cache"

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}
TEXT_DETECTION_MODEL = "PP-OCRv5_mobile_det"
TEXT_RECOGNITION_MODEL = "th_PP-OCRv5_mobile_rec"

BASELINE = {
    "text_detection_model_name": TEXT_DETECTION_MODEL,
    "text_recognition_model_name": TEXT_RECOGNITION_MODEL,
    "device": "cpu",
    "cpu_threads": 4,
    "enable_mkldnn": False,
    "use_doc_unwarping": False,
    "use_doc_orientation_classify": False,
    "use_textline_orientation": False,
    "text_recognition_batch_size": 1,
    "text_det_limit_side_len": 2560,
    "text_det_limit_type": "max",
    "text_det_thresh": 0.3,
    "text_det_box_thresh": 0.6,
    "text_det_unclip_ratio": 1.5,
    "text_rec_score_thresh": 0.0,
    "scale": 1.0,
    "min_text_length": 2,
}

PARAMETER_HELP = {
    "text_det_limit_side_len": "เพดานด้านยาวของ detector: เพิ่มเพื่อเก็บรายละเอียด แต่ใช้เวลาและ RAM เพิ่ม",
    "text_det_limit_type": "max จำกัดด้านยาว; min อาจขยายด้านสั้น",
    "text_det_thresh": "เกณฑ์พิกเซลข้อความ: ลดเพื่อรับข้อความจางและสิ่งรบกวนเพิ่ม",
    "text_det_box_thresh": "เกณฑ์รับกรอบ: ลดเพื่อรับกรอบเพิ่ม แต่เสี่ยงกรอบเกิน",
    "text_det_unclip_ratio": "ขยายกรอบก่อนอ่าน: เพิ่มเพื่อครอบวรรณยุกต์ แต่เสี่ยงติดบรรทัดข้างเคียง",
    "text_rec_score_thresh": "กรองคะแนนหลังอ่าน ไม่ได้เพิ่มความสามารถในการอ่าน",
    "scale": "ย่อ/ขยายภาพก่อน pipeline; ยังขึ้นกับเพดาน detector และใช้ RAM เพิ่มเมื่อขยาย",
    "min_text_length": "จำนวนอักขระที่ไม่ใช่ช่องว่างขั้นต่ำหลังอ่าน (Unicode NFC); 2 ตัดข้อความเดี่ยว และไม่รับข้อความที่มีแต่ combining marks",
}

DEVICE_HELP = "อุปกรณ์ประมวลผล: cpu หรือ gpu:N; เวลาที่วัดบน GPU เทียบกับ CPU ไม่ได้"
UVDOC_HELP = "ดัดภาพด้วย UVDoc ก่อน OCR; bbox จะอยู่ในพิกัดของภาพที่ดัดแล้ว (create_gt --uv-doc)"

# device is selectable per run and recorded in each report; GPU timings (and occasionally
# individual recognitions) differ from CPU, so compare runs on the same device.
FIXED = set(BASELINE) - set(PARAMETER_HELP) - {"device", "use_doc_unwarping"}

GREEN = (0, 170, 0)
RED = (255, 0, 0)
GRAY = (100, 100, 100)
ORANGE = (190, 85, 0)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    temporary = path.with_suffix(path.suffix + ".tmp")
    payload = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    temporary.write_text(payload, encoding="utf-8")
    temporary.replace(path)


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def validate_config(overrides=None):
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError("OCR config must be a JSON object")

    overrides = overrides or {}
    unknown = set(overrides) - set(BASELINE)
    if unknown:
        raise ValueError(f"Unknown OCR settings: {sorted(unknown)}")

    config = {**BASELINE, **overrides}

    for key in FIXED:
        same_type = type(config[key]) is type(BASELINE[key])
        same_value = config[key] == BASELINE[key]
        if not same_type or not same_value:
            raise ValueError(f"{key} is fixed at {BASELINE[key]!r} for comparable runs")

    for key in ("text_det_thresh", "text_det_box_thresh", "text_rec_score_thresh"):
        if type(config[key]) not in (int, float) or not 0 <= config[key] <= 1:
            raise ValueError(f"{key} must be between 0 and 1")

    for key in ("scale", "text_det_unclip_ratio", "text_det_limit_side_len"):
        if type(config[key]) not in (int, float) or not math.isfinite(config[key]) or config[key] <= 0:
            raise ValueError(f"{key} must be finite and positive")

    if type(config["text_det_limit_side_len"]) is not int:
        raise ValueError("text_det_limit_side_len must be an integer")

    if type(config["min_text_length"]) is not int or config["min_text_length"] < 1:
        raise ValueError("min_text_length must be a positive integer")

    if type(config["device"]) is not str or not re.fullmatch(r"cpu|gpu(:\d+)?", config["device"]):
        raise ValueError("device must be cpu, gpu, or gpu:N")

    if config["text_det_limit_type"] not in ("min", "max"):
        raise ValueError("text_det_limit_type must be min or max")

    if type(config["use_doc_unwarping"]) is not bool:
        raise ValueError("use_doc_unwarping must be true or false")

    return config


def describe_config(config):
    descriptions = {}

    for key, value in validate_config(config).items():
        if key == "device":
            description = DEVICE_HELP
        elif key == "use_doc_unwarping":
            description = UVDOC_HELP
        else:
            description = PARAMETER_HELP.get(key, "ค่าคงที่ในการทดลอง")

        descriptions[key] = {
            "value": value,
            "baseline": BASELINE[key],
            "changed": value != BASELINE[key],
            "description": description,
        }

    return descriptions


def print_config(config):
    for key, item in describe_config(config).items():
        if item["changed"]:
            change = f" (baseline {item['baseline']!r})"
        else:
            change = ""

        print(
            f"  {key} = {item['value']!r}{change}: {item['description']}",
            flush=True,
        )


def add_ocr_arguments(parser):
    parser.add_argument("--config", type=Path, help="JSON object of shared OCR settings")
    parser.add_argument("--scale", type=float)
    parser.add_argument("--det-max-side", type=int, dest="text_det_limit_side_len")
    parser.add_argument("--det-limit-type", choices=["max", "min"], dest="text_det_limit_type")
    parser.add_argument("--det-thresh", type=float, dest="text_det_thresh")
    parser.add_argument("--det-box-thresh", type=float, dest="text_det_box_thresh")
    parser.add_argument("--det-unclip-ratio", type=float, dest="text_det_unclip_ratio")
    parser.add_argument("--rec-score-thresh", type=float, dest="text_rec_score_thresh")
    parser.add_argument(
        "--min-text-length",
        type=int,
        help="Minimum non-whitespace Unicode characters after recognition (default: 2)",
    )
    parser.add_argument("--cpu-threads", type=int, choices=[4], default=4)
    parser.add_argument("--device", help="cpu (default), gpu, or gpu:N; needs a GPU build of paddlepaddle")
    parser.add_argument("--font", type=Path)
    parser.add_argument("--font-size", type=int)


def config_from_args(args):
    if args.config:
        overrides = validate_config(read_json(args.config))
    else:
        overrides = {}

    for key in (*PARAMETER_HELP, "device"):
        value = getattr(args, key, None)
        if value is not None:
            overrides[key] = value

    if args.font_size is not None and args.font_size <= 0:
        raise ValueError("--font-size must be positive")

    return validate_config(overrides)


def setup_model_cache():
    os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(CACHE / "paddlex"))
    os.environ.setdefault("PADDLE_HOME", str(CACHE / "paddle"))
    os.environ.setdefault("HF_HOME", str(CACHE / "huggingface"))
    os.environ.setdefault("PADDLE_PDX_MODEL_SOURCE", "BOS")


def check_device(config):
    if config["device"].startswith("gpu"):
        import paddle

        if not paddle.is_compiled_with_cuda():
            # Paddle would silently fall back to CPU and then crash with a segmentation fault.
            raise ValueError(
                f"device {config['device']!r} needs the GPU build of paddlepaddle, but this "
                f"Python ({sys.executable}) has the CPU-only build. On Jetson use .venv-jetson, "
                "or run with --device cpu."
            )


def cached_model_dir(config, kind):
    """Reuse an existing read-only cache without writing outside this project."""
    name = config[f"text_{kind}_model_name"]
    legacy = Path.home() / ".paddlex" / "official_models" / name
    local = CACHE / "paddlex" / "official_models" / name

    if legacy.is_dir() and not local.is_dir():
        return {f"text_{kind}_model_dir": str(legacy)}

    return {}


def build_engine(config):
    config = validate_config(config)
    setup_model_cache()
    started = time.perf_counter()
    check_device(config)

    from paddleocr import PaddleOCR

    kwargs = {
        key: value
        for key, value in config.items()
        if key not in ("scale", "min_text_length")
    }

    for kind in ("detection", "recognition"):
        kwargs.update(cached_model_dir(config, kind))

    engine = PaddleOCR(**kwargs)
    return engine, time.perf_counter() - started


def build_recognizer(config):
    """Load only the text recognizer so template boxes skip text detection."""
    config = validate_config(config)
    setup_model_cache()
    started = time.perf_counter()
    check_device(config)

    from paddleocr import TextRecognition

    kwargs = {
        "model_name": config["text_recognition_model_name"],
        "device": config["device"],
        "cpu_threads": config["cpu_threads"],
        "enable_mkldnn": config["enable_mkldnn"],
    }
    kwargs.update(cached_model_dir(config, "recognition"))

    recognizer = TextRecognition(**kwargs)
    return recognizer, time.perf_counter() - started


def find_images(source, output=None, cache=CACHE, recursive=False):
    source = Path(source).expanduser().resolve()

    if source.is_file():
        if source.suffix.lower() not in IMAGE_EXTENSIONS:
            raise ValueError(f"Unsupported image format: {source.suffix}")
        return [source]

    if not source.is_dir():
        raise FileNotFoundError(f"Input does not exist: {source}")

    excluded = [ROOT / ".venv", Path(cache).resolve()]
    if output is not None:
        excluded.append(Path(output).resolve())

    candidates = source.rglob("*") if recursive else source.iterdir()

    def is_excluded(path):
        return any(folder == path or folder in path.parents for folder in excluded)

    images = sorted(
        path
        for path in candidates
        if path.is_file()
        and path.suffix.lower() in IMAGE_EXTENSIONS
        and not is_excluded(path)
    )

    # stem_gt.json retains the legacy format; prevent png/jpg stem collisions.
    keys = [path.relative_to(source).with_suffix("") for path in images]
    if len(keys) != len(set(keys)):
        raise ValueError("Images with identical stems in the same folder would collide")

    return images


EXIF_ORIENTATION_TAG = 0x0112


def read_exif_orientation(path):
    """Return the EXIF orientation tag, or 1 when it is missing/unreadable."""
    try:
        from PIL import Image

        with Image.open(path) as image:
            return int(image.getexif().get(EXIF_ORIENTATION_TAG, 1) or 1)
    except Exception:
        return 1


def apply_exif_orientation(image, orientation, cv2):
    """Rotate/mirror a decoded image so it matches what browsers preview."""
    if orientation == 2:
        return cv2.flip(image, 1)
    if orientation == 3:
        return cv2.rotate(image, cv2.ROTATE_180)
    if orientation == 4:
        return cv2.flip(image, 0)
    if orientation == 5:
        return cv2.transpose(image)
    if orientation == 6:
        return cv2.rotate(image, cv2.ROTATE_90_CLOCKWISE)
    if orientation == 7:
        return cv2.rotate(cv2.transpose(image), cv2.ROTATE_180)
    if orientation == 8:
        return cv2.rotate(image, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return image


def image_size(path):
    """Return (width, height) after applying EXIF orientation."""
    from PIL import Image

    with Image.open(path) as image:
        width, height = image.size

    if read_exif_orientation(path) in (5, 6, 7, 8):
        return height, width
    return width, height


def read_image(path, cv2=None, np=None):
    if cv2 is None:
        import cv2
    if np is None:
        import numpy as np

    image = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_UNCHANGED)

    if image is None:
        raise ValueError(f"Cannot decode image: {path}")

    if image.dtype != np.uint8:
        raise ValueError("Only 8-bit images are supported")

    # cv2.imdecode ignores EXIF orientation, while browsers apply it. Rotate
    # here so OCR, annotations and previews all use the same visible pixels.
    image = apply_exif_orientation(image, read_exif_orientation(path), cv2)

    if image.ndim == 2:
        return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)

    if image.shape[2] == 4:
        alpha = image[:, :, 3:4].astype(np.float32) / 255
        return np.rint(image[:, :, :3] * alpha + 255 * (1 - alpha)).astype(np.uint8)

    return image


def languages_in(text):
    patterns = (("th", r"[\u0e00-\u0e7f]"), ("en", r"[A-Za-z]"))
    return [
        language
        for language, pattern in patterns
        if re.search(pattern, text)
    ]


def is_meaningful_text(text, min_length):
    characters = [
        char
        for char in unicodedata.normalize("NFC", text)
        if not char.isspace()
    ]

    if len(characters) < min_length:
        return False

    # A detached Thai vowel/tone mark is not a separate text region. Keep
    # marks attached to a base character, without altering the OCR text.
    return not all(unicodedata.category(char).startswith("M") for char in characters)


def predict_regions(engine, image, config, roi=None, min_confidence=None, with_image=False):
    """Return (regions, elapsed); with_image=True adds the UVDoc-unwarped image
    (None when use_doc_unwarping is off). With unwarping, bboxes are in that
    image's coordinates, not the original's."""
    import cv2
    import numpy as np

    height, width = image.shape[:2]
    x, y, crop_w, crop_h = roi or (0, 0, width, height)

    if min(x, y) < 0 or min(crop_w, crop_h) <= 0 or x + crop_w > width or y + crop_h > height:
        raise ValueError(f"ROI exceeds image dimensions {width} x {height}")

    scan_w = max(1, round(crop_w * config["scale"]))
    scan_h = max(1, round(crop_h * config["scale"]))
    scan = image[y:y + crop_h, x:x + crop_w]

    if (scan_w, scan_h) != (crop_w, crop_h):
        if config["scale"] > 1:
            interpolation = cv2.INTER_CUBIC
        else:
            interpolation = cv2.INTER_AREA
        scan = cv2.resize(scan, (scan_w, scan_h), interpolation=interpolation)

    started = time.perf_counter()
    results = list(engine.predict(scan))
    elapsed = time.perf_counter() - started

    if len(results) != 1:
        raise RuntimeError(f"Expected one OCR result, got {len(results)}")

    result = results[0]
    texts = result["rec_texts"]
    scores = result["rec_scores"]
    polygons = result["rec_polys"]

    if not len(texts) == len(scores) == len(polygons):
        raise RuntimeError("Mismatched OCR text, score and polygon counts")

    regions = []

    if min_confidence is None:
        threshold = config["text_rec_score_thresh"]
    else:
        threshold = min_confidence

    for text, score, polygon in zip(texts, scores, polygons):
        score = float(score)
        if not math.isfinite(score) or score < threshold:
            continue

        text = str(text)
        if not is_meaningful_text(text, config["min_text_length"]):
            continue

        points = np.asarray(polygon, dtype=np.float64).copy()
        points[:, 0] = np.clip(points[:, 0] * crop_w / scan_w + x, 0, width)
        points[:, 1] = np.clip(points[:, 1] * crop_h / scan_h + y, 0, height)

        bbox = [
            float(points[:, 0].min()),
            float(points[:, 1].min()),
            float(points[:, 0].max()),
            float(points[:, 1].max()),
        ]

        regions.append(
            {
                "text": text,
                "confidence": score,
                "polygon": points.tolist(),
                "bbox": bbox,
                "languages": languages_in(text),
            }
        )

    regions.sort(key=lambda region: (region["bbox"][1], region["bbox"][0]))

    for index, region in enumerate(regions, 1):
        region["id"] = index

    if not with_image:
        return regions, elapsed

    unwarped = None
    if config["use_doc_unwarping"]:
        unwarped = np.ascontiguousarray(result["doc_preprocessor_res"]["output_img"])
        if unwarped.shape[:2] != (crop_h, crop_w):
            unwarped = cv2.resize(unwarped, (crop_w, crop_h), interpolation=cv2.INTER_CUBIC)

    return regions, elapsed, unwarped


def find_thai_font(requested=None):
    if requested is not None:
        requested = Path(requested).expanduser().resolve()
        if not requested.is_file():
            raise FileNotFoundError(f"Font does not exist: {requested}")
        return requested

    candidates = [
        ROOT / "fonts/NotoSansThai-Regular.ttf",
        Path("/System/Library/Fonts/Supplemental/Thonburi.ttc"),
        Path("/System/Library/Fonts/ThonburiUI.ttc"),
        Path.home() / "Library/Fonts/THSarabunNew.ttf",
        Path("C:/Windows/Fonts/tahoma.ttf"),
        Path("/usr/share/fonts/truetype/noto/NotoSansThai-Regular.ttf"),
        Path("/usr/share/fonts/truetype/tlwg/Garuda.ttf"),
    ]

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    raise FileNotFoundError("No Thai font found. Supply --font /path/to/Thai-font.ttf")


def region_color(region):
    if "color" in region:
        return tuple(region["color"])
    if region.get("confidence", 1) >= 0.8:
        return GREEN
    return ORANGE


def frame_regions(image, regions, font_path=None, font_size=None, cv2=None, np=None, roi=None):
    """Draw BGR input as BGR output; explicit region colors are RGB tuples.

    A custom label/color is used for GT/evaluation; otherwise include confidence.
    All boxes are drawn last so an adjacent label cannot hide their status color.
    """
    if cv2 is None:
        import cv2
    if np is None:
        import numpy as np

    from PIL import Image, ImageDraw, ImageFont

    height, width = image.shape[:2]
    canvas = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(canvas)

    base_size = font_size or max(16, min(32, round(width / 60)))
    if base_size <= 0:
        raise ValueError("Font size must be positive")

    font_path = find_thai_font(font_path)
    fonts = {}
    occupied = []
    padding = 3 if min(width, height) >= 10 else 0

    for index, region in enumerate(regions, 1):
        identifier = region.get("id", index)
        label = region.get("label")

        if label is None:
            label = f"{identifier}: {region['text']}"
            if "confidence" in region:
                label += f" ({region['confidence']:.2f})"

        color = region_color(region)

        for size in range(base_size, 0, -1):
            if size not in fonts:
                fonts[size] = ImageFont.truetype(str(font_path), size=size)

            font = fonts[size]
            bounds = draw.textbbox((0, 0), label, font=font)
            label_w = bounds[2] - bounds[0] + 2 * padding
            label_h = bounds[3] - bounds[1] + 2 * padding

            if label_w <= width and label_h <= height:
                break

        # Extremely long labels are wrapped at the minimum font size.
        if label_w > width:
            chunks = []
            line = ""

            for char in label:
                candidate = line + char
                if line and draw.textbbox((0, 0), candidate, font=font)[2] > width - 2 * padding:
                    chunks.append(line)
                    line = ""
                line += char

            label = "\n".join(chunks + [line])
            bounds = draw.multiline_textbbox((0, 0), label, font=font, spacing=0)
            label_w = min(width, bounds[2] - bounds[0] + 2 * padding)
            label_h = min(height, bounds[3] - bounds[1] + 2 * padding)

        left, top, _, bottom = region["bbox"]
        label_x = max(0, min(round(left), width - label_w))

        candidates = [top - label_h - 2, bottom + 2, top]
        candidates.extend(
            top - (step + 1) * (label_h + 2)
            for step in range(1, 6)
        )
        candidates = [
            max(0, min(round(value), height - label_h))
            for value in candidates
        ]

        def cost(label_y):
            overlap = sum(
                max(0, min(label_x + label_w, right) - max(label_x, left_edge))
                * max(0, min(label_y + label_h, bottom_edge) - max(label_y, top_edge))
                for left_edge, top_edge, right, bottom_edge in occupied
            )
            return overlap, abs(label_y - (top - label_h - 2))

        label_y = min(candidates, key=cost)
        rectangle = (
            label_x,
            label_y,
            label_x + label_w - 1,
            label_y + label_h - 1,
        )
        occupied.append(rectangle)

        draw.rectangle(rectangle, fill="white", outline=color)
        draw.multiline_text(
            (label_x + padding - bounds[0], label_y + padding - bounds[1]),
            label,
            font=font,
            fill=color,
            spacing=0,
        )

    thickness = max(1, round(max(width, height) / 1000))

    for region in regions:
        color = region_color(region)

        if region.get("polygon"):
            points = [tuple(point) for point in region["polygon"]]
            draw.line(points + [points[0]], fill=color, width=thickness)
        else:
            draw.rectangle(region["bbox"], outline=color, width=thickness)

    if roi:
        x, y, w, h = roi
        draw.rectangle(
            (x, y, x + w - 1, y + h - 1),
            outline=(0, 100, 255),
            width=thickness,
        )

    return cv2.cvtColor(np.asarray(canvas), cv2.COLOR_RGB2BGR)


def save_framed(path, image, regions, font=None, font_size=None, roi=None):
    import cv2

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    framed = frame_regions(image, regions, font, font_size, roi=roi)
    ok, encoded = cv2.imencode(".png", framed)

    if not ok:
        raise RuntimeError(f"Cannot encode {path}")

    encoded.tofile(path)


def annotation_paths(folder, relative):
    base = Path(folder) / Path(relative).parent / f"{Path(relative).stem}_gt"
    return tuple(Path(str(base) + suffix) for suffix in (".json", ".png"))


def uvdoc_image_path(folder, relative):
    """UVDoc-unwarped copy of the source image, saved next to its OCR draft."""
    json_path, _ = annotation_paths(folder, relative)
    return json_path.with_name(json_path.stem + "_uv_doc.png")


def save_image(path, image):
    import cv2

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, encoded = cv2.imencode(".png", image)

    if not ok:
        raise RuntimeError(f"Cannot encode {path}")

    encoded.tofile(path)


def validate_annotations(data, width, height):
    if not isinstance(data, dict):
        raise ValueError("GT must be a pos → {text, bbox, ignore} object")

    for key, value in data.items():
        if not re.fullmatch(r"pos[1-9][0-9]*", key) or not isinstance(value, dict):
            raise ValueError(f"Invalid GT position: {key}")

        if not isinstance(value.get("text"), str):
            raise ValueError(f"{key}: text must be a string")

        if type(value.get("ignore")) is not bool:
            raise ValueError(f"{key}: ignore must be true or false")

        box = value.get("bbox")
        if not isinstance(box, list) or len(box) != 4:
            raise ValueError(f"{key}: bbox needs four finite coordinates")

        if any(type(coordinate) not in (float, int) or not math.isfinite(coordinate) for coordinate in box):
            raise ValueError(f"{key}: bbox needs four finite coordinates")

        left, top, right, bottom = box
        if not 0 <= left < right <= width or not 0 <= top < bottom <= height:
            raise ValueError(f"{key}: box outside original image or has no area")
