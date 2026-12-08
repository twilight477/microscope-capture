"""Publish a single objective-change request after a verified scan."""
import csv
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import NAMESPACE_URL, uuid5

OBJECTIVES = (4, 10, 40, 100)
STOP_FLAG = '停止请求.flag'


def _read_rows(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def publish_request(scan_dir, slide_id, objective, *, destination=None):
    """Return the request path, or None for a stopped/failed scan or the last objective.

    Call after the final scan report and photo records have been written. The
    receiver should deduplicate by request_id and control hardware independently.
    """
    if type(objective) is not int or objective not in OBJECTIVES:
        raise ValueError('物镜倍率须为 4、10、40 或 100')
    following = OBJECTIVES.index(objective) + 1
    if following == len(OBJECTIVES):
        return None
    if not isinstance(slide_id, str) or not slide_id.strip():
        raise ValueError('缺少玻片编号')

    scan_dir = Path(scan_dir)
    stop_flag = scan_dir / STOP_FLAG
    if stop_flag.exists():
        return None
    result = json.loads((scan_dir / '扫描拍照结果.json').read_text(encoding='utf-8-sig'))
    if not isinstance(result, dict):
        raise ValueError('扫描结果格式无效')
    if (result.get('模式') != '完整扫描' or result.get('本次操作通过') is not True
            or result.get('用户请求停止') or result.get('错误') or result.get('记录错误')):
        return None
    if not all(result.get(key) is True for key in ('运动完成', '相机清理成功', '通信连接已关闭')):
        raise ValueError('还没有确认运动结束、相机清理和电机通信释放')
    if result.get('当前物镜倍率') != objective:
        raise ValueError('当前物镜倍率与本轮扫描结果不一致')

    planned = _read_rows(scan_dir / '路线表.csv')
    captured = _read_rows(scan_dir / '点位记录.csv')
    names = {row['文件名'] for row in planned}
    count = len(planned)
    if (count == 0 or len(names) != count or len(captured) != count
            or result.get('计划照片数') != count or result.get('实际保存照片数') != count
            or {row['文件名'] for row in captured} != names):
        raise ValueError('计划点与成功拍摄记录不一致')
    for row in captured:
        name = row['文件名']
        if Path(name).name != name or '/' in name or '\\' in name or Path(name).suffix.lower() != '.png':
            raise ValueError('拍摄记录含无效文件名')
        if row.get('状态') != '成功':
            raise ValueError(f'点位未成功拍照：{name}')
        photo = scan_dir / '照片' / name
        size = int(row['字节数'])
        if size <= 0 or not photo.is_file() or photo.stat().st_size != size:
            raise ValueError(f'照片缺失或文件大小与记录不一致：{name}')

    scan_id = scan_dir.name
    request_id = str(uuid5(NAMESPACE_URL, f'microscope-objective-change/{slide_id}/{scan_id}/{objective}'))
    request = {
        'schema_version': 1,
        'event': 'objective_change_requested',
        'request_id': request_id,
        'slide_id': slide_id,
        'scan_id': scan_id,
        'completed_objective_x': objective,
        'target_objective_x': OBJECTIVES[following],
        'photo_count': count,
    }
    folder = Path(destination) if destination is not None else scan_dir
    name = f'换镜请求_{request_id}.json' if destination is not None else '换镜请求.json'
    target = folder / name
    temp = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder, prefix='.换镜请求-',
                                suffix='.tmp', delete=False) as stream:
            temp = Path(stream.name)
            json.dump(request, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        if stop_flag.exists():
            return None
        try:
            if os.name == 'nt':
                temp.rename(target)  # Windows rename does not replace an existing file.
            else:
                os.link(temp, target)
        except FileExistsError:
            if json.loads(target.read_text(encoding='utf-8-sig')) != request:
                raise ValueError(f'已有不同内容的换镜请求：{target}')
        return target
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
