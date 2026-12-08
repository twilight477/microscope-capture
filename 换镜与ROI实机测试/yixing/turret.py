"""Four physical turret slots and a pure, absolute-coordinate route planner."""
from dataclasses import dataclass
from math import ceil, floor, isfinite
from pathlib import Path

from .store import read_json, write_json


def number(value, name, *, positive=False):
    if type(value) not in (int, float) or not isfinite(value) or (positive and value <= 0):
        raise ValueError(f'{name} 须为有效的{"正" if positive else "有限"}数值')
    return value


def interval(value, name, length=2):
    if not isinstance(value, (tuple, list)) or len(value) != length:
        raise ValueError(f'{name} 格式无效')
    result = tuple(number(v, name) for v in value)
    if any(result[i] >= result[i + length // 2] for i in range(length // 2)):
        raise ValueError(f'{name} 上下界无效')
    return result


@dataclass(frozen=True)
class Slot:
    objective: str
    offset: float
    enabled: bool
    oil: bool
    oil_radius: float
    z_range: tuple | None


@dataclass(frozen=True)
class Turret:
    slots: tuple[Slot, ...]
    revolution: float
    wrap: bool
    tolerance: float
    stable: float
    brake_margin: float
    velocity: float
    accel: float
    decel: float
    clearance: tuple
    z_target: float
    park: tuple
    seating_di: int | None

    @classmethod
    def load(cls, data):
        if not isinstance(data, dict) or type(data.get('version')) is not int or data['version'] != 1:
            raise ValueError('须提供 v1 转盘配置')
        rows = data.get('slots')
        if not isinstance(rows, list) or len(rows) != 4:
            raise ValueError('须按物理顺序提供四个孔位')
        rev = number(data.get('rev_pulses'), '整圈脉冲', positive=True)
        tolerance = number(data.get('r_tolerance'), 'R 到位容差', positive=True)
        stable = number(data.get('r_stable_tolerance'), 'R 停稳容差', positive=True)
        margin = number(data.get('r_brake_margin'), 'R 制动余量', positive=True)
        if stable > tolerance or margin < tolerance:
            raise ValueError('R 制动余量须覆盖到位容差，到位容差须覆盖停稳容差')
        if type(data.get('allow_360_wrap')) is not bool:
            raise ValueError('R 跨圈核准须为布尔值')
        slots = []
        for row in rows:
            if not isinstance(row, dict) or row.get('objective') not in ('4×', '10×', '20×', '40×', '100×', '空孔'):
                raise ValueError('无效物镜或空孔')
            objective = row['objective']
            enabled, oil = row.get('enabled'), row.get('is_oil')
            if type(enabled) is not bool or type(oil) is not bool or (objective == '空孔' and (enabled or oil)):
                raise ValueError('孔位启用和油镜标志无效')
            if objective == '100×' and not oil:
                raise ValueError('100× 须保留油镜禁行标记')
            radius = number(row.get('oil_radius'), '油镜禁行半宽', positive=True) if oil else 0
            if radius + margin >= rev / 2:
                raise ValueError('油镜禁行区过宽')
            slots.append(Slot(objective, number(row.get('offset_from_slot0'), '槽位偏置'),
                              enabled, oil, radius,
                              interval(row['z_range'], '物镜 Z 范围') if row.get('z_range') is not None else None))
        objectives = [s.objective for s in slots if s.objective != '空孔']
        offsets = [s.offset for s in slots]
        if len(set(objectives)) != len(objectives) or offsets[0] != 0 or any(
                a - b <= 2 * tolerance for a, b in zip(offsets, offsets[1:] + [-rev])):
            raise ValueError('物镜不得重复，实测偏置须按 R 负向排序且孔位容差不得重叠')
        clearance = interval(data.get('z_clearance_range'), 'Z 避让区')
        target = number(data.get('z_clearance_target'), 'Z 避让目标')
        if not clearance[0] + 10 < target < clearance[1] - 10:
            raise ValueError('Z 避让目标须留足停稳余量')
        seating_di = data.get('seating_di')
        if seating_di is not None and (type(seating_di) is not int or not 0 <= seating_di < 32):
            raise ValueError('落座 DI 须为有效的位号')
        return cls(tuple(slots), rev, data['allow_360_wrap'], tolerance, stable, margin,
                   number(data.get('r_velocity'), 'R 速度', positive=True),
                   number(data.get('r_accel'), 'R 加速', positive=True),
                   number(data.get('r_decel'), 'R 减速', positive=True),
                   clearance, target, interval(data.get('xy_park_bounds'), '换镜 XY 安全区', 4), seating_di)

    def slot(self, index):
        if type(index) is not int or not 0 <= index < 4:
            raise ValueError('孔位须为 0 至 3')
        return self.slots[index]

    def aligned(self, current, anchor, index):
        phase = current - (anchor + self.slot(index).offset)
        return abs(phase - round(phase / self.revolution) * self.revolution) <= self.tolerance


def plan_turret_move(config, anchor, current, current_slot, target_slot, limits, *, cross_turn=False):
    """Return an exact absolute target. Both ends of an arc include stopping margin."""
    number(anchor, 'R 锚点')
    number(current, 'R 当前位置')
    low, high = interval(limits, 'R 驱动限位')
    origin, target = config.slot(current_slot), config.slot(target_slot)
    if not config.aligned(current, anchor, current_slot):
        raise ValueError('R 当前位置与核准孔位不符')
    if not target.enabled or target.objective == '空孔':
        raise ValueError('目标孔位未启用')
    if current_slot == target_slot:
        if not low <= current <= high:
            raise ValueError('R 当前孔位超出驱动限位')
        return current
    if origin.oil or target.oil:
        raise ValueError('油镜进出须独立核准，当前仅支持普通换镜')

    revolution = config.revolution
    base = anchor + target.offset
    if config.wrap and cross_turn:
        turn = floor((current - base) / revolution)
        candidates = (base + turn * revolution, base + (turn + 1) * revolution)
    else:
        if abs(current - (anchor + origin.offset)) > config.tolerance:
            raise ValueError('R 当前圈未开放跨圈，须重新核对锚点')
        candidates = (base,)

    for end in sorted(candidates, key=lambda x: (abs(x - current), x)):
        start, stop = sorted((current, end))
        start -= config.brake_margin
        stop += config.brake_margin
        if start < low or stop > high:
            continue
        for oil in config.slots:
            if oil.oil:
                center = anchor + oil.offset
                if ceil((start - oil.oil_radius - center) / revolution) <= floor(
                        (stop + oil.oil_radius - center) / revolution):
                    break
        else:
            return end
    raise ValueError('R 两侧候选路径均受驱动限位、跨圈授权或油镜禁行区约束')


def read_configuration(path):
    return Turret.load(read_json(Path(path)))


def save_configuration(path, data):
    """Save only physical configuration. Session identities and approvals stay in memory."""
    config = Turret.load(data)
    write_json(path, dict(version=1, rev_pulses=config.revolution, allow_360_wrap=config.wrap,
                         r_tolerance=config.tolerance, r_stable_tolerance=config.stable,
                         r_brake_margin=config.brake_margin, r_velocity=config.velocity,
                         r_accel=config.accel, r_decel=config.decel, z_clearance_range=config.clearance,
                         z_clearance_target=config.z_target, xy_park_bounds=config.park,
                         seating_di=config.seating_di,
                         slots=[dict(objective=slot.objective, offset_from_slot0=slot.offset,
                                     enabled=slot.enabled, is_oil=slot.oil, oil_radius=slot.oil_radius,
                                     z_range=slot.z_range) for slot in config.slots]))
    return config
