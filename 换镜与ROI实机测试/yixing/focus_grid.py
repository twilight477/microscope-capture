"""Nine-grid quality scoring in original image coordinates."""

from dataclasses import dataclass
from math import ceil, isclose, isfinite
from statistics import median
from time import perf_counter

from PIL import Image, ImageFilter, ImageStat

DEFAULT_BACKEND = 'pillow'
ABS_TOL = 1e-9
REL_TOL = 1e-10
STATES = ('全图缺少可判断内容', '已评分待标定', '全部有效格合格', '局部模糊', '全图模糊')
BLUR_STATES = STATES[-2:]
UNCONFIRMED = '位置对齐未确认'


@dataclass(frozen=True)
class GridProfile:
    min_contrast: float = 2.0
    min_score: float | None = None
    magnification: str = '4×'
    mode: str = '待现场标定'
    site_calibrated: bool = False
    operator: str = 'edge_var_ratio'
    backend: str = DEFAULT_BACKEND

    def __post_init__(self):
        if type(self.min_contrast) not in (int, float) or not isfinite(self.min_contrast) or not 0 < self.min_contrast <= 255:
            raise ValueError('对比度门槛须在 (0, 255] 内')
        if self.min_score is not None and (
            type(self.min_score) not in (int, float) or not isfinite(self.min_score) or self.min_score < 0
        ):
            raise ValueError('清晰度阈值须为非负有限数')
        if self.magnification not in ('4×', '10×', '40×', '50×', '100×') or self.operator != 'edge_var_ratio':
            raise ValueError('倍率或算子无效')
        if self.backend not in ('pillow', 'numpy'):
            raise ValueError('评分后端无效')
        valid = {
            '待现场标定': (False, False),
            '合成演练': (False, True),
            '现场标定': (True, True),
        }
        if type(self.site_calibrated) is not bool or valid.get(self.mode) != (
            self.site_calibrated, self.min_score is not None
        ):
            raise ValueError('判定模式、标定标志与阈值不一致')


def as_image(image, pixel_format):
    """Expose the original pixels as canonical L or RGB, without modifying the input."""
    if pixel_format not in ('L', 'RGB', 'BGR'):
        raise ValueError('像素格式须为 L、RGB 或 BGR')
    if isinstance(image, Image.Image):
        if image.mode != pixel_format:
            raise ValueError('Pillow 图像模式与像素格式不符')
        return image
    from numpy import ndarray, uint8
    if not isinstance(image, ndarray) or image.dtype != uint8:
        raise ValueError('需要 8 位 Pillow 图像或 uint8 数组')
    if pixel_format == 'L' and image.ndim == 2:
        return Image.fromarray(image)
    if pixel_format != 'L' and image.ndim == 3 and image.shape[-1] == 3:
        return Image.fromarray(image[..., ::-1] if pixel_format == 'BGR' else image)
    raise ValueError('图像形状与像素格式不符')


def _numpy_variances(tile, need_edges):
    import numpy as np

    pixels = np.asarray(tile).astype(np.int16)
    variance = float(pixels.var(dtype=np.float64))
    if not need_edges(variance):
        return variance, None
    height, width = pixels.shape
    edges = 8 * pixels[2:-2, 2:-2]
    for y, x in ((1, 1), (1, 2), (1, 3), (2, 1), (2, 3), (3, 1), (3, 2), (3, 3)):
        edges -= pixels[y:y + height - 4, x:x + width - 4]
    np.clip(edges, 0, 255, out=edges)
    return variance, float(edges.var(dtype=np.float64))


def _pillow_variances(tile, need_edges):
    variance = ImageStat.Stat(tile).var[0]
    if not need_edges(variance):
        return variance, None
    edge = tile.filter(ImageFilter.FIND_EDGES).crop((2, 2, tile.width - 2, tile.height - 2))
    return variance, ImageStat.Stat(edge).var[0]


def _close(a, b):
    return isclose(a, b, abs_tol=ABS_TOL, rel_tol=REL_TOL)


def score_grid(image, pixel_format, profile=None):
    profile = profile or GridProfile()
    start = perf_counter()
    original = as_image(image, pixel_format)
    if min(original.size) < 24:
        raise ValueError('九宫格质检需要至少 24×24 像素')
    gray = original.convert('L')
    min_variance = profile.min_contrast ** 2
    min_score = profile.min_score
    backend = profile.backend
    if backend == 'numpy':
        try:
            import numpy  # noqa: F401
        except ImportError:
            backend = 'pillow'

    def has_content(variance):
        return variance > 0 and variance >= min_variance

    cells = []
    for row in range(3):
        for column in range(3):
            box = (column * gray.width // 3, row * gray.height // 3,
                   (column + 1) * gray.width // 3, (row + 1) * gray.height // 3)
            tile = gray.crop(box)
            measure = _numpy_variances if backend == 'numpy' else _pillow_variances
            variance, edge_variance = measure(tile, has_content)
            score = edge_variance / variance if edge_variance is not None else None
            if backend == 'numpy' and (
                _close(variance, min_variance)
                or (score is not None and min_score is not None and _close(score, min_score))
            ):
                variance, edge_variance = _pillow_variances(tile, has_content)
                score = edge_variance / variance if edge_variance is not None else None
            if score is None:
                state = '缺少可判断内容'
            elif min_score is None:
                state = '待标定评分'
            else:
                state = '合格' if score >= min_score else '局部模糊'
            cells.append(dict(id=len(cells) + 1, row=row + 1, column=column + 1,
                              label=f'R{row + 1}C{column + 1}', box=list(box),
                              has_content=score is not None, variance=variance,
                              contrast=variance ** 0.5, score=score, state=state))

    valid = [cell for cell in cells if cell['has_content']]
    blurred = [cell['id'] for cell in valid if cell['state'] == '局部模糊']
    lowest = min(valid, key=lambda cell: cell['score'], default=None)
    if not valid:
        state = STATES[0]
    elif min_score is None:
        state = STATES[1]
    elif not blurred:
        state = STATES[2]
    else:
        state = STATES[4] if len(blurred) == len(valid) else STATES[3]
    return dict(width=gray.width, height=gray.height, cells=cells, valid_cells=len(valid),
                empty_cells=9 - len(valid), passed_cells=sum(cell['state'] == '合格' for cell in valid),
                blurred_cells=len(blurred), blurred_cell_ids=blurred,
                median_score=median(cell['score'] for cell in valid) if valid else None,
                lowest_score=lowest['score'] if lowest else None,
                lowest_cell_id=lowest['id'] if lowest else None, state=state,
                score_ms=(perf_counter() - start) * 1000, operator=profile.operator, backend=backend,
                magnification=profile.magnification, site_calibrated=profile.site_calibrated,
                mode=profile.mode, min_score=min_score, min_contrast=profile.min_contrast)


def score_focus_frame(image, *, objective='4×'):
    """Score all nine native-resolution BGR tiles before applying content gates."""
    import cv2
    import numpy as np

    from .autofocus import SCORING_VERSIONS

    if objective not in SCORING_VERSIONS:
        raise ValueError('当前物镜未接入视觉对焦评分')

    started = perf_counter()
    if (not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.ndim != 3
            or image.shape[2] != 3 or min(image.shape[:2]) < 24):
        raise ValueError('对焦评分需要最小 24×24 的原始 BGR8 图像')
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    height, width = gray.shape
    cells = []
    for row in range(3):
        for column in range(3):
            y = slice(row*height//3, (row+1)*height//3)
            x = slice(column*width//3, (column+1)*width//3)
            tile = gray[y, x]
            variance, edge_variance = _numpy_variances(tile, lambda _: True)
            blur = cv2.GaussianBlur(tile, (3, 3), .8)
            gx = cv2.Sobel(blur, cv2.CV_32F, 1, 0)
            gy = cv2.Sobel(blur, cv2.CV_32F, 0, 1)
            tenengrad = float((gx*gx + gy*gy)[2:-2, 2:-2].mean(dtype=np.float64))
            b, g, r = (channel.astype(np.int16) for channel in cv2.split(image[y, x]))
            chroma = np.maximum((r+b)/2-g, b-g)
            stained = ((chroma >= 10) & (tile < 245)) | ((chroma >= 4) & (tile < 205))
            maximum, minimum = np.maximum.reduce((r, g, b)), np.minimum.reduce((r, g, b))
            stain_fraction = float(stained.mean())
            clipped = float(((maximum >= 254) | (maximum <= 2)).mean())
            neutral_dark = float(((tile < 110) & (maximum-minimum < 12)).mean())
            cells.append(dict(id=len(cells)+1, variance=variance,
                              edge_var_ratio=edge_variance/variance if variance else 0.0,
                              tenengrad=tenengrad, content=variance > 0,
                              stain=stain_fraction > 0, stain_fraction=stain_fraction,
                              saturated=clipped >= .05, artifact=neutral_dark >= .02,
                              clipped_fraction=clipped, neutral_dark_fraction=neutral_dark))
    return dict(version=SCORING_VERSIONS[objective], size=[width, height], cells=cells,
                score_ms=(perf_counter()-started)*1000)


def timing_summary(samples):
    values = sorted(samples)
    n = len(values)
    return dict(count=n, p50=values[ceil(n * 0.50) - 1] if n else None,
                p95=values[ceil(n * 0.95) - 1] if n else None,
                max=values[-1] if n else None)


def _retake_reasons(record):
    grid = record.get('grid') or {}
    reasons = [grid['state']] if grid.get('state') in BLUR_STATES else []
    if (record.get('position') or {}).get('source') == UNCONFIRMED:
        reasons.append(UNCONFIRMED)
    return reasons


def _manual_review_reason(record):
    if record['quality_status'] == 'failed':
        return '质检失败'
    if (record.get('grid') or {}).get('state') == STATES[0]:
        return STATES[0]
    return None


def retake_list(records):
    retakes, review = [], []
    for record in records:
        if record['save_status'] != 'saved':
            continue
        grid = record.get('grid') or {}
        item = {key: record.get(key) for key in ('run_id', 'frame_id', 'row', 'column', 'segment')}
        item.update(x=record['position'].get('x'), y=record['position'].get('y'),
                    blurred_cell_ids=grid.get('blurred_cell_ids', []))
        reasons = _retake_reasons(record)
        if reasons:
            retakes.append(dict(item, reasons=reasons))
        reason = _manual_review_reason(record)
        if reason:
            review.append(dict(item, reasons=[reason], image_path=record.get('image_path'),
                               error=record.get('error')))
    return dict(retakes=retakes, manual_review=review)


def summarize_batch(records):
    records = list(records)
    saved = [record for record in records if record['save_status'] == 'saved']
    accepted = sum(record['status'] == 'accepted' for record in records)
    states = dict.fromkeys(STATES, 0)
    for record in saved:
        if record.get('grid'):
            states[record['grid']['state']] += 1
    return dict(
        attempted=len(records), accepted=accepted, saved=len(saved), failed_frames=len(records) - len(saved),
        save_failed=sum(record['save_status'] == 'failed' for record in records),
        quality_failed=sum(record['quality_status'] == 'failed' for record in saved),
        rejected=sum(record['status'] == 'rejected' for record in records),
        queue_dropped=sum(record['status'] == 'queue_dropped' for record in records),
        camera_gap=sum(record.get('camera_gap', 0) for record in records),
        states=states, retake_frames=sum(bool(_retake_reasons(record)) for record in saved),
        manual_review_frames=sum(bool(_manual_review_reason(record)) for record in saved),
        bytes_written=sum(record['bytes'] for record in saved),
        score_ms=timing_summary(record['grid']['score_ms'] for record in saved if record.get('grid')),
        write_ms=timing_summary(record['write_ms'] for record in saved),
        queue_wait_ms=timing_summary(record['queue_wait_ms'] for record in records
                                     if record.get('queue_wait_ms') is not None),
    )
