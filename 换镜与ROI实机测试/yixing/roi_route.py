"""Project detected 4× regions into stage coordinates and tile them at 10×."""
from itertools import product
from math import ceil, isfinite

from .turret import number


def vector(raw, name):
    if not isinstance(raw, (tuple, list)) or len(raw) != 2:
        raise ValueError(name+'须提供两个数值')
    return tuple(number(value, name) for value in raw)


def geometry(raw, image_size):
    if not isinstance(raw, dict) or raw.get('site_validated') is not True:
        raise ValueError('自动接扫须使用现场核对的 4× → 10× 视野和光心标定')
    if raw.get('image_size_4x') != list(image_size):
        raise ValueError('4× ROI 标定的原图尺寸与本次相机配置不符')
    rows = raw.get('pixel_to_xy_4x')
    if not isinstance(rows, (tuple, list)) or len(rows) != 2:
        raise ValueError('4× 像素到 XY 的标定须为 2×2 矩阵')
    matrix = tuple(vector(row, '4× 像素到 XY 标定') for row in rows)
    (a, b), (c, d) = matrix
    det = a*d-b*c
    if not isfinite(det) or det == 0:
        raise ValueError('4× 像素到 XY 的标定不可逆')
    size = vector(raw.get('view_xy_10x'), '10× 可用视野宽高')
    if min(size) <= 24:
        raise ValueError('10× 可用视野须大于 XY 到位误差')
    return matrix, vector(raw.get('center_offset_xy'), '换镜光心偏移'), size


def checked_box(box, size):
    if (not isinstance(box, (tuple, list)) or len(box) != 4
            or any(type(value) is not int for value in box)):
        raise ValueError('4× ROI 像素边界无效')
    x0, y0, x1, y1 = box
    if not (0 <= x0 < x1 <= size[0] and 0 <= y0 < y1 <= size[1]):
        raise ValueError('4× ROI 像素边界超出相机画面')
    return x0, y0, x1, y1


def precision_views(raw, image_size):
    if not isinstance(raw, dict) or raw.get('site_validated') is not True:
        raise ValueError('整块 ROI 精扫须配置已核对的两档视野宽高')
    if raw.get('image_size_4x') != list(image_size):
        raise ValueError('视野标定尺寸与本次原图尺寸不符')
    views = tuple(vector(raw.get(f'view_xy_{lens}x'), f'{lens}× 可用视野宽高')
                  for lens in (4, 10))
    if any(min(view) <= 24 for view in views):
        raise ValueError('两档视野都须大于 XY 到位误差')
    return views


def precision_routes(centers, views, tolerances, max_points):
    """Cover the same bounding rectangle of confirmed 4× fields at both magnifications."""
    bounds = tuple((min(axis)-width/2, max(axis)+width/2)
                   for axis, width in zip(zip(*centers), views[0]))
    routes = []
    for view in views:
        axes = []
        for axis, (low, high), width in zip('XY', bounds, view):
            usable = width-2*tolerances[axis]-2
            span = high-low
            pitch = usable*.8
            if pitch <= 0 or not isfinite(span) or span > max_points*pitch:
                raise ValueError('ROI 精扫路线超出点数上限或视野过小')
            count = max(1, 1+ceil((span-usable)/pitch))
            if count == 1:
                axes.append([round((low+high)/2)])
            else:
                spacing = (span-usable)/(count-1)
                axes.append([round(low+usable/2+i*spacing) for i in range(count)])
        xs, ys = axes
        if len(xs)*len(ys) > max_points:
            raise ValueError('ROI 精扫路线超出点数上限')
        routes.append([(x,y) for i,x in enumerate(xs)
                       for y in (ys if i%2 == 0 else reversed(ys))])
    return routes


def plan_roi_points(regions, calibration, image_size, tolerances, max_points):
    matrix, offset, view = calibration
    usable = tuple(width-2*tolerances[axis]-2 for axis, width in zip('XY', view))
    points = {}
    for (x, y), box in regions:
        corners = []
        x0, y0, x1, y1 = checked_box(box, image_size)
        for px, py in product((x0, x1), (y0, y1)):
            pixel = px-image_size[0]/2, py-image_size[1]/2
            corners.append(tuple(origin+shift+sum(a*b for a, b in zip(row, pixel))
                                 for origin, shift, row in zip((x, y), offset, matrix)))
        axes = []
        for coords, width in zip(zip(*corners), usable):
            low, high = min(coords), max(coords)
            span = high-low
            if not isfinite(span) or span > max_points*width:
                raise ValueError('10× ROI 路线超出点数上限，请核对视野标定')
            count = max(1, ceil(span/width))
            spacing = span/count
            axes.append([round(low+(index+.5)*spacing) for index in range(count)])
        xs, ys = axes
        if len(xs)*len(ys) > max_points:
            raise ValueError('10× ROI 路线超出点数上限')
        for index, stage_y in enumerate(ys):
            for stage_x in xs if index%2 == 0 else reversed(xs):
                points[(stage_x, stage_y)] = None
                if len(points) > max_points:
                    raise ValueError('10× ROI 路线超出点数上限')
    return list(points)
