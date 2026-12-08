"""厂家x64 SDK的XY试走：PreOP+SDO，不启动PDO；默认预览，不采图。"""
import argparse
import ctypes as C
import importlib.util
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

BASE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('nim_reader', BASE/'电机连接检查.py')
R = importlib.util.module_from_spec(spec)
spec.loader.exec_module(R)
AXES = {'X': 1, 'Y': 2}
P = C.POINTER
H, I, D = C.c_uint, C.c_int, C.c_double
MOTION = {
    'Nim_get_workModeDisplay': (H,I,P(I),I),
    'Nim_get_posLimit': (H,I,P(D),P(D)),
    'Nim_get_currentMotorSpeed': (H,I,P(I),I),
    'Nim_power_on': (H,I,I),
    'Nim_set_profileVelocity': (H,I,D),
    'Nim_set_profileAccel': (H,I,D), 'Nim_set_profileDecel': (H,I,D),
    'Nim_moveAbsolute': (H,I,D,I,I), 'Nim_fastStop': (H,I,I),
}


def number(v):
    return type(v) in (int,float) and math.isfinite(v)


def load(path,project="六点弓字"):
    if path.stat().st_size > 65536: raise ValueError('参数文件过大')
    cfg = json.loads(path.read_text(encoding='utf-8-sig'), object_pairs_hook=R.unique)
    template = json.loads((BASE/'XY弓字试走参数.json').read_text(encoding='utf-8-sig'))
    if not isinstance(cfg,dict) or set(cfg)!=set(template): raise ValueError('参数字段缺失或多余')
    for key in ('老师已确认XY试走及Z可靠固定','SDK与NiMStudio位置数值已核对一致'):
        if type(cfg[key]) is not bool: raise ValueError(key+'须为true或false')
    if type(cfg['连接配置']) is not str or not cfg['连接配置'].strip(): raise ValueError('连接配置须为文件路径')
    cfg['连接配置'] = str((path.parent/cfg['连接配置']).resolve())
    for key in ('起点','每步增量','位置允许误差','SDK单位因子','速度','加速度','减速度','安全范围'):
        if not isinstance(cfg[key],dict) or set(cfg[key])!=set(AXES): raise ValueError(key+'须仅包含X和Y')
        for axis in AXES:
            value=cfg[key][axis]
            if key=='安全范围':
                if not isinstance(value,list) or len(value)!=2 or not all(number(v) for v in value) or not value[0]<value[1]:
                    raise ValueError(axis+'安全范围未填写或无效')
            elif not number(value) or (key=='每步增量' and value==0) or (key not in ('起点','每步增量') and value<=0):
                raise ValueError(key+'的'+axis+'未填写或无效')
    for key,low,high in [('单段超时秒',1,60),('总超时秒',5,600)]:
        if not number(cfg[key]) or not low<=cfg[key]<=high: raise ValueError(key+'超出允许范围')
    cfg['试走项目']=project
    route(cfg)
    return cfg


def route(cfg):
    x,y=cfg['起点']['X'],cfg['起点']['Y']
    dx,dy=cfg['每步增量']['X'],cfg['每步增量']['Y']
    project=cfg.get('试走项目','六点弓字')
    if project=='X单轴': points=[(x,y),(x+dx,y)];moving=['X']
    elif project=='Y单轴': points=[(x,y),(x,y+dy)];moving=['Y']
    elif project=='主站检查': points=[(x,y)];moving=[]
    elif project=='六点弓字':
        points=[(x,y),(x+dx,y),(x+2*dx,y),(x+2*dx,y+dy),(x+dx,y+dy),(x,y+dy)]
        moving=list(AXES)
    else: raise ValueError('未知试走项目')
    for axis in moving:
        if abs(cfg['每步增量'][axis]) <= 2*cfg['位置允许误差'][axis]:
            raise ValueError(axis+'步长必须大于两倍位置允许误差')
    return validate_points(cfg,points)


def validate_points(cfg,points):
    if not points: raise ValueError('路线不能为空')
    if tuple(points[0]) != tuple(cfg['起点'][a] for a in AXES):
        raise ValueError('路线首点必须等于填写起点，不自动赶往起点')
    for point in points:
        if len(point)!=2: raise ValueError('每个点必须只有X/Y')
        for axis,value in zip(AXES,point):
            lo,hi=cfg['安全范围'][axis]
            if not number(value) or not lo<value<hi: raise ValueError('本次实际路线必须严格位于确认的安全范围内')
    return points


def value(api,name,h,node,kind=D,sdo=True):
    result=kind(float('nan')) if kind is D else kind()
    args=(h,node,C.byref(result),1) if sdo else (h,node,C.byref(result))
    try:R.checked(api,name,*args)
    except RuntimeError as error:
        axis=next((a for a,n in AXES.items() if n==node),'未知轴')
        raise RuntimeError(str(error)+f'；节点{node}({axis})') from error
    if not math.isfinite(result.value): raise RuntimeError(name+'返回无效数值')
    return result.value


def run_motion(api,h,cfg,report,event,stop_requested=lambda:False,*,points=None,on_arrival=None):
    """由已有protocol在PreOP扫描、加载XY参数表和首读之后调用。"""
    points=route(cfg) if points is None else validate_points(cfg,points)
    armed=[]
    step={'阶段':'运动前核对','点':None,'轴':None}
    report.update({'实际到位点':[], '停止验证':[], '运动完成':False,
                   '控制通道':'PreOP+SDO，未启动PDO周期传输'})
    def check_stop():
        if stop_requested(): raise RuntimeError('收到停止请求，不继续试走')
    def sample(axis,require_enabled=True):
        check_stop();node=AXES[axis]
        if api.Nim_is_online(h,node)!=1: raise RuntimeError(axis+'离线')
        pos=value(api,'Nim_get_currentPosition',h,node)
        sw=value(api,'Nim_get_statusWord',h,node,C.c_ushort)
        if sw & (0x8|0x800): raise RuntimeError(axis+'故障或内部限制，状态码'+hex(sw))
        if require_enabled and sw & 0x6f != 0x27: raise RuntimeError(axis+'未确认运行使能，状态码'+hex(sw))
        lo,hi=cfg['安全范围'][axis]
        if not lo<pos<hi: raise RuntimeError(axis+'实际位置超出确认安全范围')
        return pos,sw
    def stationary_probe():
        actual={a:sample(a)[0] for a in AXES}
        if any(value(api,'Nim_get_currentMotorSpeed',h,AXES[a],I)!=0 for a in AXES):
            raise RuntimeError('预留拍摄期间轴未静止')
        return actual
    try:
        # 写入运动参数之前，先把两轴的坐标、单位、限位和静止状态全部核对完。
        for axis,node in AXES.items():
            step.update(轴=axis)
            pos,_=sample(axis,False)
            if abs(pos-cfg['起点'][axis])>cfg['位置允许误差'][axis]:
                raise RuntimeError(f"{axis}当前位置{pos:g}与计划起点{cfg['起点'][axis]:g}相差{pos-cfg['起点'][axis]:g}，超过容差{cfg['位置允许误差'][axis]:g}；请先执行定位扫描起点")
            factor=value(api,'Nim_get_unitsFactor',h,node,D,False)
            if not math.isclose(factor,cfg['SDK单位因子'][axis],rel_tol=1e-9,abs_tol=0):
                raise RuntimeError(axis+'SDK单位因子与确认值不符')
            minimum,maximum=D(float('nan')),D(float('nan'))
            R.checked(api,'Nim_get_posLimit',h,node,C.byref(minimum),C.byref(maximum))
            lo,hi=cfg['安全范围'][axis]
            if not all(math.isfinite(v) for v in (minimum.value,maximum.value)) or not minimum.value<=lo<hi<=maximum.value:
                raise RuntimeError(axis+'确认范围不在SDK位置限制内，不修改设备限位')
            if value(api,'Nim_get_currentMotorSpeed',h,node,I)!=0: raise RuntimeError(axis+'尚未静止')
            if value(api,'Nim_get_workModeDisplay',h,node,I)!=1:
                raise RuntimeError(axis+'需先在原厂软件确认轮廓位置模式，本程序不脱机改模式')
        # 厂家手册3.2.3/3.2.4：OP启动PDO；3.8.1及3.5：bSDO=1直接控制。
        # 本入口全程SDO，不需要PDO配置或OP，也不吞掉OP错误后继续。
        report['主站检查通过']=True
        event({'事件':'XY主站PreOP及SDO检查通过','扫描范围':[1,2],'控制通道':'SDO'})
        check_stop()
        if cfg.get('试走项目')=='主站检查': return
        for axis,node in AXES.items():
            step.update(阶段='写入轮廓参数和使能',轴=axis)
            armed.append(axis)  # 任何写入尝试之后，退出都尝试快速停止。
            for name,key in [('Nim_set_profileVelocity','速度'),('Nim_set_profileAccel','加速度'),('Nim_set_profileDecel','减速度')]:
                R.checked(api,name,h,node,cfg[key][axis])
            R.checked(api,'Nim_power_on',h,node,1)
            deadline=time.monotonic()+cfg['单段超时秒']
            while True:
                check_stop()
                sw=value(api,'Nim_get_statusWord',h,node,C.c_ushort)
                if sw & (0x8|0x800): raise RuntimeError(axis+'使能期间故障或内部限制')
                if sw & 0x6f == 0x27: break
                if time.monotonic()>=deadline: raise RuntimeError(axis+'使能超时')
                time.sleep(.05)
            if value(api,'Nim_get_workModeDisplay',h,node,I)!=1: raise RuntimeError(axis+'未确认轮廓位置模式')
        expected=dict(cfg['起点'])
        for index,point in enumerate(points,1):
            step.update(阶段='点位核对',点=index,目标=dict(zip(AXES,point)))
            for axis,target in zip(AXES,point):
                if target==expected[axis]: continue
                for other in AXES:
                    pos,_=sample(other)
                    if abs(pos-expected[other])>cfg['位置允许误差'][other]:
                        raise RuntimeError(other+'位置偏离上一确认点')
                step.update(阶段='移动和到位回读',轴=axis)
                check_stop();event({'事件':'准备移动','点':index,'轴':axis,'目标':target})
                report['到位等待末次回读']=None;report['到位等待最近回读']=[]
                R.checked(api,'Nim_moveAbsolute',h,AXES[axis],target,0,1)
                started=time.monotonic();deadline=started+cfg['单段超时秒'];stable=0
                while True:
                    if time.monotonic()>=deadline:
                        last=report['到位等待末次回读']
                        detail=(f"；快停前末次回读位置{last['位置原数值']:g}，距目标{last['位置误差']:g}，状态{last['状态原码']}，到位标志{last['到位标志']}，转速{last['当前转速rpm']}rpm" if last else '；本段尚无完整位置/状态/转速回读')
                        raise RuntimeError(axis+'到位超时'+detail)
                    pos,sw=sample(axis)
                    for other in AXES:
                        if other!=axis:
                            other_pos,_=sample(other)
                            if abs(other_pos-expected[other])>cfg['位置允许误差'][other]: raise RuntimeError(other+'静止轴漂移')
                    speed=value(api,'Nim_get_currentMotorSpeed',h,AXES[axis],I)
                    within=abs(pos-target)<=cfg['位置允许误差'][axis]
                    stable=stable+1 if within and sw & 0x400 and speed==0 else 0
                    # These SDK reads are sequential. Keep the sample before fastStop separately from stop results.
                    row={'点':index,'轴':axis,'节点':AXES[axis],'目标':target,'位置原数值':pos,'位置误差':pos-target,
                         '允许误差':cfg['位置允许误差'][axis],'位置在容差内':within,'状态原码':f'0x{sw:04X}',
                         '到位标志':bool(sw & 0x400),'当前转速rpm':speed,'连续满足次数':stable,'所需连续次数':3,
                         '时间':R.now(),'命令返回后秒':round(time.monotonic()-started,3),'阶段':'快停前等待到位的完整回读'}
                    report['到位等待末次回读']=row
                    report['到位等待最近回读'].append(row)
                    del report['到位等待最近回读'][:-8]
                    if stable>=3: break
                    time.sleep(.05)
                expected[axis]=target
            step.update(阶段='整点到位回读',轴=None)
            actual={axis:sample(axis)[0] for axis in AXES}
            if any(abs(actual[a]-expected[a])>cfg['位置允许误差'][a] for a in AXES):
                raise RuntimeError('整点回读偏离目标')
            row={'事件':'已回读到位','点':index,'目标':dict(zip(AXES,point)),'实际':actual}
            report['实际到位点'].append(row);event(row)
            if on_arrival is not None:
                step.update(阶段='到位后预留拍摄',轴=None)
                on_arrival(index,dict(zip(AXES,point)),actual,stationary_probe)
        report['运动完成']=True
    except (RuntimeError,ValueError,OSError) as error:
        report['运动完成']=False
        report['失败动作']=dict(step,已回读到位点数=len(report['实际到位点']),错误=str(error))
        try:event({'事件':'动作失败',**report['失败动作'],'到位等待末次回读':report.get('到位等待末次回读'),'到位等待最近回读':report.get('到位等待最近回读',[])})
        except OSError as log_error:report.setdefault('记录错误',[]).append(str(log_error))
        raise
    finally:
        stop_axes(api,h,cfg,armed,report,event)


def stop_axes(api,h,cfg,armed,report,event):
    # ponytail: SDK若阻塞，软件停止也可能阻塞；父进程看门狗只能结束进程，现场须备硬件停止。
    for axis in armed:
        node=AXES[axis]
        try:
            R.checked(api,'Nim_fastStop',h,node,1)
            deadline=time.monotonic()+min(3,cfg['单段超时秒']);stable=0;last=None
            while time.monotonic()<deadline:
                pos=value(api,'Nim_get_currentPosition',h,node)
                speed=value(api,'Nim_get_currentMotorSpeed',h,node,I)
                stable=stable+1 if speed==0 and last is not None and abs(pos-last)<=cfg['位置允许误差'][axis] else 0
                if stable>=3: break
                last=pos;time.sleep(.05)
            if stable<3: raise RuntimeError('实际静止未确认')
            row={'轴':axis,'快速停止返回及回读静止':True,'停止后位置原数值':pos,'当前转速rpm':speed}
        except Exception as error:
            row={'轴':axis,'快速停止返回及回读静止':False,'错误':str(error)}
            report['运动完成']=False
        report['停止验证'].append(row)
        try: event({'事件':'停止验证',**row})
        except OSError as error:
            report.setdefault('记录错误',[]).append(str(error));report['运动完成']=False


def bind_and_run(cfg,conn,out,stop,*,points=None,on_arrival=None,action=None):
    root=Path(conn['SDK目录'])
    def event(row):
        with (out/'逐步记录.jsonl').open('a',encoding='utf-8') as f:
            f.write(json.dumps(dict(时间=R.now(),**row),ensure_ascii=False,allow_nan=False)+'\n')
    with os.add_dll_directory(str(root)):
        old=Path.cwd()
        try:
            os.chdir(root);api=C.CDLL(str(root/'NimServoSDK.dll'))
            log_flags=api.Nim_setLogFlags;log_flags.argtypes=(I,);log_flags.restype=None
            log_flags(1)  # 厂家控制台日志由父进程保存至SDK进程输出.txt。
            for name,args in (R.SIGNATURES|MOTION).items():
                fn=getattr(api,name);fn.argtypes=args;fn.restype=None if name=='Nim_clean' else I
            return R.protocol(api,conn,lambda a,h,c,r:(action or run_motion)(a,h,cfg,r,event,stop.exists,points=points,on_arrival=on_arrival),scan_range=(1,2))
        finally: os.chdir(old)


def supervise(cfg,conn,out,*,worker_script=None):
    snapshot=out/'运行参数快照.json'
    snapshot.write_text(json.dumps({'试走':cfg,'连接':conn},ensure_ascii=False,allow_nan=False),encoding='utf-8')
    stop=out/'停止请求.flag'
    cmd=[sys.executable,'-I','-B','-X','utf8',str(Path(worker_script or __file__).resolve()),'--工作目录',str(out)]
    # 不吞掉SDK进程崩溃信息，也不无限等待可能阻塞的DLL。
    with (out/'SDK进程输出.txt').open('w',encoding='utf-8') as log:
        child=subprocess.Popen(cmd,stdout=log,stderr=subprocess.STDOUT)
        reason=None
        try:
            child.wait(timeout=cfg['总超时秒'])
        except (KeyboardInterrupt,subprocess.TimeoutExpired) as error:
            reason='用户请求停止' if isinstance(error,KeyboardInterrupt) else '总超时'
            stop.write_text(reason,encoding='utf-8')
            try: child.wait(timeout=8)
            except (subprocess.TimeoutExpired,KeyboardInterrupt):
                child.kill();child.wait(timeout=5)
                raise RuntimeError(reason+'；SDK进程已结束，实际电机停止和串口清理未确认，请现场执行硬件停止并核对')
    result=out/'SDK结果.json'
    if child.returncode!=0 or not result.is_file(): raise RuntimeError('SDK进程失败，实际停止未确认；查看SDK进程输出.txt并现场核对')
    r=json.loads(result.read_text(encoding='utf-8'))
    if reason: r.update({'错误':reason,'运动完成':False})
    return r


def main():
    parser=argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument('--执行XY试走',action='store_true');mode.add_argument('--自检',action='store_true')
    mode.add_argument('--工作目录',type=Path,help=argparse.SUPPRESS)
    parser.add_argument('--参数',type=Path,default=BASE/'XY弓字试走参数.json')
    parser.add_argument('--已与老师确认',action='store_true')
    parser.add_argument('--试走项目',choices=['X单轴','Y单轴','六点弓字','主站检查'],default='六点弓字')
    args=parser.parse_args()
    if args.自检:
        import runpy
        runpy.run_path(str(BASE/'XY弓字试走自检.py'),run_name='__main__');return 0
    if args.工作目录:
        out=args.工作目录.resolve()
        snap=json.loads((out/'运行参数快照.json').read_text(encoding='utf-8'))
        cfg,conn=snap['试走'],snap['连接']
        if not(cfg['老师已确认XY试走及Z可靠固定'] and cfg['SDK与NiMStudio位置数值已核对一致'] and conn['老师已确认厂家初始化']):
            raise ValueError('缺少现场确认，拒绝调用SDK')
        r=bind_and_run(cfg,conn,out,out/'停止请求.flag')
        (out/'SDK结果.json').write_text(json.dumps(r,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
        return 0
    out=BASE.parent/'现场记录'/'XY弓字试走'/('真机' if args.执行XY试走 else '离线预览')/R.datetime.now(R.TZ).strftime('%Y%m%d_%H%M%S_%f')
    out.mkdir(parents=True,exist_ok=False)
    r={'时间':R.now(),'模式':'真机XY试走' if args.执行XY试走 else '离线预览','真实运动已验证':False}
    try:
        cfg=load(args.参数.resolve(),args.试走项目);r['参数']=cfg;r['路线']=route(cfg)
        if not args.执行XY试走:
            r['结论']='仅路线预览，未加载SDK、未连接设备'
        else:
            conn=R.load_config(Path(cfg['连接配置']));conn['读取轴']=['X','Y']
            if not(args.已与老师确认 and cfg['老师已确认XY试走及Z可靠固定'] and cfg['SDK与NiMStudio位置数值已核对一致'] and conn['老师已确认厂家初始化']):
                raise ValueError('现场初始化、位置数值对应、XY及Z固定安全条件未确认，不连接设备')
            r['预检']=R.preflight(conn)
            if not all(row['通过'] for row in r['预检']): raise ValueError('连接预检未通过')
            r.update(supervise(cfg,conn,out))
            success=bool(r.get('全部读取成功') and r.get('运动完成') and not r.get('记录错误') and len(r.get('实际到位点',[]))==len(route(cfg)) and len(r.get('停止验证',[]))==2 and all(v['快速停止返回及回读静止'] for v in r['停止验证']))
            r['真实运动已验证']=success
            if cfg['试走项目']=='主站检查':
                passed=bool(r.get('全部读取成功') and r.get('主站检查通过'))
                r['本次检查通过']=passed
                r['结论']='XY的PreOP及SDO检查通过，未发使能或运动命令' if passed else 'XY的PreOP及SDO检查失败，未进入运动阶段'
            else:
                r['本次检查通过']=success
                r['结论']='所选路线实际到位及停止回读通过，待现场复核' if success else '试走失败，现场核对停止和错误记录'
    except (OSError,ValueError,RuntimeError,KeyError,TypeError) as error:
        r.update({'结论':'失败','错误':str(error)})
    (out/'试走结果.json').write_text(json.dumps(r,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
    print(r['结论']);print(r.get('错误',''));print('记录目录：'+str(out))
    return 1 if r['结论']=='失败' or (args.执行XY试走 and not r.get('本次检查通过')) else 0


if __name__=='__main__': raise SystemExit(main())
