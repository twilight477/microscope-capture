"""Run the platform's actual point scan, camera and turret from the camera development folder."""

import argparse
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sys
from threading import Thread
from time import monotonic, monotonic_ns, sleep

from yixing import motor_session as motor
from yixing.autofocus_site import scan_focus_setup
from yixing.turret import Turret


BASE = Path(__file__).resolve().parent


def read_config(path):
    if not path.is_file():
        raise ValueError(f'缺少文件：{path}')
    if path.stat().st_size > 32768:
        raise ValueError(f'配置文件超过 32 KiB：{path}')
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'配置格式错误：{path}')
    return data


def site_settings(site, sdk_override, port_override):
    source = site/'显微镜自动化资料'/'连接检查程序'
    settings = read_config(site/'设备设置'/'显微镜控制.json')
    saved_sdk = settings.get('sdk')
    if sdk_override is not None:
        sdk = sdk_override.resolve()
    elif isinstance(saved_sdk, str) and (Path(saved_sdk)/'NimServoSDK.dll').is_file():
        sdk = Path(saved_sdk).resolve()
    else:
        sdk = (source.parent/'相机和厂家资料'/'电机SDK_64位'/
               'NimServoSDK-MM-bin-Windows-X64'/'bin')
    if not (sdk/'NimServoSDK.dll').is_file():
        raise ValueError(f'找不到 64 位厂家 SDK：{sdk}，可用 --SDK 指定 bin 文件夹')
    port = port_override or settings.get('port')
    if not isinstance(port, str) or not re.fullmatch(r'COM[1-9][0-9]*', port.strip().upper()):
        raise ValueError('现场设置里的串口无效，可用 --串口 指定实际 COM 号')
    if not (source/'三轴回零清零.py').is_file():
        raise ValueError(f'找不到现场电机控制资料：{source}')
    return source, settings, {'SDK目录': str(sdk), '串口': port.strip().upper()}


def scan_inputs(site, source, settings, focus_path, slide, *, single_4x=False):
    config_path = site/'设备设置'/'物镜转盘.json'
    if not config_path.is_file() or not focus_path.is_file():
        missing = [str(path) for path in (config_path, focus_path) if not path.is_file()]
        raise ValueError('实机接扫还缺以下现场配置：\n'+'\n'.join(missing))
    raw_turret = read_config(config_path)
    turret = Turret.load(raw_turret)
    slots = {lens.objective: index for index, lens in enumerate(turret.slots) if lens.enabled}
    if '4×' not in slots or (not single_4x and '10×' not in slots):
        raise ValueError('物镜转盘配置须启用本次使用的物镜')
    focus = read_config(focus_path)
    followup = focus.pop('followup_10x', None)
    if single_4x:
        followup = None
    else:
        if not isinstance(followup, dict):
            raise ValueError('整块 ROI 接扫须配置 followup_10x')
        followup['whole_roi'] = True
    profile, _ = scan_focus_setup(focus)
    four_range = turret.slot(slots['4×']).z_range
    if four_range is None or not four_range[0] <= profile.outer[0] < profile.outer[1] <= four_range[1]:
        raise ValueError('4× 对焦的 Z 范围超出转盘配置许可')
    saved_scan = dict(settings['scan'])
    saved_scan.update(运动参数文件=str(source/'XY弓字试走参数.json'),每点预留拍摄秒=0,
                      保存目录=str(site/'现场记录'/'显微镜扫描'/'摄像实机测试'),
                      已确认全扫描范围及Z固定安全=True)
    if slide:
        saved_scan['玻片编号'] = slide
    camera = dict(settings.get('camera') or {})
    if 'size' in camera and camera['size'] != list(profile.camera_size):
        raise ValueError('现场相机尺寸与 4× 对焦配置不同')
    camera.setdefault('discard', 3)
    camera.setdefault('settle', .3)
    camera.setdefault('format', 'tiff_raw')
    camera.update(size=list(profile.camera_size), properties=profile.camera_properties)
    if camera['format'] not in ('png_fast', 'tiff_raw'):
        raise ValueError('实机测试的相机原图格式须为 PNG 或无压缩 TIFF')
    scan = dict(op='scan', scan=saved_scan, 走位方式=motor.POINT, 逐点采图=True,
                速度=settings['speed'], 加速度=settings['accel'], 减速度=settings['accel'],
                roi_scan=dict(approved=True, profile=focus), followup_10x=followup)
    motor.SOURCE = source
    engine = motor.engine()
    if single_4x:
        checked = motor.validate_scan(engine,saved_scan,source)
        engine.M.load(Path(checked['运动参数文件']),'主站检查')
        scan['single_roi_4x'] = True
        return raw_turret, slots['4×'], profile, camera, scan, []
    _, next_profile, _, bottom = motor.followup_settings(followup, saved_scan, profile.camera_size)
    motor.validate_handoff_z(turret,turret.slot(slots['4×']).z_range,
                            turret.slot(slots['10×']).z_range,next_profile,bottom)
    _, _, _, points = motor.motion_config(scan, engine)
    if not all(all(lo < v < hi for v,(lo,hi) in zip(point,profile.xy)) for point in points):
        raise ValueError('4× 扫描路线超出核准的 4× 对焦 XY 行程')
    if next_profile.site != profile.site or next_profile.camera_size != profile.camera_size:
        raise ValueError('4×、10× 对焦配置须使用同一装夹和相机尺寸')
    return raw_turret, slots['4×'], profile, camera, scan, points


class MotorProcess:
    def __init__(self, source):
        self.events = Queue()
        self.process = subprocess.Popen(
            [sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--motor-worker', str(source)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding='utf-8',
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        self.reader = Thread(target=self.read_output, name='motor-output', daemon=True)
        self.reader.start()

    def read_output(self):
        try:
            for line in self.process.stdout:
                if line.startswith(motor.WIRE):
                    self.events.put(json.loads(line[len(motor.WIRE):]))
        except (OSError, ValueError) as exc:
            self.events.put(dict(event='error',错误=str(exc)))
        finally:
            self.events.put(dict(event='worker_exit'))

    def send(self, **payload):
        self.process.stdin.write(json.dumps(payload, ensure_ascii=False, allow_nan=False)+'\n')
        self.process.stdin.flush()

    def event(self, timeout):
        try:
            row = self.events.get(timeout=timeout)
        except Empty as exc:
            raise TimeoutError('等待实机电机后台响应超时') from exc
        if row['event'] == 'error':
            detail = row.get('预检')
            if detail:
                print(json.dumps(detail, ensure_ascii=False), flush=True)
            raise RuntimeError(row.get('错误','电机后台报错'))
        if row['event'] == 'worker_exit':
            raise RuntimeError('电机后台已退出')
        return row

    def wait_for(self, expected, request_id, seconds=30):
        end = monotonic()+seconds
        while monotonic() < end:
            row = self.event(max(.01, end-monotonic()))
            if row['event'] == expected and row.get('id') == request_id:
                return row
        raise TimeoutError(f'后台没有确认 {expected}')

    def close(self):
        if self.process.poll() is None:
            try:
                self.send(id=99,op='disconnect')
            except OSError:
                pass
        self.process.stdin.close()
        try:
            status = self.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            print('电机后台没有确认停止与断开，请现场核对停机状态。', file=sys.stderr, flush=True)
            return False
        self.reader.join(timeout=2)
        disconnected = None
        while not self.events.empty():
            row = self.events.get_nowait()
            if row['event'] == 'disconnected':
                disconnected = row
        if disconnected and disconnected['通信连接已关闭'] and all(
                item['快速停止返回及回读静止'] and item['已恢复位置模式1']
                for item in disconnected.get('停止验证',())):
            print('电机通信已断开，已操作轴的停止回读通过。', flush=True)
            return status == 0
        if disconnected:
            print('停止或断开回读未通过，请现场核对。', file=sys.stderr, flush=True)
        return False


class Capture:
    def __init__(self, settings):
        import cv2

        from yixing.camera_uvc import Camera

        if not cv2.videoio_registry.hasBackend(cv2.CAP_DSHOW):
            raise RuntimeError('当前 Python 的 OpenCV 缺少 DirectShow 相机支持')

        self.camera = Camera(settings)
        self.format = settings['format']
        self.pending = None

    def open(self, size, properties):
        self.camera.thread.start()
        deadline = monotonic_ns()+20_000_000_000
        while not self.camera.ready:
            if self.camera.error or not self.camera.thread.is_alive():
                raise RuntimeError(self.camera.error or '相机启动失败')
            if monotonic_ns() >= deadline:
                raise TimeoutError('相机预热超时，请检查是否被其他软件占用')
            sleep(.05)
        frame = self.camera.capture_fresh(deadline)
        if (tuple(frame.image.shape[1::-1]) != size
                or any(frame.camera_properties['values'].get(k)!=v for k,v in properties.items())):
            raise RuntimeError('相机实测帧尺寸或属性与 4× 配置不符')
        print(f'HY-500B 实机取流已通过，{size[0]}×{size[1]}。', flush=True)

    def respond(self, row):
        from yixing.camera_uvc import measure_focus, measure_roi, save_focus

        op, token = row['流程'], row['token']
        try:
            if op == 'roi_preview':
                result = measure_roi(self.camera,row)
            elif op == 'focus_measure':
                self.pending = None
                frame, result = measure_focus(self.camera,row)
                self.pending = token,frame
            elif op == 'focus_save':
                if self.pending is None or self.pending[0] != token:
                    raise RuntimeError('对焦帧已失效')
                _,frame = self.pending
                self.pending = None
                result = save_focus(frame,dict(row,format=self.format))
            elif op == 'set_props':
                result = self.camera.props(row['values'])
            else:
                raise RuntimeError(f'未支持的相机请求：{op}')
            return dict(result,ok=True)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            return dict(ok=False,error=str(exc))

    def release(self, token):
        if self.pending and self.pending[0] == token:
            self.pending = None


def read_hardware(worker, connected):
    axes = connected['位置']
    print('设备实际坐标：'+'  '.join(f'{row["轴"]}={row.get("位置","离线")}' for row in axes), flush=True)
    if {row['轴'] for row in axes if row['在线']} != set('XYZR'):
        raise RuntimeError('X、Y、Z、R 四轴未全部在线')
    worker.send(id=2,op='r_info')
    diag = worker.wait_for('r_info',2)['diag']
    worker.send(id=3,op='home_read',axes=['Z'])
    z = worker.wait_for('home_info',3)['轴信息'][0]
    print(f'Z 输入原码 {z.get("DI开关原码")}；R 输入原码 {diag.get("di")}。', flush=True)


def confirm_start_z(worker, profile, limit):
    bottom = motor.bottom_settings(limit) if limit is not None else None
    worker.send(id=6,op='home_read',axes=['Z'])
    z = worker.wait_for('home_info',6)['轴信息'][0]
    if (not z.get('在线') or z.get('故障位') or z.get('限位触发位')
            or z.get('当前转速rpm') != 0 or z.get('工作模式') != 1 or z.get('SDK单位因子') != 1):
        raise RuntimeError('启动扫描前，Z 须在线、无故障、处于位置模式 1 并且停稳')
    position = z['位置原数值']
    if (not profile.search[0] <= position <= profile.search[1]
            or (bottom is not None and position >= bottom.position_z-motor.Z_TOLERANCE)):
        raise RuntimeError(f'当前 Z={position:g}，请在现场将 Z 调到本片核准的 4× 对焦范围后再开扫')
    if bottom is None:
        return
    raw = z.get('DI开关原码')
    if raw is None:
        raise RuntimeError('启动前 Z 限位输入读取失败')
    if bool(int(raw,16) & 1<<bottom.di_bit) == bottom.active_high:
        raise RuntimeError('Z 当前远离最低位，但最低位输入已触发，请核对位号和电平')


def run_hardware(worker, capture, scan, seconds):
    worker.send(id=5,**scan)
    end = monotonic()+seconds
    while monotonic() < end:
        row = worker.event(max(.01,end-monotonic()))
        event = row['event']
        if event == 'camera_request':
            result = capture.respond(row)
            worker.send(op='camera_reply',id=row['id'],流程=row['流程'],token=row['token'],**result)
        elif event == 'focus_release':
            capture.release(row['token'])
        elif event == 'scan_phase':
            print(row['阶段'], flush=True)
        elif event == 'r_switch_finished':
            result = row.get('result') or {}
            if row['success']:
                method = '编码器停稳' if result.get('confirmation') == 'encoder' else '落座信号'
                print(f'{result["objective"]} 到位，已核对 R {method}，实际 Z={result["z"]}。', flush=True)
        elif event == 'reserved':
            print(f'进度 {row["完成点"]}/{row["总点数"]}，已保存 {row["实际保存照片数"]} 张。', flush=True)
        elif event == 'finished':
            print('结果目录：'+row['目录'], flush=True)
            result = row['结果']
            if not row['成功']:
                raise RuntimeError(result.get('错误','实机扫描未结束'))
            print(result.get('接扫状态') or f'实机扫描完成，已保存 {result["实际保存照片数"]} 张。', flush=True)
            return
    raise TimeoutError('超过整轮实机执行时限')


def main(argv=None):
    parser = argparse.ArgumentParser(description='摄像开发包的 4× → 10× 实机测试')
    parser.add_argument('--现场目录', type=Path, default=BASE.parents[1]/'医形智荧现场版')
    parser.add_argument('--对焦配置', type=Path)
    parser.add_argument('--SDK', type=Path)
    parser.add_argument('--串口')
    parser.add_argument('--玻片编号')
    parser.add_argument('--4倍原地试拍',dest='single_4x',action='store_true',help='在当前 XY 对焦和识别 ROI')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--检查配置',action='store_true',help='检查本轮配置，不连接设备')
    mode.add_argument('--读取设备',action='store_true',help='读取现场四轴坐标和 Z/R 输入，不发送移动命令')
    mode.add_argument('--开始',action='store_true',help='现场确认后使用真实电机与相机扫描')
    args = parser.parse_args(argv)
    worker = capture = None
    code = 0
    try:
        site = args.现场目录.resolve()
        source, settings, connection = site_settings(site,args.SDK,args.串口)
        if not args.读取设备:
            default_focus=BASE/('4倍实机试拍配置.json' if args.single_4x else '实机对焦配置.json')
            raw_turret, slot, profile, camera_config, scan, points = scan_inputs(
                site,source,settings,(args.对焦配置 or default_focus).resolve(),args.玻片编号,
                single_4x=args.single_4x)
            if args.single_4x:
                print('4× 原地试拍，使用载物台当前视野。',flush=True)
            else:
                print(f'4× 计划 {len(points)} 点，起点 {points[0]}，终点 {points[-1]}。', flush=True)
        if args.检查配置:
            print('配置检查通过。现场设备保持关闭。', flush=True)
            return 0
        if os.name != 'nt' or sys.maxsize <= 2**32:
            raise RuntimeError('实机测试需要 Windows 64 位 Python')
        worker = MotorProcess(source)
        worker.send(id=1,op='connect',connection=connection)
        connected = worker.wait_for('connected',1,45)
        read_hardware(worker,connected)
        if args.开始:
            capture = Capture(camera_config)
            capture.open(profile.camera_size,profile.camera_properties)
            print('确认现场已装好本片、当前为 4× 且已落座，Z 零点及 XY/Z 行程已核准。', flush=True)
            if input('确认开始实机扫描请输入「开始」，运行中按 Ctrl+C 请求停机：').strip() == '开始':
                followup=scan['followup_10x']
                confirm_start_z(worker,profile,followup['bottom_limit'] if followup is not None else None)
                worker.send(id=4,op='r_confirm_slot',slot=slot,config=raw_turret,
                            physically_confirmed=True,motion_confirmed=True,
                            setup_id=profile.site,z_zero_id=profile.site)
                confirmed = worker.wait_for('r_slot',4)
                if confirmed['objective'] != '4×' or not abs(confirmed['position']-profile.r)<profile.r_tol:
                    raise RuntimeError('当前 R 位置与 4× 实测对焦配置不同')
                stages=1 if args.single_4x else 3
                run_hardware(worker,capture,scan,stages*scan['scan']['总超时秒']+180)
    except KeyboardInterrupt:
        print('\n已请求停止，正在等待电机后台完成停机。', flush=True)
        code = 130
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, EOFError, ImportError) as exc:
        print(str(exc),file=sys.stderr,flush=True)
        code = 1
    finally:
        if worker is not None and not worker.close():
            code = code or 1
        if capture is not None and capture.camera.thread.ident is not None:
            capture.camera.close()
    return code


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--motor-worker':
        motor.SOURCE = Path(sys.argv[2]).resolve()
        sys.exit(motor.cli())
    sys.exit(main())
