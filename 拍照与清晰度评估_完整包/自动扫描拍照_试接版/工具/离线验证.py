"""Uses only fake cameras/motion probes. Never loads a vendor DLL."""
import csv
import importlib.util
from pathlib import Path
import tempfile
import unittest
import queue
import time

BASE = Path(__file__).resolve().parent.parent


def module(name, file):
    spec = importlib.util.spec_from_file_location(name, BASE / file)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


A = module('auto', '自动扫描拍照.py')
C = module('cam', 'camera_io.py')


class OfflineTests(unittest.TestCase):
    def test_physical_names_on_reverse_lane(self):
        rows = [{'目标X': 0, '目标Y': 10}, {'目标X': 0, '目标Y': 0},
                {'目标X': 1, '目标Y': 0}, {'目标X': 1, '目标Y': 10}]
        self.assertEqual([r['文件名'] for r in A.position_names(rows)],
                         ['R001_C001.png', 'R002_C001.png', 'R002_C002.png', 'R001_C002.png'])

    def test_real_route_and_config(self):
        c = A.load_config(BASE / '拍照配置.json')
        s = A.load_motion()
        scan = s.load(Path(c['扫描配置文件']))
        cfg, rows, points = s.prepare(scan)
        self.assertEqual(len(rows), 1034)
        self.assertEqual(len(set(r['文件名'] for r in A.position_names(rows))), 1034)
        self.assertEqual(points[0], (-590063, -336877))

    def exercise_callback(self, failure=None, drift=False, stopped=False):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder)
            (out / '照片').mkdir()
            calls = []
            class Fake:
                def capture(self, path, probe):
                    calls.append('capture')
                    probe()
                    if failure:
                        raise RuntimeError(failure)
                    return dict(width=2, height=1, seq=8, bytes=72)
            rows = [dict(顺序=1, 行=1, 列=1, 文件名='R001_C001.png', 目标X=0, 目标Y=0)]
            n = [0]
            def probe():
                n[0] += 1
                return {'X': 9 if drift and n[0] > 1 else 0, 'Y': 0}
            callback = A.make_arrival({'到位后稳定秒': 0}, rows, out, Fake(), {'X': 1, 'Y': 1}, lambda: stopped)
            try:
                callback(1, {'X': 0, 'Y': 0}, {'X': 0, 'Y': 0}, probe)
                calls.append('next_move')
            except RuntimeError:
                pass
            with (out / '点位记录.csv').open(encoding='utf-8-sig', newline='') as f:
                log = list(csv.DictReader(f))
            return calls, log

    def test_success_ack_before_next_move(self):
        calls, log = self.exercise_callback()
        self.assertEqual(calls, ['capture', 'next_move'])
        self.assertEqual(log[0]['状态'], '成功')

    def test_camera_failure_blocks_next_move(self):
        calls, log = self.exercise_callback(failure='相机断开')
        self.assertNotIn('next_move', calls)
        self.assertIn('相机断开', log[0]['错误'])

    def test_drift_blocks_next_move(self):
        calls, log = self.exercise_callback(drift=True)
        self.assertNotIn('next_move', calls)
        self.assertEqual(log[0]['状态'], '失败')

    def test_stop_blocks_capture_and_next_move(self):
        calls, log = self.exercise_callback(stopped=True)
        self.assertEqual(calls, [])
        self.assertEqual(log[0]['状态'], '失败')

    def test_png_color_stride_and_no_overwrite(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '中文图片.png'
            data = bytes([255, 0, 0, 0, 255, 0, 0, 0])
            C.save_png(path, data, (2, 1), 8)
            with Image.open(path) as image:
                self.assertEqual(list(image.getdata()), [(255, 0, 0), (0, 255, 0)])
            with self.assertRaises(FileExistsError):
                C.save_png(path, data, (2, 1), 8)
            self.assertFalse(path.with_name(path.name + '.partial').exists())

    def test_camera_wait_timeout(self):
        with tempfile.TemporaryDirectory() as folder:
            client = A.CameraClient({}, Path(folder))
            start = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, '超时'):
                client.wait(.02)
            self.assertLess(time.monotonic() - start, .5)

    def test_camera_error_response(self):
        with tempfile.TemporaryDirectory() as folder:
            client = A.CameraClient({}, Path(folder))
            client.messages.put({'ok': False, 'error': '保存失败'})
            with self.assertRaisesRegex(RuntimeError, '保存失败'):
                client.wait(1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
