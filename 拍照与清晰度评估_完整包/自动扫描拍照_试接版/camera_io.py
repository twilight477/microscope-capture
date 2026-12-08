"""Murzider mzcam 54.x compatibility adapter. Run in an isolated camera process.

The OEM mzcam header was not supplied. ABI follows the corresponding ToupCam
API family; DLL exports/version are checked, but real device acceptance is required.
No motor API is imported here. All captured files are new, lossless RGB24 PNGs.
"""
import ctypes as C
import json
import os
from pathlib import Path
import queue
import struct
import sys
import threading
import time

PREFIX = '@@CAM@@'


class Device(C.Structure):
    _fields_ = [('name', C.c_wchar * 64), ('id', C.c_wchar * 64), ('model', C.c_void_p)]


class Frame(C.Structure):
    _fields_ = [('width', C.c_uint), ('height', C.c_uint), ('flag', C.c_uint),
                ('seq', C.c_uint), ('timestamp', C.c_uint64)]


def checked(result, name):
    if result < 0:
        raise RuntimeError(f'{name}失败：HRESULT=0x{result & 0xffffffff:08X}')
    return result


def save_png(path, data, size, stride):
    from PIL import Image
    path = Path(path)
    if path.suffix.lower() != '.png':
        raise ValueError('只允许PNG输出')
    if path.exists():
        raise FileExistsError('不覆盖已有照片：' + str(path))
    # BYTEORDER=0 explicitly requests RGB; UPSIDE_DOWN=0 requests top-down rows.
    image = Image.frombytes('RGB', size, data, 'raw', 'RGB', stride, 1)
    partial = path.with_name(path.name + '.partial')
    try:
        with partial.open('xb') as f:
            image.save(f, format='PNG')
            f.flush()
            os.fsync(f.fileno())
        with Image.open(partial) as check:
            check.load()
            if check.size != size or check.mode != 'RGB':
                raise RuntimeError('保存后图像校验失败')
        # Windows rename refuses an existing destination; do not use replace().
        partial.rename(path)
    finally:
        if partial.exists():
            partial.unlink()
    return {'path': str(path.resolve()), 'width': size[0], 'height': size[1],
            'bytes': path.stat().st_size, 'format': 'PNG_RGB24'}


class Camera:
    def __init__(self, config):
        if sys.platform != 'win32' or struct.calcsize('P') != 8:
            raise RuntimeError('需要Windows 64位Python')
        self.c = config
        self.h = None
        self.running = False
        self.events = queue.Queue()
        self.last_seq = None
        p = Path(config['DLL']).resolve()
        self.search = os.add_dll_directory(str(p.parent))
        self.dll = C.WinDLL(str(p))
        self.callback_type = C.WINFUNCTYPE(None, C.c_uint, C.c_void_p)
        H, U, I, P = C.c_void_p, C.c_uint, C.c_int, C.c_void_p
        self.f = {}
        signatures = {
            'Version': (C.c_wchar_p, []), 'EnumV2': (U, [C.POINTER(Device)]),
            'Open': (H, [C.c_wchar_p]), 'Close': (None, [H]),
            'get_SerialNumber': (I, [H, C.c_char_p]),
            'put_eSize': (I, [H, U]), 'get_Size': (I, [H, C.POINTER(I), C.POINTER(I)]),
            'put_Option': (I, [H, U, I]), 'get_Option': (I, [H, U, C.POINTER(I)]),
            'put_AutoExpoEnable': (I, [H, I]),
            'put_ExpoTime': (I, [H, U]), 'get_ExpoTime': (I, [H, C.POINTER(U)]),
            'put_ExpoAGain': (I, [H, C.c_ushort]),
            'StartPullModeWithCallback': (I, [H, self.callback_type, P]),
            'Stop': (I, [H]), 'Flush': (I, [H]), 'Trigger': (I, [H, C.c_ushort]),
            'PullImageV2': (I, [H, P, I, C.POINTER(Frame)]),
        }
        for name, (result, args) in signatures.items():
            fn = getattr(self.dll, 'Mzcam_' + name)
            fn.restype, fn.argtypes = result, args
            self.f[name] = fn
        self.version = self.f['Version']()
        if not self.version.startswith('54.'):
            raise RuntimeError('此适配器仅针对已检查的54.x DLL：' + self.version)

    def call(self, name, *args):
        return checked(self.f[name](self.h, *args), 'Mzcam_' + name)

    def devices(self):
        items = (Device * 128)()
        count = self.f['EnumV2'](items)
        if count > 128:
            raise RuntimeError('枚举数量异常，停止')
        return [{'name': items[i].name, 'id': items[i].id} for i in range(count)]

    def option(self, key, value):
        self.call('put_Option', key, value)
        got = C.c_int()
        self.call('get_Option', key, C.byref(got))
        if got.value != value:
            raise RuntimeError(f'相机选项0x{key:X}回读不一致')

    def open(self):
        devices = self.devices()
        wanted = self.c['设备ID']
        if wanted:
            devices = [d for d in devices if d['id'] == wanted]
        if len(devices) != 1:
            raise RuntimeError(f'检测到{len(devices)}台候选相机；应为1台，多相机请填写设备ID')
        self.device = devices[0]
        self.h = self.f['Open'](self.device['id'])
        if not self.h:
            raise RuntimeError('相机打开失败，请关闭原拍照软件，检查USB及原有驱动')
        serial = C.create_string_buffer(64)
        self.call('get_SerialNumber', serial)
        self.serial = serial.value.decode('ascii', errors='replace')
        self.call('put_eSize', self.c['分辨率索引'])
        # API-family option constants, checked by readback. No silent fallback.
        for key, value in [(0x04, 0), (0x06, 0), (0x0c, 0),
                           (0x23, 0), (0x2a, 0), (0x0b, 1)]:
            self.option(key, value)
        self.call('put_AutoExpoEnable', 0)
        self.call('put_ExpoTime', self.c['曝光微秒'])
        self.call('put_ExpoAGain', self.c['增益百分比'])
        w, h = C.c_int(), C.c_int()
        self.call('get_Size', C.byref(w), C.byref(h))
        if not 1 <= w.value <= 20000 or not 1 <= h.value <= 20000:
            raise RuntimeError('相机尺寸异常')
        self.size = (w.value, h.value)
        self.stride = (w.value * 3 + 3) & ~3
        if self.stride * h.value > 512 * 1024 * 1024:
            raise RuntimeError('图像缓冲区超过512MB')
        self.buffer = C.create_string_buffer(self.stride * h.value)
        # Callback only queues events. Pull/Stop/Close run on this main thread.
        self.callback = self.callback_type(lambda event, ctx: self.events.put(event))
        self.call('StartPullModeWithCallback', self.callback, None)
        self.running = True
        return {'device': self.device, 'serial': self.serial, 'version': self.version,
                'size': self.size, 'trigger': '软件触发', 'exposure_us': self.c['曝光微秒']}

    def capture(self, path):
        self.call('Flush')
        while True:
            try:
                event = self.events.get_nowait()
                if event in (0x07, 0x80, 0x81, 0x82):
                    raise RuntimeError(f'相机错误事件0x{event:X}')
            except queue.Empty:
                break
        self.call('Trigger', 1)
        deadline = time.monotonic() + self.c['拍照超时秒']
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError('触发后等待新图像超时')
            try:
                event = self.events.get(timeout=min(.1, remaining))
            except queue.Empty:
                continue
            if event in (0x07, 0x80, 0x81, 0x82):
                raise RuntimeError(f'相机错误事件0x{event:X}')
            if event != 0x04:
                continue
            info = Frame()
            self.call('PullImageV2', self.buffer, 24, C.byref(info))
            if (info.width, info.height) != self.size:
                raise RuntimeError('实际帧尺寸发生变化，不保存')
            if info.flag & 1:
                if info.seq == self.last_seq:
                    raise RuntimeError('重复帧序号，不作为本次新图保存')
                self.last_seq = info.seq
            result = save_png(path, self.buffer.raw, self.size, self.stride)
            result.update(seq=info.seq, camera_timestamp=info.timestamp, frame_flags=info.flag)
            return result

    def close(self):
        errors = []
        if self.h:
            if self.running:
                try:
                    self.call('Stop')
                except Exception as e:
                    errors.append(str(e))
            self.f['Close'](self.h)
            self.h = None
        self.search.close()
        if errors:
            raise RuntimeError('; '.join(errors))


def reply(value):
    print(PREFIX + json.dumps(value, ensure_ascii=False), flush=True)


def serve(config_path, list_only=False):
    camera = None
    try:
        config = json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
        camera = Camera(config['相机'])
        if list_only:
            reply({'ok': True, 'devices': camera.devices(), 'version': camera.version})
            return 0
        reply({'ok': True, 'ready': camera.open()})
        for line in sys.stdin:
            request = json.loads(line)
            if request['op'] == 'close':
                camera.close()
                camera = None
                reply({'ok': True, 'closed': True})
                return 0
            if request['op'] != 'capture':
                raise ValueError('未知相机操作')
            reply({'ok': True, 'image': camera.capture(request['path'])})
        return 0
    except Exception as error:
        reply({'ok': False, 'error': str(error)})
        return 1
    finally:
        if camera:
            try:
                camera.close()
            except Exception as error:
                print('相机清理失败：' + str(error), file=sys.stderr)


if __name__ == '__main__':
    raise SystemExit(serve(sys.argv[1], '--list' in sys.argv[2:]))
