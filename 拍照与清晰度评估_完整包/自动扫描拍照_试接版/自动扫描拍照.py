"""PyCharm入口：默认只预览；相机检查/单张拍照不会连接电机。"""
import argparse
import csv
from datetime import datetime, timezone, timedelta
import importlib.util
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

BASE = Path(__file__).resolve().parent
TZ = timezone(timedelta(hours=8))
ENTRY_REVISION = 'SCAN-CONSOLE-STOP2-HANDOFF1'
FIELDS = ['顺序', '行', '列', '文件名', '目标X', '目标Y', '实际X', '实际Y',
          '拍后X', '拍后Y', '时间', '宽', '高', '帧序号', '字节数', '状态', '错误']


def now():
    return datetime.now(TZ).isoformat(timespec='milliseconds')


def write_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')


def load_config(path):
    c = json.loads(path.read_text(encoding='utf-8-sig'))
    for key in ('扫描配置文件', '照片保存根目录'):
        c[key] = str((path.parent / c[key]).resolve())
    cam = c['相机']
    backend = cam.get('接口', 'MZCAM')
    if backend not in ('MZCAM', 'UVC'):
        raise ValueError('相机接口只支持UVC或MZCAM')
    if backend == 'MZCAM':
        cam['DLL'] = str((path.parent / cam['DLL']).resolve())
    if not isinstance(cam.get('设备ID', ''), str):
        raise ValueError('设备ID必须是字符串，单相机可留空')
    integer_fields = [('曝光微秒', 1, 10000000), ('增益百分比', 100, 10000), ('分辨率索引', 0, 16)] if backend == 'MZCAM' else [
        ('图像宽', 1, 20000), ('图像高', 1, 20000), ('丢弃帧数', 1, 60)]
    for key, low, high in integer_fields:
        if type(cam[key]) is not int or not low <= cam[key] <= high:
            raise ValueError(key + '不在允许范围')
    for obj, key, low, high in [(cam, '拍照超时秒', 1, 120),
                                (c, '相机启动超时秒', 1, 120),
                                (c, '到位后稳定秒', 0, 10)]:
        v = obj[key]
        if type(v) not in (int, float) or not math.isfinite(v) or not low <= v <= high:
            raise ValueError(key + '不在允许范围')
    if backend == 'MZCAM' and cam['拍照超时秒'] < cam['曝光微秒'] / 1e6 + 2:
        raise ValueError('拍照超时至少应比曝光时间多2秒')
    if backend == 'UVC':
        for key in ('VID', 'PID'):
            if not isinstance(cam[key], str) or len(cam[key]) != 4:
                raise ValueError(key + '必须为4位十六进制字符串')
            int(cam[key], 16)
        if not isinstance(cam['设备名称'], str) or not cam['设备名称'].strip():
            raise ValueError('必须填写设备名称，避免误开其他摄像头')
        if cam.get('传输格式', 'MJPG') not in ('默认', 'MJPG', 'YUY2'):
            raise ValueError('传输格式应为默认、MJPG或YUY2')
        delay = cam['取新帧等待秒']
        if type(delay) not in (int, float) or not math.isfinite(delay) or not 0 <= delay <= 5:
            raise ValueError('取新帧等待秒须为0至5秒')
    return c


def load_motion():
    spec = importlib.util.spec_from_file_location('scan_engine', BASE / 'runtime' / 'XY完整扫描.py')
    s = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(s)
    return s


def position_names(rows):
    # Current physical mapping: X increasing is left->right; Y decreasing is top->bottom.
    # These are spatial labels, independent of fast axis and acquisition order.
    xs = {v: i for i, v in enumerate(sorted({r['目标X'] for r in rows}), 1)}
    ys = {v: i for i, v in enumerate(sorted({r['目标Y'] for r in rows}, reverse=True), 1)}
    result = []
    for source in rows:
        r = dict(source)
        r['行'], r['列'] = ys[r['目标Y']], xs[r['目标X']]
        r['文件名'] = f"R{r['行']:03d}_C{r['列']:03d}.png"
        r.pop('预留照片名', None)
        result.append(r)
    return result


class CameraClient:
    def __init__(self, c, out, stop=lambda: False):
        self.c, self.out, self.stop = c, out, stop
        self.messages = queue.Queue()
        self.closed = False
        self.p = None
        self.started_ok = False

    def start(self, list_only=False, *, preview_file=None):
        self.list_only = list_only
        snap = self.out / '拍照配置快照.json'
        write_json(snap, self.c)
        adapter = 'uvc_io.py' if self.c['相机'].get('接口') == 'UVC' else 'camera_io.py'
        cmd = [sys.executable, '-I', '-B', '-X', 'utf8', str(BASE / adapter), str(snap)]
        if list_only:
            cmd.append('--list')
        elif preview_file and adapter == 'uvc_io.py':
            cmd.extend(('--preview-file', str(Path(preview_file).resolve())))
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        def reader():
            with (self.out / '相机进程日志.txt').open('a', encoding='utf-8') as log:
                for line in self.p.stdout:
                    log.write(line)
                    log.flush()
                    if line.startswith('@@CAM@@'):
                        try:
                            self.messages.put(json.loads(line[7:]))
                        except ValueError:
                            self.messages.put({'ok': False, 'error': '相机响应JSON无效'})
            self.messages.put({'ok': False, 'error': '相机进程已退出，查看相机进程日志.txt'})
        self.reader = threading.Thread(target=reader, daemon=True)
        self.reader.start()
        response = self.wait(self.c['相机启动超时秒'])
        self.started_ok = True
        return response

    def wait(self, timeout, probe=lambda: None):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.stop():
                raise RuntimeError('收到停止请求，不再等待拍照')
            probe()
            try:
                msg = self.messages.get(timeout=min(.1, max(.001, deadline - time.monotonic())))
            except queue.Empty:
                continue
            if not msg.get('ok'):
                raise RuntimeError(msg.get('error', '相机失败'))
            return msg
        raise RuntimeError('相机进程响应超时')

    def send(self, request):
        try:
            self.p.stdin.write(json.dumps(request, ensure_ascii=False) + '\n')
            self.p.stdin.flush()
        except (OSError, ValueError) as e:
            raise RuntimeError('无法发送相机命令：' + str(e)) from e

    def capture(self, path, probe=lambda: None):
        if Path(path).exists():
            raise FileExistsError('照片已存在，不覆盖：' + str(path))
        self.send({'op': 'capture', 'path': str(Path(path).resolve())})
        msg = self.wait(self.c['相机']['拍照超时秒'] + 5, probe)
        image = msg['image']
        p = Path(image['path'])
        if p != Path(path).resolve() or not p.is_file() or p.stat().st_size != image['bytes']:
            raise RuntimeError('相机返回路径或文件大小不一致')
        return image

    def close(self):
        if self.p is None:
            return
        try:
            if not self.started_ok:
                # Preserve the original initialization error instead of masking it
                # with a second 'process exited' exception during cleanup.
                if self.p.stdin and not self.p.stdin.closed:
                    self.p.stdin.close()
                try:
                    self.p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                return
            if getattr(self, 'list_only', False):
                self.p.wait(timeout=3)
            if self.p.poll() is None:
                self.send({'op': 'close'})
                # Stop flags must not prevent camera cleanup; no motor operations here.
                saved = self.stop
                self.stop = lambda: False
                try:
                    self.wait(3)
                finally:
                    self.stop = saved
                self.p.wait(timeout=2)
            if self.p.returncode != 0:
                raise RuntimeError('相机进程异常退出')
            self.closed = True
        finally:
            if self.p.poll() is None:
                self.p.kill()
                self.p.wait(timeout=2)


def append_record(out, row):
    with (out / '点位记录.csv').open('a', encoding='utf-8-sig', newline='') as f:
        csv.DictWriter(f, fieldnames=FIELDS).writerow(row)
        f.flush()
        os.fsync(f.fileno())


def console_stop_listener(out, finished, input_stream=None, emit=None):
    """Translate a console command into the EXISTING stop flag. No motor API calls.

    Run only in the supervising parent, never in the SDK worker. A daemon reader
    keeps the original motion supervision/timeouts active while input blocks.
    """
    stream = sys.stdin if input_stream is None else input_stream
    if emit is None:
        emit = lambda message: print(message, flush=True)
    flag = out / '停止请求.flag'
    if stream is None:
        emit('控制台输入不可用；可在本轮输出目录创建“停止请求.flag”请求停止。')
        return
    while not finished.is_set():
        try:
            line = stream.readline()
        except (OSError, ValueError, EOFError) as error:
            if not finished.is_set():
                emit('控制台输入不可用：' + str(error) + '；文件停止方式仍可用。')
            return
        if not line or finished.is_set():
            return
        command = line.strip().casefold()
        if command in ('stop', '停止'):
            try:
                flag.write_text('控制台请求停止：' + now(), encoding='utf-8')
            except OSError as error:
                emit('停止请求写入失败，尚未成功提交：' + str(error))
                continue
            emit('已提交停止请求，正在等待电机停止回读和相机清理；请勿重复启动。')
            return
        if command:
            emit('可输入 stop 并回车请求停止；此处不执行其他命令。')


def stop_verification(result):
    """Read existing results; do not issue new commands or reinterpret absence as success."""
    checks = result.get('停止验证') or result.get('定位记录', {}).get('停止验证', [])
    return bool(len(checks) == 2 and all(v.get('快速停止返回及回读静止') for v in checks))


def supervise_scan(cfg, conn, out, *, worker_script=None, input_stream=None, emit=None):
    """Photo-entry supervisor: isolate worker stdin from the interactive console.

    Keeps the existing snapshot, worker, timeout, stop flag, 8s stop grace and
    SDK-result contract. All actual motion remains in the unchanged runtime.
    Start the input listener AFTER Popen; the worker must never consume console
    input intended for stop commands. No SDK is loaded by this function.
    """
    if emit is None:
        emit = lambda message: print(message, flush=True)
    def show(message):
        try:
            emit(message)
        except (OSError, ValueError):
            pass  # A detached console must not interrupt motion supervision.
    write_json(out / '运行参数快照.json', {'试走': cfg, '连接': conn})
    flag = out / '停止请求.flag'
    log_path = out / 'SDK进程输出.txt'
    cmd = [sys.executable, '-I', '-B', '-X', 'utf8',
           str(Path(worker_script or __file__).resolve()), '--工作目录', str(out)]
    position, pending = 0, b''
    def forward_progress(final=False):
        nonlocal position, pending
        try:
            with log_path.open('rb') as stream:
                stream.seek(position)
                chunk = stream.read(65536)
                position = stream.tell()
        except OSError:
            return
        pending += chunk
        lines = pending.split(b'\n')
        pending = lines.pop()
        if final and pending:
            lines.append(pending)
            pending = b''
        for raw in lines:
            line = raw.decode('utf-8', errors='replace').rstrip('\r')
            if line.startswith('[阶段]') or (line.startswith('[') and '] ' in line and '/' in line.split(']', 1)[0]):
                show(line)
    finished = threading.Event()
    reason = None
    show('[阶段] 正在启动扫描工作进程……')
    with log_path.open('w', encoding='utf-8') as log:
        child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=subprocess.STDOUT, close_fds=True)
        show(f'[阶段] 工作进程已创建，PID={child.pid}；等待相机预检。')
        # Do not block on console readline before creating the worker process.
        try:
            threading.Thread(target=console_stop_listener,
                             args=(out, finished, input_stream, show), daemon=True,
                             name='scan-console-command').start()
        except RuntimeError as error:
            show('控制台监听未启动：' + str(error) + '；仍可使用停止请求.flag。')
        deadline = time.monotonic() + cfg['总超时秒']
        try:
            while True:
                forward_progress()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, cfg['总超时秒'])
                try:
                    child.wait(timeout=min(.25, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        except (KeyboardInterrupt, subprocess.TimeoutExpired) as error:
            reason = '用户请求停止' if isinstance(error, KeyboardInterrupt) else '总超时'
            flag.write_text(reason, encoding='utf-8')
            try:
                child.wait(timeout=8)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                child.kill()
                child.wait(timeout=5)
                raise RuntimeError(reason + '；SDK进程已结束，实际电机停止和串口清理未确认，请现场执行硬件停止并核对')
        finally:
            finished.set()
            forward_progress(final=True)
    result_path = out / 'SDK结果.json'
    if child.returncode != 0 or not result_path.is_file():
        raise RuntimeError('SDK进程失败，实际停止未确认；查看SDK进程输出.txt并现场核对')
    result = json.loads(result_path.read_text(encoding='utf-8'))
    if reason:
        result.update(错误=reason, 运动完成=False)
    return result


def make_arrival(c, rows, out, camera, tolerance, stop):
    with (out / '点位记录.csv').open('x', encoding='utf-8-sig', newline='') as f:
        csv.DictWriter(f, fieldnames=FIELDS).writeheader()
    def arrived(index, target, actual, probe):
        row = dict(rows[index - 1], 实际X=actual['X'], 实际Y=actual['Y'], 时间=now(), 状态='失败', 错误='')
        def guard():
            if stop():
                raise RuntimeError('收到停止请求')
            current = probe()
            if any(abs(current[a] - target[a]) > tolerance[a] for a in ('X', 'Y')):
                raise RuntimeError('拍照期间位置偏离目标')
            return current
        try:
            deadline = time.monotonic() + c['到位后稳定秒']
            while True:
                guard()
                remain = deadline - time.monotonic()
                if remain <= 0:
                    break
                time.sleep(min(.1, remain))
            image = camera.capture(out / '照片' / row['文件名'], guard)
            after = guard()
            row.update(拍后X=after['X'], 拍后Y=after['Y'], 宽=image['width'], 高=image['height'],
                       帧序号=image['seq'], 字节数=image['bytes'], 状态='成功')
        except Exception as e:
            row['错误'] = str(e)
            raise RuntimeError('点位拍照失败：' + str(e)) from e
        finally:
            append_record(out, row)
        print(f"[{index}/{len(rows)}] {row['文件名']} 已保存，继续移动", flush=True)
    return arrived


def worker(out):
    print('[阶段] 工作进程已启动，正在加载现有运动模块。', flush=True)
    s = load_motion()
    snap = json.loads((out / '运行参数快照.json').read_text(encoding='utf-8'))
    cfg, conn = snap['试走'], snap['连接']
    c, rows = cfg['自动拍照配置'], cfg['拍摄路线']
    camera = CameraClient(c, out, (out / '停止请求.flag').exists)
    result = {'运动完成': False, '相机接入': False, '实际保存照片数': 0}
    try:
        print('[阶段] 正在启动相机并等待就绪。', flush=True)
        result['相机信息'] = camera.start()['ready']
        result['相机接入'] = True
        print('[阶段] 相机已就绪，正在拍摄并校验预检图片。', flush=True)
        # Prove a real acquisition/save before ANY motor initialization or move.
        result['相机预检图'] = camera.capture(out / '相机预检.png')
        print('[阶段] 相机预检图已保存，开始现有定位及扫描流程。', flush=True)
        callback = make_arrival(c, rows, out, camera, cfg['位置允许误差'], (out / '停止请求.flag').exists)
        camera_info = dict(result)
        result = s.M.bind_and_run(cfg, conn, out, out / '停止请求.flag',
                                 points=[(r['目标X'], r['目标Y']) for r in rows],
                                 on_arrival=callback, action=s.scan_after_origin)
        result.update({k: v for k, v in camera_info.items() if k != '运动完成'})
    except Exception as e:
        result.update(错误=str(e), 运动完成=False)
    finally:
        try:
            camera.close()
            result['相机清理成功'] = camera.closed
        except Exception as e:
            result['相机清理成功'] = False
            result['相机清理错误'] = str(e)
        record = out / '点位记录.csv'
        if record.exists():
            with record.open(encoding='utf-8-sig', newline='') as f:
                result['实际保存照片数'] = sum(r['状态'] == '成功' for r in csv.DictReader(f))
        write_json(out / 'SDK结果.json', result)
    return 0


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument('--模式', choices=['预览', '相机检查', '单张拍照', '三点联拍', '完整扫描'], default='预览')
    p.add_argument('--配置', type=Path, default=BASE / '拍照配置.json')
    p.add_argument('--已确认现场安全', action='store_true')
    p.add_argument('--当前物镜', type=int, choices=(4, 10, 40, 100), help='完整扫描成功后按该倍率生成换镜请求')
    p.add_argument('--换镜请求目录', type=Path, help='双方约定的接收目录；省略则保存到本轮输出目录')
    p.add_argument('--工作目录', type=Path, help=argparse.SUPPRESS)
    a = p.parse_args()
    if a.工作目录:
        return worker(a.工作目录.resolve())
    publish_request = None
    if a.当前物镜 is not None and a.模式 != '完整扫描':
        p.error('--当前物镜仅用于完整扫描')
    if a.换镜请求目录 is not None:
        if a.当前物镜 is None:
            p.error('--换镜请求目录须配合 --当前物镜')
        a.换镜请求目录 = a.换镜请求目录.resolve()
        if not a.换镜请求目录.is_dir():
            p.error('--换镜请求目录须为已存在的目录')
    if a.当前物镜 is not None:
        spec = importlib.util.spec_from_file_location('objective_handoff', BASE / 'objective_handoff.py')
        handoff = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(handoff)
        publish_request = handoff.publish_request
    print('入口版本：' + ENTRY_REVISION, flush=True)
    c = load_config(a.配置.resolve())
    if a.模式 in ('相机检查', '单张拍照'):
        out = Path(c['照片保存根目录']) / '相机测试' / datetime.now(TZ).strftime('%Y%m%d_%H%M%S_%f')
        out.mkdir(parents=True, exist_ok=False)
        camera = CameraClient(c, out)
        try:
            msg = camera.start(list_only=a.模式 == '相机检查')
            print(json.dumps(msg, ensure_ascii=False, indent=2))
            if a.模式 == '单张拍照':
                print(camera.capture(out / '单张测试.png'))
        finally:
            already_failed = sys.exc_info()[0] is not None
            try:
                camera.close()
            except Exception as cleanup_error:
                if not already_failed:
                    raise
                print('相机清理信息：' + str(cleanup_error), file=sys.stderr)
            print('输出目录：' + str(out))
        return 0
    s = load_motion()
    scan = s.load(Path(c['扫描配置文件']))
    cfg, raw_rows, points = s.prepare(scan)
    all_rows = position_names(raw_rows)
    rows = all_rows[:3] if a.模式 == '三点联拍' else all_rows
    print(f"模式：{a.模式}；路线：{len(all_rows)}点；本次：{len(rows)}点")
    print('空间命名：靠镜臂为上；从上向下为行，从左向右为列。当前X增大向右，Y减小向下。')
    for row in rows[:3]:
        print(row)
    print('保存根目录：' + c['照片保存根目录'])
    if a.模式 == '预览':
        print('仅预览：未加载DLL、未连接设备、未创建扫描输出文件。')
        return 0
    if not a.已确认现场安全:
        raise ValueError('真实运动需参数 --已确认现场安全；先完成单张拍照与三点联拍验证')
    if not (scan['已确认全扫描范围及Z固定安全'] and cfg['老师已确认XY试走及Z可靠固定']
            and cfg['SDK与NiMStudio位置数值已核对一致']):
        raise ValueError('现有运动配置中的现场确认未通过')
    conn = s.R.load_config(Path(cfg['连接配置']))
    conn['读取轴'] = ['X', 'Y']
    if not conn['老师已确认厂家初始化'] or not all(r['通过'] for r in s.R.preflight(conn)):
        raise ValueError('现有电机连接配置预检未通过')
    cfg.update(运行任务='定位后扫描', 自动拍照配置=c, 拍摄路线=rows)
    out = Path(c['照片保存根目录']) / scan['玻片编号'] / datetime.now(TZ).strftime('%Y%m%d_%H%M%S_%f')
    out.mkdir(parents=True, exist_ok=False)
    (out / '照片').mkdir()
    write_json(out / '扫描配置快照.json', scan)
    with (out / '路线表.csv').open('x', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    result = {'本次操作通过': False, '计划照片数': len(rows), '模式': a.模式}
    if a.当前物镜 is not None:
        result['当前物镜倍率'] = a.当前物镜
    print('本轮输出目录：' + str(out), flush=True)
    print('扫描运行时，可点击本运行控制台，输入 stop 后按回车请求停止。', flush=True)
    try:
        result.update(supervise_scan(cfg, conn, out))
        stopped = result.get('停止验证', [])
        result['本次操作通过'] = bool(result.get('全部读取成功') and result.get('运动完成')
            and result.get('定位记录', {}).get('定位起点已验证')
            and result.get('相机清理成功') and not result.get('错误') and not result.get('记录错误')
            and result.get('实际保存照片数') == len(rows)
            and len(result.get('实际到位点', [])) == len(rows)
            and len(stopped) == 2 and all(v['快速停止返回及回读静止'] for v in stopped))
    except Exception as e:
        result['错误'] = str(e)
    finally:
        result['用户请求停止'] = (out / '停止请求.flag').exists()
        if result['用户请求停止']:
            result['本次操作通过'] = False
            result['停止回读通过'] = stop_verification(result)
        write_json(out / '扫描拍照结果.json', result)
    handoff_failed = False
    if publish_request is not None and result['本次操作通过']:
        try:
            request_path = publish_request(out, scan['玻片编号'], a.当前物镜, destination=a.换镜请求目录)
            if request_path is not None:
                print('换镜请求：' + str(request_path), flush=True)
            elif a.当前物镜 == 100:
                print('已完成最后一档，无下一档换镜请求。', flush=True)
            else:
                handoff_failed = True
                print('检测到停止，本轮未发出换镜请求。', flush=True)
        except (OSError, ValueError, KeyError, TypeError) as error:
            handoff_failed = True
            print('本轮已完成，但未发出换镜请求：' + str(error), flush=True)
    if result['本次操作通过']:
        print('扫描通过；换镜请求未发出' if handoff_failed else '通过')
    elif result.get('用户请求停止'):
        print('已按请求中止，本轮扫描未完成；' + ('两轴停止回读通过' if result['停止回读通过'] else '实际停止尚未确认，请现场核对'))
    else:
        print('失败：查看结果与日志；核对设备停止状态')
    print(f"已保存扫描照片：{result.get('实际保存照片数', 0)} / {len(rows)}")
    print('输出目录：' + str(out))
    if result.get('错误'):
        print(result['错误'])
    return 0 if result['本次操作通过'] and not handoff_failed else 1


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (Exception, KeyboardInterrupt) as e:
        print('失败：' + (str(e) or '用户中断'), file=sys.stderr)
        raise SystemExit(1)
