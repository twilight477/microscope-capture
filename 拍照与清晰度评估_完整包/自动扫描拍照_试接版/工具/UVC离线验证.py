"""Fake streaming devices only: no real camera/motor is opened."""
import importlib.util
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from PIL import Image

BASE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('uvc_adapter', BASE / 'uvc_io.py')
U = importlib.util.module_from_spec(spec)
spec.loader.exec_module(U)
CONFIG = {'设备名称': 'HY-500B', 'VID': '0AC8', 'PID': '3420', '设备ID': '',
          '图像宽': 2, '图像高': 1, '传输格式': 'MJPG', '取新帧等待秒': 0,
          '丢弃帧数': 2, '拍照超时秒': 1, '启动预热秒': 0, '启动预热帧': 2}
DEVICE = {'name': 'HY-500B', 'vid': 0x0AC8, 'pid': 0x3420, 'path': 'usb-target',
          'index': 7, 'backend': cv2.CAP_DSHOW}


class UvcTests(unittest.TestCase):
    def test_select_by_name_and_hardware_not_default_camera(self):
        laptop = dict(DEVICE, name='Laptop Webcam', vid=1, index=0)
        self.assertEqual(U.select_device([laptop, DEVICE], CONFIG)['index'], 7)

    def test_missing_camera_no_fallback(self):
        with self.assertRaisesRegex(RuntimeError, '0台'):
            U.select_device([dict(DEVICE, vid=1)], CONFIG)

    def test_duplicate_cameras_need_path(self):
        second = dict(DEVICE, path='second', index=8)
        with self.assertRaisesRegex(RuntimeError, '2台'):
            U.select_device([DEVICE, second], CONFIG)
        self.assertEqual(U.select_device([DEVICE, second], dict(CONFIG, 设备ID='second'))['index'], 8)

    def test_cached_frame_not_accepted(self):
        latest = U.LatestFrame()
        latest.publish(np.zeros((1, 2, 3), dtype=np.uint8), 1, 2)
        with self.assertRaisesRegex(RuntimeError, '超时'):
            latest.wait_new(1, 2, 0, .02)

    def test_inflight_read_excluded_and_discard_count(self):
        latest = U.LatestFrame()
        data = np.zeros((1, 2, 3), dtype=np.uint8)
        latest.publish(data, 100, 101)
        latest.publish(data, 101, 103)
        with self.assertRaisesRegex(RuntimeError, '超时'):
            latest.wait_new(1, 102, 0, .02)
        latest.publish(data, 103, 104)
        with self.assertRaisesRegex(RuntimeError, '超时'):
            latest.wait_new(1, 102, 2, .02)
        latest.publish(data, 104, 105)
        self.assertEqual(latest.wait_new(1, 102, 2, .02)[1], 4)

    def test_disconnect_never_returns_previous_frame(self):
        latest = U.LatestFrame()
        latest.publish(np.zeros((1, 2, 3), dtype=np.uint8), 100, 101)
        latest.fail('断开')
        with self.assertRaisesRegex(RuntimeError, '断开'):
            latest.wait_new(0, 0, 0, .02)

    def test_bgr_to_rgb_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '中文测试.png'
            frame = np.array([[[0, 0, 255], [255, 0, 0]]], dtype=np.uint8)
            U.save_png(path, frame, cv2, Image)
            with Image.open(path) as image:
                self.assertEqual(list(image.getdata()), [(255, 0, 0), (0, 0, 255)])
            with self.assertRaises(ValueError):
                U.save_png(path, frame, cv2, Image)

    def fake_camera(self, wrong_size=False, dark=False):
        class FakeCapture:
            calls = []
            def __init__(self, index, backend):
                self.index, self.backend, self.counter = index, backend, 0
                self.released = False
            def isOpened(self): return True
            def set(self, key, value):
                self.calls.append(key)
                return True
            def get(self, key): return 0
            def getBackendName(self): return 'FAKE_DSHOW'
            def read(self):
                time.sleep(.01)
                self.counter += 1
                return True, np.full((1, 3 if wrong_size else 2, 3), 0 if dark else self.counter % 255, dtype=np.uint8)
            def release(self): self.released = True
        fake = SimpleNamespace(**{name: getattr(cv2, name) for name in
            ['CAP_DSHOW', 'CAP_PROP_FOURCC', 'CAP_PROP_FRAME_WIDTH', 'CAP_PROP_FRAME_HEIGHT',
             'CAP_PROP_BUFFERSIZE', 'CAP_PROP_EXPOSURE', 'COLOR_BGR2RGB', 'VideoWriter_fourcc', 'cvtColor']})
        for name in ['CAP_PROP_FPS', 'CAP_PROP_CONVERT_RGB', 'CAP_PROP_AUTO_EXPOSURE', 'CAP_PROP_GAIN']:
            setattr(fake, name, getattr(cv2, name))
        fake.VideoCapture, fake.__version__ = FakeCapture, 'fake'
        info = SimpleNamespace(**DEVICE)
        with patch.object(U, 'dependencies', return_value=(fake, lambda backend: [info], Image)):
            return U.Camera(CONFIG)

    def test_full_fake_stream_two_distinct_receipts(self):
        camera = self.fake_camera()
        with tempfile.TemporaryDirectory() as folder:
            try:
                ready = camera.open()
                first = camera.capture(Path(folder) / '第一张.png')
                second = camera.capture(Path(folder) / '第二张.png')
                self.assertEqual(ready['device']['index'], 7)
                self.assertGreater(second['seq'], first['seq'])
                self.assertGreaterEqual(second['read_started_monotonic'], second['request_monotonic'])
                self.assertTrue(Path(second['path']).is_file())
            finally:
                camera.close()
        self.assertFalse(camera.thread.is_alive())

    def test_wrong_resolution_fails_before_ready(self):
        camera = self.fake_camera(wrong_size=True)
        try:
            with self.assertRaisesRegex(RuntimeError, '实际3×1'):
                camera.open()
        finally:
            camera.close()

    def test_black_stream_not_reported_ready(self):
        camera = self.fake_camera(dark=True)
        try:
            with self.assertRaisesRegex(RuntimeError, '有效亮度'):
                camera.open()
        finally:
            camera.close()

    def test_format_applied_after_dimensions_and_fps(self):
        camera = self.fake_camera()
        camera.config = dict(camera.config, 帧率=30)
        try:
            camera.open()
            calls = camera.cv2.VideoCapture.calls
            fmt = calls.index(cv2.CAP_PROP_FOURCC)
            for setting in [cv2.CAP_PROP_FRAME_WIDTH, cv2.CAP_PROP_FRAME_HEIGHT, cv2.CAP_PROP_FPS]:
                self.assertGreater(fmt, calls.index(setting))
        finally:
            camera.close()

    def test_black_capture_not_saved(self):
        camera = self.fake_camera()
        dark = np.zeros((1, 2, 3), dtype=np.uint8)
        camera.latest.wait_new = lambda *args: (dark, 9, 0, 1)
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / '不应保存.png'
            with self.assertRaisesRegex(RuntimeError, '全黑'):
                camera.capture(target)
            self.assertFalse(target.exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
