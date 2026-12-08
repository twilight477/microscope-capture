"""Offline frame ingestion, position binding and lossless batch storage."""

import csv
import json
import math
from bisect import bisect_left, bisect_right
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Empty, Full, Queue
from statistics import median
from threading import Event, Thread
from time import monotonic_ns, perf_counter, sleep
from uuid import uuid4

from PIL import Image, ImageDraw, ImageFilter

from .focus_grid import GridProfile, STATES, UNCONFIRMED, as_image, retake_list, score_grid, summarize_batch
from .store import write_json

VERSION = 1
FORMATS = {
    'bmp': ('BMP', '.bmp', {}),
    'tiff_raw': ('TIFF', '.tif', {'compression': 'raw'}),
    'png_fast': ('PNG', '.png', {'compress_level': 1}),
    'png_default': ('PNG', '.png', {}),
}
TZ = timezone(timedelta(hours=8))
META = '批次信息.json'
RECORDS = '九宫格记录.jsonl'
INDEX = '帧与位置记录.csv'
REPORT = '批次统计.json'
RETAKES = '待补拍清单.json'
FIELD_NAMES = ('run_id', 'attempt_id', 'frame_id', 'captured_wall', 'row', 'column', 'segment',
               'target_x', 'target_y', 'x', 'y', 'position_source', 'position_reason',
               'image_path', 'save_status', 'quality_status')
SITE_POSE_MAX_SPAN_MS = 350


@dataclass(frozen=True)
class CapturedFrame:
    """received_mono_ns is host receipt time; exposure_mono_ns uses the same clock."""
    image: object
    pixel_format: str
    frame_id: int
    received_mono_ns: int
    captured_wall: str
    exposure_mono_ns: int | None = None
    exposure_us: float | None = None
    gain: float | None = None
    camera_properties: dict | None = None

    @classmethod
    def from_legacy(cls, image, pixel_format, frame_id, captured_ns, captured_wall):
        return cls(image, pixel_format, frame_id, captured_ns, captured_wall)


@dataclass(frozen=True)
class PoseSample:
    segment: str
    t_ns: int
    x: float
    y: float
    speed_x_rpm: float | None = None
    speed_y_rpm: float | None = None


@dataclass(frozen=True)
class ScanInput:
    frame: CapturedFrame | None
    row: int | None = None
    column: int | None = None
    segment: str | None = None
    target_xy: tuple | None = None
    actual_xy: tuple | None = None
    fresh_after_ns: int | None = None
    error: str | None = None


def beijing_now():
    return datetime.now(TZ).isoformat(timespec='milliseconds')


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _xy(values):
    return isinstance(values, (tuple, list)) and len(values) == 2 and all(map(_finite, values))


def capture_point(capture_fresh, deadline_mono, *, target_xy, read_stationary, row=None, column=None):
    """read_stationary verifies stability and returns measured XY, or raises."""
    context = dict(row=row, column=column, target_xy=target_xy)
    try:
        actual = read_stationary()
        if not _xy(actual):
            raise ValueError('停稳回读缺失或无效')
        after = monotonic_ns()
        if after / 1e9 >= deadline_mono:
            raise TimeoutError('停稳后已超过取帧期限')
        frame = capture_fresh(deadline_mono)
        checked = read_stationary()
        if not _xy(checked) or tuple(checked) != tuple(actual):
            raise ValueError('拍后停稳回读缺失或坐标变化')
        if monotonic_ns() / 1e9 >= deadline_mono:
            raise TimeoutError('逐点取帧超时')
        return ScanInput(frame, actual_xy=actual, fresh_after_ns=after, **context)
    except (OSError, RuntimeError, ValueError) as exc:
        return ScanInput(None, error=str(exc) or type(exc).__name__, **context)


def capture_continuous(next_frame, timeout_s, *, segment, row=None, column=None):
    context = dict(segment=segment, row=row, column=column)
    try:
        return ScanInput(next_frame(timeout_s), **context)
    except (OSError, RuntimeError, ValueError) as exc:
        return ScanInput(None, error=str(exc) or type(exc).__name__, **context)


def _unknown(reason, **evidence):
    return dict(source=UNCONFIRMED, x=None, y=None, reason=reason, **evidence)


def interpolate_pose(exposure_ns, segment, samples, max_span_ms=100):
    if exposure_ns is None:
        return _unknown('缺少已对齐的曝光时刻')
    if not segment:
        return _unknown('缺少走列段标识')
    index = bisect_left(samples, exposure_ns, key=lambda sample: sample.t_ns)
    if index < len(samples) and samples[index].t_ns == exposure_ns:
        sample = samples[index]
        evidence = dict(sample=asdict(sample), span_ms=0.0, simulated=True)
        if sample.segment != segment:
            return _unknown('同刻样本属于其他走列段', **evidence)
        if not _xy((sample.x, sample.y)):
            return _unknown('同刻位姿读数无效', **evidence)
        return dict(source='连续走位同刻回读', x=sample.x, y=sample.y, reason=None, **evidence)
    if index == 0 or index == len(samples):
        return _unknown('同一走列段缺少曝光前后样本')
    before, after = samples[index - 1], samples[index]
    if before.segment != segment or after.segment != segment:
        return _unknown('同一走列段缺少曝光前后样本')
    span = after.t_ns - before.t_ns
    evidence = dict(before=asdict(before), after=asdict(after), span_ms=span / 1e6, simulated=True)
    if span <= 0 or span > max_span_ms * 1e6:
        return _unknown('插值时间跨度无效或超限', **evidence)
    if not (_xy((before.x, before.y)) and _xy((after.x, after.y))):
        return _unknown('位姿读数无效')
    # A segment represents one direction. Opposite signed reads on either axis are suspect.
    for first, last in ((before.speed_x_rpm, after.speed_x_rpm), (before.speed_y_rpm, after.speed_y_rpm)):
        if first is not None and last is not None and first * last < 0:
            return _unknown('曝光前后读数出现反向', **evidence)
    ratio = (exposure_ns - before.t_ns) / span
    return dict(source='连续走位时间插值', reason=None,
                x=before.x + (after.x - before.x) * ratio,
                y=before.y + (after.y - before.y) * ratio, **evidence)


def _validate_frame(item, previous, mode):
    frame = item.frame
    if item.error or not isinstance(frame, CapturedFrame):
        raise ValueError(item.error or '没有有效相机帧')
    if type(frame.frame_id) is not int or frame.frame_id < 0:
        raise ValueError('帧号无效')
    received = frame.received_mono_ns
    if type(received) is not int or not 0 < received <= monotonic_ns():
        raise ValueError('主机收帧时间无效')
    if previous and (frame.frame_id <= previous[0] or received < previous[1]):
        raise ValueError('重复帧、乱序或收帧时间倒退')
    exposure = frame.exposure_mono_ns
    if exposure is not None and (
        type(exposure) is not int or not 0 < exposure <= received
        or (previous and previous[2] is not None and exposure < previous[2])
    ):
        raise ValueError('曝光时间无效或倒退')
    if mode == 'point' and (
        not _xy(item.target_xy) or not _xy(item.actual_xy) or type(item.fresh_after_ns) is not int
        or received < item.fresh_after_ns or (exposure is not None and exposure < item.fresh_after_ns)
    ):
        raise ValueError('缺少停稳证据或取得停稳前旧帧')
    if datetime.fromisoformat(frame.captured_wall).utcoffset() != TZ.utcoffset(None):
        raise ValueError('采集时间须含北京时间时区')
    for v in (frame.exposure_us, frame.gain):
        if v is not None and (not _finite(v) or v < 0):
            raise ValueError('曝光或增益数值无效')
    image = as_image(frame.image, frame.pixel_format)
    if min(image.size) < 24:
        raise ValueError('帧尺寸小于 24×24')
    return image


def _record(run_id, attempt_id, item):
    frame = item.frame
    record = dict(schema_version=VERSION, run_id=run_id, attempt_id=attempt_id,
                  status='rejected', save_status='not_saved', quality_status='not_scored',
                  row=item.row, column=item.column, segment=item.segment,
                  source='synthetic', frame_id=None, received_mono_ns=None, exposure_mono_ns=None,
                  captured_wall=None, pixel_format=None, exposure_us=None, gain=None,
                  target_x=None, target_y=None, position=None, image_path=None, bytes=0,
                  grid=None, write_ms=None, queue_wait_ms=None, camera_gap=0, error=None)
    if isinstance(frame, CapturedFrame) and type(frame.frame_id) is int:
        record['frame_id'] = frame.frame_id
    if _xy(item.target_xy):
        record['target_x'], record['target_y'] = item.target_xy
    return record


def _save_image(output, relative, image, image_format):
    img_type, _, options = FORMATS[image_format]
    dest = output / relative
    temp = dest.with_name(dest.name + '.tmp')
    try:
        with temp.open('xb') as fd:
            image.save(fd, format=img_type, **options)
        size = temp.stat().st_size
        if size <= 0:
            raise OSError('编码后图像为空')
        temp.replace(dest)
        return size
    finally:
        temp.unlink(missing_ok=True)


def _process(record, image, output, image_format, profile):
    _, suffix, _ = FORMATS[image_format]
    relative = f"原图/{record['frame_id']:08d}{suffix}"
    start = perf_counter()
    try:
        record['bytes'] = _save_image(output, relative, image, image_format)
    except Exception as exc:
        record.update(save_status='failed', error=f'原图保存失败 · {exc}')
        return
    record.update(image_path=relative, save_status='saved', write_ms=(perf_counter() - start) * 1000)
    try:
        record.update(grid=score_grid(image, image.mode, profile), quality_status='scored')
    except Exception as exc:
        record.update(quality_status='failed', error=f'九宫格评分失败 · {exc}')


def _write_index(output, records):
    path = output / INDEX
    temp = path.with_suffix('.csv.tmp')
    try:
        with temp.open('x', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELD_NAMES)
            writer.writeheader()
            for record in records:
                if record['status'] != 'accepted':
                    continue
                row = {name: record.get(name) for name in FIELD_NAMES}
                position = record.get('position') or {}
                row.update(x=position.get('x'), y=position.get('y'),
                           position_source=position.get('source'), position_reason=position.get('reason'))
                writer.writerow(row)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _append_record(stream, record):
    stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + '\n')
    stream.flush()


class SiteBatch:
    """The camera process is the only writer for a site batch."""
    def __init__(self, output, image_format, *, synthetic=False, snapshot=False):
        self.output = _offline_path(output)
        if image_format not in ('tiff_raw', 'png_fast'):
            raise ValueError('采图格式须为无压缩 TIFF 或快速 PNG')
        self.format = image_format
        self.profile = GridProfile()
        self.records = []
        self.previous = None
        self.source = 'synthetic' if synthetic else 'site'
        self.run_id = uuid4().hex
        self.output.mkdir(parents=True, exist_ok=False)
        (self.output / '原图').mkdir()
        self.meta = dict(schema_version=VERSION, run_id=self.run_id, source=self.source,
                         mode='snapshot' if snapshot else 'point', image_format=image_format, profile=asdict(self.profile),
                         camera_native_ids=False, exposure_reference='主机收帧，非硬件触发',
                         status='running', started_wall=beijing_now())
        write_json(self.output / META, self.meta)

    def record(self, frame, request, *, snapshot_position=None):
        actual, target = request.get('actual'), request.get('target')
        item = ScanInput(frame, row=request.get('row'), column=request.get('column'),
                         actual_xy=actual, target_xy=target, fresh_after_ns=request.get('fresh_after'))
        image = _validate_frame(item, self.previous, 'point' if actual is not None else 'single')
        self.previous = (frame.frame_id, frame.received_mono_ns, None)
        position = dict(source='单拍无电机位置', x=None, y=None, reason=None)
        if actual is not None:
            position.update(source='停稳实测回读', x=actual[0], y=actual[1], simulated=self.source=='synthetic')
        if snapshot_position is not None:
            position.update(source=snapshot_position, reason='快照仅另存最近一次电机读数')
        record = _record(self.run_id, len(self.records) + 1, item)
        record.update(source=self.source, position=position, status='accepted',
                      received_mono_ns=frame.received_mono_ns, exposure_mono_ns=None,
                      captured_wall=frame.captured_wall, pixel_format=frame.pixel_format)
        record.update(exposure_us=frame.exposure_us, gain=frame.gain)
        if frame.camera_properties is not None:
            record['camera_properties']=frame.camera_properties
        _process(record, image, self.output, self.format, self.profile)
        with (self.output / RECORDS).open('a', encoding='utf-8') as stream:
            _append_record(stream, record)
        self.records.append(record)
        if record['save_status'] != 'saved':
            raise OSError(record['error'])
        return dict(saved=len([r for r in self.records if r['save_status']=='saved']),
                    quality_error=record['error'] if record['quality_status']=='failed' else None)

    def finish(self, error=None):
        report = summarize_batch(self.records)
        report.update(status='failed' if error else 'completed_with_errors' if report['quality_failed'] else 'completed',
                      reason=error)
        self.meta.update(status=report['status'], reason=error, ended_wall=beijing_now())
        (self.output / RECORDS).touch(exist_ok=True)
        _write_index(self.output, self.records)
        write_json(self.output / RETAKES, retake_list(self.records))
        write_json(self.output / REPORT, report)
        write_json(self.output / META, self.meta)
        return dict(batch=str(self.output), saved=report['saved'])


class ContinuousCapture:
    """The camera thread only offers frame references. One writer owns disk I/O."""
    def __init__(self, output, image_format, interval_ms, *, synthetic=False, geometry_context=None):
        if image_format not in ('png_fast','tiff_raw') or type(interval_ms) is not int or not 100<=interval_ms<=2000:
            raise ValueError('粗扫抽帧间隔须为 100–2000 ms，格式须为快速 PNG 或无压缩 TIFF')
        self.output = _offline_path(output)
        (self.output / '原图').mkdir(parents=True, exist_ok=False)
        self.format = image_format
        self.interval_ns = interval_ms * 1_000_000
        self.next_frame = monotonic_ns()
        self.source = 'synthetic' if synthetic else 'site'
        self.geometry_context = geometry_context
        self.queue = Queue(maxsize=4)
        self.stopping = Event()
        self.rows = []
        self.dropped = self.black = 0
        self.error = None
        self.writer = Thread(target=self.write_frames, daemon=True)
        self.writer.start()

    def offer(self, frame):
        received = frame[3]
        if self.stopping.is_set() or received < self.next_frame:
            return
        self.next_frame = received + self.interval_ns
        if frame[5]:
            self.black += 1
            return
        try:
            self.queue.put_nowait(frame)
        except Full:
            self.dropped += 1

    def write_frames(self):
        try:
            with (self.output/'原始帧记录.jsonl').open('x', encoding='utf-8') as log:
                while not self.stopping.is_set() or not self.queue.empty():
                    try:
                        image, frame_id, started, received, wall, _, props = self.queue.get(timeout=.05)
                    except Empty:
                        continue
                    row = dict(frame_id=frame_id, captured_wall=wall, read_started_mono_ns=started,
                               received_mono_ns=received, camera_properties=props, image_path=None, error=None)
                    relative = f'原图/{frame_id:08d}{FORMATS[self.format][1]}'
                    try:
                        _save_image(self.output, relative, as_image(image, 'BGR'), self.format)
                        row['image_path'] = relative
                    except (OSError, ValueError, RuntimeError) as exc:
                        row['error'] = str(exc)
                    self.rows.append(row)
                    _append_record(log, row)
        except (OSError, ValueError, RuntimeError) as exc:
            self.error = str(exc)

    def finish(self, poses, error):
        self.stopping.set()
        self.writer.join(8)
        if self.writer.is_alive():
            raise TimeoutError('粗扫帧落盘尚未完成，原图与原始帧日志已单独保留')
        windows, samples = [], []
        if poses:
            try:
                recorded = json.loads((self.output/'位姿样本.json').read_text(encoding='utf-8'))
                windows = recorded['windows']
                samples = [PoseSample(*row) for row in recorded['samples']]
            except (KeyError, OSError, ValueError, TypeError) as exc:
                self.error = f'无法读取粗扫位姿 · {exc}'
        starts = [window[1] for window in windows]
        spans = [(after.t_ns-before.t_ns)/1e6 for before,after in zip(samples,samples[1:])
                 if before.segment==after.segment and after.t_ns>before.t_ns]
        saved = positioned = 0
        fields = ('frame_id','captured_wall','received_mono_ns','read_started_mono_ns','segment','x','y',
                  'position_source','position_reason','image_path','camera_properties','error')
        with (self.output/INDEX).open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for row in self.rows:
                t = row['received_mono_ns']
                i = bisect_right(starts, t) - 1
                segment = windows[i][0] if i >= 0 and t <= windows[i][2] else None
                pose = (interpolate_pose(t, segment, samples, max_span_ms=SITE_POSE_MAX_SPAN_MS)
                        if segment else _unknown('主机收帧时刻不在已记录的 Y 走列段内'))
                if pose['x'] is not None:
                    pose['source'] = '连续走位主机收帧同刻回读' if pose.get('span_ms')==0 else '连续走位时间插值（主机收帧时刻）'
                saved += bool(row['image_path'])
                positioned += bool(row['image_path'] and pose['x'] is not None)
                writer.writerow(dict(row, segment=segment, x=pose['x'], y=pose['y'], position_source=pose['source'],
                                     position_reason=pose['reason'], camera_properties=json.dumps(row['camera_properties'])))
        failures = len(self.rows) - saved
        error = error or self.error or (f'{failures} 帧保存失败' if failures else None)
        report = dict(batch=str(self.output), saved=saved, dropped_frames=self.dropped, rejected_black=self.black,
                      failed_frames=failures, positioned=positioned, unconfirmed=saved-positioned,
                      camera_properties=self.rows[-1]['camera_properties'] if self.rows else None,
                      source=self.source, reason=error, status='failed' if error else 'completed',
                      clock='Windows 同机 QueryPerformanceCounter / time.monotonic_ns',
                      time_reference='主机收到视频帧的时间，驱动与传输延迟未标定，无硬件曝光时间戳',
                      max_interpolation_span_ms=SITE_POSE_MAX_SPAN_MS,
                      sample_span_p50_ms=round(median(spans),3) if spans else None,
                      sample_span_max_ms=round(max(spans),3) if spans else None,
                      optical_quality='粗扫原图未评分', interval_ms=self.interval_ns//1_000_000,
                      mode='连续走列同步抽帧（粗扫测试）')
        if self.geometry_context is not None:
            report['geometry_context'] = self.geometry_context
        write_json(self.output/REPORT, report)
        return report


def run_scan(inputs, output, *, mode='point', profile=None, image_format='png_fast',
             asynchronous=True, poses=(), max_span_ms=100, queue_capacity=4, queue_timeout_s=5.0,
             stop_requested=lambda: False, progress=None, budget_bytes=None, camera_native_ids=True):
    """Run a synthetic batch. Only the writer processes and commits frames."""
    if mode not in ('point', 'continuous') or image_format not in FORMATS:
        raise ValueError('采集模式或无损格式无效')
    if (type(queue_capacity) is not int or queue_capacity < 1
            or not math.isfinite(queue_timeout_s) or queue_timeout_s <= 0
            or not math.isfinite(max_span_ms) or max_span_ms <= 0):
        raise ValueError('队列或位姿插值参数无效')
    poses = tuple(poses)
    if any(type(pose.t_ns) is not int or pose.t_ns <= 0 or not _xy((pose.x, pose.y))
           or not pose.segment or any(v is not None and not _finite(v)
                                     for v in (pose.speed_x_rpm, pose.speed_y_rpm)) for pose in poses
           ) or any(a.t_ns >= b.t_ns for a, b in zip(poses, poses[1:])):
        raise ValueError('合成位姿轨须含有效同钟位姿并按时刻严格递增')
    profile = profile or GridProfile()
    if profile.site_calibrated:
        raise ValueError('离线合成批次不接受现场标定标志')
    output = _offline_path(output)
    output.mkdir(parents=True, exist_ok=False)
    (output / '原图').mkdir()
    run_id = uuid4().hex
    meta = dict(schema_version=VERSION, run_id=run_id, source='synthetic', mode=mode,
                image_format=image_format, queue_capacity=queue_capacity if asynchronous else 0,
                profile=asdict(profile), max_span_ms=max_span_ms, camera_native_ids=camera_native_ids,
                status='running', started_wall=beijing_now())
    write_json(output / META, meta)
    queue = Queue(maxsize=queue_capacity) if asynchronous else None
    sentinel = object()
    records, writer_errors, unregistered, save_times = [], [], [], []
    last = None
    highwater = waits = queued_aborted = total_bytes = 0
    wait_ms = 0.0
    status, reason = 'completed', None
    begin = perf_counter()

    def commit(record, image):
        nonlocal queued_aborted, total_bytes
        if writer_errors:
            queued_aborted += record['status'] == 'accepted'
            return
        if image is not None:
            _process(record, image, output, image_format, profile)
            total_bytes += record['bytes']
        try:
            _append_record(stream, record)
        except Exception as exc:
            writer_errors.append(f'主记录提交失败 · {exc}')
            if record['image_path']:
                unregistered.append(record['image_path'])
            return
        records.append(record)
        if record['save_status'] == 'saved':
            save_times.append(perf_counter())
        if progress:
            try:
                progress(len(records))
            except Exception as exc:
                writer_errors.append(f'进度回调失败 · {exc}')
        if budget_bytes is not None and total_bytes > budget_bytes:
            writer_errors.append('已达到本组磁盘写入预算')

    def consume():
        while True:
            task = queue.get()
            if task is sentinel:
                return
            commit(*task)

    def submit(record, image):
        nonlocal highwater, waits, wait_ms
        if queue is None:
            commit(record, image)
            return True
        record['queue_wait_ms'] = 0.0
        try:
            queue.put_nowait((record, image))
            highwater = max(highwater, queue.qsize())
            return True
        except Full:
            waits += 1
            highwater = queue_capacity
        started = perf_counter()
        deadline = started + queue_timeout_s
        while not writer_errors and not stop_requested():
            # Reserve the timing before publishing a mutable record to the writer.
            record['queue_wait_ms'] = (perf_counter() - started) * 1000
            try:
                queue.put_nowait((record, image))
            except Full:
                remaining = deadline - perf_counter()
                if remaining <= 0:
                    break
                sleep(min(remaining, .005))
            else:
                wait_ms += record['queue_wait_ms']
                return True
        record['queue_wait_ms'] = (perf_counter() - started) * 1000
        wait_ms += record['queue_wait_ms']
        return False

    tail = None
    with (output / RECORDS).open('x', encoding='utf-8', newline='\n') as stream:
        worker = Thread(target=consume, name='grid-writer') if queue is not None else None
        if worker is not None:
            worker.start()
        try:
            iterator = iter(inputs)
            attempt = 0
            while not writer_errors and not stop_requested():
                try:
                    item = next(iterator)
                except StopIteration:
                    break
                attempt += 1
                record = _record(run_id, attempt, item)
                try:
                    image = _validate_frame(item, last, mode)
                except (ValueError, TypeError, ImportError) as exc:
                    record['error'] = str(exc)
                    image = None
                if image is not None:
                    frame = item.frame
                    exposure = frame.exposure_mono_ns
                    gap = max(0, frame.frame_id - last[0] - 1) if last and camera_native_ids else 0
                    last = (frame.frame_id, frame.received_mono_ns, exposure if exposure is not None
                            else last[2] if last else None)
                    if mode == 'point':
                        position = dict(source='停稳实测回读', reason=None, x=item.actual_xy[0], y=item.actual_xy[1],
                                        simulated=True, fresh_after_ns=item.fresh_after_ns)
                    else:
                        position = interpolate_pose(exposure, item.segment, poses, max_span_ms)
                    record.update(status='accepted', position=position, camera_gap=gap, pixel_format=frame.pixel_format,
                                  received_mono_ns=frame.received_mono_ns, exposure_mono_ns=exposure,
                                  captured_wall=frame.captured_wall, exposure_us=frame.exposure_us, gain=frame.gain)
                    if worker is not None:
                        image = image.copy()
                if not submit(record, image):
                    reason = '收到取消请求' if stop_requested() else '队列等待超时'
                    status = 'stopped' if stop_requested() else 'failed'
                    if record['status'] == 'accepted':
                        record.update(status='queue_dropped', error=reason)
                    tail = record
                    break
            if stop_requested() and status == 'completed':
                status, reason = 'stopped', '收到取消请求'
        except Exception as exc:
            status, reason = 'failed', f'采集衔接失败 · {exc}'
        finally:
            if worker is not None:
                if tail is not None and not writer_errors:
                    queue.put((tail, None))
                queue.put(sentinel)
                worker.join()

    if writer_errors:
        status, reason = 'failed', writer_errors[0]
    summary = summarize_batch(records)
    if status == 'completed' and (summary['failed_frames'] or summary['quality_failed']):
        status, reason = 'completed_with_errors', '部分帧保存、评分或接收失败'
    end = perf_counter()
    duration = max(end - begin, 1e-9)
    steady = ((len(save_times) - 1) / (save_times[-1] - save_times[0])
              if len(save_times) > 1 and save_times[-1] > save_times[0] else None)
    report = dict(summary, status=status, reason=reason, elapsed_s=duration, steady_saved_fps=steady,
                  batch_saved_fps=summary['saved'] / duration,
                  output_mb_s=summary['bytes_written'] / duration / 1e6,
                  theoretical_y_units_s=12414 * steady if steady is not None else None,
                  queue_highwater=highwater, backpressure_events=waits, backpressure_ms=wait_ms,
                  unregistered_images=unregistered, aborted_queued=queued_aborted)
    try:
        _write_index(output, records)
        write_json(output / RETAKES, retake_list(records))
        write_json(output / REPORT, report)
    except OSError as exc:
        report.update(status='failed', reason=f'批次收尾写入失败 · {exc}')
        try:
            write_json(output / REPORT, report)
        except OSError:
            pass
    meta.update(status=report['status'], reason=report['reason'], ended_wall=beijing_now())
    write_json(output / META, meta)
    return report


def _offline_path(path):
    path = Path(path)
    if any(part.casefold() == 'workspace_data' for part in path.parts):
        raise ValueError('离线目录不能使用 workspace_data')
    path = path.resolve()
    if path.drive.upper() != 'D:' or any(part.casefold() == 'workspace_data' for part in path.parts):
        raise ValueError('离线目录须位于 D 盘且不能使用 workspace_data')
    return path


def load_batch(path):
    """Read synthetic or site v1 records without following paths outside the batch."""
    root = _offline_path(path)
    for name in (META, RECORDS, INDEX):
        _contained_file(root, name)
    meta = json.loads((root / META).read_text(encoding='utf-8'))
    if not isinstance(meta, dict) or meta.get('schema_version') != VERSION:
        raise ValueError('仅支持 v1 质检批次')
    source = meta.get('source')
    if source not in ('synthetic', 'site'):
        raise ValueError('质检批次来源无效')
    if meta.get('status') == 'running':
        raise ValueError('批次仍在运行或异常中断，请检查运行记录')
    records = []
    recorded_frames = set()
    with (root / RECORDS).open(encoding='utf-8') as stream:
        for line in stream:
            if not line.endswith('\n') and meta.get('status') == 'failed':
                break
            if not line.endswith('\n'):
                raise ValueError('记录末行不完整')
            record = json.loads(line)
            if (not isinstance(record, dict) or record['schema_version'] != VERSION or record['run_id'] != meta['run_id']
                    or record['attempt_id'] != len(records) + 1):
                raise ValueError('记录的版本、运行号或序号无效')
            # Early v1 demos recorded synthetic provenance only in the batch metadata.
            if record.setdefault('source', 'synthetic') != source:
                raise ValueError('帧记录来源与质检批次不一致')
            if record['save_status'] == 'saved':
                if record['frame_id'] in recorded_frames:
                    raise ValueError('同批次已保存帧号重复')
                recorded_frames.add(record['frame_id'])
                image_path = _contained_file(root, record['image_path'])
                if image_path.stat().st_size != record['bytes']:
                    raise ValueError('原图字节数与记录不一致')
                position = record['position']
                if not isinstance(position, dict) or not (
                    _xy((position['x'], position['y'])) or position['x'] is position['y'] is None
                ):
                    raise ValueError('原图的位置信息无效')
                if record['quality_status'] == 'scored':
                    _validate_grid(record['grid'])
            elif record.get('image_path') is not None:
                raise ValueError('未保存帧不能引用原图路径')
            records.append(record)
    with (root / INDEX).open(encoding='utf-8-sig', newline='') as stream:
        index = [(row['run_id'], int(row['attempt_id']), row['frame_id']) for row in csv.DictReader(stream)]
    expected = [(record['run_id'], record['attempt_id'], str(record['frame_id']))
                for record in records if record['status'] == 'accepted']
    if index != expected:
        raise ValueError('位置索引与主记录无法对齐')
    return meta, records


def _validate_grid(grid):
    if grid['state'] not in STATES or len(grid['cells']) != 9:
        raise ValueError('九宫格状态或格数无效')
    width, height = grid['width'], grid['height']
    if any(type(value) is not int or value < 24 for value in (width, height)):
        raise ValueError('九宫格原图尺寸无效')
    states = ('合格', '局部模糊', '缺少可判断内容', '待标定评分')
    for i, cell in enumerate(grid['cells']):
        row, col = divmod(i, 3)
        expected = [col * width // 3, row * height // 3, (col + 1) * width // 3, (row + 1) * height // 3]
        if cell['id'] != i + 1 or cell['box'] != expected or cell['state'] not in states:
            raise ValueError('九宫格原图坐标或格状态无效')
        if not _finite(cell['contrast']) or (cell['score'] is not None and not _finite(cell['score'])):
            raise ValueError('九宫格对比度或分数无效')


def _contained_file(root, relative):
    relative = Path(relative)
    if relative.is_absolute() or relative.drive or '..' in relative.parts:
        raise ValueError('批次文件路径必须是目录内的相对路径')
    path = _offline_path(root / relative)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f'批次文件缺失或越界 · {relative}')
    return path


def synthetic_images(width=2592, height=1944):
    """Eight deterministic RGB cases, generated entirely in memory."""
    if min(width, height) < 96:
        raise ValueError('合成演练至少需要 96 像素边长')
    import random

    rng = random.Random(20261124)
    step = max(8, width // 216)
    small = Image.new('RGB', (width // step + 1, height // step + 1))
    small.putdata([(v, min(255, v + 9), max(0, v - 14))
                   for v in (rng.randint(30, 226) for _ in range(small.width * small.height))])
    sharp = small.resize((width, height), Image.Resampling.NEAREST)
    alternate = sharp.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    smooth = sharp.filter(ImageFilter.GaussianBlur(step * 1.3))
    local = sharp.copy()
    local.paste(smooth.crop((width // 3, height // 3, 2 * width // 3, 2 * height // 3)),
                (width // 3, height // 3))
    edge = sharp.copy()
    edge.paste(smooth.crop((2 * width // 3, 0, width, height)), (2 * width // 3, 0))
    import numpy as np

    pixels = np.asarray(sharp)
    offset = max(3, step)
    trail = np.zeros(pixels.shape, dtype=np.uint16)
    for dx in range(-offset, offset + 1, max(1, offset // 3)):
        trail += np.roll(pixels, dx, axis=1)
    trail //= len(range(-offset, offset + 1, max(1, offset // 3)))
    motion = Image.fromarray(trail.astype(np.uint8))
    blank = Image.new('RGB', sharp.size, (172, 181, 158))
    mixed = sharp.copy()
    ImageDraw.Draw(mixed).rectangle((0, 0, width // 3 - 1, height // 3 - 1), fill=(172, 181, 158))
    return sharp, alternate, local, edge, smooth, motion, blank, mixed


def synthetic_profile(images, backend=None):
    reference = GridProfile(backend='pillow')
    sharp = score_grid(images[0], 'RGB', reference)
    blurred = score_grid(images[4], 'RGB', reference)
    low = max(cell['score'] for cell in blurred['cells'] if cell['has_content'])
    high = sharp['lowest_score']
    if low >= high:
        raise ValueError('合成参照的清晰和全图模糊分数未分开')
    kwargs = {} if backend is None else dict(backend=backend)
    return GridProfile(min_score=(low + high) / 2, mode='合成演练', **kwargs)


def synthetic_inputs(images, count, *, mode='point'):
    def make_frame(index, exposure=None):
        return CapturedFrame(images[index % len(images)], 'RGB', index + 1, monotonic_ns(),
                             beijing_now(), exposure, 2500, 1.0)

    if mode == 'continuous':
        begin = monotonic_ns() - (count + 2) * 20_000_000
        track = tuple(PoseSample('Y1', begin + i * 20_000_000, 300, i * 12414, 0, 90)
                      for i in range(count + 1))
        inputs = (capture_continuous(lambda _timeout: make_frame(i, track[i].t_ns + 10_000_000),
                                     .2, segment='Y1', row=i + 1, column=1) for i in range(count))
        return inputs, track

    def points():
        for i in range(count):
            xy = (300, i * 12414)
            yield capture_point(lambda _deadline: make_frame(i), monotonic_ns() / 1e9 + 2,
                                target_xy=xy, read_stationary=lambda: xy, row=i + 1, column=1)

    return points(), ()


def run_demo(output, *, mode='point', stop_requested=lambda: False, progress=None):
    images = synthetic_images(768, 576)
    inputs, poses = synthetic_inputs(images, len(images), mode=mode)
    return run_scan(inputs, output, mode=mode, poses=poses, profile=synthetic_profile(images),
                    stop_requested=stop_requested, progress=progress)
