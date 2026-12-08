"""Pure 4× frame analysis and calibrated XY projection for offline ROI replay."""

from dataclasses import dataclass
from math import ceil, isfinite
from time import perf_counter

import cv2
import numpy as np
from PIL import Image

from .focus_grid import as_image

WIDTH, HEIGHT = 320, 240
PIXEL_Y, PIXEL_X = np.indices((HEIGHT, WIDTH), dtype=np.float64)
METHODS = ('v0', 'v0_corrected', 'hsv', 'gray_otsu')
UNOBSERVED, BLANK, REVIEW, POSITIVE = range(4)


@dataclass(frozen=True)
class Thresholds:
    weak_s: float = .025
    strong_s: float = .045
    blank_darkness: float = .08
    usable_value_min: float = .20

    def __post_init__(self):
        values = (self.weak_s, self.strong_s, self.blank_darkness, self.usable_value_min)
        if any(type(value) not in (int, float) or not 0 < value < 1 for value in values):
            raise ValueError('ROI 门槛须为 0 与 1 之间的数值')
        if self.weak_s >= self.strong_s:
            raise ValueError('弱饱和度门槛须小于强门槛')


@dataclass(frozen=True)
class BlankReference:
    rgb: tuple[float, float, float]
    noise_s99: float

    def __post_init__(self):
        if (len(self.rgb) != 3 or any(not 1 <= channel < 254 for channel in self.rgb)
                or not 0 <= self.noise_s99 < 1):
            raise ValueError('空白参考的通道或噪声门槛无效')


@dataclass
class Mask:
    state: np.ndarray
    whole: float
    cells: tuple[float, ...]
    keep: bool


@dataclass
class FrameResult:
    thumbnail: np.ndarray
    masks: dict[str, Mask | None]
    brightness: np.ndarray | None
    possible_artifact: np.ndarray
    ms: dict[str, float | None]
    resize_ms: float


def thumbnail(image, pixel_format='RGB'):
    rgb = as_image(image, pixel_format)
    if rgb.mode != 'RGB':
        raise ValueError('ROI 输入须为 RGB 或 BGR')
    return np.asarray(rgb.resize((WIDTH, HEIGHT), Image.Resampling.BOX))


def estimate_blank_reference(patch):
    """Validate an operator-selected patch for stability, without guessing its provenance."""
    pixels = np.asarray(patch.convert('RGB')).reshape(-1, 3)
    if min(patch.size) < 8:
        raise ValueError('空白参考区域至少 8×8 像素')
    median = np.median(pixels, axis=0)
    if median.min() < 48 or np.mean(np.any(pixels >= 254, axis=1)) > .01:
        raise ValueError('空白参考亮度过低或有过多饱和像素')
    relative = pixels / median
    noise = np.quantile(abs(relative - 1).max(axis=1), .99)
    high, low = relative.max(axis=1), relative.min(axis=1)
    noise_s99 = float(np.quantile((high - low) / np.maximum(high, 1e-6), .99))
    if noise > .12 or noise_s99 > .08:
        raise ValueError('空白参考不均匀或包含明显结构')
    return BlankReference(tuple(map(float, median)), noise_s99)


def _v0(red, green, blue):
    chroma = np.maximum((red + blue) / 2 - green, blue - green)
    gray = (red + green + blue) / 3
    return ((chroma >= 10) & (gray < 245)) | ((chroma >= 4) & (gray < 205))


def _mask(positive, *, review=False, retain_small=False):
    whole = float(positive.mean())
    rows = np.array_split(positive, 3, axis=0)
    cells = tuple(float(cell.mean()) for row in rows for cell in np.array_split(row, 3, axis=1))
    keep = whole >= .02 or max(cells) >= .03
    state = np.full(positive.shape, BLANK, np.uint8)
    np.copyto(state, REVIEW, where=np.broadcast_to(review, positive.shape))
    state[positive] = POSITIVE if keep or retain_small else BLANK
    return Mask(state, whole, cells, keep)


def _artifact_candidates(dark, weak, strong, usable):
    possible = dark & (~weak | ~usable)
    _, shapes, stats, _ = cv2.connectedComponentsWithStats((dark | strong).astype(np.uint8))
    x, y, width, height, _ = stats.T
    long, short = np.maximum(width, height), np.minimum(width, height)
    touches_edge = (x == 0) | (y == 0) | (x + width == WIDTH) | (y + height == HEIGHT)
    flagged = (long >= 32) & ((long >= 8 * short) | (touches_edge & (long >= 5 * short)))
    flagged[0] = False
    return possible | flagged[shapes]


def analyze_frame(image, *, pixel_format='RGB', reference=None, thresholds=Thresholds(), gray_cut=None):
    """Analyze canonical pixels without I/O, hardware, or session state."""
    start = perf_counter()
    rgb = thumbnail(image, pixel_format)
    resize_ms = (perf_counter() - start) * 1000
    timings = {}
    masks = dict.fromkeys(METHODS)

    start = perf_counter()
    channels = tuple(channel.astype(np.float32) for channel in cv2.split(rgb))
    split_ms = (perf_counter() - start) * 1000
    start = perf_counter()
    masks['v0'] = _mask(_v0(*channels))
    v0_ms = (perf_counter() - start) * 1000
    timings['v0'] = resize_ms + split_ms + v0_ms

    start = perf_counter()
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    if gray_cut is not None:
        masks['gray_otsu'] = _mask(gray <= gray_cut)
    timings['gray_otsu'] = (resize_ms + (perf_counter() - start) * 1000
                           if gray_cut is not None else None)

    if reference is None:
        # v0 stays available as evidence without assigning its fixed thresholds to HSV.
        masks['hsv'] = Mask(np.full((HEIGHT, WIDTH), REVIEW, np.uint8), 0., (0.,) * 9, False)
        timings.update(v0_corrected=None, hsv=None)
        return FrameResult(rgb, masks, None, np.zeros((HEIGHT, WIDTH), bool), timings, resize_ms)

    start = perf_counter()
    relative = tuple(channel / value for channel, value in zip(channels, reference.rgb))
    correction_ms = split_ms + (perf_counter() - start) * 1000
    start = perf_counter()
    corrected = [np.trunc(np.clip(channel * 245, 0, 255)) for channel in relative]
    masks['v0_corrected'] = _mask(_v0(*corrected))
    timings['v0_corrected'] = resize_ms + correction_ms + (perf_counter() - start) * 1000

    start = perf_counter()
    red, green, blue = relative
    value = np.maximum(np.maximum(red, green), blue)
    low = np.minimum(np.minimum(red, green), blue)
    saturation = (value - low) / np.maximum(value, 1e-6)
    weak = saturation >= max(thresholds.weak_s, reference.noise_s99 + .005)
    strong = saturation >= max(thresholds.strong_s, reference.noise_s99 + .015)
    brightness = (red + green + blue) / 3
    dark = brightness < 1 - thresholds.blank_darkness
    raw_r, raw_g, raw_b = channels
    raw_value = np.maximum(np.maximum(raw_r, raw_g), raw_b)
    raw_low = np.minimum(np.minimum(raw_r, raw_g), raw_b)
    neutral_dark = dark & ((raw_value - raw_low) < .025 * np.maximum(raw_value, 1))
    clipped = (channels[0] >= 254) | (channels[1] >= 254) | (channels[2] >= 254)
    usable = (value >= thresholds.usable_value_min) & ~clipped & ~neutral_dark
    possible_artifact = _artifact_candidates(dark, weak, strong, usable)
    review = weak | dark | clipped | (brightness > 1 + thresholds.blank_darkness)
    masks['hsv'] = _mask(strong & usable, review=review, retain_small=True)
    timings['hsv'] = resize_ms + correction_ms + (perf_counter() - start) * 1000
    return FrameResult(rgb, masks, brightness, possible_artifact, timings, resize_ms)


def preview_decision(result, reference):
    """Only a calibrated, unambiguous blank frame can skip acquisition."""
    if reference is None:
        return 'roi' if result.masks['v0'].keep else 'review'
    mask = result.masks['hsv']
    if mask.keep:
        return 'roi'
    if np.all(mask.state == BLANK) and not result.possible_artifact.any():
        return 'blank'
    return 'review'


@dataclass(frozen=True)
class Geometry:
    bounds: tuple[float, float, float, float]
    # Matrix columns are stage XY displacement per thumbnail pixel along image x and y.
    pixel_to_xy: tuple[tuple[float, float], tuple[float, float]]
    grid_step: float

    def __post_init__(self):
        matrix = np.asarray(self.pixel_to_xy)
        if (matrix.shape != (2, 2) or not np.isfinite(matrix).all()
                or not all(isfinite(n) for n in (*self.bounds, self.grid_step))):
            raise ValueError('4× 标定须提供有限的 2×2 变换与地图范围')
        x0, y0, x1, y1 = self.bounds
        if not x0 < x1 or not y0 < y1 or self.grid_step <= 0:
            raise ValueError('地图范围或网格间距无效')
        if np.linalg.svd(matrix, compute_uv=False)[-1] <= 1e-9:
            raise ValueError('4× 像素到平台变换不可逆')
        w, h = (x1 - x0) / self.grid_step, (y1 - y0) / self.grid_step
        if w > 8192 or h > 8192 or ceil(w) * ceil(h) > 6_000_000:
            raise ValueError('4× 分析地图超出 600 万网格或单边 8192 的离线预算')

    @property
    def shape(self):
        x0, y0, x1, y1 = self.bounds
        return ceil((y1 - y0) / self.grid_step), ceil((x1 - x0) / self.grid_step)

    def grid_box(self, box):
        x0, y0, x1, y1 = box
        ox, oy = self.bounds[:2]
        step = self.grid_step
        height, width = self.shape
        return [ox + x0 * step, oy + y0 * step,
                self.bounds[2] if x1 == width else ox + x1 * step,
                self.bounds[3] if y1 == height else oy + y1 * step]


class Atlas:
    """Fixed-grid mosaic. RGB picks the first sample, while evidence takes the maximum."""

    def __init__(self, geometry):
        self.geometry = geometry
        self.rgb = np.zeros((*geometry.shape, 3), np.uint8)
        self.coverage = np.zeros(geometry.shape, bool)
        self.masks = {name: np.zeros(geometry.shape, np.uint8) for name in METHODS}
        self.brightness = np.full(geometry.shape, np.nan, np.float32)
        self.artifact = np.zeros(geometry.shape, bool)
        self.frames = []

    def add(self, frame_id, xy, result):
        geometry = self.geometry
        height, width = geometry.shape
        step = geometry.grid_step
        matrix = np.asarray(geometry.pixel_to_xy) / step
        center = (np.asarray(xy) - geometry.bounds[:2]) / step - .5
        offset = center - matrix @ ((WIDTH - 1) / 2, (HEIGHT - 1) / 2)
        corners = np.asarray([[-.5, -.5], [WIDTH - .5, -.5],
                              [-.5, HEIGHT - .5], [WIDTH - .5, HEIGHT - .5]])
        edges = corners @ matrix.T + offset
        lows = np.maximum(np.floor(edges.min(axis=0)), 0)
        highs = np.minimum(np.ceil(edges.max(axis=0)) + 1, (width, height))
        if np.any(highs <= lows):
            return False
        x0, y0 = map(int, lows)
        x1, y1 = map(int, highs)
        target = np.s_[y0:y1, x0:x1]
        affine = np.column_stack((matrix, offset - (x0, y0)))

        def warp(data, interpolation):
            return cv2.warpAffine(data, affine, (x1 - x0, y1 - y0), flags=interpolation)

        nearest = cv2.INTER_NEAREST
        observed = warp(np.ones((HEIGHT, WIDTH), np.uint8), nearest).astype(bool)
        # Project source pixel centers too so small positives survive a coarser map.
        gx = matrix[0, 0] * PIXEL_X + matrix[0, 1] * PIXEL_Y + offset[0] + .5
        gy = matrix[1, 0] * PIXEL_X + matrix[1, 1] * PIXEL_Y + offset[1] + .5
        xmax = (geometry.bounds[2] - geometry.bounds[0]) / step
        ymax = (geometry.bounds[3] - geometry.bounds[1]) / step
        valid = (gx >= 0) & (gx < xmax) & (gy >= 0) & (gy < ymax)
        iy = gy[valid].astype(np.intp) - y0
        ix = gx[valid].astype(np.intp) - x0
        observed &= ((np.arange(x0, x1)[None, :] + .5 < xmax)
                     & (np.arange(y0, y1)[:, None] + .5 < ymax))
        if not observed.any() and not ix.size:
            return False
        coverage = self.coverage[target]
        first = observed & ~coverage
        self.rgb[target][first] = warp(result.thumbnail, nearest)[first]
        rim = ~observed[iy, ix] & ~coverage[iy, ix]
        self.rgb[target][iy[rim], ix[rim]] = result.thumbnail[valid][rim]
        coverage |= observed
        coverage[iy, ix] = True
        for name, mask in result.masks.items():
            if mask is None:
                continue
            state = warp(mask.state, nearest)
            state[~observed] = UNOBSERVED
            source = mask.state[valid]
            np.maximum.at(state, (iy, ix), source)
            np.maximum(self.masks[name][target], state, out=self.masks[name][target])
        if result.brightness is not None:
            field = self.brightness[target]
            positive = self.masks['hsv'][target] == POSITIVE
            source_positive = warp((result.masks['hsv'].state == POSITIVE).astype(np.uint8), nearest) != 0
            chosen = observed & (np.isnan(field) | (positive & source_positive))
            field[chosen] = warp(result.brightness, nearest)[chosen]
        artifact = observed & warp(result.possible_artifact.astype(np.uint8), nearest).astype(bool)
        artifact[iy[result.possible_artifact[valid]], ix[result.possible_artifact[valid]]] = True
        self.artifact[target] |= artifact
        self.frames.append((frame_id, x0, y0, x1, y1))
        return True
