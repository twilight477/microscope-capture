"""Run the existing capture entry in an isolated process; never rewrite motor files."""
import csv
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
import threading


def inspect_entry(path):
    path = Path(path).resolve()
    if not path.is_file() or path.suffix.lower() != '.py':
        raise ValueError('请选择现场现有的对焦采集.py')
    text = path.read_text(encoding='utf-8-sig')
    revision = re.search(r"REVISION\s*=\s*['\"]FOCUS-STACK-(\d+)['\"]", text)
    if revision is None or int(revision.group(1)) < 6 or '--仅单向采集' not in text:
        raise ValueError('请先同步对焦采集.py（FOCUS-STACK-6），当前入口不支持受约束的单向采集')
    config_path = path.parent / '拍照配置.json'
    config = json.loads(config_path.read_text(encoding='utf-8-sig'))
    root = (config_path.parent / config['照片保存根目录']).resolve()
    return path, root


def make_plan(info, end, count, margin=1):
    start_value = info['XYZ回读']['Z']['位置']
    factor = info['Z单位因子']
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (start_value, factor)) or factor <= 0:
        raise ValueError('未取得有效的当前Z或Z单位因子')
    if info['Z工作模式'] != 1:
        raise ValueError('当前Z不是PP位置模式1，请交由电机同学核对；本工具不切换模式')
    if any(row['转速rpm'] != 0 for row in info['XYZ回读'].values()):
        raise ValueError('读取时XYZ尚未静止')
    if any(row['状态'] & (0x8 | 0x800) for row in info['XYZ回读'].values()):
        raise ValueError('读取到轴故障或内部限制，请现场处理，不启动采集')
    if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in info['Z现有轮廓参数'].values()):
        raise ValueError('Z现有速度/加减速度无效；本工具不改写这些设置')
    if type(end) is not int or type(count) is not int or not 3 <= count <= 51:
        raise ValueError('终点须为整数，候选点数须为3至51')
    if type(margin) not in (int, float) or not math.isfinite(margin) or not 0 <= margin <= 1:
        raise ValueError('本界面回读余量只支持0至1个原数值单位')
    start = round(start_value)
    if start == end:
        raise ValueError('终点不能与当前Z相同')
    points = [round(start + (end - start) * i / (count - 1)) for i in range(count)]
    if len(set(points)) != count or min(abs(a-b) for a,b in zip(points,points[1:])) <= 2:
        raise ValueError('候选点过密；请减少点数，不扩大现场未确认的范围')
    low, high = sorted((start, end))
    device_low, device_high = info['Z设备位置限制']
    if not device_low <= low < high <= device_high:
        raise ValueError('端点不在设备位置限制内')
    if not low - margin <= start_value <= high + margin:
        raise ValueError('当前回读不在计划范围内')
    return {'start': start, 'end': end, 'count': count, 'factor': factor, 'margin': margin,
            'points': points, 'direction': 'Z数值增大' if end > start else 'Z数值减小',
            'read_bounds': [max(device_low, low-margin), min(device_high, high+margin)],
            'timeout': min(1800, max(300, count * 35 + 60))}


def capture_arguments(plan):
    return ['--模式', '采集', '--Z起点', str(plan['start']), '--Z终点', str(plan['end']),
            '--张数', str(plan['count']), '--Z单位因子', str(plan['factor']),
            '--Z边界余量', str(plan['margin']), '--总超时秒', str(plan['timeout']),
            '--按实际Z采集', '--仅单向采集', '--隐藏评分输出', '--已确认Z范围安全']


def redact_score(line):
    return re.sub(r'(Tenengrad|Laplacian|拉普拉斯方差)\s*[:=]\s*[-+0-9.eE]+',
                  r'\1=<评分暂隐藏>', line)


def verified_photos(out):
    """Only import files with a completed, durable capture row, not stray PNGs."""
    record = Path(out) / '清晰度记录.csv'
    names, errors = [], []
    if not record.is_file():
        return names, errors
    with record.open(encoding='utf-8-sig', newline='') as stream:
        for row in csv.DictReader(stream):
            try:
                name = row['文件名']
                if Path(name).name != name or '/' in name or '\\' in name or Path(name).suffix.lower() != '.png':
                    raise ValueError('文件名异常')
                if name in names:
                    raise ValueError('重复记录')
                path = Path(out) / '照片' / name
                if not path.is_file() or path.stat().st_size != int(row['字节数']):
                    raise ValueError('文件不存在或字节数不符')
                if not math.isfinite(float(row['实际Z'])):
                    raise ValueError('实际Z无效')
                names.append(name)
            except (KeyError, TypeError, ValueError, OSError) as error:
                errors.append(str(error))
    return names, errors


class CameraPreview:
    """Own the camera-only process and the temporary frame shared with capture."""

    def __init__(self):
        self.directory = TemporaryDirectory(prefix='focus-preview-')
        self.frame = Path(self.directory.name) / 'preview.jpg'
        self.log = self.frame.with_name('camera.log')
        self.process = None

    @staticmethod
    def adapter(entry):
        config = Path(entry).resolve().with_name('拍照配置.json')
        settings = json.loads(config.read_text(encoding='utf-8-sig'))
        if settings['相机'].get('接口') != 'UVC':
            raise ValueError('实时预览目前支持 HY-500B 的 UVC 接口')
        adapter = config.with_name('uvc_io.py')
        if '--preview-file' not in adapter.read_text(encoding='utf-8-sig'):
            raise ValueError('请同步新版 uvc_io.py')
        return adapter, config

    def start(self, entry):
        if self.process is not None and self.process.poll() is None:
            return
        adapter, config = self.adapter(entry)
        self.frame.unlink(missing_ok=True)
        with self.log.open('w', encoding='utf-8') as log:
            self.process = subprocess.Popen(
                [sys.executable, '-I', '-B', '-X', 'utf8', str(adapter), str(config),
                 '--preview-file', str(self.frame)],
                stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )

    def error(self):
        if self.process is None or self.process.poll() is None:
            return None
        for line in reversed(self.log.read_text(encoding='utf-8', errors='replace').splitlines()):
            if line.startswith('@@CAM@@'):
                response = json.loads(line[7:])
                if not response.get('ok'):
                    return response.get('error', '相机打开失败')
        return '预览相机进程已退出'

    def stop(self):
        child = self.process
        if child is not None:
            child.stdin.close()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=2)
            self.process = None
        self.frame.unlink(missing_ok=True)

    def close(self):
        self.stop()
        self.directory.cleanup()


class CaptureRunner:
    def __init__(self, entry, *, output_root=None):
        self.entry = Path(entry).resolve()
        if output_root is None:
            self.entry, self.root = inspect_entry(self.entry)
        else:
            # Injection used by offline subprocess tests; UI always uses inspect_entry.
            self.root = Path(output_root).resolve()
        self.lock = threading.Lock()
        self.process = None
        self.output = None
        self.stop_requested = False
        self.running = False

    def _send_stop_locked(self):
        delivered = False
        if self.output is not None:
            try:
                (self.output / '停止请求.flag').write_text('界面请求停止', encoding='utf-8')
                delivered = True
            except OSError:
                pass
        if self.process is not None and self.process.poll() is None:
            try:
                self.process.stdin.write('stop\n')
                self.process.stdin.flush()
                delivered = True
            except (OSError, ValueError):
                pass
            if not delivered:
                raise RuntimeError('停止请求未能送达；需现场核对实际停止')

    def request_stop(self):
        with self.lock:
            self.stop_requested = True
            self._send_stop_locked()

    def run(self, arguments, emit=lambda line: None):
        with self.lock:
            if self.running:
                raise RuntimeError('已有设备任务运行')
            self.running = True
        report = {}
        try:
            cmd = [sys.executable, '-B', '-X', 'utf8', str(self.entry), *arguments]
            child = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            with self.lock:
                self.process = child
                if self.stop_requested:
                    self._send_stop_locked()
            for raw in child.stdout:
                line = raw.rstrip('\r\n')
                for prefix in ('本轮输出目录：', '输出目录：'):
                    if line.startswith(prefix):
                        out = Path(line[len(prefix):].strip()).resolve()
                        if not out.is_relative_to(self.root) or out == self.root:
                            raise RuntimeError('设备进程报告了配置保存根目录之外的路径，拒绝接管')
                        with self.lock:
                            if self.output is not None and self.output != out:
                                raise RuntimeError('设备任务输出目录发生变化')
                            self.output = out
                            if self.stop_requested:
                                self._send_stop_locked()
                emit(redact_score(line))
            child.wait()
            if self.output is not None:
                target = self.output / '对焦采集结果.json'
                if target.is_file():
                    if target.stat().st_size > 4_000_000:
                        raise ValueError('设备结果文件异常大')
                    report = json.loads(target.read_text(encoding='utf-8-sig'))
                    if not isinstance(report, dict):
                        raise ValueError('设备结果格式无效')
            names, problems = verified_photos(self.output) if self.output else ([], [])
            stop_ok = bool(report.get('Z停止验证', {}).get('快速停止返回及回读静止'))
            stop_state = 'Z停止回读通过' if stop_ok else ('未进入Z使能' if report.get('Z尝试使能') is False else 'Z停止未确认')
            return {'returncode': child.returncode, 'out': str(self.output) if self.output else None,
                    'report': report, 'verified_names': names, 'file_warnings': problems,
                    'stop_state': stop_state, 'stop_verified': stop_ok,
                    'success': child.returncode == 0 and report.get('本次操作通过') is True}
        except Exception:
            # Do not silently kill a process that may own a moving Z axis.
            self.request_stop()
            if self.process is not None:
                try:
                    self.process.wait(timeout=10)
                except subprocess.TimeoutExpired as error:
                    raise RuntimeError('界面接管失败，已请求停止但设备进程仍在运行；需现场核对实际停止') from error
            raise
        finally:
            with self.lock:
                self.running = self.process is not None and self.process.poll() is None
                if self.process is not None and self.process.poll() is not None:
                    if self.process.stdin:
                        self.process.stdin.close()
                    if self.process.stdout:
                        self.process.stdout.close()

class SlideFocus:
    """Keep one explicitly selected glass slide active across focus runs."""

    def __init__(self, path):
        self.path = Path(path)
        self.record = None
        self.pending = False
        try:
            record = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return
        if record is not None:
            if (not isinstance(record, dict)
                    or type(record.get('low')) is not int or record['low'] >= 0
                    or type(record.get('clearance')) is not int or record['clearance'] <= 2
                    or not isinstance(record.get('signature'), dict)):
                raise ValueError('上次玻片记录无法识别，请重新设置玻片')
            reference = record.get('reference')
            if reference is not None and (type(reference) not in (int, float) or not math.isfinite(reference)
                                          or not record['low'] <= reference <= 0):
                raise ValueError('上次玻片的焦点记录无效')
            record.pop('reuse', None)
            self.record = record
            self.pending = True

    def _save(self, record):
        # Replace only after the whole JSON is written, including on Windows.
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent, delete=False) as stream:
            temp = Path(stream.name)
            try:
                json.dump(record, stream, ensure_ascii=False, allow_nan=False)
            except BaseException:
                stream.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            temp.replace(self.path)
        finally:
            temp.unlink(missing_ok=True)
        self.record = record
        self.pending = False

    @staticmethod
    def signature(info, entry):
        return {'entry': str(Path(entry).resolve()), 'mode': info['Z工作模式'],
                'factor': info['Z单位因子'], 'limits': list(info['Z设备位置限制']),
                'profile': info['Z现有轮廓参数']}

    def start(self, low, clearance, info, entry):
        self._save({'low': low, 'clearance': clearance, 'reference': None,
                    'signature': self.signature(info, entry)})

    def new(self):
        self._save(None)

    def accept_result(self, result, *, approve_first=False):
        if (self.pending or not self.record
                or (self.record['reference'] is None and not approve_first)
                or not result['success'] or not result['stop_verified']):
            return False
        report = result['report']
        candidate, returned = report['焦点候选'], report['回位复拍']
        if any(row['文件名'] not in result['verified_names'] for row in (candidate, returned)):
            return False
        reference = candidate['实际Z']
        low, clearance = self.record['low'], self.record['clearance']
        if not math.isfinite(reference) or not low + clearance <= reference <= -clearance:
            return False
        self._save(dict(self.record, reference=reference))
        return True


def adaptive_plan(info, low, high, clearance, count, direction, *, reference=None):
    current = info['XYZ回读']['Z']['位置']
    device_low, device_high = info['Z设备位置限制']
    if not device_low <= low <= current <= high <= device_high or low >= high:
        raise ValueError('上下界须包含当前 Z，并处于设备回读限制内')
    if clearance <= 2:
        raise ValueError('边界留量须大于 2，且能覆盖电机的制动和超调')
    if direction not in (-1, 1):
        raise ValueError('抬升方向请填 +1 或 -1')
    if not 6 <= count <= 51:
        raise ValueError('最多照片数须为 6 至 51')
    inner_low, inner_high = low + clearance, high - clearance
    fine = 5
    span = inner_high - inner_low
    if span < 3 * fine + 1:
        raise ValueError('扣除边界留量后，剩余行程不足以找焦')
    # Begin with a conservative local probe even if the far boundary is zero.
    coarse = min(1000, max(fine + 1, span // 16))
    if reference is None:
        start = inner_high if direction > 0 else inner_low
        travel = direction * (start - current)
        description = '首点，先到安全高位内侧，再向下找焦'
        if travel > 0:
            description += f'（先抬升 {travel:g} 个 Z 单位）'
    else:
        if not inner_low <= reference <= inner_high:
            raise ValueError('上一轮焦点已不在允许指令范围内，请重新设置本片')
        offset = 1500
        start = max(inner_low, min(inner_high, round(reference + direction * offset)))
        available_offset = direction * (start - reference)
        if available_offset <= 2:
            raise ValueError('安全边界内无法从上一轮焦点上方开始，请用「新玻片」重新找首点')
        coarse = min(coarse, max(fine + 1, int(available_offset // 4)))
        description = f'参考上一轮 Z={reference:g}，从其上方 {available_offset:g} 开始'
    arguments = ['--模式', '采集', '--自适应对焦', '--自动调整步距', '--已确认Z范围安全']
    for key, value in (('Z起点', low), ('Z终点', high), ('Z单位因子', info['Z单位因子']),
                       ('张数', count), ('边界留量', clearance), ('抬升Z方向', direction),
                       ('试探步距', coarse), ('细步距', fine), ('总超时秒', min(1800, max(300, count * 35 + 60)))):
        arguments.extend((f'--{key}', str(value)))
    if reference is None:
        arguments.extend(('--首点确认Z', str(current)))
    else:
        arguments.extend(('--参考焦点Z', str(reference), '--焦点上方偏移', str(offset)))
    return {'arguments': arguments, 'safety': (low, clearance),
            'summary': f'{description}。起始目标 Z={start}，指令限制 [{inner_low}, {inner_high}]，回读边界 [{low}, {high}]。'}
