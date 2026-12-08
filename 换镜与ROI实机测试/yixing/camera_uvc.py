"""HY-500B DirectShow adapter and isolated photo worker."""
import argparse
import base64
import ctypes as C
from ctypes import wintypes as W
import json
import math
from multiprocessing.connection import Listener
from pathlib import Path
from queue import Empty, Full, Queue
import re
from threading import Condition, Event, Thread
from time import monotonic_ns, sleep
from uuid import UUID

from .focus_grid import as_image, score_focus_frame
from .scan_capture import FORMATS, CapturedFrame, ContinuousCapture, SiteBatch, _save_image, beijing_now
from .store import write_json

NAME = 'HY-500B'
REVISION = 'HY500B-UVC-20261117-BLACKFIX1'
VID_PID = re.compile(r'vid_0ac8&pid_3420(?=[&#\\]|$)', re.I)
MAX_MESSAGE = 1024 * 1024
PROPERTIES = {'auto_exposure':'AUTO_EXPOSURE', 'exposure':'EXPOSURE', 'gain':'GAIN',
              'brightness':'BRIGHTNESS', 'contrast':'CONTRAST', 'auto_wb':'AUTO_WB',
              'wb_temperature':'WB_TEMPERATURE'}
SYNTHETIC_PROPERTIES = dict(auto_exposure=1, exposure=-8, gain=12, brightness=30, auto_wb=1, wb_temperature=4500)


def enumerate_devices():
    ole = C.OleDLL('ole32')
    automation = C.OleDLL('oleaut32')
    p = C.c_void_p
    guid = C.c_ubyte * 16

    def g(value):
        return guid.from_buffer_copy(UUID(value).bytes_le)

    def method(obj, index, result, *args):
        vtable = C.cast(obj, C.POINTER(C.POINTER(p)))[0]
        return C.WINFUNCTYPE(result, p, *args)(vtable[index])

    def release(obj):
        if obj:
            method(obj, 2, W.ULONG)(obj)

    class Value(C.Structure):
        _fields_ = [('vt', C.c_ushort), ('reserved', C.c_ushort * 3),
                    ('string', p), ('extra', p)]

    def read(bag, name):
        variant = Value()
        try:
            hr = method(bag, 3, C.c_long, W.LPCWSTR, C.POINTER(Value), p)(bag, name, C.byref(variant), None)
            return C.wstring_at(variant.string) if hr == 0 and variant.vt == 8 and variant.string else ''
        finally:
            automation.VariantClear(C.byref(variant))

    ole.CoInitializeEx.argtypes = (p, W.DWORD)
    ole.CoUninitialize.argtypes = ()
    ole.CoUninitialize.restype = None
    automation.VariantClear.argtypes = (C.POINTER(Value),)
    ole.CoInitializeEx(None, 2)
    creator, entries = p(), p()
    try:
        ole.CoCreateInstance.argtypes = (C.POINTER(guid), p, W.DWORD, C.POINTER(guid), C.POINTER(p))
        ole.CoCreateInstance(C.byref(g('62be5d10-60eb-11d0-bd3b-00a0c911ce86')), None, 1,
                             C.byref(g('29840822-5b84-11d0-bd3b-00a0c911ce86')), C.byref(creator))
        hr = method(creator, 3, C.c_long, C.POINTER(guid), C.POINTER(p), W.DWORD)(
            creator, C.byref(g('860bb310-5d01-11d0-bd3b-00a0c911ce86')), C.byref(entries), 0)
        if hr == 1:
            return []
        if hr != 0:
            raise OSError(f'DirectShow 枚举失败 {hr:#x}')
        devices = []
        while True:
            moniker, count = p(), W.ULONG()
            hr = method(entries, 3, C.c_long, W.ULONG, C.POINTER(p), C.POINTER(W.ULONG))(
                entries, 1, C.byref(moniker), C.byref(count))
            if hr == 1:
                return devices
            if hr != 0 or count.value != 1:
                raise OSError(f'DirectShow 读取设备失败 {hr:#x}')
            bag = p()
            try:
                hr = method(moniker, 9, C.c_long, p, p, C.POINTER(guid), C.POINTER(p))(
                    moniker, None, None, C.byref(g('55272a00-42cb-11ce-8135-00aa004bb851')), C.byref(bag))
                devices.append((read(bag, 'FriendlyName'), read(bag, 'DevicePath')) if hr == 0 else ('', ''))
            finally:
                release(bag)
                release(moniker)
    finally:
        release(entries)
        release(creator)
        ole.CoUninitialize()


def select_device(devices, path=''):
    matches = [index for index, (name, device) in enumerate(devices)
               if name.strip().casefold() == NAME.casefold() and VID_PID.search(device)
               and (not path or path.casefold() == device.casefold())]
    if len(matches) != 1:
        raise ValueError(f'找到 {len(matches)} 台匹配的 HY-500B，请核对 USB 或在工程设置填写设备路径')
    return matches[0]


def nearly_black(frame):
    return int(frame[::8, ::8].max()) <= 2


class Camera:
    def __init__(self, settings, synthetic=False):
        self.config = settings
        self.synthetic = synthetic
        self.condition = Condition()
        self.stop = Event()
        self.ready = False
        self.error = None
        self.frame = None
        self.device_path = 'synthetic' if synthetic else ''
        self.sequence = 0
        self.settings_queue = Queue(maxsize=1)
        self.properties = {}
        self.defaults = {}
        self.simulated_props = SYNTHETIC_PROPERTIES.copy()
        self.continuous = None
        self.thread = Thread(target=self.stream, daemon=True)

    def read_props(self, capture, cv2):
        if self.synthetic:
            return {key:self.simulated_props.get(key) for key in PROPERTIES}
        values = {}
        for key, name in PROPERTIES.items():
            try:
                raw = capture.get(getattr(cv2, 'CAP_PROP_' + name))
                # DirectShow reports -1 for unavailable reads, also an ambiguous exposure value.
                values[key] = raw if type(raw) in (int,float) and math.isfinite(raw) and raw != -1 else None
            except (AttributeError, OSError, cv2.error):
                values[key] = None
        return values

    def apply_props(self, capture, cv2, changes):
        errors = {}
        current = self.read_props(capture, cv2)
        for key, name in PROPERTIES.items():
            if key not in changes:
                continue
            value = changes[key]
            if current[key] is None:
                errors[key] = 'DirectShow 无可确认的回读'
            elif type(value) not in (int, float) or not math.isfinite(value) or not -100000 <= value <= 100000 or (
                    key.startswith('auto_') and value not in (0, 1)):
                errors[key] = '设置值无效'
            elif value != current[key]:
                try:
                    if self.synthetic:
                        self.simulated_props[key] = value
                    elif not capture.set(getattr(cv2, 'CAP_PROP_' + name), value):
                        errors[key] = '驱动拒绝写入'
                except (OSError, cv2.error):
                    errors[key] = '驱动写入异常'
        values = self.read_props(capture, cv2)
        for key, value in changes.items():
            if key not in errors and values.get(key) != value:
                errors[key] = '请求值与驱动回读不同'
        return values, errors

    def props(self, changes=None, restore=False):
        if not self.ready or self.error:
            raise RuntimeError('相机尚未就绪')
        if changes is not None and (not isinstance(changes,dict) or set(changes)-PROPERTIES.keys()):
            raise ValueError('相机属性无效')
        reply = Queue(maxsize=1)
        try:
            self.settings_queue.put_nowait((changes, restore, reply, monotonic_ns()+2_000_000_000))
            return reply.get(timeout=2)
        except (Full, Empty) as exc:
            raise RuntimeError('相机属性读写未及时返回') from exc

    def stream(self):
        import cv2
        import numpy as np

        capture = None
        try:
            width, height = self.config['size']
            if not self.synthetic:
                devices = enumerate_devices()
                index = select_device(devices, self.config.get('device_path', ''))
                self.device_path = devices[index][1]
                capture = cv2.VideoCapture(index, cv2.CAP_DSHOW)
                if not capture.isOpened() or capture.getBackendName() != 'DSHOW':
                    raise RuntimeError('打开 HY-500B 失败，请检查相机权限与占用')
                capture.set(cv2.CAP_PROP_FRAME_WIDTH, width)
                capture.set(cv2.CAP_PROP_FRAME_HEIGHT, height)
                capture.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
                capture.set(cv2.CAP_PROP_CONVERT_RGB, 1)
                capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                if enumerate_devices() != devices:
                    raise RuntimeError('相机设备清单发生变化，请重新开启')
            began = monotonic_ns()
            self.defaults = self.read_props(capture, cv2)
            prefs = self.config.get('properties', {})
            values, errors = self.apply_props(capture, cv2, prefs) if prefs else (self.defaults, {})
            self.properties = dict(values=values, read_mono_ns=monotonic_ns())
            self.preference_errors = errors
            while not self.stop.is_set():
                try:
                    changes, restore, reply, expires = self.settings_queue.get_nowait()
                except Empty:
                    if monotonic_ns() - self.properties['read_mono_ns'] >= 500_000_000:
                        self.properties = dict(values=self.read_props(capture, cv2), read_mono_ns=monotonic_ns())
                else:
                    if monotonic_ns() >= expires:
                        continue
                    if restore:
                        changes = {key:value for key,value in self.defaults.items() if value is not None}
                    values, errors = self.apply_props(capture, cv2, changes) if changes else (self.read_props(capture, cv2), {})
                    self.properties = dict(values=values, read_mono_ns=monotonic_ns())
                    reply.put_nowait(dict(**self.properties, errors=errors, preference_errors=self.preference_errors))
                started = monotonic_ns()
                if self.synthetic:
                    sleep(.04)
                    image = np.full((height, width, 3), 85, dtype=np.uint8)
                    image[::6] = 180
                else:
                    ok, image = capture.read()
                    if not ok or image is None:
                        raise RuntimeError('HY-500B 视频断流')
                received = monotonic_ns()
                if image.shape != (height, width, 3) or image.dtype != np.uint8:
                    raise RuntimeError('HY-500B 实际帧尺寸或 BGR 格式不符')
                black = nearly_black(image)
                with self.condition:
                    self.sequence += 1
                    self.frame = (image, self.sequence, started, received, beijing_now(), black, self.properties)
                    if self.sequence >= 5 and received - began >= 2_000_000_000 and not black:
                        self.ready = True
                    self.condition.notify_all()
                    if self.continuous is not None and self.ready:
                        self.continuous.offer(self.frame)
        except Exception as exc:
            with self.condition:
                self.error = str(exc)
                self.ready = False
                self.condition.notify_all()
        finally:
            if capture is not None:
                capture.release()

    def capture_fresh(self, deadline_ns, *, settle=None, discard=None, include_started=False):
        settle=self.config['settle'] if settle is None else settle
        discard=self.config['discard'] if discard is None else discard
        if type(settle) not in (int,float) or not 0<=settle<=2 or type(discard) is not int or not 0<=discard<=10:
            raise ValueError('取帧等待秒或丢帧数无效')
        with self.condition:
            requested = monotonic_ns()
            baseline = self.sequence + discard
            earliest = requested + int(settle * 1e9)
            while not self.stop.is_set():
                if self.error:
                    raise RuntimeError(self.error)
                if self.ready and self.frame:
                    image, number, started, received, wall, black, properties = self.frame
                    if number > baseline and started >= earliest:
                        if black:
                            raise RuntimeError('收到近全黑帧，未保存')
                        captured = self.as_frame(image.copy(), number, received, wall, properties)
                        return (captured, started) if include_started else captured
                remain = (deadline_ns - monotonic_ns()) / 1e9
                if remain <= 0:
                    raise TimeoutError('等待 HY-500B 新帧超时')
                self.condition.wait(min(.05, remain))
        raise RuntimeError('相机已关闭')

    @staticmethod
    def as_frame(image, number, received, wall, properties):
        gain = properties['values'].get('gain')
        return CapturedFrame(image, 'BGR', number, received, wall, gain=gain if gain is not None and gain>=0 else None,
                             camera_properties=properties)

    def snapshot(self):
        with self.condition:
            frame = self.frame
            if not self.ready or self.error or not frame or frame[5] or monotonic_ns()-frame[3]>1_000_000_000:
                raise RuntimeError('当前没有可保存的非黑预览帧')
        image, number, _, received, wall, _, properties = frame
        return self.as_frame(image.copy(), number, received, wall, properties)

    def preview(self, previous):
        import cv2

        with self.condition:
            frame = self.frame
            ready, error = self.ready, self.error
        result = dict(ready=ready, error=error, device_path=self.device_path if ready else '')
        if ready and frame and frame[1] != previous:
            image = frame[0]
            scale = min(1, 700 / image.shape[1])
            thumb = cv2.resize(image, (int(image.shape[1] * scale), int(image.shape[0] * scale)))
            ok, encoded = cv2.imencode('.jpg', thumb, [cv2.IMWRITE_JPEG_QUALITY, 78])
            if ok:
                result.update(sequence=frame[1], preview=base64.b64encode(encoded).decode('ascii'))
        return result

    def close(self):
        self.stop.set()
        with self.condition:
            self.condition.notify_all()
        self.thread.join(timeout=1.5)


def measure_focus(camera, request):
    frame, started = camera.capture_fresh(request['deadline'], include_started=True)
    metrics = score_focus_frame(frame.image, objective=request.get('objective', '4×'))
    if monotonic_ns() >= request['deadline']:
        raise TimeoutError('对焦取帧或评分已过期')
    return frame, dict(metrics, started=started, received=frame.received_mono_ns,
                       frame_id=frame.frame_id, camera_properties=frame.camera_properties)


def measure_roi(camera, request):
    from .roi import HEIGHT, POSITIVE, WIDTH, BlankReference, analyze_frame, preview_decision

    config = request.get('blank_reference')
    reference = BlankReference(tuple(config['rgb']), config['noise_s99']) if config is not None else None
    frame, started = camera.capture_fresh(request['deadline'], include_started=True)
    image = as_image(frame.image, frame.pixel_format)
    result = analyze_frame(image, reference=reference)
    if monotonic_ns() >= request['deadline']:
        raise TimeoutError('ROI 预览取帧或识别已过期')
    decision = preview_decision(result, reference)
    box = None
    if decision == 'roi':
        mask = result.masks['hsv' if reference is not None else 'v0'].state
        ys, xs = (mask == POSITIVE).nonzero()
        w, h = image.size
        box = [math.floor(int(xs.min())*w/WIDTH), math.floor(int(ys.min())*h/HEIGHT),
               math.ceil((int(xs.max())+1)*w/WIDTH), math.ceil((int(ys.max())+1)*h/HEIGHT)]
    return dict(decision=decision, roi_box=box, started=started, received=frame.received_mono_ns,
                frame_id=frame.frame_id, size=list(image.size), camera_properties=frame.camera_properties)


def save_focus(frame, request):
    if monotonic_ns() >= request['deadline']:
        raise TimeoutError('对焦原图保存请求已过期')
    image_format = request['format']
    if image_format not in ('tiff_raw', 'png_fast'):
        raise ValueError('对焦图像保存格式无效')
    output = Path(request['output'])
    if not output.is_absolute() or not output.is_dir():
        raise ValueError('对焦图像目录未就绪')
    relative = f"原图/{frame.frame_id:08d}{FORMATS[image_format][1]}"
    (output/'原图').mkdir(exist_ok=True)
    if (output/relative).exists():
        raise ValueError('重复对焦帧，未覆盖原图')
    size = _save_image(output, relative, as_image(frame.image, frame.pixel_format), image_format)
    return dict(frame_id=frame.frame_id, image_path=relative, bytes=size)


def serve(address, key, synthetic=False):
    import cv2

    with Listener(address, family='AF_PIPE', authkey=key) as listener, listener.accept() as pipe:
        camera = batch = pending = focus_pending = None
        try:
            while True:
                request = json.loads(pipe.recv_bytes(MAX_MESSAGE))
                op = request['op']
                try:
                    result = {}
                    if op == 'probe':
                        result = dict(dshow=cv2.videoio_registry.hasBackend(cv2.CAP_DSHOW), revision=REVISION)
                    elif op == 'open':
                        if camera:
                            raise RuntimeError('相机已经开启')
                        camera = Camera(request['settings'], synthetic)
                        camera.thread.start()
                    elif op == 'preview':
                        result = camera.preview(request.get('sequence'))
                    elif op in ('get_props','set_props'):
                        result = camera.props(request.get('values'), request.get('restore') is True)
                    elif op == 'snapshot':
                        if request.get('fresh') is True:
                            frame = camera.capture_fresh(monotonic_ns()+5_000_000_000)
                        else:
                            frame = camera.snapshot()
                        snapshot = SiteBatch(Path(request['output']), request['format'], synthetic=synthetic, snapshot=True)
                        context = request['context']
                        snapshot.record(frame, {}, snapshot_position=context['position_source'])
                        result = snapshot.finish()
                        write_json(snapshot.output/'快照信息.json', dict(**context, frame_id=frame.frame_id,
                                   captured_wall=frame.captured_wall, received_mono_ns=frame.received_mono_ns,
                                   camera_properties=frame.camera_properties, exposure_us=frame.exposure_us, gain=frame.gain))
                    elif op == 'stream_capture_start':
                        if camera.continuous is not None or not camera.ready:
                            raise RuntimeError('相机未就绪或粗扫批次尚未结束')
                        geometry_context = request.get('geometry_context')
                        if geometry_context and geometry_context['camera']['path'] != camera.device_path.casefold():
                            geometry_context = None
                        stream = ContinuousCapture(Path(request['output']), request['format'], request['interval_ms'],
                                                   synthetic=synthetic, geometry_context=geometry_context)
                        with camera.condition:
                            camera.continuous = stream
                    elif op == 'stream_capture_stop':
                        with camera.condition:
                            if camera.continuous is not None and camera.continuous.output!=Path(request['output']).resolve():
                                raise RuntimeError('粗扫批次目录不匹配')
                            stream, camera.continuous = camera.continuous, None
                        if stream is not None:
                            result = stream.finish(request.get('poses'), request.get('error'))
                    elif op == 'capture':
                        if not camera:
                            raise RuntimeError('相机未接入')
                        frame = camera.capture_fresh(request['deadline'],settle=request.get('settle'),discard=request.get('discard'))
                        pending = (request['token'], frame)
                        result = dict(received=frame.received_mono_ns, frame_id=frame.frame_id)
                    elif op == 'roi_preview':
                        if not camera or camera.continuous is not None or batch or pending:
                            raise RuntimeError('相机未就绪，或有采集任务占用相机')
                        result = measure_roi(camera, request)
                    elif op == 'focus_measure':
                        focus_pending = None
                        if not camera or camera.continuous is not None or batch or pending:
                            raise RuntimeError('相机未就绪，或有采集任务占用相机')
                        frame, result = measure_focus(camera, request)
                        focus_pending = (request['token'], frame)
                    elif op == 'focus_save':
                        if focus_pending is None or focus_pending[0] != request['token']:
                            raise RuntimeError('对焦帧已失效')
                        frame, focus_pending = focus_pending[1], None
                        result = save_focus(frame, request)
                    elif op == 'focus_discard':
                        if focus_pending is not None and focus_pending[0] == request['token']:
                            focus_pending = None
                    elif op == 'commit':
                        if pending is None or pending[0] != request['token']:
                            raise RuntimeError('没有对应的新帧')
                        if monotonic_ns() >= request['deadline']:
                            raise RuntimeError('采图请求过期，未保存')
                        frame, pending = pending[1], None
                        output = Path(request['output'])
                        if batch is None:
                            batch = SiteBatch(output, request['format'], synthetic=synthetic)
                        if batch.output != output:
                            raise RuntimeError('本轮采图目录已绑定')
                        result = batch.record(frame, request)
                    elif op == 'finish':
                        pending = None
                        if batch:
                            result = batch.finish(request.get('error'))
                            batch = None
                    elif op == 'close':
                        break
                    else:
                        raise ValueError('未知相机操作')
                    response = dict(result, ok=True)
                except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
                    response = {'ok': False, 'error': str(exc)}
                pipe.send_bytes(json.dumps(response, ensure_ascii=False, allow_nan=False).encode('utf-8'))
        except (EOFError, BrokenPipeError):
            pass
        finally:
            if camera:
                camera.close()
                if camera.continuous is not None:
                    camera.continuous.finish(None,'相机会话关闭')
            if batch:
                batch.finish('相机会话关闭')
    return 0


def cli(args):
    parser = argparse.ArgumentParser()
    parser.add_argument('pipe')
    parser.add_argument('key')
    parser.add_argument('--synthetic', action='store_true')
    options = parser.parse_args(args)
    return serve(options.pipe, bytes.fromhex(options.key), options.synthetic)
