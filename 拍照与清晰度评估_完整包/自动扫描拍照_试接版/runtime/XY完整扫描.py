"""完整XY弓字扫描第一版：真机到位后预留拍摄时间；没有相机接口，不生成照片。"""
import argparse
import csv
import importlib.util
import json
import math
from pathlib import Path
import re
import sys
import time

BASE=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location('xy_motion',BASE/'XY弓字试走.py')
M=importlib.util.module_from_spec(spec);spec.loader.exec_module(M)
R=M.R
FIELDS=['顺序','行','列','预留照片名','目标X','目标Y','实际X','实际Y','时间','预留秒','状态']


def load(path):
    if path.stat().st_size>65536: raise ValueError('扫描配置过大')
    c=json.loads(path.read_text(encoding='utf-8-sig'),object_pairs_hook=R.unique)
    return validate_config(c,path.parent)


def validate_config(c,folder):
    c=dict(c) if isinstance(c,dict) else c
    keys={'说明','运动参数文件','玻片编号','保存目录','X起止','Y起止','每步最大移动量','每点预留拍摄秒','最多点数','总超时秒','全扫描安全范围','已确认全扫描范围及Z固定安全'}
    if not isinstance(c,dict) or set(c)-{'扫描快轴'}!=keys: raise ValueError('扫描配置字段缺失或多余')
    if c.get('扫描快轴','X') not in ('X','Y'):raise ValueError('扫描快轴须为X或Y')
    for key in ('运动参数文件','保存目录'):
        if type(c[key]) is not str or not c[key].strip() or '\0' in c[key]: raise ValueError(key+'无效')
        c[key]=str((folder/c[key]).resolve())
    # 编号放在文件夹层；图名只保留行列，禁止路径字符与Windows保留名称。
    if type(c['玻片编号']) is not str or not re.fullmatch(r'[A-Za-z0-9\u4e00-\u9fff_-]{1,24}',c['玻片编号']) or c['玻片编号'].upper() in {'CON','PRN','AUX','NUL',*[f'COM{i}' for i in range(1,10)],*[f'LPT{i}' for i in range(1,10)]}:
        raise ValueError('玻片编号用1至24个中文、字母、数字、下划线或短横线，不填患者姓名')
    for key in ('X起止','Y起止'):
        if not isinstance(c[key],list) or len(c[key])!=2 or not all(M.number(v) for v in c[key]) or c[key][0]==c[key][1]:
            raise ValueError(key+'须填写不同的起点与终点数值')
    for key in ('每步最大移动量','全扫描安全范围'):
        if not isinstance(c[key],dict) or set(c[key])!={'X','Y'}: raise ValueError(key+'须包含X/Y')
    for axis in ('X','Y'):
        if not M.number(c['每步最大移动量'][axis]) or c['每步最大移动量'][axis]<=0: raise ValueError(axis+'步距必须为正数')
        limits=c['全扫描安全范围'][axis]
        if not isinstance(limits,list) or len(limits)!=2 or not all(M.number(v) for v in limits) or not limits[0]<limits[1]: raise ValueError(axis+'全扫描安全范围无效')
    if not M.number(c['每点预留拍摄秒']) or not 0<=c['每点预留拍摄秒']<=10: raise ValueError('预留拍摄时间须为0至10秒')
    if type(c['最多点数']) is not int or not 4<=c['最多点数']<=10000: raise ValueError('最多点数须为4至10000整数')
    if not M.number(c['总超时秒']) or not 30<=c['总超时秒']<=43200: raise ValueError('总超时须为30至43200秒')
    if type(c['已确认全扫描范围及Z固定安全']) is not bool: raise ValueError('安全确认须为true或false')
    return c



def platform_parameters(path,confirmed=False):
    """Use the same saved controls as MotorControls.settings(), without importing Qt."""
    if path.stat().st_size>65536:raise ValueError('平台设置文件过大')
    saved=json.loads(path.read_text(encoding='utf-8-sig'),object_pairs_hook=R.unique)
    if not isinstance(saved,dict) or set(saved)!={'scan','port','sdk','speed','accel','step'}:
        raise ValueError('请选择平台保存的设备设置/显微镜控制.json')
    values=validate_config(saved['scan'],path.parent.parent)
    # The GUI restores these fields, while keeping the current bundle's motion file and internal limits.
    c=load(BASE/'XY完整扫描配置.json')
    for key in ('玻片编号','保存目录','X起止','Y起止','每步最大移动量','每点预留拍摄秒','全扫描安全范围'):
        c[key]=values[key]
    c['扫描快轴']=values.get('扫描快轴','X')
    c['已确认全扫描范围及Z固定安全']=bool(confirmed)
    for key,upper in [('speed',100000),('accel',125000)]:
        if not M.number(saved[key]) or not 0<saved[key]<=upper:raise ValueError('平台'+key+'超出允许范围')
    port=saved['port'];sdk=saved['sdk']
    if not isinstance(port,str) or not re.fullmatch(r'COM[1-9][0-9]*',port.strip().upper()):raise ValueError('平台串口未正确保存')
    if not isinstance(sdk,str) or not sdk.strip() or '\0' in sdk or not Path(sdk.strip()).is_absolute():
        raise ValueError('请在平台选择SDK的完整绝对路径并保存设置')
    conn={'SDK目录':str(Path(sdk.strip()).resolve()),'串口':port.strip().upper(),'读取轴':['X','Y'],
          '连接参数':dict(R.CONNECTION),'老师已确认厂家初始化':bool(confirmed),'总超时秒':30}
    profile={'速度':saved['speed'],'加速度':saved['accel'],'减速度':saved['accel']}
    return c,conn,profile

def coordinates(start,end,step):
    """最后一段可缩短，必须包含边界；不重复终点。"""
    n=math.ceil(abs(end-start)/step)
    direction=1 if end>start else -1
    return [start+direction*min(i*step,abs(end-start)) for i in range(n+1)]


def plan(c):
    counts=[math.ceil(abs(c[k][1]-c[k][0])/c['每步最大移动量'][a])+1 for k,a in [('X起止','X'),('Y起止','Y')]]
    if counts[0]*counts[1]>c['最多点数']: raise ValueError('路线点数超过最多点数；请核对步距或扫描区域')
    xs=coordinates(*c['X起止'],c['每步最大移动量']['X'])
    ys=coordinates(*c['Y起止'],c['每步最大移动量']['Y'])
    rows=[]
    rw,cw=max(2,len(str(len(ys)))),max(2,len(str(len(xs))))
    fast=c.get('扫描快轴','X')
    if fast not in ('X','Y'):raise ValueError('扫描快轴须为X或Y')
    outer,inner=(len(ys),len(xs)) if fast=='X' else (len(xs),len(ys))
    for lane in range(1,outer+1):
        indices=range(1,inner+1) if lane%2 else range(inner,0,-1)
        for index in indices:
            r,col=(lane,index) if fast=='X' else (index,lane)
            rows.append({'顺序':len(rows)+1,'行':r,'列':col,'预留照片名':f'R{r:0{rw}d}C{col:0{cw}d}.png','目标X':xs[col-1],'目标Y':ys[r-1]})
    return rows


def prepare(c):
    # 复用已测试的速度、单位及连接配置，不改原单轴参数文件。
    cfg=M.load(Path(c['运动参数文件']),'主站检查')
    cfg['起点']=dict(zip(('X','Y'),(c['X起止'][0],c['Y起止'][0])))
    cfg['安全范围']=c['全扫描安全范围']
    cfg['总超时秒']=c['总超时秒']
    cfg['试走项目']='完整弓字'
    rows=plan(c);points=[(p['目标X'],p['目标Y']) for p in rows]
    M.validate_points(cfg,points)
    for first,last in zip(points,points[1:]):
        if sum(a!=b for a,b in zip(first,last))!=1: raise ValueError('路线应每次仅移动一个轴')
        axis='X' if first[0]!=last[0] else 'Y'
        delta=abs(first[0]-last[0]) if axis=='X' else abs(first[1]-last[1])
        if delta<=2*cfg['位置允许误差'][axis]: raise ValueError('相邻点距过小，不能区别于到位容差')
    if len(rows)*c['每点预留拍摄秒']>=c['总超时秒']: raise ValueError('总超时小于仅预留拍摄所需时间')
    cfg['完整扫描配置']=c
    return cfg,rows,points


def write_plan(out,rows):
    with (out/'路线表.csv').open('x',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=FIELDS);writer.writeheader();writer.writerows(rows)


def reservation(c,rows,out,stop):
    """相机接入点：以后在到位后调用厂家采图并核实文件；当前绝不伪造图片。"""
    record=out/'点位记录.csv'
    with record.open('x',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=FIELDS);writer.writeheader()
    def arrived(index,target,actual,probe):
        row=dict(rows[index-1],实际X=actual['X'],实际Y=actual['Y'],时间=R.now(),预留秒=c['每点预留拍摄秒'],状态='预留开始，未拍照')
        error=None
        try:
            deadline=time.monotonic()+c['每点预留拍摄秒']
            while True:
                if stop(): raise RuntimeError('预留拍摄期间收到停止请求')
                current=probe()
                if any(abs(current[a]-target[a])>motion_tolerance[a] for a in ('X','Y')):
                    raise RuntimeError('预留拍摄期间位置漂移')
                remaining=deadline-time.monotonic()
                if remaining<=0: break
                time.sleep(min(.1,remaining))
            row['状态']='仅预留拍摄，未生成照片'
        except (RuntimeError,OSError,ValueError) as exc:
            row['状态']='预留中断：'+str(exc);error=exc
        with record.open('a',encoding='utf-8-sig',newline='') as f:
            csv.DictWriter(f,fieldnames=FIELDS).writerow(row);f.flush()
        if error is not None: raise error
    # 从已校验的同一次参数读取，避免再读现场文件。
    motion_tolerance=c['到位容差']
    return arrived



def origin_points(cfg,current):
    """Keep the nominal scan origin; segment the route from this actual position."""
    target=dict(cfg['起点']);cursor=dict(current);points=[tuple(cursor[a] for a in M.AXES)]
    tol=cfg['位置允许误差'];c=cfg['完整扫描配置']
    for axis in M.AXES:
        start=cursor[axis];delta=target[axis]-start
        if abs(delta)<=tol[axis]:continue
        count=math.ceil(abs(delta)/c['每步最大移动量'][axis])
        if len(points)+count>c['最多点数']:raise ValueError('定位路径过长，请先核对当前坐标、允许范围与步距')
        for i in range(1,count+1):
            v=target[axis] if i==count else start+delta*i/count
            if float(start).is_integer() and float(target[axis]).is_integer():v=round(v)
            cursor[axis]=v;point=tuple(cursor[a] for a in M.AXES)
            if point!=points[-1]:points.append(point)
    M.validate_points(dict(cfg,起点=current),points)
    return points


def origin_motion(api,h,cfg,report,event,stop_requested,**unused):
    target=dict(cfg['起点']);tol=cfg['位置允许误差']
    report.update({'定位起点已验证':False,'定位目标':target,'定位容差':dict(tol),'相机接入':False,'实际保存照片数':0})
    current={a:M.value(api,'Nim_get_currentPosition',h,node) for a,node in M.AXES.items()}
    points=origin_points(cfg,current);report['定位路线']=points;report['定位前实际']=current
    working=dict(cfg,起点=current,试走项目='主站检查' if len(points)==1 else '定位扫描起点')
    # Use at most the already-confirmed low-speed proposal; retain lower user settings.
    for key,cap in [('速度',20000),('加速度',25000),('减速度',25000)]:working[key]={a:min(cfg[key][a],cap) for a in M.AXES}
    report['定位采用速度']=working['速度'];report['无需移动']=len(points)==1
    M.run_motion(api,h,working,report,event,stop_requested,points=points)
    # Confirm the original target within tolerance after motion/stop, or check a stationary start without enabling.
    actual={}
    for i in range(3):
        if stop_requested():raise RuntimeError('定位核对期间收到停止请求')
        for axis,node in M.AXES.items():
            if api.Nim_is_online(h,node)!=1:raise RuntimeError(axis+'定位后离线')
            actual[axis]=M.value(api,'Nim_get_currentPosition',h,node)
            sw=M.value(api,'Nim_get_statusWord',h,node,M.C.c_ushort)
            speed=M.value(api,'Nim_get_currentMotorSpeed',h,node,M.I)
            if sw&(0x8|0x800) or speed!=0 or abs(actual[axis]-target[axis])>tol[axis]:
                raise RuntimeError(axis+'未在扫描起点容差内稳定静止')
        if i<2:time.sleep(.05)
    stopped=len(points)==1 or (len(report['停止验证'])==2 and all(v['快速停止返回及回读静止'] for v in report['停止验证']))
    report['定位后实际']=dict(actual);report['定位起点已验证']=bool(stopped and not report.get('记录错误'))
    event({'事件':'定位起点核对完成','目标':target,'实际':dict(actual),'允许误差':dict(tol),'无需移动':len(points)==1,'通过':report['定位起点已验证']})
    if not report['定位起点已验证']:raise RuntimeError('定位停止回读未通过，不开始扫描')


def scan_after_origin(api,h,cfg,report,event,stop_requested,*,points,on_arrival):
    origin={};report['定位记录']=origin
    origin_motion(api,h,cfg,origin,lambda row:event(dict(row,事件='定位_'+row['事件'])),stop_requested)
    if not origin['定位起点已验证']:raise RuntimeError('定位起点未通过')
    M.run_motion(api,h,cfg,report,event,stop_requested,points=points,on_arrival=on_arrival)

def live_worker(cfg,conn,out):
    c=cfg['完整扫描配置']
    if not(c['已确认全扫描范围及Z固定安全'] and cfg['老师已确认XY试走及Z可靠固定'] and cfg['SDK与NiMStudio位置数值已核对一致'] and conn['老师已确认厂家初始化']):
        raise ValueError('缺少完整扫描范围、Z固定或厂家初始化确认')
    if cfg.get('运行任务')=='定位扫描起点':
        result=M.bind_and_run(cfg,conn,out,out/'停止请求.flag',action=origin_motion)
        result['相机接入']=False;result['实际保存照片数']=0;return result
    rows=plan(c);points=[(p['目标X'],p['目标Y']) for p in rows]
    M.validate_points(cfg,points)
    callback_cfg=dict(c,到位容差=cfg['位置允许误差'])
    arrived=reservation(callback_cfg,rows,out,(out/'停止请求.flag').exists)
    extra={'action':scan_after_origin} if cfg.get('运行任务')=='定位后扫描' else {}
    result=M.bind_and_run(cfg,conn,out,out/'停止请求.flag',points=points,on_arrival=arrived,**extra)
    result['相机接入']=False;result['实际保存照片数']=0
    with (out/'点位记录.csv').open(encoding='utf-8-sig',newline='') as f:
        result['完成预留点数']=sum(row['状态']=='仅预留拍摄，未生成照片' for row in csv.DictReader(f))
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__,allow_abbrev=False)
    modes=p.add_mutually_exclusive_group()
    modes.add_argument('--执行完整扫描',action='store_true')
    modes.add_argument('--定位扫描起点',action='store_true',help='读取当前XY后分段定位，完成后停止；不扫描')
    modes.add_argument('--定位后扫描',action='store_true',help='先定位到扫描起点容差内，再执行完整扫描')
    modes.add_argument('--自检',action='store_true')
    modes.add_argument('--工作目录',type=Path,help=argparse.SUPPRESS)
    p.add_argument('--配置',type=Path,default=BASE/'XY完整扫描配置.json')
    p.add_argument('--已确认现场安全',action='store_true')
    p.add_argument('--平台设置',type=Path,nargs='?',const=BASE.parents[1]/'设备设置'/'显微镜控制.json',help='读取平台保存的设置；不填写路径时使用本平台目录的设备设置')
    p.add_argument('--输出根目录',type=Path,help='可覆盖保存目录；用于离线预览或另选保存位置')
    a=p.parse_args()
    if a.自检:
        import runpy
        runpy.run_path(str(BASE/'XY完整扫描自检.py'),run_name='__main__');return 0
    if a.工作目录:
        out=a.工作目录.resolve();snap=json.loads((out/'运行参数快照.json').read_text(encoding='utf-8'))
        r=live_worker(snap['试走'],snap['连接'],out)
        (out/'SDK结果.json').write_text(json.dumps(r,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8');return 0
    live=a.执行完整扫描 or a.定位扫描起点 or a.定位后扫描
    out=None
    r={'时间':R.now(),'模式':'真机定位起点' if a.定位扫描起点 else '真机扫描_预留拍摄' if live else '离线路线预览','真实运动已验证':False,'相机接入':False,'实际保存照片数':0}
    try:
        platform_conn=None
        if a.平台设置 is not None:
            c,platform_conn,profile=platform_parameters(a.平台设置.resolve(),a.已确认现场安全)
        else:c=load(a.配置.resolve())
        if a.输出根目录: c['保存目录']=str(a.输出根目录.resolve())
        cfg,rows,points=prepare(c)
        if platform_conn is not None:
            for key,v in profile.items():cfg[key]={'X':v,'Y':v}
            cfg['老师已确认XY试走及Z可靠固定']=bool(a.已确认现场安全)
            r['平台设置文件']=str(a.平台设置.resolve())
            r['采用的运动参数']={key:cfg[key] for key in ('起点','安全范围','速度','加速度','减速度','位置允许误差','SDK单位因子')}
            r['配置串口']=platform_conn['串口']
        cfg['运行任务']='定位扫描起点' if a.定位扫描起点 else '定位后扫描' if a.定位后扫描 else '完整扫描'
        if a.定位扫描起点:cfg['总超时秒']=min(cfg['总超时秒'],180)
        mode='真机_定位起点' if a.定位扫描起点 else '真机_定位后扫描' if a.定位后扫描 else '真机_预留拍摄' if live else '离线预览'
        out=Path(c['保存目录'])/c['玻片编号']/mode/R.datetime.now(R.TZ).strftime('%Y%m%d_%H%M%S_%f')
        out.mkdir(parents=True,exist_ok=False)
        (out/'照片').mkdir()
        write_plan(out,rows)
        (out/'扫描配置快照.json').write_text(json.dumps(c,ensure_ascii=False,indent=2),encoding='utf-8')
        r.update({'点数':len(rows),'行数':max(p['行'] for p in rows),'列数':max(p['列'] for p in rows),'仅预留拍摄总秒':len(rows)*c['每点预留拍摄秒'],'扫描区域为配置矩形':True,'已确认全覆盖':False,'扫描快轴':c.get('扫描快轴','X')})
        if not live:
            r['结论']='完整路线已预览，未加载SDK、未连接设备、未拍照'
        else:
            if not(a.已确认现场安全 and c['已确认全扫描范围及Z固定安全'] and cfg['老师已确认XY试走及Z可靠固定'] and cfg['SDK与NiMStudio位置数值已核对一致']):
                raise ValueError('完整区域大于昨晚小框，须现场确认全扫描范围及Z固定后再执行')
            conn=platform_conn if platform_conn is not None else R.load_config(Path(cfg['连接配置']));conn['读取轴']=['X','Y']
            if not conn['老师已确认厂家初始化']: raise ValueError('现场连接配置尚未确认初始化')
            r['预检']=R.preflight(conn)
            if not all(v['通过'] for v in r['预检']): raise ValueError('连接预检未通过')
            r.update(M.supervise(cfg,conn,out,worker_script=__file__))
            success=bool(r.get('全部读取成功') and r.get('运动完成') and not r.get('记录错误') and len(r.get('实际到位点',[]))==len(rows) and r.get('完成预留点数')==len(rows) and len(r.get('停止验证',[]))==2 and all(v['快速停止返回及回读静止'] for v in r['停止验证']))
            if a.定位扫描起点:
                success=bool(r.get('全部读取成功') and r.get('定位起点已验证') and not r.get('错误') and not r.get('记录错误'))
                r['本次操作通过']=success
                r['真实运动已验证']=success and not r.get('无需移动',False)
                r['结论']=('已在起点容差内，无需移动' if r.get('无需移动') else '定位扫描起点及停止回读通过') if success else '定位失败，现场核对停止及记录'
            else:
                r['本次操作通过']=success;r['真实运动已验证']=success
                r['结论']='完整路线到位、预留拍摄和停止回读通过；未拍照，待现场复核' if success else '扫描失败，现场核对停止及记录'
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,OverflowError) as error:
        r.update({'结论':'失败','错误':str(error)})
    if out:
        (out/'扫描结果.json').write_text(json.dumps(r,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
    print(r['结论'])
    if r.get('错误'): print(r['错误'])
    if r.get('平台设置文件'):print('参数来源：'+r['平台设置文件']+'；配置串口：'+r['配置串口'])
    if a.定位扫描起点:
        print('本次仅定位扫描起点，不扫描、不清零；照片0张')
        if r.get('定位后实际'):print('目标：'+str(r['定位目标'])+'；实际：'+str(r['定位后实际'])+'；允许误差：'+str(r['定位容差']))
    elif r.get('点数'): print(f"{r['行数']}行 × {r['列数']}列，共{r['点数']}点；每点预留{c['每点预留拍摄秒']}秒，照片0张")
    if live and not a.定位扫描起点 and r.get('实际到位点') is not None:
        print(f"已回读到位{len(r['实际到位点'])}点；完成预留{r.get('完成预留点数',0)}点 / 计划{r.get('点数',0)}点")
        if r.get('失败动作'):print('失败动作：'+str(r['失败动作']))
        for row in r.get('停止验证',[]):
            print(row['轴']+'停止核对：'+('回读静止通过' if row['快速停止返回及回读静止'] else '未确认，现场核对')+('；'+row['错误'] if row.get('错误') else ''))
    if out: print('记录目录：'+str(out))
    return 0 if r['结论']!='失败' and (not live or r.get('本次操作通过',False)) else 1


if __name__=='__main__': raise SystemExit(main())
