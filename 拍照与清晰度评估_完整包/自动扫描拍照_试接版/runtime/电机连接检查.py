"""x64独立读取源码。默认仅离线；按厂家初始化读取，不含运动接口。"""
import argparse
import ctypes as C
from datetime import datetime, timezone, timedelta, timezone, timedelta
import json
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time

BASE = Path(__file__).resolve().parent
TZ = timezone(timedelta(hours=8))
TZ = timezone(timedelta(hours=8))
AXES = {'X':1, 'Y':2, 'Z':3, 'R':4}
CONNECTION = {'Baudrate':115200,'Parity':'N','DataBits':8,'StopBits':1,'PDOIntervalMS':10,'SyncIntervalMS':0}
SIGNATURES = {
 'Nim_init':(C.c_char_p,), 'Nim_clean':(),
 'Nim_create_master':(C.c_int,C.POINTER(C.c_uint)), 'Nim_destroy_master':(C.c_uint,),
 'Nim_master_run':(C.c_uint,C.c_char_p), 'Nim_master_stop':(C.c_uint,),
 'Nim_master_changeToPreOP':(C.c_uint,),
 'Nim_scan_nodes':(C.c_uint,C.c_int,C.c_int),
 'Nim_is_online':(C.c_uint,C.c_int),
 'Nim_load_params':(C.c_uint,C.c_int,C.c_char_p),
 'Nim_get_currentPosition':(C.c_uint,C.c_int,C.POINTER(C.c_double),C.c_int),
 'Nim_get_statusWord':(C.c_uint,C.c_int,C.POINTER(C.c_ushort),C.c_int),
 'Nim_get_unitsFactor':(C.c_uint,C.c_int,C.POINTER(C.c_double)),
}
MOTION_READ_SIGNATURES = {
 'Nim_get_profileVelocity':(C.c_uint,C.c_int,C.POINTER(C.c_double)),
 'Nim_get_profileAccel':(C.c_uint,C.c_int,C.POINTER(C.c_double)),
 'Nim_get_profileDecel':(C.c_uint,C.c_int,C.POINTER(C.c_double)),
 'Nim_get_posLimit':(C.c_uint,C.c_int,C.POINTER(C.c_double),C.POINTER(C.c_double)),
 'Nim_get_workModeDisplay':(C.c_uint,C.c_int,C.POINTER(C.c_int),C.c_int),
 'Nim_get_currentMotorSpeed':(C.c_uint,C.c_int,C.POINTER(C.c_int),C.c_int),
}


def read_motion_parameters(api,handle,cfg,report):
    """仅调用getter，供现场核对运动准备参数；不发使能、设置、运动。"""
    report['XY运动参数']={}
    for axis in cfg['读取轴']:
        if axis not in ('X','Y'): raise ValueError('运动参数选项仅允许X/Y读取轴')
        node=AXES[axis];row={};report['XY运动参数'][axis]=row
        for name,key in [('Nim_get_profileVelocity','当前轮廓速度'),('Nim_get_profileAccel','当前轮廓加速度'),('Nim_get_profileDecel','当前轮廓减速度')]:
            val=C.c_double(float('nan'));checked(api,name,handle,node,C.byref(val))
            if not math.isfinite(val.value): raise ValueError(axis+key+'不是有效数值')
            row[key]=val.value
        lo,hi=C.c_double(float('nan')),C.c_double(float('nan'))
        checked(api,'Nim_get_posLimit',handle,node,C.byref(lo),C.byref(hi))
        if not all(math.isfinite(v) for v in (lo.value,hi.value)): raise ValueError(axis+'设备位置限制不是有效数值')
        row['设备位置限制']=[lo.value,hi.value]
        for name,key in [('Nim_get_workModeDisplay','工作模式原码'),('Nim_get_currentMotorSpeed','当前转速rpm')]:
            val=C.c_int();checked(api,name,handle,node,C.byref(val),1);row[key]=val.value
    report['运动参数说明']='仅真实读取现有设置。设备位置限制不等于机械安全行程；当前速度和加减速度不自动视为适合本次测试。'


NEEDED=['NimServoSDK.dll','AbstractMaster.dll','Global.dll','Qt5Core.dll','ModbusMaster.dll',
        'modbus.dll','DataBase.dll','Qt5Sql.dll','MSVCP120.dll','MSVCR120.dll','Config.db',
        'Modbus.db','sqldrivers/qsqlite.dll']


def now(): return datetime.now(TZ).isoformat(timespec='seconds')


def unique(pairs):
    d={}
    for k,v in pairs:
        if k in d: raise ValueError(f'字段重复：{k}')
        d[k]=v
    return d


def load_config(path):
    if path.stat().st_size>65536: raise ValueError('配置过大')
    d=json.loads(path.read_text(encoding='utf-8-sig'),object_pairs_hook=unique)
    keys={'SDK目录','串口','读取轴','老师已确认厂家初始化','总超时秒','连接参数'}
    if not isinstance(d,dict) or set(d)!=keys: raise ValueError('配置缺字段或含未知字段')
    if d['SDK目录'] is not None:
        if type(d['SDK目录']) is not str or not d['SDK目录'].strip() or '\0' in d['SDK目录']:
            raise ValueError('SDK目录必须是路径或null')
        d['SDK目录']=str((path.parent/d['SDK目录']).resolve())
    a=d['读取轴']
    if not isinstance(a,list) or not a or any(type(x) is not str or x not in AXES for x in a) or len(set(a))!=len(a):
        raise ValueError('读取轴须从X、Y、Z、R选择且不能重复')
    if type(d['总超时秒']) is not int or not 5<=d['总超时秒']<=60: raise ValueError('超时须为5至60秒整数')
    if type(d['老师已确认厂家初始化']) is not bool: raise ValueError('老师确认须为true或false')
    c=d['连接参数']
    if not isinstance(c,dict) or set(c)!=set(CONNECTION) or any(type(c[k]) is not type(v) or c[k]!=v for k,v in CONNECTION.items()):
        raise ValueError('通信参数与已确认设置不符')
    if d['串口'] is not None and (type(d['串口']) is not str or not re.fullmatch(r'COM[1-9][0-9]*',d['串口'])):
        raise ValueError('串口填写如COM3，不要填说明文字')
    return d


def require_x64(path):
    with path.open('rb') as f:
        dos=f.read(64)
        if len(dos)!=64 or dos[:2]!=b'MZ': raise ValueError(f'不是PE文件：{path.name}')
        f.seek(struct.unpack_from('<I',dos,60)[0]);h=f.read(26)
    if (len(h)!=26 or h[:4]!=b'PE\0\0' or struct.unpack_from('<H',h,4)[0]!=0x8664
            or struct.unpack_from('<H',h,24)[0]!=0x20b or not struct.unpack_from('<H',h,22)[0]&0x2000):
        raise ValueError(f'需要x64 DLL，不能使用C#示例旁的32位DLL：{path.name}')


def preflight(cfg):
    rows=[]
    def check(name, fn):
        try: fn(); rows.append({'项目':name,'通过':True})
        except (OSError,ValueError) as e: rows.append({'项目':name,'通过':False,'原因':str(e)})
    def env():
        if sys.platform!='win32' or struct.calcsize('P')!=8: raise ValueError('需要Windows64位Python，不是旧x86环境')
    def sdk():
        if cfg['SDK目录'] is None: raise ValueError('SDK目录未填，请选择已解压的完整x64 bin路径')
        root=Path(cfg['SDK目录'])
        missing=[n for n in NEEDED if not (root/n).is_file() or not (root/n).stat().st_size]
        if missing: raise ValueError('SDK关键文件缺少：'+'、'.join(missing))
        for n in NEEDED:
            if n.lower().endswith('.dll'): require_x64(root/n)
    def port():
        if cfg['串口'] is None: raise ValueError('实际COM号未填；现场插线后确认')
    check('64位运行环境',env);check('SDK关键文件和位数',sdk);check('串口已填写',port)
    return rows


def checked(api,name,*args):
    code=getattr(api,name)(*args)
    if code!=0: raise RuntimeError(f'{name} 返回错误码 {code}')


def protocol(api,cfg,action=None,*,scan_range=(1,7)):
    """登记节点和参数表后读数；默认读取不传action；可选只读参数及独立XY入口可复用连接。"""
    r={'节点结果':[],'清理错误':[],'通信连接已关闭':False,'初始化方式':'厂家流程 PreOP 扫描1-7 加载Modbus.db 后SDO读取','流程记录':[]}
    initialized=created=started=False;handle=C.c_uint();stage='SDK初始化'
    try:
        checked(api,'Nim_init',(Path(cfg['SDK目录']).as_posix()+'/').encode('utf-8'));initialized=True
        stage='创建Modbus主站';checked(api,'Nim_create_master',2,C.byref(handle));created=True
        stage='打开通信主站';started=True
        checked(api,'Nim_master_run',handle,json.dumps(dict(cfg['连接参数'],SerialPort=cfg['串口'])).encode('utf-8'))
        stage='进入PreOP模式';checked(api,'Nim_master_changeToPreOP',handle)
        time.sleep(0.05)  # 厂商示例要求状态切换后延时50ms。
        r['流程记录'].append('PreOP成功，不切换OP模式')
        first,last=scan_range
        if type(first) is not int or type(last) is not int or not 1<=first<=last<=7:
            raise ValueError('扫描范围无效')
        if any(not first<=AXES[a]<=last for a in cfg['读取轴']): raise ValueError('读取轴不在扫描范围内')
        stage=f'扫描节点{first}至{last}';checked(api,'Nim_scan_nodes',handle,first,last)
        r['扫描范围']=[first,last]
        r['流程记录'].append(f'Nim_scan_nodes({first},{last})成功')
        r['初始化方式']=f'厂家流程 PreOP 扫描{first}-{last} 加载Modbus.db 后SDO读取'
        for axis in cfg['读取轴']:
            row={'轴':axis,'节点':AXES[axis],'读取时间':now(),'成功':False};r['节点结果'].append(row)
            try:
                stage=f'{axis}轴在线检查'
                online=api.Nim_is_online(handle,AXES[axis])
                if online!=1: raise RuntimeError(f'{axis}轴节点{AXES[axis]}未确认在线，返回值{online}')
                stage=f'{axis}轴加载Modbus参数表'
                checked(api,'Nim_load_params',handle,AXES[axis],b'Modbus.db')
                r['流程记录'].append(f'{axis}轴在线，Modbus.db已加载')
                stage=f'{axis}轴位置读取';pos=C.c_double(float('nan'))
                checked(api,'Nim_get_currentPosition',handle,AXES[axis],C.byref(pos),1)
                if not math.isfinite(pos.value): raise ValueError('无效位置数值')
                row['位置原数值']=pos.value
                stage=f'{axis}轴状态读取';sw=C.c_ushort()
                checked(api,'Nim_get_statusWord',handle,AXES[axis],C.byref(sw),1)
                row.update({'状态原码':f'0x{sw.value:04X}','成功':True})
                factor=C.c_double(float('nan'));code=api.Nim_get_unitsFactor(handle,AXES[axis],C.byref(factor))
                if code==0 and math.isfinite(factor.value) and factor.value>0: row['SDK单位因子']=factor.value
                else: row['单位因子说明']=f'未取得可信因子，返回码{code}；与NiMStudio的对应关系待核对'
            except (RuntimeError,ValueError) as e:
                row.update({'失败步骤':stage,'错误':str(e)});break
        if action is not None:
            if len(r['节点结果'])!=len(cfg['读取轴']) or not all(x['成功'] for x in r['节点结果']):
                raise RuntimeError('初始读取失败，不进入后续操作')
            stage='后续操作';action(api,handle,cfg,r)
    except (RuntimeError,ValueError,OSError) as e: r.update({'失败步骤':stage,'错误':str(e)})
    finally:
        actions=[]
        if started: actions.append(('Nim_master_stop',(handle,)))
        if created: actions.append(('Nim_destroy_master',(handle,)))
        if initialized: actions.append(('Nim_clean',()))
        for name,args in actions:
            try:
                if name=='Nim_clean': api.Nim_clean()
                else: checked(api,name,*args)
            except Exception as e: r['清理错误'].append(f'{name}: {e}')
        r['通信连接已关闭']=bool(started and not r['清理错误'])
    r['全部读取成功']=bool(len(r['节点结果'])==len(cfg['读取轴']) and all(x['成功'] for x in r['节点结果']) and not r.get('错误') and not r['清理错误'])
    return r


def live_worker(cfg,include_motion=False):
    root=Path(cfg['SDK目录'])
    with os.add_dll_directory(str(root)):
        old=Path.cwd()
        try:
            os.chdir(root);api=C.CDLL(str(root/'NimServoSDK.dll'))
            for name,args in (SIGNATURES | (MOTION_READ_SIGNATURES if include_motion else {})).items():
                f=getattr(api,name);f.argtypes=args;f.restype=None if name=='Nim_clean' else C.c_int
            return protocol(api,cfg,read_motion_parameters if include_motion else None)
        finally: os.chdir(old)


class Fake:
    """假数据替身，不访问SDK。"""
    def __init__(self,fail=None): self.calls=[];self.fail=fail
    def __getattr__(self,name):
        if name not in SIGNATURES: raise AttributeError(name)
        def call(*args):
            self.calls.append(name)
            if name==self.fail: return 9
            if name=='Nim_is_online': return 1
            if name=='Nim_create_master': args[1]._obj.value=1
            if name=='Nim_get_currentPosition': args[2]._obj.value=1200+args[1]
            if name=='Nim_get_statusWord': args[2]._obj.value=0x40
            if name=='Nim_get_unitsFactor': args[2]._obj.value=1
            return 0
        return call


def save_report(report,folder):
    folder.mkdir(parents=True,exist_ok=False)
    (folder/'原始读取记录.json').write_text(json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
    lines=[f'模式：{report["模式"]}',f'时间：{report["时间"]}',f'结论：{report["结论"]}',f'串口：{report.get("串口") or "未填写"}',
           '离线结果不能证明设备已连接。位置和状态原码待与NiMStudio核对。']
    for row in report.get('预检',[]): lines.append(f'预检 {row["项目"]}：'+('通过' if row['通过'] else row['原因']))
    for row in report.get('节点结果',[]):
        if row['成功']: lines.append(f'{row["轴"]}轴 {row["节点"]}号：读取成功；位置原数值={row["位置原数值"]}；状态原码={row["状态原码"]}')
        else: lines.append(f'{row["轴"]}轴 {row["节点"]}号：失败；{row.get("失败步骤")}；{row.get("错误")}')
    for axis,data in report.get('XY运动参数',{}).items():
        lines.append(axis+'运动参数：'+json.dumps(data,ensure_ascii=False))
    for key in ('失败步骤','错误','清理错误','说明','运动参数说明'):
        if report.get(key): lines.append(f'{key}：{report[key]}')
    if report['模式']=='真机只读': lines.append('通信清理：'+('按SDK返回完成' if report.get('通信连接已关闭') else '未确认，现场核对串口释放'))
    (folder/'读取结果说明.txt').write_text('\n'.join(lines)+'\n',encoding='utf-8-sig')


def main():
    p=argparse.ArgumentParser(description='默认离线预检，不自动连接设备。',allow_abbrev=False)
    mode=p.add_mutually_exclusive_group()
    for name in ('预检','离线演示','自检','读取真机'): mode.add_argument('--'+name,action='store_true')
    p.add_argument('--已与老师确认',action='store_true')
    p.add_argument('--附带XY运动参数',action='store_true',help='真机读取时附带现有速度、加减速度、设备限位及模式；不发运动命令')
    p.add_argument('--配置',type=Path,default=BASE/'现场连接配置.json')
    p.add_argument('--工作进程结果',type=Path,help=argparse.SUPPRESS)
    a=p.parse_args()
    if a.自检:
        import runpy
        runpy.run_path(str(BASE/'离线自检.py'),run_name='__main__');return 0
    mode='离线演示 假数据' if a.离线演示 else ('真机只读' if a.读取真机 else '离线预检')
    r={'模式':mode,'时间':now(),'结论':'未完成','节点结果':[],'设备真实读取成功':False}
    try:
        cfg=load_config(a.配置.resolve())
        if a.附带XY运动参数 and (not a.读取真机 or any(axis not in ('X','Y') for axis in cfg['读取轴'])):
            raise ValueError('附带XY运动参数须使用真机读取模式且读取轴仅含X/Y')
        r.update({'串口':cfg['串口'],'目标轴':cfg['读取轴'],'连接参数':cfg['连接参数'],'SDK目录':cfg['SDK目录']})
        if a.工作进程结果:
            if not(a.读取真机 and a.已与老师确认 and cfg['老师已确认厂家初始化']): raise ValueError('未明确确认，拒绝加载DLL')
            if not all(x['通过'] for x in preflight(cfg)): raise ValueError('工作进程预检未通过')
            a.工作进程结果.write_text(json.dumps(live_worker(cfg,a.附带XY运动参数),ensure_ascii=False,allow_nan=False),encoding='utf-8');return 0
        if a.离线演示:
            fake_cfg=dict(cfg,SDK目录=str(BASE),串口='COM999')
            r.update(protocol(Fake(),fake_cfg));r['结论']='仅假数据演示，不代表设备连接成功'
        else:
            r['预检']=preflight(cfg)
            if not all(x['通过'] for x in r['预检']): raise ValueError('预检未通过，不连接设备')
            if not a.读取真机: r['结论']='离线预检通过，未连接设备'
            else:
                if not a.已与老师确认 or not cfg['老师已确认厂家初始化']: raise ValueError('须老师核对电机型号、参数表和厂家初始化流程，在配置填true并传入--已与老师确认')
                with tempfile.TemporaryDirectory(prefix='nim_read_') as td:
                    target=Path(td)/'result.json'
                    snapshot=Path(td)/'confirmed_config.json'
                    snapshot.write_text(json.dumps(cfg,ensure_ascii=False,allow_nan=False),encoding='utf-8')
                    cmd=[sys.executable,'-I','-B','-X','utf8',str(Path(__file__).resolve()),'--配置',str(snapshot),'--读取真机','--已与老师确认','--工作进程结果',str(target)]
                    if a.附带XY运动参数: cmd.append('--附带XY运动参数')
                    child=subprocess.run(cmd,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=cfg['总超时秒'],creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
                    if child.returncode!=0 or not target.is_file(): raise RuntimeError('工作进程失败：'+child.stderr.decode('utf-8',errors='replace')[-2000:])
                    r.update(json.loads(target.read_text(encoding='utf-8')))
                r['结论']='所选节点读取成功，待与NiMStudio对照' if r['全部读取成功'] else '真实读取未通过，等待核对'
                r['设备真实读取成功']=bool(r['全部读取成功'])
                r['说明']='已按厂家主流程进行PreOP、扫描1-7、在线检查和Modbus.db加载，再读位置状态。未使能、清错、回零、切OP或发运动命令。型号适配、参数表副作用及实机读数仍须现场核对。'
    except subprocess.TimeoutExpired: r.update({'结论':'失败','错误':'SDK工作进程超时已结束；SDK清理未确认，现场核对串口释放'})
    except (OSError,ValueError,RuntimeError,KeyError,TypeError) as e: r.update({'结论':'失败','错误':str(e)})
    if a.工作进程结果:
        print(r.get('错误','工作进程失败'),file=sys.stderr);return 1
    category='真机读取' if a.读取真机 else ('离线演示' if a.离线演示 else '离线预检')
    folder=BASE.parent/'现场记录'/'连接首测'/category/datetime.now(TZ).strftime('%Y%m%d_%H%M%S_%f')
    save_report(r,folder);print(r['结论'])
    for axis,data in r.get('XY运动参数',{}).items(): print(axis+'运动参数：'+json.dumps(data,ensure_ascii=False))
    print('记录目录：'+str(folder))
    return 1 if r['结论']=='失败' or (a.读取真机 and not r.get('全部读取成功')) else 0


if __name__=='__main__': raise SystemExit(main())

