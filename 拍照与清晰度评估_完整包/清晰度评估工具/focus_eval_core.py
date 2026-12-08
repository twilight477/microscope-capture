"""Offline focus-measure evaluation. No camera, motor, SDK or network access."""
import base64
import csv
from datetime import datetime, timezone, timedelta
import hashlib
import html
import io
import json
import math
import os
from pathlib import Path
import random
import re
import statistics
import uuid

import cv2
import numpy as np
from PIL import Image

TOOL_VERSION = 'FOCUS-EVAL-3'
SCORE_VERSION = 'SHARPNESS-BASELINE-1'
EXTENSIONS = {'.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff'}


def now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    allow_nan=False).encode('utf-8')).hexdigest()


def validate_config(config):
    if config['algorithm'] not in ('Tenengrad', 'Laplacian'):
        raise ValueError('主算法应为Tenengrad或Laplacian')
    roi = config['roi']
    if len(roi) != 4 or any(type(v) not in (int, float) or not math.isfinite(v) for v in roi):
        raise ValueError('评分区域须为四个有限数值')
    if not (0 <= roi[0] < roi[2] <= 1 and 0 <= roi[1] < roi[3] <= 1):
        raise ValueError('评分区域须满足0≤左<右≤1，0≤上<下≤1')
    if config['phase'] not in ('开发', '独立验证') or not str(config['objective']).strip():
        raise ValueError('请填写评估用途和物镜')


def config_id(config):
    return digest({'score_version': SCORE_VERSION, 'config': config})


def new_project(config):
    validate_config(config)
    return {'format': 1, 'id': uuid.uuid4().hex, 'tool_version': TOOL_VERSION,
            'score_version': SCORE_VERSION, 'created': now(), 'updated': now(),
            'config': dict(config), 'config_id': config_id(config), 'groups': []}


def validate_project(project):
    if project.get('format') != 1 or project.get('score_version') != SCORE_VERSION:
        raise ValueError('记录格式或评分版本不兼容，请保留旧记录并新建本版记录')
    validate_config(project['config'])
    if project['config_id'] != config_id(project['config']):
        raise ValueError('评分设置已被改变；同一批记录须使用固定方案，请新建记录')
    seen = set()
    for group in project['groups']:
        ids = {frame['id'] for frame in group['images']}
        if len(ids) != len(group['images']) or ids & seen:
            raise ValueError('图像编号重复')
        seen.update(ids)
        annotation = group.get('annotation')
        if annotation:
            validate_annotation(group, annotation['kind'], annotation['selected'])
        result = group.get('result')
        if result and (result['config_id'] != project['config_id']
                       or result['annotation_id'] != digest(annotation)):
            raise ValueError('保存的结果与评分设置/人工标注不一致')


def save_project(path, project):
    validate_project(project)
    project['updated'] = now()
    target = Path(path)
    if target.suffix.lower() != '.json':
        raise ValueError('评估记录请保存为.json文件，不覆盖图片')
    temporary = target.with_name(target.name + '.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(project, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)


def load_project(path):
    result = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    validate_project(result)
    return result


def import_group(folder, name=None, verified_names=None):
    folder = Path(folder).resolve()
    if (folder / '照片').is_dir():
        folder = folder / '照片'
    files = sorted((p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in EXTENSIONS
                    and '预检' not in p.stem), key=lambda p: p.name.casefold())
    if verified_names is not None:
        if len(set(verified_names)) != len(verified_names):
            raise ValueError('采集清单含重复文件名')
        if any(Path(name).name != name or '/' in name or '\\' in name for name in verified_names):
            raise ValueError('采集清单只能包含本组文件名')
        files = [path for path in files if path.name in set(verified_names)]
        if {path.name for path in files} != set(verified_names):
            raise ValueError('部分已记录的采集照片不存在，未自动导入')
    if len(files) < 2:
        raise ValueError('每组至少需要2张照片；请选择同一视野、不同Z的原图文件夹')
    z_map = {}
    for record in (folder / '清晰度记录.csv', folder.parent / '清晰度记录.csv'):
        if record.is_file():
            with record.open(encoding='utf-8-sig', newline='') as stream:
                for row in csv.DictReader(stream):
                    try:
                        value = float(row.get('实际Z', ''))
                        if math.isfinite(value):
                            z_map[Path(row['文件名']).name] = value
                    except (ValueError, KeyError, TypeError):
                        continue
            break
    images, sizes, hashes = [], set(), set()
    for path in files:
        raw = path.read_bytes()
        checksum = hashlib.sha256(raw).hexdigest()
        if checksum in hashes:
            raise ValueError('同组含完全相同的文件内容：' + path.name + '；请确认分组，原图未修改')
        hashes.add(checksum)
        with Image.open(io.BytesIO(raw)) as image:
            if getattr(image, 'n_frames', 1) != 1:
                raise ValueError('暂不接受多页图像，请先导出单帧原图：' + path.name)
            if min(image.size) < 32:
                raise ValueError('图片尺寸太小：' + path.name)
            sizes.add(image.size)
        match = re.search(r'(?:^|_)Z(-?\d+(?:\.\d+)?)(?:_|$)', path.stem, re.I)
        value = z_map.get(path.name)
        origin = '采集记录中的实际Z' if value is not None else None
        if value is None and match:
            value, origin = float(match.group(1)), '文件名（未验证为设备回读）'
        images.append({'id': uuid.uuid4().hex, 'name': path.name, 'path': str(path),
                       'sha256': checksum, 'z': value, 'z_source': origin})
    if len(sizes) != 1:
        raise ValueError('同组图像分辨率不同，不能直接比较原始分数；原图未修改')
    identity = digest(sorted(hashes))
    order = [frame['id'] for frame in images]
    random.Random(identity).shuffle(order)
    return {'id': uuid.uuid4().hex, 'name': name or (folder.parent.name if folder.name == '照片' else folder.name),
            'source': str(folder), 'size': list(next(iter(sizes))), 'identity': identity,
            'images': images, 'display_order': order, 'annotation': None, 'result': None,
            'notes': '', 'created': now()}


def add_group(project, group):
    if any(old['identity'] == group['identity'] for old in project['groups']):
        raise ValueError('这些照片已作为一组导入，复制或改名不算新的独立视野')
    project['groups'].append(group)


def validate_annotation(group, kind, selected):
    if kind not in ('best', 'none', 'uncertain'):
        raise ValueError('人工判断类型无效')
    chosen = set(selected)
    ids = {frame['id'] for frame in group['images']}
    if not chosen <= ids:
        raise ValueError('标注含本组以外的图像')
    if kind == 'best' and (not chosen or chosen == ids):
        raise ValueError('请选至少1张、但不选全部；全组无区别时请选“暂无法判断”或补充对照照片')
    if kind != 'best' and chosen:
        raise ValueError('“整组都不清楚/暂无法判断”不能同时选择最佳照片')


def annotate(group, kind, selected, note=''):
    if group.get('result'):
        raise ValueError('本组已显示算法结果，原人工标签已锁定；可追加复核备注，不修改原命中记录')
    validate_annotation(group, kind, selected)
    group['annotation'] = {'kind': kind, 'selected': sorted(set(selected)), 'note': note,
                           'saved': now(), 'saved_before_scoring': True}


def score_frame(frame, roi):
    raw = Path(frame['path']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != frame['sha256']:
        raise ValueError('原图内容已改变，请重新分组并人工标注：' + frame['name'])
    image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE)
    if image is None or image.dtype != np.uint8:
        raise ValueError('无法按8位灰度读取图片：' + frame['name'])
    height, width = image.shape
    x0, y0, x1, y1 = [round(roi[i] * (width if i % 2 == 0 else height)) for i in range(4)]
    crop = image[y0:y1, x0:x1]
    if min(crop.shape) < 16:
        raise ValueError('评分区域太小，至少需要16×16像素')
    smooth = cv2.GaussianBlur(crop, (3, 3), .8)
    gx = cv2.Sobel(smooth, cv2.CV_64F, 1, 0, ksize=3)
    gy = cv2.Sobel(smooth, cv2.CV_64F, 0, 1, ksize=3)
    return {'image_id': frame['id'], 'Tenengrad': round(float(np.mean(gx * gx + gy * gy)), 6),
            'Laplacian': round(float(cv2.Laplacian(smooth, cv2.CV_64F).var()), 6),
            'mean': round(float(crop.mean()), 6), 'roi_pixels': [x0, y0, x1, y1],
            'size': [width, height], 'sha256': frame['sha256']}


def evaluate(project, group, progress=lambda done, total: None):
    validate_project(project)
    annotation = group.get('annotation')
    if not annotation:
        raise ValueError('请先保存人工判断，再显示算法分数')
    scores = []
    for index, frame in enumerate(group['images'], 1):
        row = score_frame(frame, project['config']['roi'])
        if row['size'] != group['size']:
            raise ValueError('图片尺寸与导入时不一致')
        scores.append(row)
        progress(index, len(group['images']))
    algorithm = project['config']['algorithm']
    names = {frame['id']: frame['name'] for frame in group['images']}
    ranked = sorted(scores, key=lambda row: (-row[algorithm], names[row['image_id']].casefold()))
    winner = ranked[0]['image_id']
    result = {'created': now(), 'config_id': project['config_id'], 'annotation_id': digest(annotation),
            'algorithm': algorithm, 'scores': scores, 'ranking': [row['image_id'] for row in ranked],
            'winner': winner, 'ties': [row['image_id'] for row in ranked if row[algorithm] == ranked[0][algorithm]],
            'hit': winner in annotation['selected'] if annotation['kind'] == 'best' else None,
            'environment': {'opencv': cv2.__version__, 'numpy': np.__version__}}
    result['focus'] = analyze_focus_curve(group, result)
    return result


def analyze_focus_curve(group, result):
    """Describe sampled peaks only. Never issue motor commands or infer an unseen peak.

    Independent of human best-image labels; an explicit all-blurry/uncertain
    judgment vetoes adopting a reference, but never changes the scores/ranking.
    """
    analysis = {'version': 'FOCUS-CURVE-1', 'status': 'missing_z', 'curve_status': 'missing_z',
                'candidate_z': None, 'best_sample_z': None, 'refinement_range': None,
                'points': [], 'readback_z': False, 'human_hit': result.get('hit'),
                'partial_capture': bool(group.get('capture') and not group['capture'].get('success'))}
    scores = {r['image_id']: r[result['algorithm']] for r in result['scores']}
    buckets = {}
    for frame in group['images']:
        z = frame.get('z')
        if z is None:
            return analysis
        if type(z) not in (int, float) or not math.isfinite(z):
            raise ValueError('焦点曲线中的Z须为有限数值')
        score = scores[frame['id']]
        if type(score) not in (int, float) or not math.isfinite(score) or score < 0:
            raise ValueError('焦点曲线中的清晰度分数无效')
        buckets.setdefault(z, []).append((score, frame['id'], frame['name']))
    for z, rows in sorted(buckets.items()):
        value = float(statistics.median(row[0] for row in rows))
        representative = min(rows, key=lambda row: (abs(row[0]-value), row[2].casefold()))
        analysis['points'].append({'z': z, 'score': value, 'count': len(rows), 'image_id': representative[1]})
    points = analysis['points']
    analysis['readback_z'] = all(f.get('z_source') == '采集记录中的实际Z' for f in group['images'])
    if not points:
        return analysis
    maximum = max(p['score'] for p in points)
    peaks = [i for i,p in enumerate(points) if p['score'] == maximum]
    analysis['best_sample_z'] = points[peaks[0]]['z']
    if len(points) < 3:
        status = 'insufficient'
    elif len(peaks) == len(points):
        status = 'flat'
    elif len(peaks) > 1:
        status = 'multiple'
    elif peaks[0] in (0, len(points)-1):
        status = 'edge'
    else:
        status = 'interior'
        i = peaks[0]
        analysis['candidate_z'] = points[i]['z']
        analysis['refinement_range'] = [points[i-1]['z'], points[i+1]['z']]
    analysis['curve_status'] = status
    kind = (group.get('annotation') or {}).get('kind')
    if kind in ('none', 'uncertain'):
        status = 'no_clear' if kind == 'none' else 'uncertain'
        analysis['candidate_z'] = None
        analysis['refinement_range'] = None
    analysis['status'] = status
    return analysis


def focus_description(analysis):
    status = analysis['status']
    best = analysis.get('best_sample_z')
    prefix = f'采样最高分Z={best:g}。' if best is not None else ''
    messages = {
        'missing_z': '缺少Z记录，不能定位焦点。',
        'insufficient': '不同高度不足3个，不能判断峰值两侧。',
        'flat': '各高度分数相同，未找到可区分的峰值。',
        'multiple': '多个高度并列最高，暂不确定参考焦点。',
        'edge': '最高分在采集边缘，尚不能确认已跨过焦点。',
        'no_clear': '人工判整组都模糊，本组不采用参考焦点。',
        'uncertain': '人工暂无法判断，本组暂不采用参考焦点。',
    }
    if status == 'interior':
        lo,hi = analysis['refinement_range']
        message = f'候选焦点Z={analysis["candidate_z"]:g}，附近比较范围[{lo:g}, {hi:g}]。'
        if analysis.get('human_hit') is False:
            message += '本组算法首选未获人工认可，需复核。'
        message += '仅为已拍样本中的候选，未验证精确焦点或返回定位。'
    else:
        message = messages[status]
    if analysis.get('points') and not analysis['readback_z']:
        message += 'Z未全部来自实际采集回读，仅供图像分析。'
    if analysis.get('partial_capture'):
        message += '本组来自未完成的采集。'
    return prefix + message


def summary(project):
    validate_project(project)
    results = [g for g in project['groups'] if g.get('result')]
    eligible = [g for g in results if g['annotation']['kind'] == 'best']
    hits = sum(g['result']['hit'] for g in eligible)
    return {'groups': len(project['groups']), 'scored': len(results), 'eligible': len(eligible),
            'hits': hits, 'misses': len(eligible) - hits, 'rate': hits / len(eligible) if eligible else None,
            'no_clear': sum(g['annotation']['kind'] == 'none' for g in results),
            'uncertain': sum(g['annotation']['kind'] == 'uncertain' for g in results),
            'unscored': len(project['groups']) - len(results)}


def _thumbnail(frame):
    try:
        raw = Path(frame['path']).read_bytes()
        if hashlib.sha256(raw).hexdigest() != frame['sha256']:
            return '<p>源图已改变，未嵌入预览。</p>'
        with Image.open(io.BytesIO(raw)) as image:
            image = image.convert('RGB')
            image.thumbnail((360, 270))
            stream = io.BytesIO()
            image.save(stream, format='JPEG', quality=85)
        return '<img alt="原图缩略预览" src="data:image/jpeg;base64,' + base64.b64encode(stream.getvalue()).decode() + '">'
    except Exception:
        return '<p>源图不可用；分数为保存时的历史结果。</p>'


def _curve(group, result):
    values = {row['image_id']: row[result['algorithm']] for row in result['scores']}
    frames = group['images']
    use_z = all(frame['z'] is not None for frame in frames) and len({f['z'] for f in frames}) > 1
    points = sorted((float(f['z']) if use_z else float(i + 1), values[f['id']]) for i, f in enumerate(frames))
    xmin, xmax = min(x for x, _ in points), max(x for x, _ in points)
    ymax = max(y for _, y in points) or 1
    coords = [(50 + (x - xmin) / (xmax - xmin or 1) * 500, 175 - y / ymax * 140) for x, y in points]
    line = ' '.join(f'{x:.1f},{y:.1f}' for x, y in coords)
    circles = ''.join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" fill="#2563eb"/>' for x, y in coords)
    axis = 'Z（记录中的实际Z优先；否则来自文件名）' if use_z else '原文件顺序（不代表Z等间隔）'
    return f'<svg viewBox="0 0 600 220" role="img" aria-label="本组清晰度曲线"><path d="M50 25V175H555" fill="none" stroke="#999"/><polyline points="{line}" fill="none" stroke="#2563eb" stroke-width="2"/>{circles}<text x="45" y="195">{xmin:g}</text><text x="505" y="195">{xmax:g}</text><text x="55" y="215" font-size="12">{axis}</text><text x="55" y="18" font-size="12">最高分 {ymax:.2f}；分数仅供组内比较</text></svg>'


def export_html(project, target):
    target = Path(target)
    if target.suffix.lower() not in ('.html', '.htm'):
        raise ValueError('报告请保存为.html或.htm文件，不覆盖原图或JSON记录')
    stats = summary(project)
    esc = lambda value: html.escape(str(value))
    percent = '暂无有效标注组' if stats['rate'] is None else f'{stats["rate"]:.1%}'
    parts = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>清晰度评估报告</title>',
             '<style>body{font:16px "Microsoft YaHei",sans-serif;max-width:1100px;margin:30px auto;padding:0 20px;color:#17212e}table{border-collapse:collapse;width:100%}th,td{border:1px solid #ddd;padding:9px;text-align:left}section{border-top:2px solid #ddd;margin-top:28px;padding-top:18px}svg{max-width:600px;width:100%}.good{color:#167245}.bad{color:#b42318}.photos{display:flex;gap:20px;flex-wrap:wrap}.muted{color:#667085}</style>',
             '<h1>清晰度选图评估报告</h1>',
             f'<p>{esc(TOOL_VERSION)} / {esc(SCORE_VERSION)} · {esc(project["config"]["phase"])} · 物镜 {esc(project["config"]["objective"])}</p>',
             f'<p>主算法：{esc(project["config"]["algorithm"])}；固定评分区域：{esc(project["config"]["roi"])}</p>',
             f'<p><b>命中 {stats["hits"]}/{stats["eligible"]}，命中率 {percent}</b>；未命中 {stats["misses"]} 组。</p>',
             f'<p>总组数 {stats["groups"]}；未完成评分 {stats["unscored"]}；人工判整组无清楚照片 {stats["no_clear"]}；暂无法判断 {stats["uncertain"]}。后两类单独列出，不计入选图命中率分母。</p>',
             '<p class="muted">这是同组相对选图的评估，不是单张绝对清晰度百分制，也不证明自动对焦闭环或量产性能。参考算法只供排查，命中率由固定主算法决定。</p>']
    for group in project['groups']:
        result, annotation = group.get('result'), group.get('annotation')
        parts.append(f'<section><h2>{esc(group["name"])}</h2>')
        if group.get('capture'):
            capture = group['capture']
            parts.append(f'<p>单向采集来源：{esc(capture.get("out"))}；完整采集通过：{esc(capture.get("success"))}；{esc(capture.get("stop_state"))}。部分采集保留的照片不能据此声称整轮完成。</p>')
        if not result:
            parts.append('<p>尚未完成评分，不计入命中率。</p></section>')
            continue
        images = {frame['id']: frame for frame in group['images']}
        label = '命中' if result['hit'] is True else '未命中' if result['hit'] is False else '不计入命中率'
        chosen = '、'.join(images[key]['name'] for key in annotation['selected']) or ('整组无清楚照片' if annotation['kind'] == 'none' else '暂无法判断')
        parts.append(f'<p><b>{label}</b>；人工认可：{esc(chosen)}；算法首选：{esc(images[result["winner"]]["name"])}</p>')
        if len(result['ties']) > 1:
            parts.append(f'<p>最高分完全相同的照片有 {len(result["ties"])} 张；首选按文件名排序确定，不使用人工标签打破并列。</p>')
        parts.append('<div class="photos"><div><p>算法首选（缩略图）</p>' + _thumbnail(images[result['winner']]) + '</div>')
        for key in annotation['selected'][:2]:
            parts.append('<div><p>人工认可（缩略图）</p>' + _thumbnail(images[key]) + '</div>')
        parts.append('</div>' + _curve(group, result))
        parts.append('<p>焦点分析：' + esc(focus_description(analyze_focus_curve(group, result))) + '</p>')
        scores = {row['image_id']: row for row in result['scores']}
        parts.append('<table><tr><th>排名</th><th>文件名</th><th>Z</th><th>Tenengrad</th><th>Laplacian</th><th>人工认可</th></tr>')
        for rank, key in enumerate(result['ranking'], 1):
            frame, row = images[key], scores[key]
            parts.append(f'<tr><td>{rank}</td><td>{esc(frame["name"])}</td><td>{esc(frame["z"])}</td><td>{row["Tenengrad"]:.3f}</td><td>{row["Laplacian"]:.3f}</td><td>{"是" if key in annotation["selected"] else ""}</td></tr>')
        parts.append('</table><p>标注备注：' + esc(annotation.get('note', '')) + '</p><p>复核备注：' + esc(group.get('notes', '')) + '</p></section>')
    parts.append('</html>')
    Path(target).write_text('\n'.join(parts), encoding='utf-8')
