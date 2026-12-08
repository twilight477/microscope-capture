"""Persistent x64 SDK session. SDK calls run on one thread; GUI never loads vendor DLLs."""
import copy
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, replace
import ctypes as C
import importlib.util
import json
import math
import os
from pathlib import Path
from queue import Queue, Empty
import sys
from threading import Event, Thread
import time
from uuid import uuid4

from .autofocus import predict_seed
from .autofocus_site import SiteFocus, focus_setup, run_site, scan_focus_setup
from .roi_route import checked_box, geometry, plan_roi_points, precision_routes, precision_views
from .runtime import ROOT
from .store import write_json
from .turret import Turret, interval as turret_interval, plan_turret_move

WIRE='YIXING64 '
SOURCE=ROOT/'显微镜自动化资料'/'连接检查程序'
POINT='逐点停稳'
CONTINUOUS='连续走列'
ROUGH='连续走列同步抽帧（粗扫测试）'
TOLERANCE={'X':10,'Y':10}
Z_OPS=('z_jog','z_goto')
FOCUS_OPS=('focus_prepare','focus_site')
R_OPS=('r_info','r_confirm_slot','r_switch','r_clear','r_revoke_motion')
HOME_REVIEW_SECONDS=60
R_DI_SIGNATURE=(C.c_uint,C.c_int,C.POINTER(C.c_uint),C.c_int)
Z_TOLERANCE=10
Z_ACCEL=25000
ROI_FOCUS_OFFSET=1500


@dataclass(frozen=True)
class BottomLimit:
    di_bit: int
    active_high: bool
    position_z: float

    def near(self, position):
        return abs(position-self.position_z)<=Z_TOLERANCE


def engine(*, allow_homing=True):
    spec=importlib.util.spec_from_file_location('nim_full',SOURCE/'XY完整扫描.py')
    s=importlib.util.module_from_spec(spec);spec.loader.exec_module(s)
    spec=importlib.util.spec_from_file_location('nim_continuous',SOURCE/'连续弓字试走副本'/'XY连续弓字试走.py')
    continuous=importlib.util.module_from_spec(spec);spec.loader.exec_module(continuous)
    continuous.M=s.M;continuous.R=s.R
    s.continuous=continuous
    s.homing=None
    if allow_homing:
        if getattr(sys,'frozen',False):
            import yixing_homing_frozen as homing  # Staged by the two-EXE build.
        else:
            spec=importlib.util.spec_from_file_location('nim_homing',SOURCE/'三轴回零清零.py')
            homing=importlib.util.module_from_spec(spec);spec.loader.exec_module(homing)
        homing.R=s.R
        s.homing=homing
    return s


def scan_engine(s, mode):
    if mode == POINT:
        return s
    if mode in (CONTINUOUS,ROUGH):
        return s.continuous
    raise ValueError('走位方式无效')


def ports():
    """Windows exposes enumerated COM ports; no pyserial dependency or probe."""
    import winreg
    found=[]
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,r'HARDWARE\DEVICEMAP\SERIALCOMM') as key:
            for i in range(winreg.QueryInfoKey(key)[1]):
                value=winreg.EnumValue(key,i)[1]
                if isinstance(value,str) and value.upper().startswith('COM'): found.append(value.upper())
    except FileNotFoundError: pass
    return sorted(set(found),key=lambda s:int(s[3:]) if s[3:].isdigit() else 99999)


def validate_request(request,s):
    if not isinstance(request,dict) or type(request.get('id')) is not int or not 0<=request['id']<2**31:
        raise ValueError('无效请求编号')
    if request.get('op') not in ('connect','read','jog','goto','origin','scan','home_read','home','full_cycle','stop','disconnect','camera_reply','cycle_continue',*Z_OPS,*FOCUS_OPS,*R_OPS):
        raise ValueError('未知操作')
    if request['op'] in ('home','home_read','full_cycle',*Z_OPS,*FOCUS_OPS,'r_switch') and getattr(s,'homing',None) is None:
        raise ValueError('本版 Z/R 只读，未启用回零')
    if request['op'] in ('r_confirm_slot','r_switch'):
        if type(request.get('slot')) is not int or not 0<=request['slot']<4:
            raise ValueError('物镜孔位须为 0 至 3')
        for key in ('auto_lower_z','cross_turn_confirmed','motion_confirmed','physically_confirmed','reanchor'):
            if key in request and type(request[key]) is not bool:
                raise ValueError(key+' 须为布尔值')
    if request['op']=='jog':
        if request.get('axis') not in ('X','Y') or type(request.get('direction')) is not int or request['direction'] not in (-1,1):
            raise ValueError('仅允许XY手动移动')
        if not s.M.number(request.get('step')) or not 0<request['step']<=100000: raise ValueError('手动步距须为1至100000以内正数')
    if request['op']=='home_read':
        axes=request.get('axes',['Z','X','Y'])
        if not isinstance(axes,list) or not axes or any(a not in s.homing.AXES for a in axes):
            raise ValueError('回零只读轴须从 Z、X、Y 选择')
    if request['op']=='home':
        home_cfg=s.homing.validate_home_config(request.get('home'))
        if not home_cfg['已确认限位开关与防撞安全']:
            raise ValueError('请先勾选确认限位开关与防撞安全')
        save_dir=request.get('保存目录','')
        if not isinstance(save_dir,str) or not save_dir.strip() or '\0' in save_dir:
            raise ValueError('回零保存目录无效')
    if request['op']=='full_cycle':
        s.homing.cycle_config(request.get('cycle'))
        home=s.homing.validate_home_config(request.get('home'))
        if (not home['已确认限位开关与防撞安全'] or home['回零轴']!=['Z','X','Y']
                or any(home['回零后清零偏移'].values()) or home['回零到位容差']!=10):
            raise ValueError('完整流程须确认现场防撞安全及三轴回零，清零偏移0、容差10')
    return request


def validate_scan(s,c,folder):
    xs=c.get('X起止') if isinstance(c,dict) else None
    if (isinstance(xs,list) and len(xs)==2 and all(s.M.number(x) for x in xs)
            and xs[0]==xs[1] and c.get('扫描快轴')=='Y'):
        # The protected validator expects a rectangle. Its planners accept one column.
        checked=s.validate_config(dict(c,X起止=[xs[0],math.nextafter(xs[0],0 if xs[0] else 1)]),folder)
        checked['X起止']=xs.copy()
        return checked
    return s.validate_config(c,folder)


def prepare_scan(s,c,mode):
    planner=scan_engine(s,mode)
    if mode in (CONTINUOUS,ROUGH) and c['每点预留拍摄秒']!=0:
        raise ValueError('连续走位预留秒必须为0')
    if mode==ROUGH and c.get('扫描快轴')!='Y':
        raise ValueError('粗扫抽帧只支持沿 Y 走列，请先核对路线和安全范围')
    return planner.prepare(c)


def motion_config(request,s,*,roi_points=None):
    c=validate_scan(s,request['scan'],SOURCE)
    if not c['已确认全扫描范围及Z固定安全']: raise ValueError('请先确认本次XY工作范围及Z可靠固定')
    if roi_points is not None:
        cfg=s.M.load(Path(c['运动参数文件']),'主站检查')
        cfg.update(起点=dict(zip('XY',roi_points[0])),安全范围=c['全扫描安全范围'],
                   总超时秒=c['总超时秒'],试走项目='ROI 接扫')
        points=s.M.validate_points(cfg,roi_points)
        rows=[{'顺序':i,'行':i,'列':1,'预留照片名':f'ROI_{i:06d}.png','目标X':x,'目标Y':y}
              for i,(x,y) in enumerate(points,1)]
    elif request.get('op')=='goto':
        target=request.get('target_xy')
        if not isinstance(target,dict) or set(target)!=set('XY') or not all(s.M.number(v) for v in target.values()):
            raise ValueError('请输入有效的 X/Y 目标坐标')
        cfg=s.M.load(Path(c['运动参数文件']),'主站检查')
        cfg.update(起点=target.copy(),安全范围=c['全扫描安全范围'],总超时秒=c['总超时秒'])
        rows=[]
        points=s.M.validate_points(cfg,[(target['X'],target['Y'])])
    else:
        cfg,rows,points=prepare_scan(s,c,request.get('走位方式',POINT))
    if cfg['位置允许误差']!=TOLERANCE:
        raise ValueError('平台要求到位容差 X=10 / Y=10，请核对运动参数文件')
    for key,upper in [('速度',100000),('加速度',125000),('减速度',125000)]:
        v=request.get(key)
        if not s.M.number(v) or not 0<v<=upper: raise ValueError(key+'超出已限定设置范围')
        cfg[key]={'X':v,'Y':v}
    cfg['老师已确认XY试走及Z可靠固定']=True
    return cfg,c,rows,points


def bottom_settings(bottom):
    if (not isinstance(bottom,dict) or type(bottom.get('di_bit')) is not int
            or not 0<=bottom['di_bit']<32 or type(bottom.get('active_high')) is not bool):
        raise ValueError('自动接扫须配置现场核对的 Z 最底位限位输入位号和有效电平')
    position=bottom.get('position_z',0)
    if type(position) not in (int,float) or not math.isfinite(position):
        raise ValueError('Z 最底位 position_z 须为本次坐标系里的实测数值')
    return BottomLimit(bottom['di_bit'],bottom['active_high'],position)


def followup_settings(data, current_scan, image_size):
    if not isinstance(data,dict):
        raise ValueError('自动接扫须提供 10× 对焦及标定配置')
    profile,_=scan_focus_setup(data.get('profile'),objective='10×')
    bottom=bottom_settings(data.get('bottom_limit'))
    scan=dict(current_scan,每点预留拍摄秒=0)
    parser=precision_views if data.get('whole_roi') is True else geometry
    return scan,profile,parser(data.get('geometry'),image_size),bottom


def validate_handoff_z(turret, origin, target, profile, bottom):
    lower=bottom.position_z-Z_TOLERANCE
    upper=bottom.position_z+Z_TOLERANCE
    clearance=turret.clearance
    if not clearance[0]<=lower<upper<=clearance[1]:
        raise ValueError(f'实测 Z 底位 {bottom.position_z:g} 及停稳误差超出换镜安全区 {clearance}，请核对两者的零点')
    if (origin is None or target is None or not origin[0]<lower<upper<origin[1]
            or not target[0]<=profile.outer[0]<lower<upper<profile.outer[1]<=target[1]
            or profile.search[1]>=lower):
        raise ValueError('两档物镜的 Z 安全范围须覆盖本次底位；10× 对焦范围须在底位上方')


def roi_scan_ready_for_switch(report, planned):
    return (planned>0 and report.get('停止回读已验证') is True
            and report.get('完成走位核对点数')==planned
            and report['ROI空白跳过数']+report['ROI正式照片数']+report['ROI待复核保存数']==planned
            and report['实际保存照片数']==report['ROI正式照片数']+report['ROI待复核保存数'])


def segment_seconds(distance, speed, acceleration, deceleration, floor=15):
    return max(floor, math.ceil(1.35 * (distance/speed + speed/acceleration + speed/deceleration) + 5))


def route_timeout(cfg, points):
    return max((segment_seconds(abs(last[i]-first[i]),cfg['速度'][axis],cfg['加速度'][axis],
                                cfg['减速度'][axis],cfg['单段超时秒'])
                for first,last in zip(points,points[1:]) for i,axis in enumerate('XY') if first[i]!=last[i]),
               default=cfg['单段超时秒'])


def verify_origin(api,handle,cfg,report,event,requested,m,*,purpose='扫描起点',stay=False):
    target=cfg['起点'];tol=cfg['位置允许误差']
    verified='定位目标已验证' if purpose=='指定位置' else '定位起点已验证'
    report.update(定位目标=target,定位容差=tol,停止验证=[],
                  定位采用速度=cfg['速度'],定位采用加速度=cfg['加速度'],定位采用减速度=cfg['减速度'])
    report[verified]=False
    try:
        if requested():raise RuntimeError('收到停止或断开请求，不开始定位')
        current={a:m.value(api,'Nim_get_currentPosition',handle,m.AXES[a]) for a in 'XY'}
        route=[tuple(current.values())]
        if abs(current['X']-target['X'])>tol['X']:
            route.append((target['X'],current['Y']))
        if abs(current['Y']-target['Y'])>tol['Y']:
            route.append((route[-1][0],target['Y']))
        if stay and len(route)!=1:
            raise RuntimeError('原地试拍前 XY 位置已变化，请停稳后重试')
        working=dict(cfg,起点=current,试走项目='主站检查' if len(route)==1 else '定位扫描起点')
        report.update(定位路线=route,定位前实际=current,无需移动=len(route)==1)
        m.validate_points(cfg,[(target['X'],target['Y'])])
        m.validate_points(working,route)
        working['单段超时秒']=route_timeout(working,route)
        report['单段超时秒']=working['单段超时秒']
        m.run_motion(api,handle,working,report,event,requested,points=route)
        if len(route)>1 and (not report['运动完成'] or not xy_stopped(report['停止验证'])):
            raise RuntimeError('XY定位停止未验证')
        for sample in range(3):
            actual={}
            for axis,node in m.AXES.items():
                if requested():raise RuntimeError('定位静止核对中收到停止或断开请求')
                if api.Nim_is_online(handle,node)!=1:raise RuntimeError(axis+'定位后离线')
                pos=m.value(api,'Nim_get_currentPosition',handle,node)
                status=m.value(api,'Nim_get_statusWord',handle,node,C.c_ushort)
                speed=m.value(api,'Nim_get_currentMotorSpeed',handle,node,m.I)
                low,high=cfg['安全范围'][axis]
                if not low<pos<high or status&(0x8|0x800) or speed!=0 or abs(pos-target[axis])>tol[axis]:
                    raise RuntimeError(f'{axis}未在{purpose}容差内稳定静止')
                actual[axis]=pos
            report['定位静止连续回读次数']=sample+1
            if sample<2:time.sleep(.05)
        report['定位后实际']=actual
        event({'事件':'定位目标核对完成' if purpose=='指定位置' else '定位起点核对完成',
               '目标':target,'实际':actual,'无需移动':len(route)==1})
        if requested():raise RuntimeError('定位核对完成时收到停止或断开请求')
        if report.get('记录错误'):raise RuntimeError('定位记录写入失败')
        report[verified]=True
    except (RuntimeError,ValueError,OSError,KeyError,TypeError) as exc:
        report['错误']=str(exc)
        if xy_stopped(report['停止验证']):
            report['定位移动后停止验证']=report['停止验证']
            report['停止验证']=[]
        checked={row['轴'] for row in report['停止验证']}
        m.stop_axes(api,handle,cfg,[axis for axis in 'XY' if axis not in checked],report,event)
        raise


def xy_stopped(rows):
    return {row['轴'] for row in rows}=={'X','Y'} and all(row['快速停止返回及回读静止'] for row in rows)


def z_motion_config(request, approved_range=...):
    if request.get('已确认Z防撞安全') is not True:
        raise ValueError('请单独确认 4× 调 Z 路径和物镜防撞安全')
    if approved_range is ...:
        # The existing UI only validates its form; the session supplies the safety range.
        approved_range=turret_interval(request.get('Z范围'),'手动 Z 范围')
    if approved_range is None:
        raise ValueError('当前物镜未核准手动 Z 范围')
    low,high=turret_interval(request.get('Z范围',approved_range),'手动 Z 范围')
    if not approved_range[0]<=low<high<=approved_range[1]:
        raise ValueError('手动 Z 范围超出当前物镜核准范围')
    velocity=request.get('速度')
    if type(velocity) not in (int,float) or not 1<=velocity<=50000:
        raise ValueError('Z 速度须为 1 至 50000')
    if request['op']=='z_jog':
        direction,step=request.get('direction'),request.get('step')
        if type(direction) is not int or direction not in (-1,1) or type(step) not in (int,float) or not 1<=step<=5000:
            raise ValueError('Z 点动方向和步距无效，步距须为 1 至 5000')
    else:
        target=request.get('target')
        if type(target) not in (int,float) or not low<target<=0 or target>=high:
            raise ValueError('目标 Z 超出当前物镜允许区间或实测最低位 0')
    save_dir=request.get('保存目录')
    if not isinstance(save_dir,str) or not save_dir.strip() or '\0' in save_dir:
        raise ValueError('请填写有效的 Z 调焦保存目录')
    return [low,high],velocity,Path(save_dir)


def stop_manual_axes(api,handle,s,axes,*,z_tolerance=Z_TOLERANCE,r_tolerance=1,restore_axes=()):
    """Send every stop before any readback. Only existing homing axes may restore mode."""
    m=s.M;rows=[]
    for axis in axes:
        node=s.R.AXES[axis]
        row={'轴':axis,'节点':node,'快速停止返回及回读静止':False,'已恢复位置模式1':False}
        try:m.R.checked(api,'Nim_fastStop',handle,node,1)
        except (RuntimeError,ValueError,OSError) as exc:row['错误']=str(exc)
        rows.append(row)
    for row in rows:
        axis,node=row['轴'],row['节点']
        tolerance={'Z':z_tolerance,'R':r_tolerance}.get(axis,TOLERANCE.get(axis,10))
        deadline=time.monotonic()+3
        stable=[]
        try:
            while time.monotonic()<deadline:
                if api.Nim_is_online(handle,node)!=1:raise RuntimeError(axis+'轴离线，停止未确认')
                pos=m.value(api,'Nim_get_currentPosition',handle,node)
                rpm=m.value(api,'Nim_get_currentMotorSpeed',handle,node,m.I)
                if rpm!=0 or (stable and max(abs(pos-v) for v in stable)>tolerance):
                    stable.clear()
                if rpm==0:stable.append(pos)
                if len(stable)>=3:break
                time.sleep(.05)
            if len(stable)<3:raise RuntimeError(axis+'轴实际静止未确认')
            mode=m.value(api,'Nim_get_workModeDisplay',handle,node,m.I)
            row.update(快速停止返回及回读静止='错误' not in row,停止后位置原数值=pos,
                       当前转速rpm=rpm,最终工作模式=mode,已恢复位置模式1=mode==1)
            if mode!=1 and axis in restore_axes and '错误' not in row:
                restored={}
                result=s.homing.stop_and_restore_axes(api,handle,(axis,),tolerance,restored,
                                                      lambda row:None,skip_faststop=(axis,))[0]
                row.update(result)
                mode=1 if row['已恢复位置模式1'] else mode
            if mode!=1:row.setdefault('错误',f'{axis}轴当前模式为 {mode}，需现场核对位置模式 1')
        except (RuntimeError,ValueError,OSError) as exc:row.setdefault('错误',str(exc))
    return rows


def run_manual_z(api,handle,s,request,limits,velocity,report,requested,event):
    m=s.M;node=s.homing.AXES['Z']
    def check_stop():
        if requested():raise RuntimeError('Z 调焦收到停止或断开请求')

    try:
        check_stop()
        # A set internal-limit bit alone cannot identify a safe release direction.
        position,_,rpm=s.homing.axis_sample(api,handle,'Z',limits)
        target=request['target'] if request['op']=='z_goto' else position+request['direction']*request['step']
        report.update(定位前实际Z=position,目标Z=target,无需移动=abs(target-position)<=Z_TOLERANCE)
        if position>Z_TOLERANCE or not limits[0]<target<limits[1] or target>0:
            raise ValueError('当前 Z 或目标 Z 超出已核对的调焦行程，最低目标为 0')
        if rpm!=0 or m.value(api,'Nim_get_workModeDisplay',handle,node,m.I)!=1:
            raise RuntimeError('Z 必须在位置模式 1 静止后才能调焦')
        s.homing.verify_limits(api,handle,'Z',limits,target)
        event({'事件':'Z目标与设备范围核对通过','位置':position,'目标':target,'速度':velocity})
        if not report['无需移动']:
            for name,value in (('Nim_set_profileVelocity',velocity),('Nim_set_profileAccel',Z_ACCEL),('Nim_set_profileDecel',Z_ACCEL)):
                check_stop();m.R.checked(api,name,handle,node,value)
            check_stop()
            # An enable can change the actual Z height even if the subsequent target is never sent.
            report['已尝试移动']=True
            m.R.checked(api,'Nim_power_on',handle,node,1)
            s.homing._wait_power_state(api,handle,node,'Z',True,3,check_stop)
            time.sleep(.2)
            check_stop()
            actual,status,rpm=s.homing.axis_sample(api,handle,'Z',limits)
            if rpm!=0 or abs(actual-position)>Z_TOLERANCE or status&0x6f!=0x27 or m.value(api,'Nim_get_workModeDisplay',handle,node,m.I)!=1:
                raise RuntimeError('Z 使能后位置、静止或模式核对失败')
            check_stop()
            m.R.checked(api,'Nim_moveAbsolute',handle,node,target,0,1)
        timeout=min(7200,segment_seconds(abs(target-position),velocity,Z_ACCEL,Z_ACCEL))
        report['单段超时秒']=timeout
        deadline=time.monotonic()+timeout
        hits=0
        while time.monotonic()<deadline:
            check_stop()
            actual,status,rpm=s.homing.axis_sample(api,handle,'Z',limits)
            if not report['无需移动'] and status&0x6f!=0x27:
                raise RuntimeError('Z 调焦过程中失能')
            arrived=report['无需移动'] or bool(status&0x400)
            hits=hits+1 if abs(actual-target)<=Z_TOLERANCE and rpm==0 and arrived else 0
            if hits==3:
                report['到位连续次数']=hits
                break
            time.sleep(.05)
        else:raise RuntimeError('Z 到位超时')
    except (RuntimeError,ValueError,OSError) as exc:
        report['错误']=str(exc)
    finally:
        report['停止验证']=stop_manual_axes(api,handle,s,('Z',))
    stop=report['停止验证'][0]
    report['停止回读已验证']=stop['快速停止返回及回读静止'] and stop['已恢复位置模式1']
    if not report['停止回读已验证']:
        report.setdefault('错误',stop.get('错误','Z 停止未确认'))
    try:
        if not report.get('错误'):
            check_stop()
            actual,_,rpm=s.homing.axis_sample(api,handle,'Z',limits)
            if rpm!=0 or abs(actual-target)>Z_TOLERANCE:
                raise RuntimeError('Z 停止后最终位置或转速超出容差')
            report['定位后实际Z']=actual
    except (RuntimeError,ValueError,OSError) as exc:
        report.setdefault('错误',str(exc))
    report['Z目标已验证']=not report.get('错误') and report['停止回读已验证']


def axis_limits(api, handle, s, axis):
    node = s.R.AXES[axis]
    lower, upper = C.c_double(float('nan')), C.c_double(float('nan'))
    s.R.checked(api, 'Nim_get_posLimit', handle, node, C.byref(lower), C.byref(upper))
    return turret_interval((lower.value, upper.value), axis+' 驱动限位')


def read_r_info(api, handle, s):
    node = s.R.AXES['R']
    result = dict(online=api.Nim_is_online(handle, node) == 1, errors={})
    readers = dict(position=('Nim_get_currentPosition', C.c_double, True),
                   status_word=('Nim_get_statusWord', C.c_ushort, True),
                   rpm=('Nim_get_currentMotorSpeed', C.c_int, True),
                   mode=('Nim_get_workModeDisplay', C.c_int, True),
                   di=('Nim_get_DIs', C.c_uint, True),
                   units=('Nim_get_unitsFactor', C.c_double, False),
                   velocity=('Nim_get_profileVelocity', C.c_double, False),
                   accel=('Nim_get_profileAccel', C.c_double, False),
                   decel=('Nim_get_profileDecel', C.c_double, False))
    for key, (name, kind, sdo) in readers.items():
        result[key] = None
        if result['online']:
            try:
                result[key] = s.M.value(api, name, handle, node, kind, sdo)
            except (AttributeError, RuntimeError, ValueError, OSError) as exc:
                result['errors'][key] = str(exc)
    result['limits'] = None
    if result['online']:
        try:
            result['limits'] = axis_limits(api, handle, s, 'R')
        except (AttributeError, RuntimeError, ValueError, OSError) as exc:
            result['errors']['limits'] = str(exc)
    return result


def turret_pose(api, handle, s, axis, *, allow_limit=False):
    node = s.R.AXES[axis]
    if api.Nim_is_online(handle, node) != 1:
        raise RuntimeError(axis+' 轴离线')
    value = s.M.value
    position = value(api, 'Nim_get_currentPosition', handle, node)
    status = value(api, 'Nim_get_statusWord', handle, node, C.c_ushort)
    mode = value(api, 'Nim_get_workModeDisplay', handle, node, C.c_int)
    rpm = value(api, 'Nim_get_currentMotorSpeed', handle, node, C.c_int)
    if status & (0x8 if allow_limit else 0x808) or mode != 1:
        raise RuntimeError(axis+' 轴有故障、限位触发或未处于位置模式 1')
    return position, status, rpm


def settled_axis(read, check, tolerance, *, target=None, arrival=None, window=None, timeout=.65, powered=False):
    stable = []
    deadline = time.monotonic()+timeout
    while time.monotonic() < deadline:
        check()
        position, status, rpm = read()
        if powered and status & 0x6f != 0x27:
            raise RuntimeError('换镜过程中轴已失能')
        if window is not None and not window[0] < position < window[1]:
            raise RuntimeError('换镜轴超出核准区间')
        arrived = target is None or (abs(position-target) <= (arrival or tolerance) and status & 0x400)
        if rpm == 0 and arrived:
            if stable and max(abs(position-v) for v in stable) > tolerance:
                stable.clear()
            stable.append(position)
            if len(stable) == 3:
                return position
        else:
            stable.clear()
        time.sleep(.05)
    raise RuntimeError('换镜轴到位或连续停稳未确认')


def bottom_signal(api, handle, s, limit):
    value = s.M.value(api, 'Nim_get_DIs', handle, s.R.AXES['Z'], C.c_uint)
    return bool(value & 1 << limit.di_bit) == limit.active_high


def verified_bottom(api, handle, s, limit):
    position, _, rpm = turret_pose(api, handle, s, 'Z', allow_limit=True)
    if not limit.near(position) or rpm or not bottom_signal(api, handle, s, limit):
        raise RuntimeError(f'Z 最底位 {limit.position_z:g} 未确认，须同时满足位置、停稳与限位输入')
    return position


def run_turret_switch(api, handle, s, config, anchor, current_slot, target_slot,
                      cross_turn, auto_lower_z, registered, check, *, bottom_limit=None):
    """Execute with the SDK owner's existing PreOP + SDO session."""
    origin = config.slot(current_slot)
    target_slot_config = config.slot(target_slot)
    reads = {axis: lambda axis=axis: turret_pose(api, handle, s, axis) for axis in 'XYZR'}
    def read_bottom_path():
        position, status, rpm = turret_pose(api, handle, s, 'Z', allow_limit=True)
        active = bottom_signal(api, handle, s, bottom_limit)
        if (position > bottom_limit.position_z+Z_TOLERANCE
                or not bottom_limit.near(position) and (active or status & 0x800)):
            raise RuntimeError('Z 限位和底位坐标不一致，禁止换镜')
        return position, status, rpm

    if bottom_limit is not None:
        reads['Z'] = read_bottom_path
    for axis in 'ZR':
        check()
        node = s.R.AXES[axis]
        if s.M.value(api, 'Nim_get_unitsFactor', handle, node, sdo=False) != 1:
            raise RuntimeError(axis+' 单位因子须为 1')
    limits = {axis: axis_limits(api, handle, s, axis) for axis in 'ZR'}
    r0 = settled_axis(reads['R'], check, config.stable)
    target = plan_turret_move(config, anchor, r0, current_slot, target_slot, limits['R'], cross_turn=cross_turn)
    if target_slot == current_slot:
        return dict(slot=current_slot, r=r0, z=reads['Z']()[0], target=target,
                    seating_verified=True, moved=False)

    parked = {axis: settled_axis(reads[axis], check, 10, window=(config.park[i], config.park[i+2]))
              for i, axis in enumerate('XY')}

    z0 = settled_axis(reads['Z'], check, Z_TOLERANCE)
    z_low, z_high = limits['Z']
    clearance_low, clearance_high = config.clearance
    if not z_low <= clearance_low < clearance_high <= z_high:
        raise RuntimeError('Z 避让区超出驱动限位')

    def ensure_axis(axis, baseline, tolerance, window=None, *, powered=False):
        check()
        position, status, rpm = reads[axis]()
        if (rpm != 0 or abs(position-baseline) > tolerance
                or (window is not None and not window[0] < position < window[1])
                or (powered and status & 0x6f != 0x27)):
            raise RuntimeError(axis+' 轴漂移、失能或离开换镜避让区')
        return position

    def start_move(axis, baseline, destination, velocity, accel, decel, tolerance, guard):
        node = s.R.AXES[axis]
        for name, value in zip(('Velocity', 'Accel', 'Decel'), (velocity, accel, decel)):
            guard()
            s.R.checked(api, 'Nim_set_profile'+name, handle, node, value)
            actual = s.M.value(api, 'Nim_get_profile'+name, handle, node, sdo=False)
            if not math.isclose(actual,value,rel_tol=1e-6):
                raise RuntimeError(axis+' 轴轮廓运动参数回读与核准值不符')
        guard()
        registered.add(axis)
        s.R.checked(api, 'Nim_power_on', handle, node, 1)
        s.homing._wait_power_state(api, handle, node, axis, True, 3, guard)
        guard()
        ensure_axis(axis, baseline, tolerance, powered=True)
        guard()
        s.R.checked(api, 'Nim_moveAbsolute', handle, node, destination, 0, 1)
        return min(120., segment_seconds(abs(destination-baseline), velocity, accel, decel))

    def guard_xy():
        for i,axis in enumerate('XY'):
            ensure_axis(axis,parked[axis],10,(config.park[i],config.park[i+2]))

    if bottom_limit is not None:
        bottom_z=bottom_limit.position_z
        lower,upper=bottom_z-Z_TOLERANCE,bottom_z+Z_TOLERANCE
        if not clearance_low<=lower<upper<=clearance_high:
            raise RuntimeError(f'换镜避让区须覆盖实测 Z 底位 {bottom_z:g} 及停稳容差')
        if not (bottom_limit.near(z0) and bottom_signal(api, handle, s, bottom_limit)):
            if (origin.z_range is None or not origin.z_range[0]<z0<=bottom_z
                    or not z_low<=origin.z_range[0]<lower<upper<origin.z_range[1]<=z_high):
                raise RuntimeError('当前物镜无覆盖整段的已核准 Z 最底位下降路径')
            def guard_descent():
                guard_xy()
                ensure_axis('R', r0, config.stable, limits['R'])

            timeout = start_move('Z', z0, bottom_z, 10000, Z_ACCEL, Z_ACCEL, Z_TOLERANCE, guard_descent)
            z0 = settled_axis(reads['Z'], guard_descent, Z_TOLERANCE, target=bottom_z,
                              window=origin.z_range, timeout=timeout, powered=True)
        for index in range(3):
            check()
            verified_bottom(api, handle, s, bottom_limit)
            if index<2:time.sleep(.05)
    elif not clearance_low < z0 < clearance_high:
        if not auto_lower_z:
            raise RuntimeError('Z 未在核准避让区，禁止转 R')
        if (origin.z_range is None or not origin.z_range[0] < z0 < config.z_target < origin.z_range[1]
                or not z_low <= origin.z_range[0] < origin.z_range[1] <= z_high):
            raise RuntimeError('当前物镜无覆盖整段的已核准 Z 下降路径')
        guard_r = lambda: ensure_axis('R', r0, config.stable, limits['R'])
        timeout = start_move('Z', z0, config.z_target, 10000, Z_ACCEL, Z_ACCEL, Z_TOLERANCE, guard_r)
        z0 = settled_axis(reads['Z'], guard_r, Z_TOLERANCE, target=config.z_target,
                          window=origin.z_range, timeout=timeout, powered=True)

    def guard_z():
        if bottom_limit is not None:
            guard_xy()
            return verified_bottom(api, handle, s, bottom_limit)
        return ensure_axis('Z', z0, Z_TOLERANCE, config.clearance)

    if bottom_limit is None:
        settled_axis(reads['Z'], check, Z_TOLERANCE, window=config.clearance)
    # Replan with fresh driver limits and the current R pose after any Z move.
    limits_r = axis_limits(api, handle, s, 'R')
    r0 = ensure_axis('R', r0, config.stable, limits_r)
    target = plan_turret_move(config, anchor, r0, current_slot, target_slot, limits_r, cross_turn=cross_turn)
    guard_xy()
    timeout = start_move('R', r0, target, config.velocity, config.accel, config.decel, config.stable, guard_z)

    def read_path():
        position, status, rpm = reads['R']()
        lo, hi = sorted((r0, target))
        if not lo-config.brake_margin <= position <= hi+config.brake_margin:
            raise RuntimeError('R 实际方向或超调超出核准路径')
        return position, status, rpm

    r1 = settled_axis(read_path, guard_z, config.stable, target=target, arrival=config.tolerance, window=limits_r,
                      timeout=timeout, powered=True)
    if not config.aligned(r1, anchor, target_slot):
        raise RuntimeError('R 停稳位置与目标孔不符')
    seated = False
    if config.seating_di is not None:
        guard_z()
        di = s.M.value(api, 'Nim_get_DIs', handle, s.R.AXES['R'], C.c_uint)
        seated = bool(di & 1 << config.seating_di)
    return dict(slot=target_slot, r=r1, z=guard_z(), target=target, seating_verified=seated,
                position_verified=True,
                moved=True, objective=target_slot_config.objective)


class ColumnPoseReads:
    """Observe the existing PP polling calls in the motor thread. No extra SDO or I/O."""
    def __init__(self, api, rows):
        self.api, self.rows = api, rows
        self.segment = self.start = None
        self.positions = {}
        self.last = 0
        self.windows = []
        # ponytail: cap at 4 hours of nominal 20 Hz reads; evicted samples leave positions unconfirmed.
        self.samples = deque(maxlen=288000)

    def __getattr__(self, name):
        return getattr(self.api,name)

    def event(self, row):
        if row['事件']=='准备移动' and row['轴']=='Y':
            self.segment=f"Y{self.rows[row['点']-1]['列']}"
            self.positions.clear()
            self.last=0
        elif row['事件'] in ('已回读到位','动作失败'):
            self.end_segment()

    def end_segment(self):
        if self.start is not None:
            self.windows.append((self.segment,self.start,time.monotonic_ns()))
        self.start=self.segment=None

    def Nim_moveAbsolute(self, *args):
        result=self.api.Nim_moveAbsolute(*args)
        if result==0 and self.segment and args[1]==2:
            self.start=time.monotonic_ns()
        return result

    def Nim_get_currentPosition(self, handle, node, out, sdo):
        result=self.api.Nim_get_currentPosition(handle,node,out,sdo)
        if result==0 and self.start is not None and node in (1,2):
            self.positions[node]=out._obj.value
        return result

    def Nim_get_currentMotorSpeed(self, handle, node, out, sdo):
        result=self.api.Nim_get_currentMotorSpeed(handle,node,out,sdo)
        if result==0 and self.start is not None and node==2 and len(self.positions)==2:
            now=time.monotonic_ns()
            if now-self.last>=50_000_000:
                x,y=self.positions[1],self.positions[2]
                if math.isfinite(x) and math.isfinite(y):
                    self.samples.append((self.segment,now,x,y,None,out._obj.value))
                    self.last=now
        return result


def reviewed_home_modes(homing, rows, axes, choices):
    by_axis={row['轴']:row for row in rows}
    modes={}
    for axis in axes:
        row=by_axis.get(axis,{})
        if (not row.get('在线') or row.get('当前转速rpm')!=0 or row.get('故障位')
                or row.get('工作模式')!=1 or row.get('SDK单位因子')!=1):
            raise ValueError(axis+' 轴未取得在线、无故障、模式 1、单位因子 1 的静止读数')
        if not row.get('DI开关原码'):
            raise ValueError(axis+' 轴 DI 回读失败，禁止回零')
        selected=choices[axis]
        mode=row.get('电机当前回零方式') if selected==homing.USE_DEVICE_TYPE else selected
        if mode not in homing.ALLOWED_HOME_TYPES:
            raise ValueError(f'{axis} 轴回零方式 {mode} 未获准')
        if axis=='Z' and mode!=18:
            raise ValueError(f'Z 轴方式 {mode} 与现场已核对的下降回零方式 18 不符')
        modes[axis]=mode
    return modes


def guarded_homing(api, handle, homing, cfg, limits, modes, report, event, requested):
    di_error=None

    class ReadGuard:
        def __getattr__(self,name):
            return getattr(api,name)

        def Nim_get_DIs(self,*args):
            nonlocal di_error
            try:
                code=api.Nim_get_DIs(*args)
            except (AttributeError,RuntimeError,ValueError,OSError) as exc:
                di_error=f'DI 回读失败（节点 {args[1]}）：{exc}'
                raise
            if code!=0:
                di_error=f'DI 回读失败（节点 {args[1]}，错误码 {code}）'
            return code

    def log(row):
        event(row)
        if row['事件']=='回零前读取完成':
            actual=reviewed_home_modes(homing,row['各轴'],cfg['回零轴'],cfg['各轴回零方式'])
            if actual!=modes:
                raise RuntimeError('电机回零方式已变化，请重新读取和核对')
            report['核准回零方式']=actual
            report['核准行程']=limits

    def stop():
        if di_error is not None:
            raise RuntimeError(di_error)
        return requested()

    homing.run_homing(ReadGuard(),handle,cfg,report,log,stop,travel_limits=limits)


def session(api,conn,commands,stop,emit,s,initial_id=0,closing=None,camera_replies=None,
            clarity_evaluator=None,switching=None):
    """Same vendor PreOP/scan/load/SDO chain, kept open until explicit disconnect."""
    m=s.M;r=m.R
    closing=closing or Event()
    switching=switching or Event()
    initialized=created=started=False;handle=C.c_uint();known={};nodes=[]
    closed=False;errors=[];last_stop=[]
    active_axes=set();homing_axes_used=set();deferred=deque()
    queued_roi=None
    focus_prepared=None;focus_lockout=False;focus_settings=None;focus_anchors=[]
    turret=None;slot=None;anchor=None;pending_slot=None;pending_r=None
    motion_confirmed=False;cross_turn_confirmed=False
    motion_context=None
    home_review=None
    current_id=initial_id;stage='SDK初始化';connection_reported=False
    def send(event,**payload):emit(dict(event=event,id=current_id,时间=r.datetime.now(r.TZ).isoformat(timespec='milliseconds'),**payload))
    def check_stop():
        if stop.is_set() or closing.is_set():
            raise RuntimeError('已收到停止或断开请求')

    def stop_registered(axes=None):
        axes=active_axes if axes is None else axes
        return stop_manual_axes(api,handle,s,[axis for axis in 'ZRXY' if axis in axes],
                                r_tolerance=turret.stable if turret else 1,restore_axes=homing_axes_used)

    def stop_verified(rows, axes):
        return bool(axes) and {v['轴'] for v in rows}==axes and all(
            v['快速停止返回及回读静止'] and v['已恢复位置模式1'] for v in rows)

    def require_objective(expected=None):
        nonlocal slot,motion_confirmed,cross_turn_confirmed
        if turret is None or slot is None:
            raise ValueError('当前物镜与孔位未知，请核对实际落座并在本会话确认')
        objective=turret.slot(slot).objective
        try:
            current,_,rpm=turret_pose(api,handle,s,'R')
            if rpm or not turret.aligned(current,anchor,slot):
                raise RuntimeError('当前 R 位置偏离已核准孔位')
        except (RuntimeError,ValueError,OSError):
            slot=None
            motion_confirmed=cross_turn_confirmed=False
            raise
        if expected is not None and objective!=expected:
            raise ValueError('此操作须使用 '+expected+' 物镜，当前为 '+objective)
        return turret.slot(slot)

    def take_home_review(request, cfg):
        nonlocal home_review
        review,home_review=home_review,None
        if (review is None or request.get('home_review')!=review[0]
                or time.monotonic()-review[1]>HOME_REVIEW_SECONDS):
            raise ValueError('须先读取并核对本次回零方式和 DI 开关状态')
        return reviewed_home_modes(s.homing,review[2],cfg['回零轴'],cfg['各轴回零方式'])

    def reject_waiting_switch_requests():
        for _ in range(commands.qsize()):
            try: queued=commands.get_nowait()
            except Empty: break
            if queued.get('op') in ('stop','disconnect','r_revoke_motion'):
                deferred.append(queued)
            else:
                emit(dict(event='error',id=queued.get('id',0),错误='换镜期间拒绝此请求'))

    def change_objective(target_slot, *, auto_lower_z, automatic=False, bottom_limit=None):
        nonlocal slot,pending_slot,pending_r,motion_context,motion_confirmed,cross_turn_confirmed,focus_lockout,last_stop
        check_stop()
        require_objective()
        if not motion_confirmed:
            raise ValueError('本会话尚未核准 Z/R 换镜行程')
        prior_slot=slot
        touched=set()
        result=None
        error=None
        switching.set()
        try:
            send('r_switch_running',slot=slot,target_slot=target_slot)
            options={'bottom_limit':bottom_limit} if bottom_limit is not None else {}
            result=run_turret_switch(api,handle,s,turret,anchor,prior_slot,target_slot,
                                     cross_turn_confirmed,auto_lower_z,touched,check_stop,**options)
            check_stop()
        except (RuntimeError,ValueError,OSError) as exc:
            error=str(exc)
        finally:
            active_axes.update(touched)
            if touched:
                last_stop=stop_registered()
                stopped=stop_verified(last_stop,active_axes)
                focus_lockout |= not stopped
                if not stopped:
                    error=error or '换镜停止未确认'
                if error or stop.is_set() or closing.is_set():
                    slot=pending_slot=pending_r=None
                    motion_confirmed=cross_turn_confirmed=False
        if error is None and (stop.is_set() or closing.is_set()):
            error='换镜期间收到停止或断开请求'
        if error is None and result['moved']:
            try:
                check_stop()
                encoder_only=automatic and turret.seating_di is None
                if encoder_only:
                    if result.get('position_verified') is not True:
                        raise RuntimeError('R 目标角度和到位停稳未确认')

                    def read_stopped_r():
                        position,status,rpm=turret_pose(api,handle,s,'R')
                        if (abs(position-result['target'])>turret.tolerance
                                or abs(position-result['r'])>turret.stable):
                            raise RuntimeError('换镜停止后 R 偏离目标孔位')
                        return position,status,rpm

                    # The drive's arrival bit was confirmed before fast-stop. Recheck the encoder after it.
                    position=settled_axis(read_stopped_r,check_stop,turret.stable)
                    rpm=0
                else:
                    position,_,rpm=turret_pose(api,handle,s,'R')
                if bottom_limit is None:
                    z,_,z_rpm=turret_pose(api,handle,s,'Z')
                    in_clearance=turret.clearance[0]<z<turret.clearance[1]
                else:
                    z,z_rpm=verified_bottom(api,handle,s,bottom_limit),0
                    in_clearance=turret.clearance[0]<=z<=turret.clearance[1]
                if (rpm or z_rpm or abs(position-result['r'])>turret.stable
                        or abs(position-result['target'])>turret.tolerance
                        or not in_clearance
                        or abs(z-result['z'])>Z_TOLERANCE):
                    raise RuntimeError('换镜停止后的位置变化，孔位未确认')
                if turret.seating_di is not None:
                    di=m.value(api,'Nim_get_DIs',handle,s.R.AXES['R'],C.c_uint)
                    result['seating_verified'] &= bool(di & 1<<turret.seating_di)
                if encoder_only:
                    result['confirmation']='encoder'
                result.update(r=position,z=z)
            except (RuntimeError,ValueError,OSError) as exc:
                error=str(exc)
        if error is None:
            confirmed=result['seating_verified'] or result.get('confirmation')=='encoder'
            if result['seating_verified']:
                result['confirmation']='seating_di' if turret.seating_di is not None else 'unchanged'
            slot=result['slot'] if confirmed else None
            pending_slot=None if confirmed else result['slot']
            pending_r=None if confirmed else result['r']
            if turret.slot(result['slot']).z_range is None:
                motion_context=None
                motion_confirmed=cross_turn_confirmed=False
        elif touched:
            slot=pending_slot=pending_r=None
            motion_confirmed=cross_turn_confirmed=False
        reject_waiting_switch_requests()
        switching.clear()
        outcome=dict(success=error is None and slot is not None,error=error,
                     result=result,pending_slot=pending_slot,stop_unverified=focus_lockout,
                     stops=last_stop if touched else [])
        send('r_switch_finished',自动接扫=automatic,**outcome)
        return outcome

    def positions():
        result=[]
        for node,axis in known.items():
            row={'节点':node,'轴':axis,'在线':False}
            try:
                if api.Nim_is_online(handle,node)!=1: raise RuntimeError('节点离线')
                position={'在线':True,'位置':m.value(api,'Nim_get_currentPosition',handle,node),
                    '状态':f"0x{m.value(api,'Nim_get_statusWord',handle,node,C.c_ushort):04X}",
                    '模式':m.value(api,'Nim_get_workModeDisplay',handle,node,C.c_int)}
                if axis in 'XYZ':position['转速rpm']=m.value(api,'Nim_get_currentMotorSpeed',handle,node,m.I)
                row.update(position)
            except (RuntimeError,ValueError) as exc:row.update({'在线':False,'错误':str(exc)})
            result.append(row)
        return result
    try:
        if closing.is_set():raise RuntimeError('连接请求已取消，未打开设备')
        send('stage',阶段=stage)
        r.checked(api,'Nim_init',(Path(conn['SDK目录']).as_posix()+'/').encode('utf-8'));initialized=True
        stage='创建Modbus主站';send('stage',阶段=stage)
        r.checked(api,'Nim_create_master',2,C.byref(handle));created=True
        stage='打开串口 '+conn['串口'];send('stage',阶段=stage)
        started=True;r.checked(api,'Nim_master_run',handle,json.dumps(dict(r.CONNECTION,SerialPort=conn['串口'])).encode('utf-8'))
        stage='进入PreOP模式';send('stage',阶段=stage)
        r.checked(api,'Nim_master_changeToPreOP',handle);time.sleep(.05)
        stage='扫描电机地址1至7';send('stage',阶段=stage)
        r.checked(api,'Nim_scan_nodes',handle,1,7)
        mapping={1:'X',2:'Y',3:'Z',4:'R'}
        for node in range(1,8):
            online=api.Nim_is_online(handle,node)
            if online not in (0,1):raise RuntimeError(f'节点{node}在线查询返回{online}')
            if online==1:
                nodes.append({'节点':node,'轴':mapping.get(node,'未指定'),'在线':True})
                if node in mapping:
                    stage='加载'+mapping[node]+'轴参数表';send('stage',阶段=stage)
                    r.checked(api,'Nim_load_params',handle,node,b'Modbus.db');known[node]=mapping[node]
        stage='读取各轴位置';send('stage',阶段=stage)
        send('connected',节点=nodes,位置=positions(),相机接入=False,
             turret_version=1 if s.homing is not None else None);connection_reported=True
        while not closed:
            try:request=deferred.popleft() if deferred else commands.get(timeout=.5)
            except Empty:
                if closing.is_set():closed=True;continue
                send('positions',位置=positions());continue
            scan_roi_points=entry_bottom_limit=None
            if queued_roi is not None and request is queued_roi[0]:
                _,scan_roi_points,entry_bottom_limit=queued_roi
                queued_roi=None
            current_id=request.get('id',0)
            try:
                validate_request(request,s);op=request['op']
                if request.get('_switch_busy') and op not in ('stop','disconnect','r_revoke_motion'):
                    raise RuntimeError('换镜期间拒绝此请求')
                if op not in ('read','r_info','home_read','home','full_cycle'):
                    home_review=None
                if op=='r_revoke_motion':
                    motion_context=None
                    motion_confirmed=cross_turn_confirmed=False
                    focus_prepared=focus_settings=None
                    focus_anchors.clear()
                    continue
                if op not in ('read','r_info','focus_site'):
                    focus_prepared=None
                if op in ('home','full_cycle','stop','disconnect','r_confirm_slot','r_switch',*Z_OPS):
                    focus_anchors.clear()
                if op in R_OPS[1:]:
                    focus_settings=None
                if focus_lockout and op not in ('disconnect','stop','read','home_read','r_info'):
                    raise RuntimeError('上次停止未确认，需先现场排查并重新连接')
                if pending_slot is not None and op not in ('disconnect','stop','read','home_read','r_info','r_confirm_slot'):
                    raise RuntimeError('换镜后须先确认实际落座')
                if turret is not None and slot is None and op not in (
                        'disconnect','stop','read','home_read','r_info','r_confirm_slot','r_clear'):
                    raise RuntimeError('当前物镜与孔位未知，请重新核对实际落座')
                if op=='disconnect':
                    if request.get('接收错误'):send('error',阶段='接收控制请求',错误=request['接收错误'])
                    closed=True;continue
                if op=='stop':
                    expected=active_axes or set('XY').intersection(known.values())
                    last_stop=stop_registered(expected)
                    verified=stop_verified(last_stop,expected)
                    focus_lockout |= bool(expected) and not verified
                    slot=pending_slot=pending_r=None
                    motion_confirmed=cross_turn_confirmed=False
                    send('stopped',停止验证=last_stop,已确认静止=verified)
                    stop.clear()
                    continue
                if op=='read':send('positions',位置=positions());continue
                if op=='r_info':
                    diag=read_r_info(api,handle,s)
                    if slot is not None and (diag['position'] is None or diag['rpm']!=0 or diag['mode']!=1
                            or diag['status_word'] is None or diag['status_word']&0x808
                            or not turret.aligned(diag['position'],anchor,slot)):
                        slot=None
                        motion_confirmed=cross_turn_confirmed=False
                        focus_prepared=None
                        focus_anchors.clear()
                    send('r_info',diag=diag,slot=slot,
                         objective=turret.slot(slot).objective if turret is not None and slot is not None else None,
                         pending_slot=pending_slot,stop_unverified=focus_lockout,
                         motion_context=motion_context if motion_confirmed else None)
                    continue
                if op=='r_clear':
                    slot=anchor=pending_slot=pending_r=None
                    motion_confirmed=cross_turn_confirmed=False
                    focus_anchors.clear()
                    send('r_slot',slot=None,objective=None)
                    continue
                if op=='r_confirm_slot':
                    check_stop()
                    if request.get('physically_confirmed') is not True:
                        raise ValueError('须现场核对物镜身份和落座后才可确认孔位')
                    config=Turret.load(request['config']) if 'config' in request else turret
                    if config is None:
                        raise ValueError('请提供已核对的四孔配置')
                    selected=request['slot']
                    if config.slot(selected).objective=='空孔':
                        raise ValueError('空孔不能声明为已落座物镜')
                    if pending_slot is not None and (pending_slot!=selected or config!=turret):
                        raise ValueError('只能确认本次换镜目标孔位')
                    context=None
                    if pending_slot is None and request.get('motion_confirmed') is True:
                        if config.slot(selected).z_range is None:
                            raise ValueError('须先设置当前物镜的 Z 行程，再核准运动')
                        context=(request.get('setup_id'), request.get('z_zero_id'))
                        if not all(isinstance(value,str) and value.strip() for value in context):
                            raise ValueError('换镜及手动 Z 核准须绑定本次装夹与 Z 零点')
                    measured=settled_axis(lambda:turret_pose(api,handle,s,'R'),check_stop,config.stable)
                    if m.value(api,'Nim_get_unitsFactor',handle,s.R.AXES['R'],sdo=False)!=1:
                        raise RuntimeError('R 单位因子须为 1')
                    if pending_r is not None and abs(measured-pending_r)>config.tolerance:
                        raise RuntimeError('实际 R 已偏离本次停稳位置')
                    if pending_slot is not None:
                        settled_axis(lambda:turret_pose(api,handle,s,'Z'),check_stop,Z_TOLERANCE,
                                     window=config.clearance)
                    limits_r=axis_limits(api,handle,s,'R')
                    if not limits_r[0]<measured<limits_r[1]:
                        raise ValueError('实测孔位超出 R 驱动限位')
                    confirmed_anchor=anchor if config==turret and anchor is not None else measured-config.slot(selected).offset
                    if ('config' in request and pending_slot is None and request.get('reanchor') is True):
                        confirmed_anchor=measured-config.slot(selected).offset
                    if not config.aligned(measured,confirmed_anchor,selected):
                        raise ValueError('实际 R 未对齐所选物镜，重新核对槽位和锚点')
                    if config.seating_di is not None:
                        di=m.value(api,'Nim_get_DIs',handle,s.R.AXES['R'],C.c_uint)
                        if not di & (1<<config.seating_di):
                            raise RuntimeError('未读取到核准的 R 落座 DI')
                    turret,slot,anchor=config,selected,confirmed_anchor
                    if pending_slot is None:
                        motion_context=context
                        motion_confirmed=context is not None
                        cross_turn_confirmed=motion_confirmed and request.get('cross_turn_confirmed') is True
                    if turret.slot(slot).z_range is None:
                        motion_context=None
                        motion_confirmed=cross_turn_confirmed=False
                    pending_slot=pending_r=None
                    send('r_slot',slot=slot,objective=turret.slot(slot).objective,anchor=anchor,
                         cross_turn=turret.wrap and cross_turn_confirmed,position=measured)
                    continue
                if op=='r_switch':
                    change_objective(request['slot'],auto_lower_z=request.get('auto_lower_z',False))
                    continue
                if op=='home_read':
                    rows=s.homing.read_home_info(api,handle,request.get('axes',['Z','X','Y']))
                    home_review=(current_id,time.monotonic(),rows)
                    send('home_info',轴信息=rows,位置=positions());continue
                if op=='connect':raise ValueError('连接已保持，无需重复连接')
                if op in FOCUS_OPS:
                    lens=require_objective() if turret is not None else None
                    objective=lens.objective if lens is not None else '4×'
                    if objective not in ('4×','10×') or camera_replies is None or not set('XYZR')<=set(known.values()):
                        raise ValueError('工程对焦须核对 4× 或 10× 物镜，并确认相机和 X/Y/Z/R 在线')
                    def focus_requested():
                        return stop.is_set() or closing.is_set()
                    if op=='focus_prepare':
                        profile,stack,output=focus_setup(request,objective=objective)
                        if objective=='10×' and (not motion_confirmed or not lens.z_range
                                or not lens.z_range[0]<=profile.outer[0]<profile.outer[1]<=lens.z_range[1]):
                            raise ValueError('须核准当前 10× 装夹与对焦安全行程')
                        site=SiteFocus(api,handle,s,profile,focus_requested,on_arm=lambda:active_axes.add('Z'))
                        if focus_settings!=request['profile']:
                            focus_anchors.clear()
                        focus_settings=request['profile']
                        try:
                            pose=site.preflight()
                        except (RuntimeError,ValueError,OSError):
                            focus_anchors.clear()
                            raise
                        seed=None if stack else predict_seed(profile,focus_anchors,pose['X'],pose['Y'])
                        token=uuid4().hex
                        focus_prepared=(token,time.monotonic()+120,site,pose,stack,output,seed)
                        send('focus_ready',token=token,装夹标识=profile.site,位置原数值=pose,
                             外层=profile.outer,内层=profile.inner,搜索窗=profile.search,
                             预测起拍Z=seed,栈目标=profile.stack if stack else [],标定Z栈=stack)
                        continue
                    prepared,focus_prepared=focus_prepared,None
                    if (prepared is None or request.get('token')!=prepared[0]
                            or request.get('现场核准') is not True or time.monotonic()>=prepared[1]):
                        raise ValueError('缺少本会话本次装夹的有效现场核准')
                    token,_,site,pose,stack,output,seed=prepared
                    site.check_stop()
                    folder=output/f'平台{objective[:-1]}倍对焦'/r.datetime.now(r.TZ).strftime('%Y%m%d_%H%M%S_%f')
                    folder.mkdir(parents=True,exist_ok=False)
                    write_json(folder/'对焦配置快照.json',dict(profile=focus_settings, approved_pose=pose, stack=stack))
                    send('running',动作=op,目录=str(folder),总点数=len(site.profile.stack) if stack else 1,开始时间=r.now())
                    report=None
                    try:
                        report=run_site(site,pose,stack,folder,current_id,token,camera_replies,send,
                                        lambda:stop_manual_axes(api,handle,s,('Z',),z_tolerance=site.profile.stable),seed)
                    finally:
                        if site.armed:
                            focus_lockout=not bool(report and report['停止回读已验证'])
                    if report.get('末次帧请求'):
                        send('focus_release',token=report['末次帧请求'])
                    last_stop=report.get('停止验证',last_stop)
                    if focus_requested() and '错误' not in report:
                        report.update(状态='失败',错误='对焦封账期间收到停止请求')
                        report.pop('合焦帧',None)
                        write_json(folder/'对焦结果.json',report)
                    if '错误' in report:
                        focus_anchors.clear()
                    elif report['状态']=='复拍合格' and site.profile.inherit_radius:
                        point=tuple(report['样本'][-1]['after'][axis] for axis in 'XYZ')
                        focus_anchors=[old for old in focus_anchors
                                       if max(abs(a-b) for a,b in zip(old[:2],point[:2]))>10][-7:]+[point]
                    send('finished',成功='错误' not in report,结果=report,目录=str(folder),位置=positions())
                    continue
                if op in Z_OPS:
                    objective=require_objective()
                    if not motion_confirmed:raise ValueError('本会话须核准当前装夹和 Z 行程')
                    limits,velocity,save_dir=z_motion_config(request,objective.z_range)
                    if 'Z' not in known.values():raise ValueError('Z 轴节点 3 未在线，禁止调焦')
                    folder=save_dir/'平台真机_Z轴调焦'/r.datetime.now(r.TZ).strftime('%Y%m%d_%H%M%S_%f')
                    folder.mkdir(parents=True,exist_ok=False)
                    start=time.monotonic();heartbeat=start
                    report={'动作':op,'Z范围':limits,'Z速度':velocity,'Z加减速':Z_ACCEL,'到位容差':Z_TOLERANCE,
                            '已尝试移动':False,'开始时间':r.now()}
                    def z_requested():
                        nonlocal heartbeat
                        now=time.monotonic()
                        if now-heartbeat>=5:
                            heartbeat=now
                            send('scan_heartbeat',阶段='Z轴调焦')
                        return stop.is_set() or closing.is_set()
                    def z_event(row):
                        with (folder/'逐步记录.jsonl').open('a',encoding='utf-8') as f:
                            f.write(json.dumps({'时间':r.now(),**row},ensure_ascii=False,allow_nan=False)+'\n')
                    send('running',动作=op,目录=str(folder),总点数=1,开始时间=report['开始时间'])
                    active_axes.add('Z')
                    run_manual_z(api,handle,s,request,limits,velocity,report,z_requested,z_event)
                    last_stop=report['停止验证']
                    focus_lockout |= not report['停止回读已验证']
                    report.update(结束时间=r.now(),总耗时秒=round(time.monotonic()-start,3))
                    (folder/'Z调焦结果.json').write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
                    send('finished',成功=report['Z目标已验证'],结果=report,目录=str(folder),位置=positions())
                    continue
                if op=='home':
                    home_cfg=s.homing.validate_home_config(request['home'])
                    axes=home_cfg['回零轴']
                    missing=[a for a in axes if a not in known.values()]
                    if missing:raise ValueError('所选回零轴未在线：'+'、'.join(missing))
                    if stop.is_set() or closing.is_set():raise RuntimeError('已收到停止或断开请求，不开始回零')
                    modes=take_home_review(request,home_cfg)
                    raw_limits=request.get('home_limits')
                    if not isinstance(raw_limits,dict) or set(axes)-raw_limits.keys():
                        raise ValueError('须提供所选轴经现场核准的回零行程')
                    limits={axis:turret_interval(raw_limits[axis],axis+' 回零行程') for axis in axes}
                    for axis in axes:
                        s.homing.verify_limits(api,handle,axis,limits[axis],home_cfg['回零后清零偏移'][axis])
                    folder=Path(request['保存目录'])/'放片回零清零'/r.datetime.now(r.TZ).strftime('%Y%m%d_%H%M%S_%f')
                    folder.mkdir(parents=True,exist_ok=False)
                    started_action=time.monotonic()
                    start_wall=r.datetime.now(r.TZ).isoformat(timespec='milliseconds')
                    report={'动作':'home','回零完成':False,'停止验证':[],'各轴结果':[],'开始时间':start_wall,
                        '计划回零顺序':list(axes),'全部轴已切回位置模式1':False}
                    deadline=started_action+float(home_cfg['总超时秒'])
                    def home_requested():return stop.is_set() or closing.is_set() or time.monotonic()>=deadline
                    def home_event(row):
                        with (folder/'逐步记录.jsonl').open('a',encoding='utf-8') as f:
                            f.write(json.dumps({'时间':r.now(),**row},ensure_ascii=False)+'\n')
                        if row.get('事件') in ('开始单轴回零','单轴回零清零通过'):
                            send('home_progress',事件=row['事件'],序号=row.get('序号',0),总轴数=row.get('总轴数',len(axes)),
                                 轴=row.get('轴'),位置=row.get('位置'),限位目标=row.get('限位目标',''),目录=str(folder))
                    try:
                        (folder/'运行参数快照.json').write_text(json.dumps({'动作':'home','回零':home_cfg,'连接':conn},ensure_ascii=False,indent=2),encoding='utf-8')
                        send('running',动作='home',目录=str(folder),总点数=len(axes),计划顺序=list(axes),开始时间=start_wall)
                        active_axes.update(axes);homing_axes_used.update(axes)
                        motion_confirmed=cross_turn_confirmed=False
                        guarded_homing(api,handle,s.homing,home_cfg,limits,modes,report,home_event,home_requested)
                    except (RuntimeError,ValueError,OSError) as exc:report['错误']=str(exc)
                    last_stop=report['停止验证']
                    timed_out=time.monotonic()>=deadline
                    focus_lockout |= bool(last_stop) and not report.get('停止回读已验证',False)
                    if home_requested() and not report.get('错误'):
                        report['错误']='本次回零超过总时限' if timed_out else '本次回零已收到停止或断开请求'
                    valid=not report.get('错误') and not report.get('记录错误')
                    success=bool(valid and report.get('回零完成') and report.get('停止回读已验证')
                                 and report.get('全部轴已切回位置模式1') and len(report.get('各轴结果',[]))==len(axes))
                    report['真实回零已验证']=success
                    report['结束时间']=r.datetime.now(r.TZ).isoformat(timespec='milliseconds')
                    report['时间']=report['结束时间']
                    report['总耗时秒']=round(time.monotonic()-started_action,3)
                    (folder/'回零结果.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
                    send('finished',成功=success,结果=report,目录=str(folder),位置=positions())
                    continue
                if not all(a in known.values() for a in ('X','Y')):raise ValueError('X/Y未全部识别，禁止运动')
                cycle=s.homing.cycle_config(request['cycle']) if op=='full_cycle' else None
                home=s.homing.validate_home_config(request['home']) if cycle else None
                if cycle or (op=='scan' and request.get('走位方式')==ROUGH):
                    require_objective('4×')
                if cycle and turret is not None and not motion_confirmed:
                    raise ValueError('完整流程须重新核准本次装夹与 Z 行程')
                cycle_home_modes=take_home_review(request,home) if cycle and (cycle['扫前回零'] or cycle['扫后回零']) else None
                if cycle:
                    home_review=None
                photos=request.get('逐点采图',False)
                if type(photos) is not bool:
                    raise ValueError('逐点采图须为布尔值')
                if cycle:
                    if 'Z' not in known.values():
                        raise ValueError('Z轴未在线，不能执行完整流程')
                    photos=cycle['扫描方式']==s.homing.PHOTO_ROUTE
                    mode=CONTINUOUS if cycle['扫描方式']==s.homing.CONTINUOUS_ROUTE else POINT
                    velocity,acceleration,settle,discard=s.homing.SPEED_PRESETS[cycle['速度档']]
                    request=dict(request,scan=dict(request['scan'],扫描快轴='Y',每点预留拍摄秒=0),
                                 走位方式=mode,速度=velocity,加速度=acceleration,减速度=acceleration)
                elif photos:
                    request=dict(request,scan=dict(request['scan'],每点预留拍摄秒=0))
                options={'roi_points':scan_roi_points} if scan_roi_points is not None else {}
                single_roi=request.get('single_roi_4x') is True
                if single_roi:
                    if (op!='scan' or request.get('走位方式')!=POINT or not photos
                            or request.get('roi_scan') is None or request.get('followup_10x') is not None
                            or request.get('focus_scan_10x') is not None):
                        raise ValueError('原地试拍只允许 4× 单视野 ROI 采图')
                    if stop.is_set() or closing.is_set():
                        raise RuntimeError('已收到停止或断开请求')
                    options['roi_points']=[tuple(m.value(api,'Nim_get_currentPosition',handle,m.AXES[a]) for a in 'XY')]
                cfg,c,rows,points=motion_config(request,s,**options)
                if not cfg['SDK与NiMStudio位置数值已核对一致']:raise ValueError('SDK与NiMStudio坐标数值尚未核对')
                mode=POINT if op=='goto' else request.get('走位方式',POINT);planner=scan_engine(s,mode)
                rough=op=='scan' and mode==ROUGH
                interval=request.get('抽帧间隔毫秒',250)
                if rough and (camera_replies is None or type(interval) is not int or not 100<=interval<=2000):
                    raise ValueError('粗扫抽帧需相机就绪，抽帧间隔须为 100–2000 ms')
                if (photos and (op not in ('scan','full_cycle') or mode!=POINT or camera_replies is None)
                        or (cycle and cycle['清晰度暂停'] and camera_replies is None)):
                    raise ValueError('仅逐点停稳扫描可启用已就绪相机采图')
                focus_profile=roi_blank=None
                roi_scan=request.get('roi_scan')
                ten_scan=request.get('focus_scan_10x')
                fine4=request.get('focus_scan_4x')
                if fine4 is not None and (scan_roi_points is None or roi_scan is not None or ten_scan is not None):
                    raise ValueError('4× 精扫须使用本轮概扫的 ROI 路线')
                precision_scan=fine4 if fine4 is not None else ten_scan
                focus_scan=roi_scan if roi_scan is not None else precision_scan
                magnification='10×' if ten_scan is not None else '4×'
                if roi_scan is not None and ten_scan is not None:
                    raise ValueError('每轮只能使用一个物镜的对焦配置')
                if ten_scan is not None and scan_roi_points is None:
                    raise ValueError('10× 接扫须使用本轮 4× ROI 结果')
                if focus_scan is not None:
                    if op!='scan' or mode!=POINT or not photos or s.homing is None:
                        raise ValueError('自动对焦采图只支持逐点停稳拍摄')
                    if not isinstance(focus_scan,dict) or focus_scan.get('approved') is not True or not motion_confirmed:
                        raise ValueError('请先核准本次装夹和当前物镜的对焦范围')
                    objective=require_objective(magnification)
                    focus_profile,roi_blank=scan_focus_setup(focus_scan.get('profile'),objective=magnification)
                    z_limits=objective.z_range
                    if (z_limits is None or focus_profile.outer[0]<z_limits[0]
                            or focus_profile.outer[1]>z_limits[1]):
                        raise ValueError(f'对焦配置的 Z 安全范围超出当前 {magnification} 许可')
                    if not all(focus_profile.xy[0][0]<x<focus_profile.xy[0][1]
                               and focus_profile.xy[1][0]<y<focus_profile.xy[1][1] for x,y in points):
                        raise ValueError('扫描点超出本次对焦配置的 XY 许可')
                followup=request.get('followup_10x')
                next_request=target_slot=target_profile=None
                roi_regions=[]
                if followup is not None:
                    whole_roi=followup.get('whole_roi') is True
                    if (roi_scan is None and fine4 is None) or not motion_confirmed:
                        raise ValueError('自动接扫须启用 4× ROI 采图并确认本次换镜行程')
                    target_slot=next((i for i,lens in enumerate(turret.slots)
                                      if lens.objective=='10×' and lens.enabled and not lens.oil),None)
                    if target_slot is None:
                        raise ValueError('没有已启用的 10× 普通物镜孔位')
                    park=turret.park
                    if (not whole_roi or fine4 is not None) and not all(park[i]+TOLERANCE[a]<points[-1][i]<park[i+2]-TOLERANCE[a]
                               for i,a in enumerate('XY')):
                        raise ValueError('4× 扫描终点须在已核准的换镜 XY 安全区内并留有到位余量')
                    scan10,target_profile,calibration,bottom_limit=followup_settings(followup,c,focus_profile.camera_size)
                    target_range=turret.slot(target_slot).z_range
                    validate_handoff_z(turret,objective.z_range,target_range,target_profile,bottom_limit)
                    if target_profile.camera_size!=focus_profile.camera_size:
                        raise ValueError('自动接扫的 4× 和 10× 须使用相同的相机帧尺寸')
                    if target_profile.site!=focus_profile.site:
                        raise ValueError('4× 和 10× 对焦配置须使用相同的装夹与零点标识')
                    next_request={key:request[key] for key in ('id','速度','加速度','减速度')}
                    next_request.update(op='scan',scan=scan10,走位方式=POINT,逐点采图=True,
                                        focus_scan_10x={'approved':True,'profile':followup['profile']})
                if op=='jog':
                    current={a:m.value(api,'Nim_get_currentPosition',handle,m.AXES[a]) for a in 'XY'}
                    cfg['起点']=current
                    target=dict(current);target[request['axis']]+=request['direction']*request['step']
                    points=[tuple(current.values()),tuple(target.values())]
                    m.validate_points(cfg,points)
                # The stop signal is never cleared here: a stop/disconnect sent before dispatch must cancel the action.
                if op not in ('goto','origin','scan') and (stop.is_set() or closing.is_set()):
                    raise RuntimeError('已收到停止或断开请求，不开始运动')
                fast=c.get('扫描快轴','X')
                if cycle:
                    label='平台真机_三轴完整流程'
                    cfg['单段超时秒']=route_timeout(cfg,points)
                    if any(not cfg['安全范围'][axis][0]<0<cfg['安全范围'][axis][1] for axis in 'XY'):
                        raise ValueError('完整流程的 XY 允许范围须包含回零点 0，请核对 4× 实测参数')
                elif op=='scan':
                    if mode in (CONTINUOUS,ROUGH) or precision_scan is not None:cfg['单段超时秒']=route_timeout(cfg,points)
                    suffix=('4倍ROI采图' if roi_scan else f'{magnification}精扫采图') if focus_profile else (
                        '同步抽帧' if rough else '采图' if photos else '不逐点停拍_照片0张' if mode==CONTINUOUS else '照片0张')
                    label=f'平台真机_{CONTINUOUS if rough else mode}_沿{fast}{"走列" if fast=="Y" else "走行"}_{suffix}'
                elif op=='goto':label='平台真机_XY绝对移动'
                else:
                    label='平台真机_定位起点' if op=='origin' else '平台真机_XY点动'
                folder=Path(c['保存目录'])/c['玻片编号']/label/r.datetime.now(r.TZ).strftime('%Y%m%d_%H%M%S_%f')
                folder.mkdir(parents=True,exist_ok=False);(folder/'照片').mkdir()
                started_action=time.monotonic()
                start_wall=r.datetime.now(r.TZ).isoformat(timespec='milliseconds')
                report={'运动完成':False,'停止验证':[],'相机接入':photos or rough,'实际保存照片数':0,'动作':op,
                    '走位方式':mode,'扫描快轴':fast,'到位容差':cfg['位置允许误差'],
                    '逐视野停拍':False,'逐视野停稳已验证':False,'开始时间':start_wall}
                if op in ('scan','full_cycle') and mode==CONTINUOUS:
                    report['采集说明']='连续走列（不逐点停拍、照片 0 张）'
                if rough:
                    report.update(采集模式=ROUGH,丢帧数=None,已插值定位帧数=None,位置未确认帧数=None,相机曝光增益回读=None)
                if focus_profile:
                    report.update(物镜=magnification,首点参考Z=None)
                    if roi_scan is not None:
                        report.update(ROI采图=True,最近成功ROIZ=None,ROI空白跳过数=0,
                                      ROI待复核保存数=0,ROI正式照片数=0,ROI空白参考已配置=roi_blank is not None)
                        report['采集说明']='首点对焦后逐点判定 ROI，确认空白不保存，待复核点保留'
                    else:
                        report.update(对焦采图=True,最近成功精扫Z=None,前序4倍目录=request.get('前序4倍目录'))
                        report['采集说明']=f'{magnification} 按本轮 ROI 生成的路线逐点对焦并保存'
                elif photos:
                    report['质检目录']=str(folder/'九宫格质检')
                    report['采集说明']='逐点停稳后收视频新帧，无硬件曝光时间戳'
                if cycle:
                    report.update(全流程配置=cycle,阶段结果={},已完成全流程=False,单段超时秒=cfg['单段超时秒'])
                    limits=dict(cfg['安全范围'],Z=cycle['Z范围'])
                    z_target=cycle['Z焦平面'] if cycle['升Z'] else 0
                deadline=started_action+cfg['总超时秒']
                emergency=None
                heartbeat=started_action
                stage_name=None
                xy_phase=None
                pose_reads=None
                stream_attempted=False
                def requested():
                    nonlocal emergency,heartbeat
                    now=time.monotonic()
                    halt=stop.is_set() or closing.is_set() or now>=deadline
                    if cycle and halt and emergency is None:
                        emergency=s.homing.fast_stop_cycle(api,handle)
                    elif cycle and now-heartbeat>=5:
                        heartbeat=now
                        send('cycle_heartbeat',阶段=stage_name)
                    elif xy_phase in ('快速回起点','XY绝对定位') and not halt and now-heartbeat>=5:
                        heartbeat=now
                        send('scan_phase',阶段=f'正在{xy_phase}并核对静止…')
                    elif rough and xy_phase=='弓字扫描' and not halt and now-heartbeat>=5:
                        heartbeat=now
                        send('scan_heartbeat',阶段=xy_phase)
                    return halt
                def check_cycle_stop():
                    if requested():raise RuntimeError('已停止完整流程')
                def event(row):
                    nonlocal emergency
                    if pose_reads is not None:pose_reads.event(row)
                    if cycle and row['事件']=='动作失败' and emergency is None:
                        emergency=s.homing.fast_stop_cycle(api,handle)
                    with (folder/'逐步记录.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps({'时间':r.now(),**row},ensure_ascii=False)+'\n')
                    if row['事件']=='已回读到位' and (not cycle or stage_name=='弓字扫描'):
                        send('progress',完成点=row['点'],总点数=len(report.get('定位路线',points)),位置=row['实际'],目录=str(folder))
                def stage_cycle(title):
                    nonlocal stage_name
                    check_cycle_stop()
                    stage_name=title
                    info=report['阶段结果'].setdefault(title, {'完成':False})
                    event({'事件':'开始阶段','阶段':title})
                    send('cycle_stage',阶段=title)
                    return info
                def home_cycle(title):
                    info=stage_cycle(title)
                    home_deadline=time.monotonic()+home['总超时秒']
                    guarded_homing(api,handle,s.homing,home,limits,cycle_home_modes,info,event,
                        lambda:requested() or time.monotonic()>=home_deadline)
                    if (not info.get('回零完成') or not info.get('停止回读已验证')
                            or not info.get('全部轴已切回位置模式1') or info.get('记录错误')):
                        raise RuntimeError(info.get('错误',title+'未核对通过'))
                    info['完成']=True
                checks=0
                def camera_request(op, token, *, guard=None, **payload):
                    sealing=op=='stream_capture_stop'
                    phase_timeout=15 if op in ('capture','stream_capture_stop') else 6
                    limit=time.monotonic_ns()+phase_timeout*1_000_000_000
                    if not sealing:limit=min(int(deadline*1e9),limit)
                    if guard is not None:guard()
                    send('camera_request',流程=op,token=token,deadline=limit,**payload)
                    while (sealing or not requested()) and time.monotonic_ns()<limit:
                        if guard is not None:guard()
                        try:
                            reply=camera_replies.get(timeout=.035)
                        except Empty:
                            continue
                        if reply.get('token')!=token or reply.get('流程')!=op or reply.get('id')!=current_id:
                            continue
                        if not reply.get('ok'):
                            raise RuntimeError(str(reply.get('error','相机操作失败')))
                        if guard is not None:guard()
                        if not sealing and (requested() or time.monotonic_ns()>=limit):
                            break
                        return reply
                    raise RuntimeError('采图等待已取消或超时')

                def focus_scan_point(name, seed, *, save, enter_from_clearance=False):
                    nonlocal focus_lockout
                    profile=replace(focus_profile,search=(seed,focus_profile.search[1]))
                    entry_options={}
                    if enter_from_clearance:
                        entry_options['release_bottom_limit']=lambda z:(
                            entry_bottom_limit.near(z) and bottom_signal(api,handle,s,entry_bottom_limit))
                    site=SiteFocus(api,handle,s,profile,requested,on_arm=lambda:active_axes.add('Z'),**entry_options)
                    pose=site.preflight(entry_target=seed) if enter_from_clearance else site.preflight()
                    output=folder/('ROI对焦' if roi_scan is not None else '对焦采集')/name
                    output.mkdir(parents=True,exist_ok=False)
                    result=None
                    try:
                        options={'save_final':save}
                        if enter_from_clearance:
                            options['enter_from_clearance']=True
                        result=run_site(site,pose,False,output,current_id,f'{current_id}:focus:{name}',camera_replies,send,
                                        lambda:stop_manual_axes(api,handle,s,('Z',),z_tolerance=profile.stable),
                                        seed,**options)
                    finally:
                        if site.armed and not (result and result['停止回读已验证']):
                            focus_lockout=True
                        if result and result.get('末次帧请求'):
                            send('focus_release',token=result['末次帧请求'])
                    if result.get('错误') or not result['停止回读已验证'] or not s.M.number(result.get('焦点实际Z')):
                        raise RuntimeError(result.get('错误','ROI 对焦结束状态未确认'))
                    if save and result.get('实际保存照片数')!=1:
                        raise RuntimeError('ROI 合焦图未确认保存')
                    return result,output

                def scan_roi_point(i,row,target):
                    nonlocal focus_lockout
                    previous=report['最近成功ROIZ']
                    reference=previous if previous is not None else report['首点参考Z']
                    site=SiteFocus(api,handle,s,focus_profile,requested)
                    pose=site.preflight()
                    site.pose=pose
                    def guard():
                        now,_,_=site.read_pose()
                        if (abs(now['Z']-reference)>focus_profile.stable
                                or any(abs(now[a]-target[a])>TOLERANCE[a] for a in 'XY')):
                            raise RuntimeError('ROI 预览时 XY/Z 偏离参考位置')
                    record=dict(顺序=i,行=row['行'],列=row['列'],实际X=pose['X'],实际Y=pose['Y'],
                                预览参考Z=reference,判定='未完成')
                    try:
                        guard()
                        fresh=time.monotonic_ns()
                        reply=camera_request('roi_preview',f'{current_id}:roi-preview:{i}',guard=guard,blank_reference=roi_blank)
                        started,received,frame_id=(reply.get(key) for key in ('started','received','frame_id'))
                        properties=reply.get('camera_properties') or {}
                        values=properties.get('values') or {}
                        if (reply.get('size')!=list(focus_profile.camera_size)
                                or any(values.get(k)!=v for k,v in focus_profile.camera_properties.items())
                                or any(type(v) is not int for v in (started,received,frame_id))
                                or not fresh<=started<=received<=time.monotonic_ns()):
                            raise RuntimeError('ROI 预览帧、曝光或尺寸与对焦配置不符')
                        decision=reply.get('decision')
                        if decision not in ('blank','roi','review'):
                            raise RuntimeError('ROI 判断结果无效')
                        record.update(判定={'blank':'空白','roi':'ROI','review':'待复核'}[decision],预览帧号=frame_id)
                        if decision=='roi' and (reply.get('roi_box') is not None or followup is not None):
                            box=checked_box(reply.get('roi_box'),focus_profile.camera_size)
                            preview_xy=pose['X'],pose['Y']
                            record.update(ROI像素边界=box,ROI预览XY=preview_xy)
                            roi_regions.append((preview_xy,box))
                        if decision=='blank':
                            report['ROI空白跳过数']+=1
                            return
                        seed=max(focus_profile.search[0],round(reference)-ROI_FOCUS_OFFSET)
                        focused,output=focus_scan_point(f'{i:06d}',seed,save=True)
                        saved=focused['样本'][-1]
                        image=output/saved['image_path']
                        if not image.is_file() or image.stat().st_size!=saved['bytes']:
                            raise RuntimeError('ROI 合焦图文件未通过保存核对')
                        record.update(实际X=saved['after']['X'],实际Y=saved['after']['Y'],
                                      对焦起拍Z=seed,焦点实际Z=focused['焦点实际Z'],
                                      照片=image.relative_to(folder).as_posix())
                        report['实际保存照片数']+=1
                        if decision=='roi':
                            report['ROI正式照片数']+=1
                            report['最近成功ROIZ']=focused['焦点实际Z']
                        else:
                            report['ROI待复核保存数']+=1
                            # Keep the last confirmed ROI reference when the preview is ambiguous.
                            restore=SiteFocus(api,handle,s,focus_profile,requested,on_arm=lambda:active_axes.add('Z'))
                            try:
                                restore.pose=restore.preflight()
                                returned=restore.move(focus_profile.target(round(reference)))
                            finally:
                                if restore.armed:
                                    stops=stop_manual_axes(api,handle,s,('Z',),z_tolerance=focus_profile.stable)
                                    if not stop_verified(stops,{'Z'}):
                                        focus_lockout=True
                                        raise RuntimeError('待复核点回位后 Z 停止未确认')
                            stopped_z=stops[0]['停止后位置原数值'] if restore.armed else returned['Z']
                            if abs(stopped_z-reference)>focus_profile.stable:
                                raise RuntimeError('待复核点后未确认返回原参考 Z')
                    except (RuntimeError,ValueError,OSError,KeyError,TypeError) as exc:
                        record['错误']=str(exc)
                        raise
                    finally:
                        with (folder/'ROI逐点记录.jsonl').open('a',encoding='utf-8') as f:
                            f.write(json.dumps(record,ensure_ascii=False,allow_nan=False)+'\n')

                def scan_precision_point(i,row):
                    previous=report['最近成功精扫Z']
                    reference=previous if previous is not None else report['首点参考Z']
                    offset=ROI_FOCUS_OFFSET if fine4 is not None else ten_scan['profile']['focus_offset_z']
                    seed=max(focus_profile.search[0],round(reference)-offset)
                    result,output=focus_scan_point(f'{i:06d}',seed,save=True)
                    saved=result['样本'][-1]
                    image=output/saved['image_path']
                    if not image.is_file() or image.stat().st_size!=saved['bytes']:
                        raise RuntimeError(f'{magnification} 合焦图未通过文件保存核对')
                    report['最近成功精扫Z']=result['焦点实际Z']
                    report['实际保存照片数']+=1
                    record=dict(顺序=i,行=row['行'],列=row['列'],物镜=magnification,实际X=saved['after']['X'],
                                实际Y=saved['after']['Y'],焦点实际Z=result['焦点实际Z'],
                                照片=image.relative_to(folder).as_posix())
                    with (folder/f'{magnification[:-1]}倍逐点记录.jsonl').open('a',encoding='utf-8') as stream:
                        stream.write(json.dumps(record,ensure_ascii=False,allow_nan=False)+'\n')

                try:
                    snapshot={'动作':op,'走位方式':mode,'运动':cfg,'连接':conn}
                    if focus_profile:
                        snapshot['对焦配置']=focus_scan['profile']
                    if next_request:
                        snapshot['10倍接扫配置']=followup
                    (folder/'运行参数快照.json').write_text(json.dumps(snapshot,ensure_ascii=False,indent=2),encoding='utf-8')
                    callback=None
                    if op in ('scan','full_cycle'):
                        planner.write_plan(folder,rows)
                        reserve=planner.reservation(dict(c,到位容差=cfg['位置允许误差']),rows,folder,requested)
                        def callback(i,target,actual,probe):
                            nonlocal checks
                            reserve(i,target,actual,probe)
                            if cycle:s.homing.stationary(api,handle,{'Z':z_target},limits,check_cycle_stop,samples=1)
                            if roi_scan is not None:
                                scan_roi_point(i,rows[i-1],target)
                            elif precision_scan is not None:
                                scan_precision_point(i,rows[i-1])
                            elif photos:
                                before=probe();fresh=time.monotonic_ns();token=f'{current_id}:{i}'
                                if any(abs(before[a]-target[a])>TOLERANCE[a] for a in ('X','Y')):
                                    raise RuntimeError('拍前 XY 超出停稳容差')
                                got=camera_request('capture',token,**(dict(settle=settle,discard=discard) if cycle else {}))
                                if not isinstance(got.get('received'),int) or not fresh<=got['received']<=time.monotonic_ns():
                                    raise RuntimeError('相机未返回停稳后的新帧')
                                if requested():raise RuntimeError('采图已取消')
                                if cycle:s.homing.stationary(api,handle,{'Z':z_target},limits,check_cycle_stop,samples=1)
                                after=probe()
                                if any(abs(after[a]-target[a])>TOLERANCE[a] or abs(after[a]-before[a])>TOLERANCE[a] for a in ('X','Y')):
                                    raise RuntimeError('拍后 XY 超出停稳容差，未保存')
                                if requested():raise RuntimeError('采图已取消')
                                row=rows[i-1]
                                saved=camera_request('commit',token,output=report['质检目录'],row=row['行'],column=row['列'],
                                                     actual=[before['X'],before['Y']],target=[target['X'],target['Y']],fresh_after=fresh)
                                report['实际保存照片数']+=1
                                if cycle and saved.get('quality_error'):
                                    raise RuntimeError('原图已保存，九宫格评分失败：'+str(saved['quality_error']))
                            checks+=1
                            send('reserved',完成点=i,总点数=len(points),目录=str(folder),走位方式=mode,相机接入=photos or rough,实际保存照片数=report['实际保存照片数'])
                    send('running',动作=op,目录=str(folder),总点数=len(points),走位方式=mode,开始时间=start_wall)
                    active_axes.update('XY')
                    if cycle:
                        homing_axes_used.add('Z')
                        active_axes.add('Z')
                        if cycle['扫前回零'] or cycle['扫后回零']:
                            motion_confirmed=cross_turn_confirmed=False
                        check_cycle_stop()
                        targets=cfg['起点']
                        for axis in 'XYZ':
                            s.homing.verify_limits(api,handle,axis,limits[axis],z_target if axis=='Z' else targets[axis])
                        if cycle['扫前回零']:home_cycle('扫前回零')
                        s.homing.stationary(api,handle,{'Z':0},limits,check_cycle_stop)
                        info=stage_cycle('XY直达起点')
                        start={a:m.value(api,'Nim_get_currentPosition',handle,m.AXES[a]) for a in 'XY'}
                        route=list(dict.fromkeys([(start['X'],start['Y']),(targets['X'],start['Y']),
                                                  (targets['X'],targets['Y'])]))
                        direct=dict(cfg,起点=start,速度=dict.fromkeys('XY',min(velocity,20000)),
                                    加速度=dict.fromkeys('XY',25000),减速度=dict.fromkeys('XY',25000))
                        direct['单段超时秒']=route_timeout(direct,route)
                        info.update(定位路线=route,单段超时秒=direct['单段超时秒'])
                        if len(route)>1:
                            m.run_motion(api,handle,direct,info,event,requested,points=route)
                            if (not info['运动完成'] or len(info['停止验证'])!=2
                                    or not all(x['快速停止返回及回读静止'] for x in info['停止验证'])):
                                raise RuntimeError('XY定位停止未验证')
                        s.homing.stationary(api,handle,dict(targets,Z=0),limits,check_cycle_stop)
                        info['完成']=True
                        if cycle['升Z']:
                            info=stage_cycle('4×焦点对位')
                            s.homing.move_to_focus(api,handle,cycle,limits['Z'],
                                segment_seconds(abs(z_target),cycle['Z速度'],25000,25000),check_cycle_stop,event)
                            s.homing.stationary(api,handle,dict(targets,Z=z_target),limits,check_cycle_stop)
                            info['完成']=True
                        if cycle['清晰度暂停']:
                            info=stage_cycle('清晰度确认')
                            token=f'{current_id}:clarity'
                            info.update(状态='等待人工确认',自动评价=None)
                            if clarity_evaluator is not None:
                                info['自动评价']=clarity_evaluator(dict(targets,Z=z_target))
                            send('cycle_pause',token=token,检查=info)
                            limit=min(deadline,time.monotonic()+300)
                            while True:
                                check_cycle_stop()
                                if time.monotonic()>=limit:raise RuntimeError('清晰度确认等待超时')
                                s.homing.stationary(api,handle,dict(targets,Z=z_target),limits,check_cycle_stop,samples=1)
                                try:answer=camera_replies.get(timeout=.15)
                                except Empty:continue
                                if answer.get('op')=='cycle_continue' and answer.get('id')==current_id and answer.get('token')==token:
                                    check_cycle_stop()
                                    info.update(完成=True,状态='人工确认清晰',确认时间=r.now())
                                    event({'事件':'人工确认清晰'})
                                    break
                        info=stage_cycle('弓字扫描')
                        m.run_motion(api,handle,cfg,report,event,requested,points=points,on_arrival=callback)
                        check_cycle_stop()
                        xy_stop=report['停止验证']
                        if (not report['运动完成'] or report.get('记录错误') or checks!=len(points)
                                or len(xy_stop)!=2 or not all(x['快速停止返回及回读静止'] for x in xy_stop)):
                            raise RuntimeError('扫描未完整完成或停止未确认')
                        if photos:
                            batch=camera_request('finish',f'{current_id}:batch')
                            if batch.get('batch')!=report['质检目录'] or batch.get('saved')!=checks:
                                raise RuntimeError('九宫格批次目录或保存计数未核对通过')
                            report['质检批次已封账']=True
                            report['逐视野停拍']=True
                        info.update(完成=True,完成点=checks)
                        if cycle['扫后回零']:
                            home_cycle('扫后回零')
                            report['停止验证']=report['阶段结果']['扫后回零']['停止验证']
                        else:
                            s.homing.stationary(api,handle,{'Z':z_target},limits,check_cycle_stop)
                            report['Z原位静止已验证']=True
                        check_cycle_stop()
                        report['已完成全流程']=True
                    elif op in ('goto','origin','scan'):
                        xy_phase='XY绝对定位' if op=='goto' else '快速回起点'
                        origin=report if op!='scan' else report.setdefault('定位记录',{})
                        send('scan_phase',阶段=f'正在{xy_phase}并核对静止…')
                        def origin_event(row):
                            event(dict(row,事件=('直达_' if op=='goto' else '归位_')+row['事件']))
                        def entry_requested():
                            if requested():
                                return True
                            if ten_scan is not None:
                                verified_bottom(api,handle,s,entry_bottom_limit)
                            return False
                        try:
                            verify_origin(api,handle,cfg,origin,origin_event,entry_requested,m,
                                          purpose='指定位置' if op=='goto' else '扫描起点',stay=single_roi)
                            if op=='scan':
                                if focus_profile:
                                    xy_phase='首点对焦'
                                    first_seed=focus_profile.search[0]
                                    if ten_scan is not None:
                                        verified_bottom(api,handle,s,entry_bottom_limit)
                                    send('scan_phase',阶段=f'{magnification} 起点已停稳，先自动对焦建立参考 Z…')
                                    first,_=focus_scan_point('首点',first_seed,save=False,
                                                             enter_from_clearance=ten_scan is not None)
                                    report['首点参考Z']=first['焦点实际Z']
                                if rough and not requested():
                                    stream_attempted=True
                                    camera_request('stream_capture_start',f'{current_id}:stream',output=str(folder),interval_ms=interval)
                                send('scan_phase',阶段='起点静止核对通过，开始扫描…')
                                if requested():
                                    origin['定位移动后停止验证']=origin['停止验证']
                                    origin['停止验证']=[]
                                    m.stop_axes(api,handle,cfg,'XY',origin,origin_event)
                                    raise RuntimeError('开始扫描前收到停止或断开请求')
                                xy_phase='弓字扫描'
                                if rough:pose_reads=ColumnPoseReads(api,rows)
                                m.run_motion(pose_reads if rough else api,handle,cfg,report,event,requested,points=points,on_arrival=callback)
                        finally:
                            if op=='scan' and xy_phase in ('快速回起点','首点对焦'):
                                report['停止验证']=origin['停止验证']
                    else:
                        m.run_motion(api,handle,cfg,report,event,requested,points=points,on_arrival=callback)
                except (RuntimeError,ValueError,OSError,KeyError,TypeError) as exc:
                    report['错误']=str(exc)
                    if xy_phase:report['失败阶段']=xy_phase
                if cycle and (report.get('错误') or requested()):
                    if emergency is None:emergency=s.homing.fast_stop_cycle(api,handle)
                    report['停止验证']=[]
                    stop_rows=s.homing.stop_and_restore_axes(api,handle,'ZXY',10,report,event,skip_faststop='ZXY')
                    for row in stop_rows:
                        if row['轴'] in emergency:
                            row.update(快速停止返回及回读静止=False,错误=emergency[row['轴']])
                    try:
                        event({'事件':'完整流程中止后三轴停止核对','核对':stop_rows})
                    except OSError as exc:
                        report.setdefault('记录错误',[]).append(str(exc))
                    report['已完成全流程']=False
                last_stop=report['停止验证']
                timed_out=time.monotonic()>=deadline
                if requested() and not report.get('错误'):
                    report['错误']='本次动作超过总时限' if timed_out else '本次动作已收到停止或断开请求'
                report['停止回读已验证']=len(last_stop)==(3 if cycle and (not report['已完成全流程'] or cycle['扫后回零']) else 2) and all(
                    v['快速停止返回及回读静止'] and v.get('已恢复位置模式1',True) for v in last_stop)
                if focus_profile and focus_lockout:
                    report['停止回读已验证']=False
                focus_lockout |= bool(last_stop) and not report['停止回读已验证']
                if stream_attempted:
                    # The motion runner has already executed its stop path before I/O or camera drain.
                    stream_error=report.get('错误') or (None if report['运动完成'] and report['停止回读已验证'] else '走列或停止回读未确认')
                    poses=False
                    if pose_reads is not None:
                        pose_reads.end_segment()
                        try:
                            (folder/'位姿样本.json').write_text(json.dumps(dict(windows=pose_reads.windows,
                                samples=list(pose_reads.samples),clock=time.get_clock_info('monotonic').implementation),
                                ensure_ascii=False,allow_nan=False),encoding='utf-8')
                            poses=True
                        except (OSError,ValueError) as exc:
                            report['位姿记录错误']=str(exc)
                            stream_error=stream_error or str(exc)
                    try:
                        result=camera_request('stream_capture_stop',f'{current_id}:seal',output=str(folder),poses=poses,error=stream_error)
                        if result.get('batch')!=str(folder):raise RuntimeError('粗扫批次未封账')
                        report.update(实际保存照片数=result['saved'],丢帧数=result['dropped_frames'],
                            已插值定位帧数=result['positioned'],位置未确认帧数=result['unconfirmed'],
                            相机曝光增益回读=result['camera_properties'],连续抽帧统计=result)
                        if stream_error or result['reason'] or not result['saved']:
                            raise RuntimeError(stream_error or result['reason'] or '粗扫未收到可保存的帧')
                    except (OSError,RuntimeError,KeyError,ValueError) as exc:
                        report['抽帧错误']=str(exc)
                        if not report.get('错误'):report['错误']=str(exc)
                    if requested() and not report.get('错误'):report['错误']='封账期间收到停止或断开请求'
                valid=not report.get('错误') and not report.get('记录错误')
                if cycle:
                    success=bool(valid and report['已完成全流程'] and report['停止回读已验证'])
                    report['真实运动已验证']=success
                    report['完成走位核对点数']=checks
                    report['逐视野停稳已验证']=checks==len(points) and mode==POINT
                elif op in ('goto','origin'):
                    success=bool(valid and report.get('定位目标已验证' if op=='goto' else '定位起点已验证'))
                    report['真实运动已验证']=success and not report.get('无需移动',False)
                else:
                    success=bool(valid and report['运动完成'] and len(report.get('实际到位点',[]))==len(points)
                                 and report['停止回读已验证'] and (op!='scan' or checks==len(points)))
                    report['真实运动已验证']=success
                    if op=='scan':
                        if precision_scan is not None and report['实际保存照片数']!=len(points):
                            success=report['真实运动已验证']=False
                            if '错误' not in report:report['错误']=f'{magnification} 正式照片数与计划点不一致'
                        report['完成走位核对点数']=checks
                        report['逐视野停稳已验证']=success and mode==POINT
                report['结束时间']=r.datetime.now(r.TZ).isoformat(timespec='milliseconds')
                report['时间']=report['结束时间']
                report['总耗时秒']=round(time.monotonic()-started_action,3)
                result_path=folder/('全流程结果.json' if cycle else '扫描结果.json')
                write_json(result_path,report)
                if next_request is not None and success:
                    try:
                        if roi_scan is not None and not roi_scan_ready_for_switch(report,len(points)):
                            raise RuntimeError('4× 点位和照片清单未封账，不启动换镜')
                        if whole_roi and fine4 is not None:
                            next_points=request['10倍精扫路线']
                        elif whole_roi and roi_regions:
                            fine_points,next_points=precision_routes([xy for xy,_ in roi_regions],calibration,
                                                                     TOLERANCE,c['最多点数'])
                        elif whole_roi:
                            next_points=[]
                        else:
                            next_points=plan_roi_points(roi_regions,calibration,focus_profile.camera_size,
                                                        TOLERANCE,c['最多点数'])
                        if not next_points:
                            report['接扫状态']='4× 未检出确认 ROI，本片接扫结束'
                            write_json(result_path,report)
                            send('finished',成功=True,结果=report,目录=str(folder),位置=positions())
                            continue
                        ten_cfg,_,_,next_points=motion_config(next_request,s,roi_points=next_points)
                        limits=[(max(low,ten_cfg['安全范围'][a][0]),min(high,ten_cfg['安全范围'][a][1]))
                                for a,(low,high) in zip('XY',target_profile.xy)]
                        if not all(all(low+TOLERANCE[a]<v<high-TOLERANCE[a]
                                       for a,v,(low,high) in zip('XY',point,limits))
                                   for point in next_points):
                            raise ValueError('10× ROI 拍摄点超出核准 XY 行程或对焦范围')
                        report['10倍计划ROI视野数']=len(next_points)
                        check_stop()
                        if whole_roi and fine4 is None:
                            fine_request=dict(request)
                            fine_request.pop('roi_scan')
                            fine_request.update(focus_scan_4x=roi_scan,前序4倍目录=str(folder))
                            fine_request['10倍精扫路线']=next_points
                            fine_cfg,_,_,fine_points=motion_config(fine_request,s,roi_points=fine_points)
                            if not all(all(max(low,fine_cfg['安全范围'][a][0])+TOLERANCE[a]<v<
                                               min(high,fine_cfg['安全范围'][a][1])-TOLERANCE[a]
                                               for a,v,(low,high) in zip('XY',point,focus_profile.xy))
                                       for point in fine_points):
                                raise ValueError('4× ROI 精扫点超出核准 XY 行程或对焦范围')
                            if not all(park[i]+TOLERANCE[a]<fine_points[-1][i]<park[i+2]-TOLERANCE[a]
                                       for i,a in enumerate('XY')):
                                raise ValueError('4× 精扫终点超出已核准的换镜 XY 行程')
                            report['接扫状态']='4× 概扫已结束，开始 4× ROI 精扫'
                            report['4倍精扫计划视野数']=len(fine_points)
                            write_json(result_path,report)
                            queued_roi=(fine_request,fine_points,None)
                            deferred.appendleft(fine_request)
                            send('scan_phase',阶段=report['接扫状态'])
                            continue
                        report['接扫状态']='4× 已结束，开始换到 10×'
                        write_json(result_path,report)
                        send('scan_phase',阶段=report['接扫状态'])
                        handoff=change_objective(target_slot,auto_lower_z=True,automatic=True,bottom_limit=bottom_limit)
                        landed=handoff['result'] or {}
                        if (handoff['success'] is not True or handoff['stop_unverified']
                                or landed.get('confirmation') not in ('encoder','seating_di')
                                or landed.get('slot')!=target_slot or landed.get('objective')!='10×'):
                            raise RuntimeError(handoff['error'] or '10× 目标孔位尚未确认')
                        check_stop()
                        if (not target_profile.outer[0]<landed['z']<target_profile.outer[1]
                                or not abs(landed['r']-target_profile.r)<target_profile.r_tol):
                            raise RuntimeError('换镜后的 R/Z 回读与 10× 对焦配置不符')
                        node=s.R.AXES['Z']
                        for key,value in zip(('Velocity','Accel','Decel'),
                                             (target_profile.velocity,target_profile.accel,target_profile.decel)):
                            check_stop()
                            verified_bottom(api,handle,s,bottom_limit)
                            s.R.checked(api,'Nim_set_profile'+key,handle,node,value)
                        SiteFocus(api,handle,s,target_profile,lambda:stop.is_set() or closing.is_set()).verify_profile()
                        deadline=time.monotonic()+6
                        settings=target_profile.camera_properties
                        camera=camera_request('set_props',f'{current_id}:10x-camera',values=settings)
                        if camera.get('errors') or any((camera.get('values') or {}).get(k)!=v for k,v in settings.items()):
                            raise RuntimeError('10× 相机参数未通过设置与回读核对')
                        check_stop()
                        report['接扫状态']='10× 到位已核对，准备开始下一轮采图'
                        report['换镜确认']=landed
                        write_json(result_path,report)
                        next_request['前序4倍目录']=str(folder)
                        queued_roi=(next_request,next_points,bottom_limit)
                        deferred.appendleft(next_request)
                        send('scan_phase',阶段=report['接扫状态'])
                        continue
                    except (RuntimeError,ValueError,OSError,KeyError,TypeError) as exc:
                        success=False
                        report.update(接扫状态='未继续',错误=str(exc))
                        if focus_lockout:
                            report['停止回读已验证']=False
                        write_json(result_path,report)
                send('finished',成功=success,结果=report,目录=str(folder),位置=positions())
                # A receiver immediately sets stop for both commands. Clear only when that command is acknowledged.
            except (RuntimeError,ValueError,OSError,KeyError,TypeError) as exc:send('error',错误=str(exc))
            if request.get('op')=='stop':stop.clear()
    except (RuntimeError,ValueError,OSError,KeyError,TypeError) as exc:send('error',阶段=stage,错误=str(exc))
    finally:
        switching.clear()
        if active_axes:
            last_stop=stop_registered()
        for name,args in ([('Nim_master_stop',(handle,))] if started else [])+([('Nim_destroy_master',(handle,))] if created else [])+([('Nim_clean',())] if initialized else []):
            try:
                if name=='Nim_clean':api.Nim_clean()
                else:r.checked(api,name,*args)
            except Exception as exc:errors.append(str(exc))
        send('disconnected',通信连接已关闭=bool(started and not errors),清理错误=errors,停止验证=last_stop)
    return connection_reported and not errors



def receive_commands(fd,commands,stop,closing,finished,s,camera_replies=None,switching=None):
    """Poll the Windows pipe; never block in Python's buffered stdin at shutdown.

    PeekNamedPipe supports anonymous pipes: https://learn.microsoft.com/windows/win32/api/namedpipeapi/nf-namedpipeapi-peeknamedpipe
    This is the only reader of the handle; consume only the reported available bytes.
    """
    import msvcrt
    from ctypes import wintypes as W
    kernel=C.WinDLL('kernel32',use_last_error=True)
    peek=kernel.PeekNamedPipe
    peek.argtypes=(W.HANDLE,C.c_void_p,W.DWORD,C.c_void_p,C.POINTER(W.DWORD),C.c_void_p);peek.restype=W.BOOL
    handle=msvcrt.get_osfhandle(fd);buffer=b''
    def end(reason=None):
        stop.set();closing.set()
        row={'id':0,'op':'disconnect'}
        if reason:row['接收错误']=reason
        try:commands.put_nowait(row)
        except Exception:pass
    try:
        while not finished.is_set():
            count=W.DWORD()
            if not peek(handle,None,0,None,C.byref(count),None):
                error=C.get_last_error()
                if error in (109,232):end()
                else:end('读取控制管道失败：'+str(error))
                return
            if not count.value:
                finished.wait(.025);continue
            raw=os.read(fd,min(count.value,65536))
            if not raw:end();return
            buffer+=raw
            while b'\n' in buffer:
                line,buffer=buffer.split(b'\n',1)
                if len(line)>65536:raise ValueError('请求过长')
                request=json.loads(line.decode('utf-8'));validate_request(request,s)
                if request['op'] in ('camera_reply','cycle_continue'):
                    if camera_replies is None:raise ValueError('相机回执未启用')
                    camera_replies.put_nowait(request)
                    continue
                if request['op'] in ('stop','disconnect'):stop.set()
                if request['op']=='disconnect':closing.set()
                if switching is not None:request['_switch_busy']=switching.is_set()
                commands.put_nowait(request)
                if request['op']=='disconnect':return
            if len(buffer)>65536:raise ValueError('请求过长')
    except Exception as exc:
        if not finished.is_set():end('控制请求无效：'+str(exc))


@contextmanager
def sdk_environment(root):
    previous_path=os.environ.get('PATH')
    previous_dir=Path.cwd()
    os.environ['PATH']=str(root)+(os.pathsep+previous_path if previous_path else '')
    try:
        with os.add_dll_directory(str(root)):
            os.chdir(root)
            yield
    finally:
        try:
            os.chdir(previous_dir)
        finally:
            if previous_path is None:os.environ.pop('PATH',None)
            else:os.environ['PATH']=previous_path


def cli(*, allow_homing=True):
    s=engine(allow_homing=allow_homing)
    def emit(row):print(WIRE+json.dumps(row,ensure_ascii=False,allow_nan=False),flush=True)
    commands=Queue(maxsize=32);stop=Event();closing=Event();finished=Event();switching=Event()
    camera_replies=Queue(maxsize=32)
    receiver=Thread(target=receive_commands,args=(sys.stdin.fileno(),commands,stop,closing,finished,s,camera_replies,switching),daemon=False)
    receiver.start();stage='等待连接配置'
    try:
        try:initial=commands.get(timeout=30)
        except Empty:raise ValueError('未收到连接配置')
        validate_request(initial,s)
        if initial['op']!='connect':raise ValueError(initial.get('接收错误','连接请求已取消'))
        conn=initial['connection']
        if not isinstance(conn,dict) or set(conn)!={'SDK目录','串口'} or not isinstance(conn['SDK目录'],str):raise ValueError('连接设置不完整')
        conn['SDK目录']=str(Path(conn['SDK目录']).resolve())
        import re
        if not isinstance(conn['串口'],str) or not re.fullmatch(r'COM[1-9][0-9]*',conn['串口']):raise ValueError('串口无效')
        stage='检查运行环境和SDK文件'
        cfg=dict(conn,读取轴=['X','Y'],连接参数=dict(s.R.CONNECTION),老师已确认厂家初始化=True,总超时秒=30)
        checks=s.R.preflight(cfg)
        if not all(v['通过'] for v in checks):
            emit({'event':'error','阶段':stage,'错误':'运行环境或SDK关键文件不完整','预检':checks});return 1
        if closing.is_set():raise ValueError('连接请求已取消，未打开设备')
        root=Path(conn['SDK目录']);stage='加载厂家SDK DLL'
        emit({'event':'stage','阶段':stage})
        with sdk_environment(root):
            api=C.CDLL(str(root/'NimServoSDK.dll'))
            stage='绑定厂家SDK接口'
            log=api.Nim_setLogFlags;log.argtypes=(C.c_int,);log.restype=None;log(0)
            signatures=s.R.SIGNATURES|s.M.MOTION|(s.homing.SIGNATURES if s.homing else {})
            for name,args in signatures.items():
                fn=getattr(api,name);fn.argtypes=args;fn.restype=None if name=='Nim_clean' else C.c_int
            for name,args in (s.R.MOTION_READ_SIGNATURES|{'Nim_get_DIs':R_DI_SIGNATURE}).items():
                if name not in signatures and (fn:=getattr(api,name,None)) is not None:
                    fn.argtypes=args;fn.restype=C.c_int
            connected=session(api,conn,commands,stop,emit,s,initial['id'],closing,camera_replies,switching=switching)
        return 0 if connected else 1
    except Exception as exc:
        emit({'event':'error','阶段':stage,'错误':str(exc)});return 1
    finally:
        finished.set();receiver.join(timeout=2)
        if receiver.is_alive():raise RuntimeError('控制指令接收线程未退出，禁止报告正常关闭')
