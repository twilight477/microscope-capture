"""HY-500B: DirectShow/UVC streaming adapter, isolated from all motor code.

This selects a newly received video frame after a capture request. It does NOT
claim a hardware exposure trigger or a hardware exposure-start timestamp.
"""
import json
import os
from pathlib import Path
import sys
import threading
import time

REVISION = 'HY500B-UVC-20261117-BLACKFIX1'


def frame_stats(frame):
    # Small spatial sample: enough for a uniform black-frame guard, not a
    # substitute for image quality/focus assessment.
    sample = frame[::8, ::8]
    return {'min': int(sample.min()), 'max': int(sample.max()),
            'mean': round(float(sample.mean()), 3)}


def nearly_black(stats):
    return stats['max'] <= 2


def dependencies():
    try:
        import cv2
        from cv2_enumerate_cameras import enumerate_cameras
        from PIL import Image
    except ImportError as e:
        raise RuntimeError('缺少UVC依赖。在当前Python环境执行：python -m pip install Pillow opencv-python cv2-enumerate-cameras') from e
    return cv2, enumerate_cameras, Image


def camera_dict(info):
    return {'name': info.name, 'path': info.path, 'vid': info.vid, 'pid': info.pid,
            'index': info.index, 'backend': info.backend}


def select_device(devices, config):
    matches = []
    for d in devices:
        if (d['vid'], d['pid']) != (int(config['VID'], 16), int(config['PID'], 16)):
            continue
        if d['name'].strip().casefold() != config['设备名称'].strip().casefold():
            continue
        if config.get('设备ID') and (d['path'] or '').casefold() != config['设备ID'].casefold():
            continue
        matches.append(d)
    if len(matches) != 1:
        raise RuntimeError(f"匹配到{len(matches)}台{config['设备名称']}，应为1台；检查名称/VID/PID，多同型号设备请填写设备ID(path)。不使用默认摄像头替代。")
    return matches[0]


class LatestFrame:
    def __init__(self):
        self.condition = threading.Condition()
        self.seq = 0
        self.frame = None
        self.started = 0
        self.received = 0
        self.error = None

    def publish(self, frame, started, received):
        with self.condition:
            self.seq += 1
            self.frame, self.started, self.received = frame, started, received
            self.condition.notify_all()

    def fail(self, error):
        with self.condition:
            self.error = str(error)
            self.condition.notify_all()

    def wait_new(self, baseline, min_start, discard, timeout):
        deadline = time.monotonic() + timeout
        with self.condition:
            while True:
                if self.error:
                    raise RuntimeError(self.error)
                if self.frame is not None and self.seq > baseline + discard and self.started >= min_start:
                    return self.frame.copy(), self.seq, self.started, self.received
                remain = deadline - time.monotonic()
                if remain <= 0:
                    raise RuntimeError('等待新的UVC视频帧超时，不保存已有缓存帧')
                self.condition.wait(min(.1, remain))


def save_png(path, frame, cv2, image_module):
    path = Path(path)
    if path.suffix.lower() != '.png' or path.exists():
        raise ValueError('输出必须是尚不存在的PNG文件：' + str(path))
    height, width = frame.shape[:2]
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    image = image_module.fromarray(rgb)
    partial = path.with_name(path.name + '.partial')
    try:
        with partial.open('xb') as f:
            image.save(f, format='PNG')
            f.flush()
            os.fsync(f.fileno())
        with image_module.open(partial) as check:
            check.load()
            if check.size != (width, height) or check.mode != 'RGB':
                raise RuntimeError('PNG保存后校验失败')
        partial.rename(path)
    finally:
        if partial.exists():
            partial.unlink()
    return {'path': str(path.resolve()), 'width': width, 'height': height,
            'bytes': path.stat().st_size, 'format': 'PNG_RGB24'}


class Camera:
    def __init__(self, config):
        if sys.platform != 'win32':
            raise RuntimeError('此UVC版本针对Windows DirectShow')
        self.config = config
        self.cv2, self.enumerate, self.Image = dependencies()
        self.latest = LatestFrame()
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.thread = None
        self.info = None
        self.last_saved_seq = 0
        self.last_stats = None

    def devices(self):
        return [camera_dict(d) for d in self.enumerate(self.cv2.CAP_DSHOW)]

    def open(self):
        self.device = select_device(self.devices(), self.config)
        self.thread = threading.Thread(target=self.stream, daemon=True)
        self.thread.start()
        if not self.ready.wait(self.config['拍照超时秒']):
            raise RuntimeError('UVC预热后仍未获得有效亮度画面；末帧亮度=' + str(self.last_stats)
                               + '；采图配置=' + str(self.info) + '；本次未进入电机控制')
        if self.latest.error:
            raise RuntimeError(self.latest.error)
        return self.info

    def stream(self):
        cap = None
        try:
            cv2, c = self.cv2, self.config
            # Enumeration and VideoCapture use the SAME backend/index definition.
            cap = cv2.VideoCapture(self.device['index'], self.device['backend'])
            if not cap.isOpened():
                raise RuntimeError('HY-500B打开失败；请退出原拍照软件并检查Windows相机隐私权限')
            settings = {}
            settings['width_set'] = bool(cap.set(cv2.CAP_PROP_FRAME_WIDTH, c['图像宽']))
            settings['height_set'] = bool(cap.set(cv2.CAP_PROP_FRAME_HEIGHT, c['图像高']))
            # DirectShow renegotiates the graph on dimensions/FPS changes.
            # Apply FOURCC LAST, otherwise the later size change may reset MJPG.
            if c.get('帧率') is not None:
                settings['fps_set'] = bool(cap.set(cv2.CAP_PROP_FPS, c['帧率']))
            if c.get('传输格式', 'MJPG') != '默认':
                settings['fourcc_set'] = bool(cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*c.get('传输格式', 'MJPG'))))
            settings['convert_bgr_set'] = bool(cap.set(cv2.CAP_PROP_CONVERT_RGB, 1))
            settings['buffer_size_set'] = bool(cap.set(cv2.CAP_PROP_BUFFERSIZE, 1))
            # Exposure/gain are not assigned SDK microsecond units on DirectShow.
            # Keep the device/driver's current controls; report available readbacks.
            opened = time.monotonic()
            count = 0
            while not self.stop.is_set():
                started = time.monotonic()
                ok, frame = cap.read()
                received = time.monotonic()
                if not ok or frame is None or frame.size == 0:
                    raise RuntimeError('HY-500B视频帧读取失败，不重复保存上一帧')
                h, w = frame.shape[:2]
                if (w, h) != (c['图像宽'], c['图像高']):
                    raise RuntimeError(f"请求{c['图像宽']}×{c['图像高']}，实际{w}×{h}；未自动降分辨率，请核对传输格式或调整配置")
                if len(frame.shape) != 3 or frame.shape[2] != 3 or str(frame.dtype) != 'uint8':
                    raise RuntimeError('UVC输出不是8位三通道BGR图像')
                count += 1
                self.last_stats = frame_stats(frame)
                if self.info is None:
                    fourcc = int(cap.get(cv2.CAP_PROP_FOURCC))
                    self.info = {'device': self.device, 'backend': cap.getBackendName(), 'size': [w, h],
                                 'revision': REVISION,
                                 'opencv': cv2.__version__, 'capture': '连续视频取新帧，不是硬件触发',
                                 'fourcc': ''.join(chr((fourcc >> (8 * i)) & 255) for i in range(4)),
                                 'requested_fourcc': c.get('传输格式', 'MJPG'),
                                 'fps_readback': cap.get(cv2.CAP_PROP_FPS),
                                 'exposure_driver_units': cap.get(cv2.CAP_PROP_EXPOSURE),
                                 'auto_exposure_readback': cap.get(cv2.CAP_PROP_AUTO_EXPOSURE),
                                 'gain_readback': cap.get(cv2.CAP_PROP_GAIN),
                                 'settings': settings}
                self.latest.publish(frame, started, received)
                if (count >= c.get('启动预热帧', 5)
                        and received - opened >= c.get('启动预热秒', 2)
                        and not nearly_black(self.last_stats)):
                    self.info['brightness'] = self.last_stats
                    self.ready.set()
        except Exception as e:
            self.latest.fail(e)
            self.ready.set()
        finally:
            if cap is not None:
                cap.release()

    def publish_preview(self, path):
        """Publish small display frames without consuming the capture sequence."""
        path = Path(path)
        partial = path.with_suffix('.partial')
        seen = 0
        try:
            while not self.stop.wait(.16):
                with self.latest.condition:
                    frame, sequence, error = self.latest.frame, self.latest.seq, self.latest.error
                if error or frame is None:
                    if error:
                        break
                    continue
                if sequence == seen:
                    continue
                seen = sequence
                height, width = frame.shape[:2]
                scale = min(1, 960 / max(width, height))
                preview = self.cv2.resize(frame, (max(1, round(width * scale)), max(1, round(height * scale))),
                                          interpolation=self.cv2.INTER_AREA)
                ok, jpeg = self.cv2.imencode('.jpg', preview, [self.cv2.IMWRITE_JPEG_QUALITY, 82])
                if ok:
                    try:
                        partial.write_bytes(jpeg.tobytes())
                        partial.replace(path)
                    except OSError:
                        if not path.parent.exists():
                            break
        except Exception as error:
            print('实时预览已中断：' + str(error), file=sys.stderr, flush=True)
        finally:
            partial.unlink(missing_ok=True)

    def capture(self, path):
        requested = time.monotonic()
        with self.latest.condition:
            baseline = self.latest.seq
        frame, seq, started, received = self.latest.wait_new(
            max(baseline, self.last_saved_seq), requested + self.config['取新帧等待秒'],
            self.config['丢弃帧数'], self.config['拍照超时秒'])
        stats = frame_stats(frame)
        if nearly_black(stats):
            raise RuntimeError('收到全黑或近全黑图像，不作为成功照片保存；亮度=' + str(stats))
        image = save_png(path, frame, self.cv2, self.Image)
        self.last_saved_seq = seq
        image.update(seq=seq, camera_timestamp=None, frame_flags=None,
                     read_started_monotonic=started, received_monotonic=received,
                     request_monotonic=requested, brightness=stats, revision=REVISION,
                     sequence_source='本进程视频接收计数，非硬件帧序号')
        return image

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=2)
            if self.thread.is_alive():
                raise RuntimeError('UVC读取线程未能及时退出，相机进程将被监督程序结束')


def reply(value):
    print('@@CAM@@' + json.dumps(value, ensure_ascii=False), flush=True)


def serve(config_path, list_only=False, preview_file=None):
    camera = None
    try:
        config = json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
        camera = Camera(config['相机'])
        if list_only:
            devices = camera.devices()
            target = select_device(devices, camera.config) if any(
                (d['vid'], d['pid']) == (int(camera.config['VID'], 16), int(camera.config['PID'], 16))
                for d in devices) else None
            reply({'ok': True, 'devices': devices, 'target': target, 'interface': 'UVC/DirectShow', 'revision': REVISION})
            return 0
        reply({'ok': True, 'ready': camera.open()})
        if preview_file:
            threading.Thread(target=camera.publish_preview, args=(preview_file,), daemon=True).start()
        for line in sys.stdin:
            command = json.loads(line)
            if command['op'] == 'close':
                camera.close()
                camera = None
                reply({'ok': True, 'closed': True})
                return 0
            if command['op'] != 'capture':
                raise ValueError('未知UVC命令')
            reply({'ok': True, 'image': camera.capture(command['path'])})
        return 0
    except Exception as e:
        reply({'ok': False, 'error': str(e)})
        return 1
    finally:
        if camera:
            try:
                camera.close()
            except Exception as e:
                print('UVC清理：' + str(e), file=sys.stderr)


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument('config')
    parser.add_argument('--list', action='store_true')
    parser.add_argument('--preview-file', type=Path)
    args = parser.parse_args()
    raise SystemExit(serve(args.config, args.list, args.preview_file))
