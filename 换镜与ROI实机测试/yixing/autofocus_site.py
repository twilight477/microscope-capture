"""Fixed-XY Phase 1 hardware adapter. The persistent motor session owns this action."""
import csv
import ctypes as C
from pathlib import Path, PurePosixPath
from queue import Empty
import time

from .autofocus import (MAX_FRAMES, SCORING_VERSIONS, FocusProfile, ReviewRequired, Sample,
                        find_focus, number)
from .store import write_json


PROFILE_READS = ('Nim_get_profileVelocity', 'Nim_get_profileAccel', 'Nim_get_profileDecel')


def focus_setup(request, *, objective='4×'):
    profile = FocusProfile.load(request.get('profile'), objective=objective)
    stack = request.get('stack', False)
    if type(stack) is not bool:
        raise ValueError('标定 Z 栈留图开关无效')
    if stack and len(set(profile.stack)) < 3:
        raise ValueError('标定 Z 栈须配置至少三个不同目标高度')
    heights = sorted(set(profile.stack))
    if stack and any(b-a <= 2*(profile.arrival+profile.stable) for a, b in zip(heights, heights[1:])):
        raise ValueError('标定 Z 栈的不同目标须在本机实际 Z 分辨能力内')
    if not stack and profile.min_score is None:
        raise ValueError('先开启标定 Z 栈留图并完成质量标定')
    output = request.get('保存目录')
    if not isinstance(output, str) or '\0' in output or not Path(output).is_absolute():
        raise ValueError('请填写绝对采图目录，作为本次对焦的输出位置')
    path = Path(output).resolve()
    if path.drive.upper() != 'D:' or 'workspace_data' in (part.casefold() for part in path.parts):
        raise ValueError('本次对焦须使用 D 盘单独的工程采图目录')
    return profile, stack, path


def scan_focus_setup(data, *, objective='4×'):
    profile = FocusProfile.load(data, objective=objective)
    if profile.min_score is None:
        raise ValueError(f'{objective} 采图须使用已完成现场质量标定的对焦配置')
    if objective=='10×':
        offset=data.get('focus_offset_z')
        if type(offset) is not int or not 0<offset<profile.search[1]-profile.search[0]:
            raise ValueError('10× 须单独配置已标定的起拍偏移 focus_offset_z')
        reference_z=data.get('reference_z')
        if reference_z is not None:
            if type(reference_z) is not int or not profile.search[0]<=reference_z<=profile.search[1]:
                raise ValueError('10× 实测参考焦点须在本次已核准的 Z 搜索范围内')
    reference = data.get('roi_blank_reference')
    if reference is not None:
        rgb = reference.get('rgb') if isinstance(reference, dict) else None
        noise = reference.get('noise_s99') if isinstance(reference, dict) else None
        if (not isinstance(rgb, (list, tuple)) or len(rgb) != 3
                or any(not number(channel) or not 1 <= channel < 254 for channel in rgb)
                or not number(noise) or not 0 <= noise < 1):
            raise ValueError('ROI 空白参考需要有效的 rgb 和 noise_s99')
    return profile, reference


class SiteFocus:
    def __init__(self, api, handle, engine, profile, requested, *, on_arm=None, release_bottom_limit=None):
        self.api, self.handle, self.engine = api, handle, engine
        self.profile, self.requested = profile, requested
        self.guard = self.check_stop
        self.pose = None
        self.armed = False
        self.on_arm = on_arm
        self.release_bottom_limit = release_bottom_limit
        self.moves = 0
        self.limits = dict(zip('XYZR', (*profile.xy, profile.outer,
                                        (profile.r-profile.r_tol, profile.r+profile.r_tol))))

    def check_stop(self):
        if self.requested():
            raise RuntimeError('对焦收到停止或断开请求')

    def z_mode(self):
        self.guard()
        m = self.engine.M
        if m.value(self.api, 'Nim_get_workModeDisplay', self.handle, 3, m.I) != 1:
            raise RuntimeError('Z 不在位置模式 1')

    def read_pose(self, *, allow_z_motion=False):
        values = {}
        for axis in 'XYRZ':
            self.guard()
            if axis == 'R':
                m = self.engine.M
                node = self.engine.R.AXES[axis]
                if self.api.Nim_is_online(self.handle, node) != 1:
                    raise RuntimeError('R 轴离线')
                pos = m.value(self.api, 'Nim_get_currentPosition', self.handle, node)
                status = m.value(self.api, 'Nim_get_statusWord', self.handle, node, C.c_ushort)
                rpm = m.value(self.api, 'Nim_get_currentMotorSpeed', self.handle, node, m.I)
                if status & 0x808 or not self.limits[axis][0] < pos < self.limits[axis][1]:
                    raise RuntimeError(f'R 轴有故障或超出 {self.profile.objective} 槽位许可')
            elif axis == 'Z' and self.release_bottom_limit is not None:
                pos, status, rpm = self.engine.homing.axis_sample(
                    self.api, self.handle, axis, self.limits[axis], allow_limit=True)
                if status & 0x800 and not self.release_bottom_limit(pos):
                    raise RuntimeError('10× 从最底位抬升时遇到未经确认的 Z 限位')
            else:
                pos, status, rpm = self.engine.homing.axis_sample(self.api, self.handle, axis, self.limits[axis])
            if axis == 'Z':
                if not allow_z_motion and rpm != 0:
                    raise RuntimeError('Z 未静止')
                if self.armed and status & 0x6f != 0x27:
                    raise RuntimeError('Z 未保持运行使能')
            elif rpm != 0 or (self.pose and abs(pos-self.pose[axis]) > (1 if axis == 'R' else 10)):
                raise RuntimeError(axis+' 位置漂移或未静止')
            values[axis] = pos
        self.z_mode()
        return values, status, rpm

    def preflight(self, *, entry_target=None):
        p = self.profile
        pose, _, _ = self.read_pose()
        # A just-switched objective may be at its approved clearance Z outside the focus search window.
        p.target(round(pose['Z']) if entry_target is None else entry_target)
        self.guard()
        self.engine.homing.verify_limits(self.api, self.handle, 'Z', p.outer, pose['Z'])
        self.verify_profile()
        return pose

    def verify_profile(self):
        p, m = self.profile, self.engine.M
        self.guard()
        if m.value(self.api, 'Nim_get_unitsFactor', self.handle, 3, sdo=False) != 1:
            raise RuntimeError('Z 单位因子必须为 1')
        for name, expected in zip(PROFILE_READS, (p.velocity, p.accel, p.decel)):
            self.guard()
            if isinstance(self.api, C.CDLL):
                fn = getattr(self.api, name)
                fn.argtypes = self.engine.R.MOTION_READ_SIGNATURES[name]
                fn.restype = C.c_int
            if m.value(self.api, name, self.handle, 3, sdo=False) != expected:
                raise RuntimeError('Z 现场轮廓速度或加减速度与核准配置不符')

    def wait_stable(self, target, *, commanded=False):
        p = self.profile
        deadline = time.monotonic() + p.segment_s
        stable = []
        while time.monotonic() < deadline:
            pose, status, rpm = self.read_pose(allow_z_motion=True)
            # Any intervening displacement resets the entire three-sample window.
            if rpm != 0 or abs(pose['Z']-target) > p.arrival or (commanded and not status & 0x400):
                stable.clear()
            else:
                stable.append(pose['Z'])
                if max(stable)-min(stable) > p.stable:
                    stable = [pose['Z']]
                if len(stable) == 3:
                    return pose
            time.sleep(.05)
        raise RuntimeError('Z 到位停稳超时')

    def move(self, target):
        p, m = self.profile, self.engine.M
        p.target(target)
        pose, _, _ = self.read_pose()
        if abs(pose['Z']-target) <= p.stable:
            return self.wait_stable(pose['Z'])
        if self.moves >= MAX_FRAMES:
            raise RuntimeError('达到本点 Z 运动次数上限')
        self.verify_profile()
        self.guard()
        self.engine.homing.verify_limits(self.api, self.handle, 'Z', p.outer, target)
        if not self.armed:
            self.guard()
            self.armed = True
            if self.on_arm is not None:
                self.on_arm()
            m.R.checked(self.api, 'Nim_power_on', self.handle, 3, 1)
            self.engine.homing._wait_power_state(self.api, self.handle, 3, 'Z', True, 3, self.guard)
            powered, _, _ = self.read_pose()
            if abs(powered['Z']-pose['Z']) > p.stable:
                raise RuntimeError('Z 使能后位置改变，未发送移动指令')
        self.guard()
        self.moves += 1
        m.R.checked(self.api, 'Nim_moveAbsolute', self.handle, 3, target, 0, 1)
        return self.wait_stable(target, commanded=True)


def measurements(reply, expected_camera, profile, guard_after, last_frame):
    expected_size = list(profile.camera_size)
    if reply.get('version') != SCORING_VERSIONS[profile.objective] or reply.get('size') != expected_size:
        raise RuntimeError('相机帧尺寸或对焦评分版本与核准配置不符')
    started, received, seq = (reply.get(key) for key in ('started', 'received', 'frame_id'))
    if (any(type(v) is not int for v in (started, received, seq))
            or not guard_after <= started <= received <= time.monotonic_ns() or seq <= last_frame):
        raise RuntimeError('相机未返回停稳后的唯一新帧')
    properties = reply.get('camera_properties')
    values = properties.get('values') if isinstance(properties, dict) else None
    if (not isinstance(values, dict) or any(values.get(k) != v for k, v in profile.camera_properties.items())
            or (expected_camera is not None and values != expected_camera)):
        raise RuntimeError('相机曝光、增益或其它属性与核准配置不符或发生漂移')
    cells = reply.get('cells')
    if not isinstance(cells, list) or len(cells) != 9:
        raise RuntimeError('相机未返回完整的九格对焦数据')
    for i, cell in enumerate(cells, 1):
        if (not isinstance(cell, dict) or cell.get('id') != i
                or any(type(cell.get(k)) is not bool for k in ('content', 'stain', 'saturated', 'artifact'))
                or any(not number(cell.get(k)) or cell[k] < 0
                       for k in ('variance', 'edge_var_ratio', 'tenengrad', 'stain_fraction'))
                or cell['stain_fraction'] > 1):
            raise RuntimeError('九格对焦分数或标记无效')
    return values, seq, cells


def write_stack_csv(folder, rows):
    metrics = ('edge_var_ratio', 'tenengrad', 'variance', 'content', 'stain', 'stain_fraction',
               'saturated', 'artifact')
    with (folder/'标定Z栈.csv').open('x', newline='', encoding='utf-8-sig') as stream:
        writer = csv.writer(stream)
        writer.writerow(['帧号', '目标Z', '实际X', '实际Y', '实际Z', '拍后Z', '原图', '保存状态',
                         *(f'G{i}_{key}' for i in range(1, 10) for key in metrics)])
        for row in rows:
            writer.writerow([row['frame_id'], row['target'], *(row['before'][a] for a in 'XYZ'),
                             row['after']['Z'], row.get('image_path'), row.get('save_status'),
                             *(cell[key] for cell in row['cells'] for key in metrics)])


def run_site(site, approved_pose, stack, folder, action_id, prefix, replies, emit, stop_axes, seed=None, *, save_final=True, enter_from_clearance=False):
    """Score and save while stationary. Stop/readback always runs before final bookkeeping."""
    p = site.profile
    records = []
    deadline = time.monotonic_ns()+p.point_s*1_000_000_000
    last_frame, expected_camera = 0, None
    report = dict(动作='focus_site', 装夹标识=p.site, 物镜=p.objective, 已尝试移动=False, 样本=records,
                  标定Z栈=stack, 外层=p.outer, 内层=p.inner, 搜索窗=p.search, 状态='失败',
                  预测起拍Z=seed, 评分版本=SCORING_VERSIONS[p.objective], 停止回读已验证=False)

    def guard():
        site.check_stop()
        if time.monotonic_ns() >= deadline:
            raise RuntimeError('本点达到总截止时间')

    site.guard = guard

    def verify_capture_pose(anchor):
        actual, _, _ = site.read_pose()
        if any(abs(actual[a]-anchor[a]) > tolerance
               for a, tolerance in (('X',10),('Y',10),('R',1),('Z',p.stable))):
            raise RuntimeError('对焦取帧或保存期间位姿漂移')
        return actual

    def exchange(op, token, xyz, **payload):
        limit = min(deadline, time.monotonic_ns()+p.segment_s*1_000_000_000)
        guard()
        emit('camera_request', 流程=op, token=token, deadline=limit, **payload)
        while time.monotonic_ns() < limit:
            guard()
            verify_capture_pose(xyz)
            try:
                reply = replies.get(timeout=.035)
            except Empty:
                continue
            if (reply.get('id'), reply.get('流程'), reply.get('token')) != (action_id, op, token):
                continue
            guard()
            if time.monotonic_ns() >= limit:
                break
            if reply.get('ok') is not True:
                raise RuntimeError(str(reply.get('error', '相机对焦操作失败')))
            return reply
        raise RuntimeError('相机对焦等待超时')

    def take(target, purpose):
        nonlocal last_frame, expected_camera
        if len(records) >= MAX_FRAMES:
            raise RuntimeError('达到本点对焦帧预算')
        motion_start = time.monotonic_ns()
        if target is None:
            before = site.wait_stable(approved_pose['Z'])
        else:
            before = site.move(target)
        token = f'{prefix}:{len(records)+1}'
        report['末次帧请求'] = token
        fresh = time.monotonic_ns()
        reply = exchange('focus_measure', token, before, objective=p.objective)
        props, last_frame, cells = measurements(reply, expected_camera, p, fresh, last_frame)
        expected_camera = props
        after = verify_capture_pose(before)
        site.verify_profile()
        records.append(dict(target=target, purpose=purpose, before=before, after=after, token=token,
                            frame_id=last_frame, cells=cells, received=reply['received'],
                            camera_properties=props, settle_ms=(fresh-motion_start)/1e6,
                            capture_and_score_ms=(time.monotonic_ns()-fresh)/1e6,
                            score_ms=reply.get('score_ms')))
        emit('scan_heartbeat', 阶段=purpose)
        return Sample(target, before['Z'], token, last_frame, tuple(cells))

    def save(row):
        guard()
        row['save_status'] = '已请求，尚未确认'
        began = time.monotonic_ns()
        reply = exchange('focus_save', row['token'], row['before'], output=str(folder))
        relative = PurePosixPath(str(reply.get('image_path', '')))
        if (reply.get('frame_id') != row['frame_id'] or type(reply.get('bytes')) is not int
                or reply['bytes'] <= 0 or len(relative.parts) != 2 or relative.parts[0] != '原图'
                or relative.suffix not in ('.png', '.tif', '.tiff')
                or relative.stem != f"{row['frame_id']:08d}"):
            raise RuntimeError('相机保存回执无效')
        verify_capture_pose(row['before'])
        row.update(save_status='已保存', image_path=relative.as_posix(), bytes=reply['bytes'],
                   save_ms=(time.monotonic_ns()-began)/1e6)

    try:
        site.pose = approved_pose
        current = site.preflight(entry_target=seed) if enter_from_clearance else site.preflight()
        if abs(current['Z']-approved_pose['Z']) > p.stable:
            raise RuntimeError('Z 与防撞确认时回读不同，请重新核对配置')
        if stack:
            for target in p.stack:
                take(target, '标定 Z 栈')
                repeated_target = any(row['target'] == target for row in records[:-1])
                if not repeated_target and any(abs(row['before']['Z']-records[-1]['before']['Z']) <= 2*p.stable
                                               for row in records[:-1]):
                    raise RuntimeError('两个不同指令在本次标定中没有产生可分辨实际 Z')
                save(records[-1])
            report['状态'] = '标定采集完成'
        else:
            final, state, cells = find_focus(p, take, seed)
            report.update(固定对比格=[i+1 for i in cells], 候选合焦帧=final.frame_id)
            if save_final:
                save(records[-1])
            report['状态'] = state
        guard()
    except ReviewRequired as exc:
        report.update(状态='待复核', 错误=str(exc))
    except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
        report.update(状态='失败', 错误=str(exc))
    finally:
        report.update(已尝试移动=site.armed, Z指令数=site.moves)
        if site.armed:
            report['开始快停单调时刻'] = time.monotonic_ns()
            rows = stop_axes()
            report['停止验证'] = rows
            report['停止回读已验证'] = bool(rows and all(
                row.get('快速停止返回及回读静止') and row.get('已恢复位置模式1')
                and p.outer[0] < row.get('停止后位置原数值', p.outer[0]) < p.outer[1] for row in rows))
            if report['停止回读已验证'] and records and '错误' not in report:
                if abs(rows[0]['停止后位置原数值']-records[-1]['after']['Z']) > p.stable:
                    report.update(状态='失败', 错误='快停后 Z 偏离最后一帧位置')
            if not report['停止回读已验证']:
                report.update(状态='失败')
                report.setdefault('错误', 'Z 快停或静止回读未确认')
        elif '错误' not in report or report['状态'] == '待复核':
            report['停止回读已验证'] = bool(records)
        if site.requested():
            report.update(状态='失败')
            report.setdefault('错误', '本点已请求停止，保存状态须按记录核对')
    if stack:
        try:
            write_stack_csv(folder, records)
        except OSError as exc:
            report.update(状态='失败')
            report.setdefault('错误', '标定 Z 栈 CSV 保存失败：'+str(exc))
    report['总耗时秒'] = round(p.point_s-(deadline-time.monotonic_ns())/1e9, 3)
    report['实际保存照片数'] = sum(row.get('save_status') == '已保存' for row in records)
    if '错误' not in report and not stack:
        report['合焦帧'] = report['候选合焦帧']
        report['焦点实际Z'] = records[-1]['after']['Z']
    write_json(folder/'对焦结果.json', report)
    return report
