"""Stopped-frame focus strategy. Inputs are measurements, never device handles."""
from dataclasses import dataclass
from itertools import combinations
from math import hypot, isfinite
from statistics import median


SCORING_VERSION = 'focus-grid-4x-v1'
SCORING_VERSIONS = {'4×': SCORING_VERSION, '10×': 'focus-grid-10x-v1'}
MAX_FRAMES = 24
CAMERA_KEYS = {'exposure', 'gain', 'brightness', 'contrast', 'white_balance',
               'auto_exposure', 'auto_wb', 'wb_temperature'}


class ReviewRequired(RuntimeError):
    """The point has no verified focus. The caller must pause."""


def number(value):
    return ((type(value) is float and isfinite(value))
            or (type(value) is int and abs(value) <= 2**53))


def integer(value):
    return type(value) is int and -2**31 <= value < 2**31


def pair(values):
    if not isinstance(values, (tuple, list)) or len(values) != 2 or not all(map(integer, values)):
        raise ValueError('位置范围须填写两个 SDK 原数值整数')
    if values[0] >= values[1]:
        raise ValueError('位置范围必须递增')
    return tuple(values)


@dataclass(frozen=True)
class FocusProfile:
    site: str
    xy: tuple
    r: int
    r_tol: int
    outer: tuple
    inner: tuple
    search: tuple
    velocity: int
    accel: int
    decel: int
    arrival: int
    stable: int
    fine: int
    coarse: int
    segment_s: int
    point_s: int
    camera_size: tuple
    camera_properties: dict
    stack: tuple
    min_contrast: float
    min_stain: float
    min_score: float | None
    delta_score: float | None
    direct_score: float | None
    inherit_radius: int
    plane_enabled: bool
    objective: str = '4×'

    @classmethod
    def load(cls, data, *, objective='4×'):
        if not isinstance(data, dict) or type(data.get('version')) is not int or data['version'] != 1:
            raise ValueError('需要版本 1 的现场对焦配置')
        if objective not in SCORING_VERSIONS or data.get('objective') != objective or data.get('near_direction') != -1:
            raise ValueError(f'对焦配置须属于已核准的 {objective} 物镜，且 Z− 靠近物镜')
        site = data.get('setup_id')
        if not isinstance(site, str) or not site.strip() or len(site) > 120:
            raise ValueError('须填写本次零点和装夹标识')
        try:
            xy = tuple(pair(bounds) for bounds in data['xy'])
            outer, search = pair(data['z_outer']), pair(data['z_search'])
            margin = data['z_margin']
            r, r_tol = data['r_position'], data['r_tolerance']
            velocity, accel, decel = (data[key] for key in ('velocity', 'acceleration', 'deceleration'))
            arrival, stable = data['arrival_tolerance'], data['stable_tolerance']
            fine, coarse = data['fine_step'], data['coarse_step']
            segment_s, point_s = data['segment_timeout_s'], data['point_timeout_s']
            size, properties = data['camera']['size'], data['camera']['properties']
        except (KeyError, TypeError) as exc:
            raise ValueError('现场对焦配置缺少有效的安全、运动或相机字段') from exc
        limits = (r_tol, velocity, accel, decel, arrival, stable, fine, coarse, segment_s, point_s)
        if len(xy) != 2 or not integer(r) or any(not integer(v) or v <= 0 for v in limits):
            raise ValueError('轴范围、速度、步距、容差及超时参数无效')
        if (r_tol >= 10000 or velocity > 50000 or max(accel, decel) > 25000
                or stable > arrival or fine <= 2 * (arrival + stable) or coarse < fine
                or not 1 <= segment_s <= min(60, point_s) or point_s > 900):
            raise ValueError('速度、停稳容差、可分辨步距或截止时间不符合 Phase 1 限制')
        if (not isinstance(margin, list) or len(margin) != 2
                or any(not integer(v) or v <= arrival for v in margin)):
            raise ValueError('两侧 Z 余量均须是大于到位容差的整数')
        inner = (outer[0] + margin[0], outer[1] - margin[1])
        if not inner[0] <= search[0] < search[1] <= inner[1] or search[1]-search[0] < 2*fine:
            raise ValueError('Z 搜索窗须位于内缩指令区间，且能容纳至少三个细采样高度')
        if not isinstance(size, list) or len(size) != 2 or any(not integer(v) or v < 24 for v in size):
            raise ValueError('须填写现场相机帧尺寸')
        if (not isinstance(properties, dict) or not {'exposure', 'gain'} <= properties.keys()
                or properties.keys() - CAMERA_KEYS or not all(map(number, properties.values()))):
            raise ValueError('须填写现场已核对的固定曝光、增益和可读相机设置')
        stack = data.get('stack_targets', [])
        if (not isinstance(stack, list) or len(stack) > MAX_FRAMES
                or any(not integer(z) or not search[0] <= z <= search[1] for z in stack)):
            raise ValueError('Z 栈目标需为已核准搜索窗内的整数，最多 24 张')
        quality = data.get('quality')
        contrast, stain = 2.0, .01
        floor = delta = direct = None
        if quality is not None:
            if (not isinstance(quality, dict) or quality.get('version') != SCORING_VERSIONS[objective]
                    or quality.get('site_validated') is not True):
                raise ValueError('质量门槛需有同配置、同评分版本的现场留出验收')
            contrast, stain, floor, delta = (quality.get(k) for k in
                                            ('min_contrast', 'min_stain', 'min_score', 'delta_score'))
            direct = quality.get('direct_score')
            if (not all(number(v) and v > 0 for v in (contrast, stain, floor, delta))
                    or contrast > 255 or stain > 1
                    or (direct is not None and (not number(direct) or direct < floor
                                                or quality.get('direct_validated') is not True))):
                raise ValueError('内容、合焦、重复性或直通门槛无效')
        radius, plane_enabled = data.get('inherit_radius', 0), data.get('plane_enabled', False)
        if (not integer(radius) or radius < 0 or type(plane_enabled) is not bool
                or (plane_enabled and (not radius or data.get('plane_validated') is not True))
                or (radius and (floor is None or data.get('inheritance_validated') is not True))):
            raise ValueError('焦位继承与平面预测须分别完成现场验证')
        return cls(site, xy, r, r_tol, outer, inner, search, velocity, accel, decel, arrival,
                   stable, fine, coarse, segment_s, point_s, tuple(size), dict(properties),
                   tuple(stack), contrast, stain, floor, delta, direct, radius, plane_enabled, objective)

    def target(self, z):
        if not integer(z) or not self.inner[0] <= z <= self.inner[1] or not self.search[0] <= z <= self.search[1]:
            raise ValueError('拒绝发送已核准 Z 对焦窗外的目标')
        return z


@dataclass(frozen=True)
class Sample:
    target: int | None
    actual_z: float
    token: str
    frame_id: int
    cells: tuple


def supported(cell, profile):
    return (cell['content'] and cell['variance'] >= profile.min_contrast**2
            and cell['stain'] and cell['stain_fraction'] >= profile.min_stain
            and not (cell['saturated'] or cell['artifact']))


def comparison(rows, profile):
    """Use support from the group, including sharp candidates after a blurry first frame."""
    return tuple(i for i in range(9)
                 if any(supported(row.cells[i], profile) for row in rows)
                 and not any(row.cells[i]['saturated'] or row.cells[i]['artifact'] for row in rows))


def score(row, indices, profile):
    # Score every fixed cell. The variance floor suppresses normalized sensor noise.
    variance_floor = profile.min_contrast**2
    return median(row.cells[i]['edge_var_ratio'] * min(1, row.cells[i]['variance']/variance_floor)
                  for i in indices)


def accepted(row, indices, profile, floor):
    return bool(indices) and all(supported(row.cells[i], profile)
                                 and row.cells[i]['edge_var_ratio'] >= floor for i in indices)


def peak(rows, profile):
    indices = comparison(rows, profile)
    if not indices or len(rows) < 3:
        return None
    ordered = sorted(rows, key=lambda row: row.actual_z)
    scores = [score(row, indices, profile) for row in ordered]
    best = max(range(len(ordered)), key=scores.__getitem__)
    if best in (0, len(ordered)-1):
        return None
    height = scores[best]
    if height - max(scores[best-1], scores[best+1]) <= profile.delta_score:
        return None
    if any(height - value <= profile.delta_score for i, value in enumerate(scores) if i != best):
        return None
    return ordered[best-1:best+2], indices


def fit_plane(points):
    count = len(points)
    x0, y0, z0 = (sum(values)/count for values in zip(*points))
    centered = [(x-x0, y-y0, z-z0) for x, y, z in points]
    xx = sum(x*x for x, _, _ in centered)
    yy = sum(y*y for _, y, _ in centered)
    xy = sum(x*y for x, y, _ in centered)
    determinant = xx*yy-xy*xy
    if determinant <= 1e-6*max(xx, yy)**2:
        return None
    xz = sum(x*z for x, _, z in centered)
    yz = sum(y*z for _, y, z in centered)
    a = (xz*yy-yz*xy)/determinant
    b = (yz*xx-xz*xy)/determinant
    return lambda x, y: z0+a*(x-x0)+b*(y-y0)


def inside_triangle(x, y, triangle):
    edges = [(bx-ax)*(y-ay)-(by-ay)*(x-ax)
             for (ax, ay, _), (bx, by, _) in zip(triangle, (*triangle[1:], triangle[0]))]
    return (min(edges) >= 0 or max(edges) <= 0) and any(edges)


def predict_seed(profile, anchors, x, y):
    if not profile.inherit_radius:
        return None
    close = sorted((p for p in anchors if hypot(p[0]-x, p[1]-y) <= profile.inherit_radius),
                   key=lambda p: hypot(p[0]-x, p[1]-y))
    if not close:
        return None
    candidates = []
    if profile.plane_enabled and len(close) >= 4 and any(
            inside_triangle(x, y, triangle) for triangle in combinations(close, 3)):
        validation = [fit_plane(close[:i]+close[i+1:]) for i in range(len(close))]
        if all(fit and abs(fit(px, py)-z) <= profile.fine
               for fit, (px, py, z) in zip(validation, close)):
            fit = fit_plane(close)
            if fit:
                candidates.append(round(fit(x, y)))
    candidates.append(round(close[0][2]))
    return next((target for target in candidates if profile.search[0] <= target <= profile.search[1]), None)


def find_focus(profile, take, seed=None):
    """Return a new verified sample. The caller owns frame/position validation and stopping."""
    if profile.min_score is None:
        raise ValueError('自动合焦须先完成现场质量标定；可先执行标定 Z 栈')
    rows = [take(seed, '初始帧' if seed is None else '预测起拍')]
    center = round(rows[0].actual_z)
    profile.target(center)
    if profile.direct_score is not None:
        cells = comparison(rows, profile)
        flagged = any(cell['saturated'] or cell['artifact'] for cell in rows[0].cells)
        if not flagged and accepted(rows[0], cells, profile, profile.direct_score):
            return rows[0], '原位直通', cells

    used = {center}

    def sample(target, purpose):
        if (target not in used and profile.search[0] <= target <= profile.search[1]
                and all(abs(target-row.actual_z) > profile.arrival + 2*profile.stable for row in rows)
                and len(used) < MAX_FRAMES-1):
            used.add(target)
            row = take(target, purpose)
            if all(abs(row.actual_z-old.actual_z) > 2*profile.stable for old in rows):
                rows.append(row)

    for step in (profile.fine, 2*profile.fine):
        for direction in (1, -1):
            sample(center+direction*step, '局部微调')
        if peak(rows, profile):
            break
    if not peak(rows, profile):
        low, high = profile.search
        for distance in range(profile.coarse, max(center-low, high-center)+profile.coarse, profile.coarse):
            for target in (min(high, center+distance), max(low, center-distance)):
                sample(target, '有界粗搜')
            if peak(rows, profile) or len(used) >= MAX_FRAMES-1:
                break
    while (bracket := peak(rows, profile)):
        (left, best, right), indices = bracket
        gaps = ((left, best), (best, right))
        a, b = max(gaps, key=lambda pair: pair[1].actual_z-pair[0].actual_z)
        if b.actual_z-a.actual_z < 2*profile.fine:
            if not accepted(best, indices, profile, profile.min_score):
                raise ReviewRequired('实测峰未通过内容及清晰度门槛')
            returned = take(profile.target(round(best.actual_z)), '回位复拍')
            if (abs(returned.actual_z-best.actual_z) > profile.arrival
                    or not accepted(returned, indices, profile, profile.min_score)
                    or score(returned, indices, profile) < score(best, indices, profile)-profile.delta_score):
                raise ReviewRequired('回位新帧未通过 Z 与清晰度复核')
            return returned, '复拍合格', indices
        previous = len(rows)
        sample(round((a.actual_z+b.actual_z)/2), '实测细扫')
        if len(rows) == previous:
            break
    raise ReviewRequired('预算或边界内未找到可复拍的显著内峰')
