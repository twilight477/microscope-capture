"""固定XY的Z序列采集；支持受限的单视野试验找焦；默认仅预览。"""
import argparse
import csv
import ctypes as C
import importlib.util
from inspect import signature
import json
import math
import os
from pathlib import Path
import sys
import time

BASE = Path(__file__).resolve().parent
REVISION = 'FOCUS-STACK-9'
AXES = {'X': 1, 'Y': 2, 'Z': 3}
H, I, D = C.c_uint, C.c_int, C.c_double


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


PHOTO = module('focus_photo_entry', BASE / '自动扫描拍照.py')
R = module('focus_sdk_reader', BASE / 'runtime' / '电机连接检查.py')
SIGNATURES = R.SIGNATURES | R.MOTION_READ_SIGNATURES | {
    'Nim_power_on': (H, I, I),
    'Nim_moveAbsolute': (H, I, D, I, I),
    'Nim_fastStop': (H, I, I),
}
DIAGNOSTIC_SIGNATURES = {
    'Nim_get_param_value': (H, I, C.c_char_p, C.POINTER(C.c_uint), I),
    'Nim_get_DIs': (H, I, C.POINTER(C.c_uint), I),
}
CSV_FIELDS = ['顺序', '目标Z', '实际Z', '实际X', '实际Y', '拍后Z', '文件名',
              'Tenengrad', '拉普拉斯方差', '平均亮度', '帧序号', '字节数', '时间',
              '采集依据', '是否发送定位', '拍摄用途']


def make_points(start, end, count):
    if type(start) is not int or type(end) is not int or start == end:
        raise ValueError('Z起点、终点须为不同的整数，使用SDK位置原数值')
    if type(count) is not int or not 3 <= count <= 51:
        raise ValueError('张数须为3至51')
    points = [round(start + (end - start) * i / (count - 1)) for i in range(count)]
    if len(set(points)) != count:
        raise ValueError('区间太小，取整后出现重复Z位置；减少张数')
    return points


def validate_job(job):
    adaptive = job.get('自适应对焦')
    points = [] if adaptive else make_points(job['Z起点'], job['Z终点'], job['张数'])
    if job.get('仅单向采集') and not job.get('按实际Z采集'):
        raise ValueError('仅单向采集须同时开启按实际Z采集，不允许结束后自动返回')
    for key in ('Z容差', 'XY容差', '单段超时秒', '总超时秒'):
        value = job[key]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(key + '须为有限正数')
    if points and job['Z容差'] >= min(abs(b - a) for a, b in zip(points, points[1:])) / 2:
        raise ValueError('Z容差须小于相邻采样间隔的一半')
    margin = job.get('Z边界余量', 0)
    if type(margin) not in (int, float) or not math.isfinite(margin) or not 0 <= margin <= job['Z容差']:
        raise ValueError('Z边界余量须为0至Z容差之间的有限数值；默认0，不自动扩大范围')
    if not 1 <= job['单段超时秒'] <= 60 or not 10 <= job['总超时秒'] <= 1800:
        raise ValueError('单段超时须为1至60秒，总超时须为10至1800秒')
    roi = job['评分区域']
    if len(roi) != 4 or any(not math.isfinite(v) for v in roi):
        raise ValueError('评分区域应为四个有限小数')
    if not (0 <= roi[0] < roi[2] <= 1 and 0 <= roi[1] < roi[3] <= 1):
        raise ValueError('评分区域须满足0≤左<右≤1，0≤上<下≤1')
    if adaptive:
        if job['模式'] not in ('采集', '预览') or not job.get('按实际Z采集') or job.get('仅单向采集') or margin:
            raise ValueError('自适应对焦使用实际Z，允许区间内往返，边界余量必须为0')
        low, high = sorted((job['Z起点'], job['Z终点']))
        clearance, fine, coarse = (job.get(k) for k in ('边界留量', '细步距', '试探步距'))
        if (job.get('抬升Z方向') not in (-1, 1)
                or any(type(v) is not int for v in (clearance, fine, coarse))
                or not 2 * job['Z容差'] < min(fine, clearance)
                or not fine < coarse <= high - low - 2 * clearance - 2 * fine):
            raise ValueError('须填写抬升Z方向和边界留量；步距须满足 2×Z容差 < 细步距 < 试探步距，且内缩区间须容纳试探和细扫')
        if type(job['张数']) is not int or not 6 <= job['张数'] <= 51:
            raise ValueError('自适应对焦张数预算须为6至51，含复拍')
        reference, offset = job.get('参考焦点Z'), job.get('焦点上方偏移')
        checked_z = job.get('首点确认Z')
        if checked_z is not None and (reference is not None or not math.isfinite(checked_z) or not low <= checked_z <= high):
            raise ValueError('首点确认 Z 须在回读边界内，且仅用于无参考焦点的首轮')
        if reference is not None and (not math.isfinite(reference) or not low + clearance <= reference <= high - clearance
                                      or type(offset) is not int or offset <= 0):
            raise ValueError('参考焦点须在内缩指令区间内，并填写正整数焦点上方偏移')
    return points


def score_image(path, roi):
    import cv2
    import numpy as np
    image = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise RuntimeError('无法读取已保存的原图进行评分')
    height, width = image.shape
    x0, y0, x1, y1 = (round(roi[0] * width), round(roi[1] * height),
                       round(roi[2] * width), round(roi[3] * height))
    crop = image[y0:y1, x0:x1]
    if min(crop.shape) < 16:
        raise ValueError('评分区域过小')
    smooth = cv2.GaussianBlur(crop, (3, 3), 0.8)
    gx = cv2.Sobel(smooth, cv2.CV_64F, 1, 0, ksize=3)
    gy = cv2.Sobel(smooth, cv2.CV_64F, 0, 1, ksize=3)
    return {'Tenengrad': round(float(np.mean(gx * gx + gy * gy)), 6),
            '拉普拉斯方差': round(float(cv2.Laplacian(smooth, cv2.CV_64F).var()), 6),
            '平均亮度': round(float(crop.mean()), 6), '评分像素区域': [x0, y0, x1, y1]}


class ZCapture:
    def __init__(self, api, handle, job, report, camera, out, stop, *, sleep=time.sleep,
                 clock=time.monotonic):
        self.api, self.h, self.job, self.report = api, handle, job, report
        self.camera, self.out, self.stop = camera, out, stop
        self.sleep, self.clock = sleep, clock
        self.armed = False
        self.baseline = None
        self.factor = None
        self.saved_profile = None
        self.rows = []
        self.phase = '运动前核对'
        self.active_target = None
        self.device_limits = None
        self.last_move_sent = False
        self.oneway_anchor = None

    def read_bounds(self):
        low, high = sorted((self.job['Z起点'], self.job['Z终点']))
        margin = self.job.get('Z边界余量', 0)
        low, high = low - margin, high + margin
        if self.device_limits is not None:
            low, high = max(low, self.device_limits[0]), min(high, self.device_limits[1])
        return low, high

    def call(self, name, *args):
        R.checked(self.api, name, self.h, *args)

    def get(self, name, axis, kind=D, sdo=True):
        value = kind(float('nan')) if kind is D else kind()
        args = (AXES[axis], C.byref(value)) + ((1,) if sdo else ())
        self.call(name, *args)
        if not math.isfinite(value.value):
            raise RuntimeError(axis + name + '返回无效数值')
        return value.value

    def check_stop(self):
        if self.stop():
            raise RuntimeError('收到停止请求；不再采集或自动返回')

    def snapshot(self):
        result = {}
        for axis, node in AXES.items():
            if self.api.Nim_is_online(self.h, node) != 1:
                raise RuntimeError(axis + '轴未确认在线')
            result[axis] = {
                '位置': self.get('Nim_get_currentPosition', axis),
                '状态': self.get('Nim_get_statusWord', axis, C.c_ushort),
                '转速rpm': self.get('Nim_get_currentMotorSpeed', axis, I),
            }
        return result

    def read_parameter(self, name, label, *, signed=False):
        self.check_stop()
        raw = C.c_uint()
        row = {'名称': label, '参数编号': name, '读取成功': False, '开始时间': PHOTO.now()}
        try:
            self.call('Nim_get_param_value', 3, name.encode('ascii'), C.byref(raw), 1)
            row.update(读取成功=True, 无符号原值=raw.value,
                       值=C.c_int32(raw.value).value if signed else raw.value)
        except Exception as error:
            row['错误'] = str(error)
        row['结束时间'] = PHOTO.now()
        return row

    def diagnostics(self):
        # The parameter numbers come from the manufacturer's Modbus.db. These are
        # real device reads (bSDO=1), never values taken from the database defaults.
        definitions = [
            ('I607A', '设备目标位置（当前值）', True), ('I6064', '设备位置反馈', True),
            ('I60F4', '用户位置偏差', True), ('I6040', '控制字', False),
            ('I6041', '状态字', False), ('I6067', '位置到达阈值', False),
            ('I6068', '位置到达时间窗口', False), ('I200B-5', 'DI输入信号监视', False),
            ('I2003-3', 'DI1端子功能', False), ('I2003-4', 'DI1端子逻辑', False),
            ('I2003-5', 'DI2端子功能', False), ('I2003-6', 'DI2端子逻辑', False),
            ('I200A-28', '软限位设置选择（保留原码，不推定含义）', False),
            ('I200A-29', '软限位正向位置', True), ('I200A-30', '软限位反向位置', True),
            ('I200D-7', 'DIDO强制输入输出使能', False), ('I200D-8', 'DI强制输入给定', False),
            ('I200C-7', '通信VDI当前值', False), ('I200C-8', '上电后VDI默认值', False),
        ]
        rows = {name: self.read_parameter(name, label, signed=signed)
                for name, label, signed in definitions}
        raw_di = {'读取成功': False}
        self.check_stop()
        try:
            value = C.c_uint()
            self.call('Nim_get_DIs', 3, C.byref(value), 1)
            raw_di.update(读取成功=True, 原值=value.value, 十六进制=f'0x{value.value:08X}')
        except Exception as error:
            raw_di['错误'] = str(error)
        functions = {0: '无定义', 1: '使能', 2: '报警复位', 12: '暂停',
                     14: '正向超程开关', 15: '反向超程开关', 31: '原点开关'}
        logics = {0: '低电平有效', 1: '高电平有效', 2: '上升沿有效',
                  3: '下降沿有效', 4: '上升下降沿均有效'}
        terminals = []
        for index in (1, 2):
            function = rows[f'I2003-{index * 2 + 1}'].get('值')
            logic = rows[f'I2003-{index * 2 + 2}'].get('值')
            level = (raw_di['原值'] >> (index - 1)) & 1 if raw_di['读取成功'] else None
            active = (level == 0 if logic == 0 else level == 1) if level is not None and logic in (0, 1) else None
            terminals.append({'端子': f'DI{index}', '电平': level, '功能原值': function,
                '功能': functions.get(function, '未解码或未读到'), '逻辑原值': logic,
                '逻辑': logics.get(logic, '未读到'), '按电平逻辑匹配': active,
                '说明': '仅按读取的配置及电平匹配，不等于已确认机械触碰；边沿逻辑不能由单次电平判断'})
        virtual = []
        for index in range(1, 17):
            name = f'I2017-{index * 2 - 1}'
            row = self.read_parameter(name, f'VDI{index}端子功能')
            rows[name] = row
            if row.get('值') in (12, 14, 15):
                logic_name = f'I2017-{index * 2}'
                logic = self.read_parameter(logic_name, f'VDI{index}端子逻辑')
                rows[logic_name] = logic
                virtual.append({'端子': f'VDI{index}', '功能': functions[row['值']],
                                '逻辑原值': logic.get('值'), '说明': '虚拟输入不是物理传感器触碰证据'})
        missing = [name for name, row in rows.items() if not row['读取成功']]
        return {'物理DI回读': raw_di, 'DI端子配置与电平': terminals, '限位或暂停相关VDI': virtual,
                '参数回读': rows, '未成功读取项': missing,
                '诊断读取完整': not missing and raw_di['读取成功'],
                '说明': ['只执行读取，不使能、移动、清错、清零、修改或屏蔽限位。',
                         '静态读取的目标位置可能已被快停等操作改变，不能用它还原上一轮发送指令时的目标。',
                         'DI电平、功能和逻辑需结合接线及强制输入配置分析；不能据此单独断言传感器实际被碰到。',
                         '未读取成功的项目保留为未知，不按0解释；软限位设置原码需按对应驱动器手册解读。']}

    def inspect(self):
        snapshot = self.snapshot()
        factor = self.get('Nim_get_unitsFactor', 'Z', sdo=False)
        profile = {key: self.get(name, 'Z', sdo=False) for key, name in (
            ('速度', 'Nim_get_profileVelocity'), ('加速度', 'Nim_get_profileAccel'),
            ('减速度', 'Nim_get_profileDecel'))}
        low, high = D(float('nan')), D(float('nan'))
        self.call('Nim_get_posLimit', 3, C.byref(low), C.byref(high))
        if not all(math.isfinite(v) for v in (low.value, high.value)) or low.value >= high.value:
            raise RuntimeError('Z轴设备位置限制无效')
        info = {'XYZ回读': snapshot, 'Z单位因子': factor, 'Z现有轮廓参数': profile,
                'Z工作模式': self.get('Nim_get_workModeDisplay', 'Z', I),
                'Z设备位置限制': [low.value, high.value],
                '说明': '仅读取；设备限位不是本视野无碰撞范围。未清零、改模式、使能或移动。'}
        if self.job.get('读取诊断'):
            info['Z只读诊断'] = self.diagnostics()
        return info

    def check_profile(self):
        factor = self.get('Nim_get_unitsFactor', 'Z', sdo=False)
        if not math.isclose(factor, self.factor, rel_tol=1e-9, abs_tol=0):
            raise RuntimeError('Z单位因子发生变化')
        if self.get('Nim_get_workModeDisplay', 'Z', I) != 1:
            raise RuntimeError('Z不在轮廓位置模式；本程序不修改工作模式')
        for key, name in (('速度', 'Nim_get_profileVelocity'),
                          ('加速度', 'Nim_get_profileAccel'), ('减速度', 'Nim_get_profileDecel')):
            if not math.isclose(self.get(name, 'Z', sdo=False), self.saved_profile[key], rel_tol=1e-9):
                raise RuntimeError('Z现有轮廓参数发生变化：' + key)

    def probe(self, target=None, enabled=True):
        self.check_stop()
        sample = self.snapshot()
        low, high = self.read_bounds()
        reading = {'时间': PHOTO.now(), '阶段': self.phase, '目标Z': self.active_target,
                   '指令Z区间': sorted((self.job['Z起点'], self.job['Z终点'])),
                   'Z边界余量': self.job.get('Z边界余量', 0),
                   '允许Z区间': [low, high], 'XYZ': sample}
        self.report['末次运动回读'] = reading
        recent = self.report.setdefault('最近运动回读', [])
        recent.append(reading)
        del recent[:-8]
        for axis, row in sample.items():
            if row['状态'] & (0x8 | 0x800):
                raise RuntimeError(axis + '故障或内部限制，状态' + hex(row['状态']))
        for axis in ('X', 'Y'):
            if sample[axis]['转速rpm'] != 0 or abs(sample[axis]['位置'] - self.baseline[axis]['位置']) > self.job['XY容差']:
                raise RuntimeError(axis + '轴移动或漂移；固定视野采集已中止')
        z = sample['Z']
        if not low <= z['位置'] <= high:
            self.report['越界瞬间回读'] = reading
            raise RuntimeError(f'Z实际位置超出本次明确的采集区间：实际Z={z["位置"]:g}，'
                               f'允许[{low:g}, {high:g}]，阶段={self.phase}，'
                               f'目标Z={self.active_target}，转速={z["转速rpm"]}rpm，'
                               f'状态={hex(z["状态"])}')
        if self.job.get('仅单向采集') and self.oneway_anchor is not None:
            direction = 1 if self.job['Z终点'] > self.job['Z起点'] else -1
            # Compare with the initial/last successfully captured stable height,
            # not the most advanced transient readback during a commanded move.
            # The latter can overshoot and settle without reversing the scan.
            if direction * (z['位置'] - self.oneway_anchor) < -self.job['Z容差']:
                reading['单向参考Z'] = self.oneway_anchor
                self.report['单向期间反向回读'] = reading
                raise RuntimeError('Z相对起始或上一稳定采集高度出现反向位移，停止本轮')
        if enabled and (z['状态'] & 0x6f) != 0x27:
            raise RuntimeError('Z未确认运行使能，状态' + hex(z['状态']))
        if target is not None and (abs(z['位置'] - target) > self.job['Z容差'] or z['转速rpm'] != 0):
            raise RuntimeError('拍摄期间Z偏离目标或未静止')
        return sample

    def wait_arrival(self, target, *, command_sent=True, origin=None, strict=False, track_progress=False):
        started = self.clock()
        interval = self.job['单段超时秒']
        deadline = started + interval
        if track_progress:
            hard_deadline = started + self.job['总超时秒']
            deadline = min(deadline, hard_deadline)
            best_error = abs(origin - target)
            next_update = started + 5
        by_actual = self.job.get('按实际Z采集', False) and not strict
        stable = 0
        last = None
        previous_position = None
        positions = []
        while self.clock() < deadline:
            last = self.probe()['Z']
            position_error = abs(last['位置'] - target)
            if track_progress:
                now = self.clock()
                if position_error < best_error - self.job['Z容差']:
                    best_error = position_error
                    deadline = min(hard_deadline, now + interval)
                if now >= next_update:
                    print(f'[阶段] 首轮前往安全高位内侧：实际 Z={last["位置"]:g}，目标 Z={target:g}。', flush=True)
                    next_update = now + 5
            within = (by_actual and command_sent) or position_error <= self.job['Z容差']
            # A newly commanded move still requires the drive's target-reached bit.
            # If no move was needed, that bit can refer to an old drive target;
            # confirm actual position/speed for three consecutive samples instead.
            reached = bool(last['状态'] & 0x400) if command_sent else True
            stationary = previous_position is None or abs(last['位置'] - previous_position) <= self.job['Z容差']
            positions.append(last['位置'])
            del positions[:-3]
            if by_actual:
                stationary = max(positions) - min(positions) <= self.job['Z容差']
            stable = stable + 1 if within and reached and last['转速rpm'] == 0 and stationary else 0
            if stable >= 3:
                # Do not mistake the previous settled position for a newly completed move.
                # If a command produces no distinct height, wait to the deadline, then
                # let the caller explicitly skip the duplicate instead of taking it twice.
                if not (by_actual and command_sent and origin is not None
                        and abs(last['位置'] - origin) <= 2 * self.job['Z容差']):
                    return last['位置']
            previous_position = last['位置']
            self.sleep(.05)
        if by_actual and stable >= 3:
            return last['位置']
        if track_progress:
            reason = '整轮剩余时间已用完' if self.clock() >= hard_deadline else f'{interval:g} 秒内未继续接近目标或未能停稳'
            raise RuntimeError(f'首轮前往安全高位超时（{reason}）；目标={target:g}，末次回读={last}')
        raise RuntimeError('Z到位超时；目标=' + str(target) + '，末次回读=' + str(last))

    def move(self, target, *, strict=False, track_progress=False):
        self.last_move_sent = False
        low, high = sorted((self.job['Z起点'], self.job['Z终点']))
        if not math.isfinite(target) or not low <= target <= high:
            raise ValueError('拒绝发送采集区间外的Z目标')
        if self.job.get('自适应对焦'):
            clearance = self.job['边界留量']
            if not low + clearance <= target <= high - clearance:
                raise ValueError('拒绝向内缩指令区间外移动')
        self.active_target = target
        self.phase = '移动前核对'
        self.check_profile()
        current = self.probe()['Z']
        if self.job.get('仅单向采集'):
            direction = 1 if self.job['Z终点'] > self.job['Z起点'] else -1
            if direction * (target - current['位置']) < -self.job['Z容差']:
                raise RuntimeError('拒绝发送与本轮方向相反的Z目标')
        if abs(current['位置'] - target) <= self.job['Z容差'] and current['转速rpm'] == 0:
            self.phase = '原地稳定核对（未发送移动指令）'
            actual = self.wait_arrival(target, command_sent=False)
            self.report.setdefault('原地确认点', []).append({'目标Z': target, '时间': PHOTO.now()})
            print(f'[阶段] Z已在目标 {target:g} 附近且稳定，不重复发送定位指令。', flush=True)
            return actual
        self.phase = '发送定位指令'
        self.last_move_sent = True
        self.call('Nim_moveAbsolute', 3, target, 0, 1)
        if self.job.get('读取诊断'):
            self.phase = '指令后的只读回读'
            self.report.setdefault('指令后设备回读', []).append({'请求目标Z': target, '时间': PHOTO.now(),
                '参数': {name: self.read_parameter(name, label, signed=signed) for name, label, signed in (
                    ('I607A', '设备收到的目标原数值', True), ('I6064', '设备位置反馈原数值', True),
                    ('I60F4', '用户位置偏差原数值', True))},
                '说明': '同一连接、快停前读取；各参数顺序读取，不是同一硬件时刻的快照。'})
        self.phase = '等待定位到位'
        return self.wait_arrival(target, origin=current['位置'], strict=strict, track_progress=track_progress)

    def stop_z(self):
        if not self.armed:
            return
        row = {'轴': 'Z', '快速停止返回及回读静止': False}
        try:
            self.call('Nim_fastStop', 3, 1)
            deadline, stable, last = self.clock() + 3, 0, None
            while self.clock() < deadline:
                pos = self.get('Nim_get_currentPosition', 'Z')
                speed = self.get('Nim_get_currentMotorSpeed', 'Z', I)
                stable = stable + 1 if speed == 0 and last is not None and abs(pos - last) <= self.job['Z容差'] else 0
                if stable >= 3:
                    row.update(快速停止返回及回读静止=True, 停止后Z=pos, 转速rpm=speed)
                    break
                last = pos
                self.sleep(.05)
            if stable < 3:
                raise RuntimeError('Z实际静止未确认')
            if self.job.get('自适应对焦'):
                low, high = self.read_bounds()
                if not low <= pos <= high:
                    row['停止后Z越界'] = True
                    self.report['采集动作完成'] = False
        except Exception as error:
            row['错误'] = str(error)
        self.report['Z停止验证'] = row

    def save_row(self, row):
        self.rows.append(row)
        self.report['已采集张数'] = len(self.rows)
        with (self.out / '采集记录.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        with (self.out / '清晰度记录.csv').open('a', encoding='utf-8-sig', newline='') as stream:
            csv.DictWriter(stream, fieldnames=CSV_FIELDS, extrasaction='ignore').writerow(row)
            stream.flush()
            os.fsync(stream.fileno())
        if self.job.get('仅单向采集'):
            self.oneway_anchor = row['实际Z']

    def capture_point(self, index, target, anchor, by_actual, purpose='序列采集'):
        self.phase = '到位稳定及拍照'
        guard = lambda: self.probe(anchor)
        deadline = self.clock() + self.job['拍照配置']['到位后稳定秒']
        while self.clock() < deadline:
            guard()
            self.sleep(.05)
        before = guard()
        name_z = format(before['Z']['位置'], '.6f').rstrip('0').rstrip('.') if by_actual else str(target)
        name = f'S{index:03d}_Z{name_z}.png'
        image = self.camera.capture(self.out / '照片' / name, guard)
        after = guard()
        self.check_profile()
        metrics = score_image(self.out / '照片' / name, self.job['评分区域'])
        # Scoring may take time; verify the same position once more before advancing.
        guard()
        row = dict(顺序=index, 目标Z=target, 实际Z=before['Z']['位置'],
                   实际X=before['X']['位置'], 实际Y=before['Y']['位置'], 拍后Z=after['Z']['位置'],
                   文件名=name, 帧序号=image['seq'], 字节数=image['bytes'], 时间=PHOTO.now(),
                   图像信息=image, 采集依据=self.report['采集依据'], 是否发送定位=self.last_move_sent, **metrics)
        row['拍摄用途'] = purpose
        self.save_row(row)
        return row

    def run_adaptive(self, find_focus):
        job = self.job
        low, high = sorted((job['Z起点'], job['Z终点']))
        low += job['边界留量']
        high -= job['边界留量']
        up = job['抬升Z方向']
        reference = job.get('参考焦点Z')
        if reference is None:
            current = self.probe()['Z']['位置']
            checked_z = job.get('首点确认Z')
            if checked_z is not None and abs(current - checked_z) > job['Z容差']:
                raise RuntimeError('当前 Z 与界面确认值不同，请重新读取当前 Z')
            start = high if up > 0 else low
            print(f'[阶段] 首轮准备前往安全高位内侧：实际 Z={current:g}，目标 Z={start:g}。', flush=True)
        else:
            start = max(low, min(high, round(reference + up * job['焦点上方偏移'])))
        if reference is not None and up * (start - reference) <= 2 * job['Z容差']:
            raise RuntimeError('安全区间内没有足够的焦点上方起始空间')
        self.report.update(内缩指令区间=[low, high], 本轮搜索区间=[low, high],
                           搜索起始目标Z=start, 参考焦点Z=reference,
                           实际起始偏移=None if reference is None else up * (start - reference))

        def sample(target, purpose):
            initial_approach = reference is None and purpose == '起始试拍'
            current = self.move(target, strict=True, track_progress=initial_approach)
            if purpose != '回位复拍':
                if any(abs(current - row['实际Z']) <= 2 * job['Z容差'] for row in self.rows):
                    raise RuntimeError('实际高度与已拍高度过近；检查定位与步距后再试')
            row = self.capture_point(len(self.rows) + 1, target, target, True, purpose)
            print(f'[阶段] {purpose} {row["文件名"]}，实际Z={row["实际Z"]:g}', flush=True)
            return row

        best = find_focus(sample, low, high, start, -up, job['试探步距'], job['细步距'],
                          job['张数'] - 1, adaptive_steps=job.get('自动调整步距', False),
                          allow_reverse_probe=False)
        self.report['焦点候选'] = best
        returned = sample(best['实际Z'], '回位复拍')
        if abs(returned['实际Z'] - best['实际Z']) > job['Z容差']:
            raise RuntimeError('候选焦点回位超出Z容差')
        self.report.update(回位复拍=returned, 回位误差Z=abs(returned['实际Z'] - best['实际Z']),
                           采集动作完成=True, 结束时实际Z=returned['拍后Z'])

    def run(self, find_focus=None):
        points = validate_job(self.job)
        self.check_stop()
        if self.job.get('自适应对焦') and not callable(find_focus):
            raise RuntimeError('自动对焦算法未加载，已取消启动')
        info = self.inspect()
        self.report['运动前Z参数'] = info
        expected_factor = self.job.get('Z单位因子')
        if type(expected_factor) not in (float, int) or not math.isfinite(expected_factor) or expected_factor <= 0:
            raise ValueError('采集需要明确填写从读取模式核对的 --Z单位因子')
        if not math.isclose(info['Z单位因子'], expected_factor, rel_tol=1e-9):
            raise RuntimeError('Z单位因子与本次填写值不一致')
        self.factor, self.saved_profile = info['Z单位因子'], info['Z现有轮廓参数']
        if any(v <= 0 for v in self.saved_profile.values()):
            raise RuntimeError('Z现有速度/加减速度须为正数；请在原电机软件中核对，不在此处改写')
        low, high = sorted((self.job['Z起点'], self.job['Z终点']))
        limit_low, limit_high = info['Z设备位置限制']
        if not limit_low <= low < high <= limit_high:
            raise RuntimeError('采集区间不在Z设备位置限制内；本程序不放宽限位')
        self.device_limits = (limit_low, limit_high)
        self.baseline = info['XYZ回读']
        initial_z = self.baseline['Z']['位置']
        checked_z = self.job.get('首点确认Z')
        if checked_z is not None and abs(initial_z - checked_z) > self.job['Z容差']:
            raise RuntimeError('当前 Z 与界面确认值不同，请重新读取当前 Z')
        if self.job.get('仅单向采集'):
            self.oneway_anchor = initial_z
        # A permitted boundary readback can be one unit outside the nominal endpoints.
        # Never turn that readback margin into a commanded target outside the endpoints.
        return_z = min(high, max(low, initial_z))
        by_actual = self.job.get('按实际Z采集', False)
        self.report.update(固定XY={a: self.baseline[a]['位置'] for a in ('X', 'Y')}, 起始Z=initial_z,
                           返回目标Z=None if by_actual else return_z, Z指令区间=[low, high],
                           采集依据='稳定实际Z' if by_actual else '目标Z到位',
                           仅单向采集=bool(self.job.get('仅单向采集')),
                           Z回读允许区间=list(self.read_bounds()), Z边界余量=self.job.get('Z边界余量', 0))
        self.check_profile()
        for _ in range(3):
            if any(row['转速rpm'] != 0 for row in self.probe(enabled=False).values()):
                raise RuntimeError('采集前XYZ尚未静止')
            self.sleep(.05)
        with (self.out / '清晰度记录.csv').open('x', encoding='utf-8-sig', newline='') as stream:
            csv.DictWriter(stream, fieldnames=CSV_FIELDS).writeheader()
        try:
            self.check_stop()
            self.armed = True
            self.report['Z尝试使能'] = True
            self.phase = 'Z使能回读'
            self.call('Nim_power_on', 3, 1)
            deadline = self.clock() + self.job['单段超时秒']
            while True:
                sample = self.probe(enabled=False)
                if sample['Z']['转速rpm'] != 0:
                    raise RuntimeError('Z使能期间出现非计划运动')
                if (sample['Z']['状态'] & 0x6f) == 0x27:
                    break
                if self.clock() >= deadline:
                    raise RuntimeError('Z使能超时')
                self.sleep(.05)
            if self.job.get('自适应对焦'):
                self.run_adaptive(find_focus)
                return
            for index, target in enumerate(points, 1):
                if by_actual and index == 1:
                    self.phase = '首张按当前实际Z原地采集'
                    self.active_target = None
                    self.last_move_sent = False
                    current = self.probe()['Z']['位置']
                    print(f'[阶段] 首张直接使用当前实际Z={current:g}，不先返回区间起点。', flush=True)
                    settled = self.wait_arrival(current, command_sent=False)
                else:
                    if self.job.get('仅单向采集'):
                        current_z = self.probe()['Z']['位置']
                        direction = 1 if self.job['Z终点'] > self.job['Z起点'] else -1
                        if direction * (target - current_z) < -self.job['Z容差']:
                            self.report.setdefault('跳过点', []).append({'顺序': index, '目标Z': target,
                                '实际Z': current_z, '时间': PHOTO.now(), '原因': '目标在当前Z后方，为保持单向不发送指令'})
                            print(f'[阶段] 候选 {index}/{len(points)} 位于当前Z后方，不发送反向指令。', flush=True)
                            settled = current_z
                            continue
                    print(f'[阶段] Z采集 {index}/{len(points)}：准备移动至 {target}。', flush=True)
                    settled = self.move(target)
                self.phase = '到位稳定及拍照'
                anchor = settled if by_actual else target
                guard = lambda: self.probe(anchor)
                if by_actual and any(abs(settled - row['实际Z']) <= 2 * self.job['Z容差'] for row in self.rows):
                    guard()
                    skipped = {'顺序': index, '目标Z': target, '实际Z': settled, '时间': PHOTO.now(),
                               '原因': '与已采集高度的距离不超过两倍稳定容差，不重复拍摄'}
                    self.report.setdefault('跳过点', []).append(skipped)
                    print(f'[阶段] 候选 {index}/{len(points)} 实际Z={settled:g} 与已有高度接近，跳过照片。', flush=True)
                    continue
                row = self.capture_point(index, target, anchor, by_actual)
                metrics, name = row, row['文件名']
                text = f'[{index}/{len(points)}] {name} 已保存，实际Z={row["实际Z"]:g}'
                if not self.job.get('隐藏评分输出'):
                    text += f'，Tenengrad={metrics["Tenengrad"]:.2f}'
                print(text, flush=True)
            if by_actual:
                if len(self.rows) < 3:
                    raise RuntimeError('不同高度的有效样本不足3张；已保存现有照片，不宣称采集完成')
                self.report['结束时实际Z'] = self.probe(settled)['Z']['位置']
                self.report['结束说明'] = '按实际Z采集结束，停在末点；未发返回起始Z或最佳焦点的指令'
                self.report['采集动作完成'] = True
                print('[阶段] 实际Z序列采集结束，停留在末点并执行停止回读；本模式不自动返回。', flush=True)
                return
            # This is data collection, not a validated focus search. Restore initial Z only on success.
            print(f'[阶段] 采集结束，正在返回起始位置附近 Z={return_z:g}；不自动采用评分最高的位置。', flush=True)
            self.move(return_z)
            self.report['返回后实际Z'] = self.probe(return_z)['Z']['位置']
            if return_z == initial_z:
                self.report['已返回起始Z'] = self.report['返回后实际Z']
            else:
                self.report['返回说明'] = '起始回读在边界余量内，返回指令取最近的采样端点，不发送端点外目标'
            self.report['采集动作完成'] = True
        finally:
            self.stop_z()


def live(job, conn, out, camera, report, find_focus):
    root = Path(conn['SDK目录'])
    with os.add_dll_directory(str(root)):
        previous = Path.cwd()
        try:
            os.chdir(root)
            api = C.CDLL(str(root / 'NimServoSDK.dll'))
            signatures = SIGNATURES | (DIAGNOSTIC_SIGNATURES if job.get('读取诊断') else {})
            for name, signature in signatures.items():
                fn = getattr(api, name)
                fn.argtypes = signature
                fn.restype = None if name == 'Nim_clean' else I
            def action(api, handle, connection, sdk_report):
                driver = ZCapture(api, handle, job, report, camera, out,
                                  (out / '停止请求.flag').exists)
                driver.check_stop()
                if job['模式'] == '读取':
                    report['Z轴读取'] = driver.inspect()
                else:
                    driver.run(find_focus)
            return R.protocol(api, conn, action, scan_range=(1, 3))
        finally:
            os.chdir(previous)


def worker(out):
    snapshot = json.loads((out / '运行参数快照.json').read_text(encoding='utf-8'))
    job, conn = snapshot['试走'], snapshot['连接']
    report = {'本次操作通过': False, '已采集张数': 0, '自动合焦已验证': False, 'Z尝试使能': False}
    camera = None
    try:
        # Do not trust a worker snapshot to bypass the parent's validation.
        validate_job(job)
        if job['模式'] == '采集' and not job.get('已确认Z范围安全'):
            raise ValueError('缺少本轮Z范围确认')
        if (out / '停止请求.flag').exists():
            raise RuntimeError('收到停止请求')
        find_focus = None
        if job.get('自适应对焦'):
            search_path = BASE / 'focus_search.py'
            try:
                # The worker uses Python -I and the SDK later changes the working directory.
                find_focus = module('focus_search', search_path).find_focus
                if not callable(find_focus) or 'allow_reverse_probe' not in signature(find_focus).parameters:
                    raise TypeError('找焦脚本版本不匹配，请同步 focus_search.py')
            except Exception as error:
                raise RuntimeError(f'无法加载找焦脚本 {search_path}：{error}。已取消启动相机和电机。') from error
        if job['模式'] == '采集':
            print('[阶段] 正在启动相机、保存预检图；此时尚未连接电机。', flush=True)
            camera = PHOTO.CameraClient(job['拍照配置'], out, (out / '停止请求.flag').exists)
            preview_file = job.get('实时预览文件')
            ready = camera.start(preview_file=preview_file) if preview_file else camera.start()
            report['相机信息'] = ready['ready']
            report['相机预检图'] = camera.capture(out / '相机预检.png')
        print('[阶段] 正在连接现有SDK并读取XYZ；不发XY运动命令。', flush=True)
        report.update(live(job, conn, out, camera, report, find_focus))
    except Exception as error:
        report['错误'] = str(error)
    finally:
        if camera is not None:
            try:
                camera.close()
                report['相机清理成功'] = camera.closed
            except Exception as error:
                report['相机清理成功'] = False
                report['相机清理错误'] = str(error)
        report['用户请求停止'] = (out / '停止请求.flag').exists()
        connected = bool(report.get('全部读取成功') and report.get('通信连接已关闭')
                         and not report.get('错误') and not report.get('清理错误')
                         and not report['用户请求停止'])
        if job['模式'] == '读取':
            report['本次操作通过'] = bool(connected and report.get('Z轴读取'))
        else:
            count_ok = (report['已采集张数'] >= 3
                        and report['已采集张数'] + len(report.get('跳过点', [])) == job['张数']) if job.get('按实际Z采集') else report['已采集张数'] == job['张数']
            if job.get('自适应对焦'):
                count_ok = bool(report.get('焦点候选') and report.get('回位复拍'))
            report['本次操作通过'] = bool(connected and report.get('采集动作完成')
                and report.get('相机清理成功') and count_ok
                and report.get('Z停止验证', {}).get('快速停止返回及回读静止'))
        PHOTO.write_json(out / 'SDK结果.json', report)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--模式', choices=['预览', '读取', '采集'], default='预览')
    parser.add_argument('--配置', type=Path, default=BASE / '拍照配置.json', help='沿用现有拍照配置')
    parser.add_argument('--连接配置', type=Path, default=BASE / 'runtime' / '现场连接配置.json')
    parser.add_argument('--Z起点', type=int)
    parser.add_argument('--Z终点', type=int)
    parser.add_argument('--自适应对焦', action='store_true')
    parser.add_argument('--抬升Z方向', type=int, choices=(-1, 1), help='靠近玻片时实际Z变大填1，变小填-1')
    parser.add_argument('--边界留量', type=int, help='从现场确认的Z边界两端向内预留的SDK位置单位')
    parser.add_argument('--自动调整步距', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--试探步距', type=int)
    parser.add_argument('--细步距', type=int)
    parser.add_argument('--首点确认Z', type=float, help=argparse.SUPPRESS)
    parser.add_argument('--参考焦点Z', type=float, help='同一玻片首点人工验收后的实际焦点Z')
    parser.add_argument('--焦点上方偏移', type=int, help='沿抬升方向的SDK位置单位，与参考焦点Z配套')
    parser.add_argument('--张数', type=int, default=9)
    parser.add_argument('--按实际Z采集', action='store_true',
                        help='按稳定的实际高度拍照；张数表示候选点数，重复高度跳过，结束不自动返回')
    parser.add_argument('--仅单向采集', action='store_true', help='只发本轮方向的目标，跳过身后目标，不自动返回')
    parser.add_argument('--隐藏评分输出', action='store_true', help='界面先人工判断时不在控制台展示分数，原记录仍保留')
    parser.add_argument('--读取诊断', action='store_true',
                        help='增加DI、软限位和定位参数的只读回读；采集模式还会记录指令后的设备目标')
    parser.add_argument('--Z单位因子', type=float)
    parser.add_argument('--Z容差', type=float, default=1)
    parser.add_argument('--Z边界余量', type=float, default=0,
                        help='显式允许的回读边界余量，默认0，最多等于Z容差；不扩大指令端点或设备限位')
    parser.add_argument('--XY容差', type=float, default=10)
    parser.add_argument('--单段超时秒', type=float, default=15)
    parser.add_argument('--总超时秒', type=float, default=300)
    parser.add_argument('--区域', type=float, nargs=4, default=[.1, .1, .9, .9], metavar=('左', '上', '右', '下'))
    parser.add_argument('--已确认Z范围安全', action='store_true', help='已确认当前视野的Z往返范围及现有Z运动设置可用')
    parser.add_argument('--实时预览文件', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--工作目录', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.工作目录:
        return worker(args.工作目录.resolve())
    if args.自适应对焦 and not all(getattr(args, key) is not None for key in ('Z起点', 'Z终点')):
        parser.error('自适应对焦须显式填写两个现场确认的Z边界')
    args.Z起点 = -184785 if args.Z起点 is None else args.Z起点
    args.Z终点 = -184504 if args.Z终点 is None else args.Z终点
    job = {'模式': args.模式, 'Z起点': args.Z起点, 'Z终点': args.Z终点, '张数': args.张数,
           'Z单位因子': args.Z单位因子, 'Z容差': args.Z容差, 'Z边界余量': args.Z边界余量,
           '按实际Z采集': args.按实际Z采集 or args.自适应对焦,
           **{key: getattr(args, key) for key in ('自适应对焦', '自动调整步距', '抬升Z方向', '边界留量', '试探步距',
                                                '细步距', '参考焦点Z', '焦点上方偏移', '首点确认Z')},
           '仅单向采集': args.仅单向采集, '隐藏评分输出': args.隐藏评分输出,
           '读取诊断': args.读取诊断,
           'XY容差': args.XY容差,
           '单段超时秒': args.单段超时秒, '总超时秒': args.总超时秒,
           '评分区域': args.区域, '已确认Z范围安全': args.已确认Z范围安全}
    points = validate_job(job)
    print('入口版本：' + REVISION, flush=True)
    low, high = sorted((args.Z起点, args.Z终点))
    if args.模式 == '读取':
        print('模式：读取；只读取XYZ与现有Z设置，不打开相机、不使能或移动。', flush=True)
    else:
        plan = '自适应选点，张数含复拍' if args.自适应对焦 else 'Z采样点：' + str(points)
        print('模式：' + args.模式 + '；固定XY；' + plan, flush=True)
        print(f'Z指令区间：[{low:g}, {high:g}]；Z边界余量：{args.Z边界余量:g}；'
              f'回读边界：[{low - args.Z边界余量:g}, {high + args.Z边界余量:g}]（仍受设备位置限制约束）', flush=True)
        print('采集完整原图，评分使用固定区域；不识别细胞，不将最高分宣称为最佳焦点。', flush=True)
    if args.按实际Z采集 and not args.自适应对焦:
        print('采集依据：稳定实际Z；首张原地拍摄，重复高度跳过，结束停在末点、不自动返回。', flush=True)
    if args.仅单向采集:
        print('已启用仅单向采集：跳过当前Z后方的候选，不发送反向目标。', flush=True)
        print('方向检查参照起始或上一稳定采集高度；移动中允许范围内的回摆，拍照仍须停稳。', flush=True)
    if args.模式 == '预览':
        print('仅预览：未加载SDK、未连接相机/电机、不生成输出文件。')
        return 0
    if args.模式 == '采集':
        if not args.已确认Z范围安全:
            raise ValueError('采集需要 --已确认Z范围安全；当前Z也必须位于填写的区间内')
        if args.Z单位因子 is None or not math.isfinite(args.Z单位因子) or args.Z单位因子 <= 0:
            raise ValueError('先用 --模式 读取 核对Z数值和单位，再填写 --Z单位因子；不要照抄XY因子')
        # Verify imports before any hardware is accessed.
        import cv2
        import numpy
        job['拍照配置'] = PHOTO.load_config(args.配置.resolve())
        if args.实时预览文件 is not None:
            job['实时预览文件'] = str(args.实时预览文件.resolve())
        output_root = Path(job['拍照配置']['照片保存根目录'])
    else:
        output_root = Path(PHOTO.load_config(args.配置.resolve())['照片保存根目录'])
        job['总超时秒'] = min(job['总超时秒'], 60)
    conn = R.load_config(args.连接配置.resolve())
    conn['读取轴'] = list(AXES)
    if not conn['老师已确认厂家初始化']:
        raise ValueError('原连接配置未确认厂家初始化流程')
    checks = R.preflight(conn)
    if not all(row['通过'] for row in checks):
        raise ValueError('SDK连接预检未通过：' + json.dumps(checks, ensure_ascii=False))
    out = output_root / '对焦采集' / args.模式 / PHOTO.datetime.now(PHOTO.TZ).strftime('%Y%m%d_%H%M%S_%f')
    out.mkdir(parents=True, exist_ok=False)
    if args.模式 == '采集':
        (out / '照片').mkdir()
    print('本轮输出目录：' + str(out), flush=True)
    print('运行中输入 stop 并回车请求停止。', flush=True)
    result = {'本次操作通过': False, '已采集张数': 0, '自动合焦已验证': False}
    try:
        result.update(PHOTO.supervise_scan(job, conn, out, worker_script=__file__))
    except Exception as error:
        result.update(本次操作通过=False, 错误=str(error))
    if (out / '停止请求.flag').exists():
        result['本次操作通过'] = False
        result['用户请求停止'] = True
    PHOTO.write_json(out / '对焦采集结果.json', result)
    if args.模式 == '读取' and result.get('Z轴读取'):
        print(json.dumps(result['Z轴读取'], ensure_ascii=False, indent=2))
        if args.读取诊断 and not result['Z轴读取'].get('Z只读诊断', {}).get('诊断读取完整'):
            print('部分诊断项目未读到，请按单项成功状态分析；未读到不表示0或未触发。')
    print('读取通过' if result['本次操作通过'] and args.模式 == '读取' else (
          ('找焦并回位复拍完成，请检查复拍图' if args.自适应对焦 else '采集通过：已完成Z序列采集') if result['本次操作通过'] else '未完成：查看结果与SDK进程输出'))
    if args.模式 == '采集':
        print(f'已保存采集照片：{result.get("已采集张数", 0)} / {args.张数}')
        if args.按实际Z采集:
            print(f'候选点数：{args.张数}；跳过重复高度：{len(result.get("跳过点", []))}；照片文件名使用实际Z。')
    if result.get('错误'):
        print(result['错误'])
    if not result['本次操作通过'] and (result.get('Z停止验证') or result.get('用户请求停止')):
        print('Z停止回读：' + ('通过' if result.get('Z停止验证', {}).get('快速停止返回及回读静止') else '未确认；请现场核对'))
    print('输出目录：' + str(out))
    return 0 if result['本次操作通过'] else 1


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (Exception, KeyboardInterrupt) as error:
        print('失败：' + (str(error) or '用户中断'), file=sys.stderr)
        raise SystemExit(1)
