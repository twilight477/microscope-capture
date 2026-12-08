"""本地资料与分析记录。只管理本工程目录，不连接旧数据库。"""
import copy
import hashlib
import json
import os
import threading
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path

ACTIVE = {'preparing', 'running', 'stopping'}
IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff'}


def now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')


def new_id(prefix):
    return prefix + '_' + uuid.uuid4().hex


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write_json(path, data, *, replace=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False).encode('utf-8')
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temp.open('xb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temp, path)
        else:
            # 同目录完整暂存后原子发布；目标已存在时失败，避免留下半份新JSON。
            os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def clean_name(value):
    value = value.strip()
    if not value or len(value) > 80 or any(ord(c) < 32 for c in value):
        raise ValueError('名称需为1—80个可见字符，请使用脱敏名称。')
    return value


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.catalog_path = self.root / 'catalog.json'
        if not self.catalog_path.exists():
            write_json(self.catalog_path, {'schema': 1, 'groups': [], 'specimens': [], 'images': []}, replace=False)
        self.catalog = read_json(self.catalog_path)  # 损坏时拒绝启动，绝不重置为空资料。
        if self.catalog.get('schema') != 1:
            raise ValueError('资料版本不支持，请保留文件并联系集成人。')
        # 旧格式只在内存补可选字段；打开资料不自动迁移或猜项目。
        self.catalog.setdefault('projects', [])

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root) or Path(relative).is_absolute():
            raise ValueError('记录路径越出本工程资料目录。')
        return path

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.catalog)

    def _edit(self, operation):
        with self.lock:
            changed = copy.deepcopy(self.catalog)
            value = operation(changed)
            write_json(self.catalog_path, changed)
            self.catalog = changed
            return copy.deepcopy(value)

    def add_project(self, name, direction='unspecified'):
        project = {'id': new_id('PRJ'), 'name': clean_name(name), 'direction': direction, 'created_at': now()}
        self._edit(lambda c: c['projects'].append(project))
        return project

    def add_group(self, name, project_id=None, application=None, scheme_id=None, specimen_id=None):
        data = self.snapshot()
        if project_id and project_id not in {p['id'] for p in data['projects']}:
            raise ValueError('项目不存在。')
        if specimen_id and specimen_id not in {s['id'] for s in data['specimens']}:
            raise ValueError('标本不存在。')
        group = {'id': new_id('GRP'), 'name': clean_name(name), 'created_at': now(),
                 'project_id': project_id, 'application': application, 'scheme_id': scheme_id,
                 'specimen_id': specimen_id}
        self._edit(lambda c: c['groups'].append(group))
        return copy.deepcopy(group)

    def configure_group(self, identity, project_id, application, scheme_id, specimen_id, name=None):
        def change(c):
            if project_id and project_id not in {p['id'] for p in c['projects']}:
                raise ValueError('项目不存在。')
            if specimen_id and specimen_id not in {s['id'] for s in c['specimens']}:
                raise ValueError('标本不存在。')
            group = next(g for g in c['groups'] if g['id'] == identity)
            if name is not None:
                group['name'] = clean_name(name)
            group.update(project_id=project_id, application=application, scheme_id=scheme_id, specimen_id=specimen_id)
            return group
        return self._edit(change)

    def replace_group_specimens(self, identity, specimen_id):
        """仅供界面明确批量替换动作；例行设置保存不调用。"""
        def change(c):
            if specimen_id and specimen_id not in {s['id'] for s in c['specimens']}:
                raise ValueError('标本不存在。')
            rows=[i for i in c['images'] if i['group_id']==identity]
            for image in rows:
                image['specimen_id']=specimen_id
            return len(rows)
        return self._edit(change)

    def rename(self, kind, identity, name):
        name = clean_name(name)
        def change(c):
            row = next(r for r in c[kind] if r['id'] == identity)
            row['name'] = name
            return row
        return self._edit(change)

    def import_one(self, source, group_id):
        """source仅临时读取；不持久保存原文件名/路径，原始字节另存。"""
        from PIL import Image
        source = Path(source)
        if source.suffix.lower() not in IMAGE_EXTS:
            raise ValueError('不支持此格式；目前支持PNG、JPEG、BMP、单页TIFF。')
        if group_id not in {g['id'] for g in self.snapshot()['groups']}:
            raise ValueError('资料分组不存在。')
        identity = new_id('IMG')
        relative = f'originals/{identity}{source.suffix.lower()}'
        target = self.path(relative)
        target.parent.mkdir(exist_ok=True)
        try:
            # 同一份字节用于校验和保存，防止读两遍时源图改变。
            raw = source.read_bytes()
            import io
            with Image.open(io.BytesIO(raw)) as image:
                if getattr(image, 'n_frames', 1) != 1:
                    raise ValueError('多页TIFF尚未接入，请先提供单页图片。')
                if image.mode not in {'L', 'RGB', 'RGBA', 'P', '1'}:
                    raise ValueError('当前分割链仅接常见8位图片；高位深／特殊颜色格式未接入。')
                if image.getexif().get(274, 1) != 1:
                    raise ValueError('此图带旋转方向元数据；请先另存为方向明确的合成图。')
                image.load()
                width, height = image.size
            with target.open('xb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            row = {'id': identity, 'name': '', 'group_id': group_id,
                   'specimen_id': None, 'path': relative, 'sha256': hashlib.sha256(raw).hexdigest(),
                   'width': width, 'height': height, 'quality': 'unassessed',
                   'scale_um_per_px': None, 'origin': 'imported_copy', 'created_at': now()}
            def add(c):
                group = next(g for g in c['groups'] if g['id'] == group_id)
                names = {i['name'] for i in c['images'] if i['group_id'] == group_id}
                number = 1
                while f'图片 {number:03}' in names:
                    number += 1
                row['name'] = f'图片 {number:03}'
                row['specimen_id'] = group.get('specimen_id')
                c['images'].append(row)
            self._edit(add)
            return copy.deepcopy(row)
        except Exception:
            target.unlink(missing_ok=True)
            raise

    def add_specimen(self, case_code='', specimen_code='', slide_code='', *, allow_duplicate=False):
        def code(value):
            import re
            if value and not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', value):
                raise ValueError('脱敏代号仅用字母、数字、下划线和短横线；可留空。')
            return value or None
        specimen = {'id': new_id('SPC'), 'case_code': code(case_code),
                    'specimen_code': code(specimen_code), 'slide_code': code(slide_code), 'created_at': now()}
        def change(c):
            if not allow_duplicate and any(all(s.get(k) == specimen[k] for k in
                    ('case_code', 'specimen_code', 'slide_code')) for s in c['specimens']):
                raise ValueError('已有相同代号的标本，请明确选择复用，或确认创建独立标本。')
            c['specimens'].append(specimen)
            return specimen
        return self._edit(change)

    def link_specimen(self, image_ids, specimen_id):
        def change(c):
            specimen = next(s for s in c['specimens'] if s['id'] == specimen_id)
            rows = [r for r in c['images'] if r['id'] in image_ids]
            if len(rows) != len(set(image_ids)) or not rows:
                raise ValueError('请先选择有效图片。')
            for row in rows:
                row['specimen_id'] = specimen['id']
            return specimen
        return self._edit(change)

    def assign_specimen(self, image_ids, case_code='', specimen_code='', slide_code=''):
        if not image_ids or set(image_ids) - {i['id'] for i in self.snapshot()['images']}:
            raise ValueError('请先选择有效图片。')
        specimen = self.add_specimen(case_code, specimen_code, slide_code)
        return self.link_specimen(image_ids, specimen['id'])

    def create_run(self, image_ids, plan):
        catalog = self.snapshot()
        by_id = {i['id']: i for i in catalog['images']}
        if not image_ids or len(set(image_ids)) != len(image_ids):
            raise ValueError('请选中至少一张图片，且不能重复。')
        inputs = [copy.deepcopy(by_id[i]) for i in image_ids]
        groups = {g['id']: g['name'] for g in catalog['groups']}
        specimens = {s['id']: s for s in catalog['specimens']}
        for image in inputs:
            image['group_name_at_start'] = groups[image['group_id']]
            image['specimen_at_start'] = specimens.get(image['specimen_id'])
            group = next(g for g in catalog['groups'] if g['id'] == image['group_id'])
            project = next((p for p in catalog['projects'] if p['id'] == group.get('project_id')), None)
            image['project_at_start'] = copy.deepcopy(project)
        run = {'schema': 1, 'id': new_id('RUN'), 'created_at': now(), 'status': 'preparing',
               'message': '正在准备模型；不估算虚假百分比。', 'plan': copy.deepcopy(plan),
               'inputs': inputs, 'items': [dict(image_id=i['id'], status='pending',
                   segmentation_status='pending', classification_status='not_integrated',
                   candidate_count=None, result=None, error=None) for i in inputs], 'reports': []}
        write_json(self.root / 'analyses' / run['id'] / 'record.json', run, replace=False)
        return run

    def save_run(self, run):
        write_json(self.path(f"analyses/{run['id']}/record.json"), run)

    def runs(self):
        rows = []
        for path in sorted((self.root / 'analyses').glob('RUN_*/record.json')):
            rows.append(read_json(path))  # 错误必须可见，不静默丢掉历史。
        return sorted(rows, key=lambda r: (r['created_at'], r['id']), reverse=True)

    def recover(self):
        recovered = []
        for run in self.runs():
            if run['status'] in ACTIVE:
                run['status'] = 'interrupted'
                run['message'] = '上次程序退出时未收尾；已保存结果保留，未完成图片不自动续跑。'
                for item in run['items']:
                    if item['status'] == 'running':
                        item['status'] = 'pending'
                        item['error'] = 'interrupted_before_commit'
                self.save_run(run)
                recovered.append(run['id'])
        return recovered

    def add_feedback(self, image_id, analysis_id, x, y, text, *, supersedes=None, copied_from=None):
        image = next(i for i in self.snapshot()['images'] if i['id'] == image_id)
        if not (0 <= x < image['width'] and 0 <= y < image['height']):
            raise ValueError('反馈坐标超出原图。')
        if analysis_id:
            run = read_json(self.path(f'analyses/{analysis_id}/record.json'))
            if image_id not in {i['id'] for i in run['inputs']}:
                raise ValueError('反馈图片与分析记录不对应。')
        for source, is_edit in [(supersedes, True), (copied_from, False)]:
            if source:
                previous = read_json(self.path('feedback/' + source + '.json'))
                if previous['image_id'] != image_id or (is_edit and previous['analysis_id'] != analysis_id):
                    raise ValueError('修订或复制来源不匹配；不能改变原意见归属。')
        group = next(g for g in self.snapshot()['groups'] if g['id'] == image['group_id'])
        note = {'id': new_id('FB'), 'image_id': image_id, 'analysis_id': analysis_id,
                'xy': [int(x), int(y)], 'coordinate_space': 'original_pixels',
                'text': clean_name(text), 'status': 'opinion_not_annotation', 'created_at': now(),
                'project_id': group.get('project_id'), 'supersedes': supersedes, 'copied_from': copied_from}
        write_json(self.root / 'feedback' / (note['id'] + '.json'), note, replace=False)
        return note

    def feedbacks(self, image_id, analysis_id):
        return sorted([n for n in (read_json(p) for p in (self.root / 'feedback').glob('FB_*.json'))
            if n['image_id'] == image_id and n['analysis_id'] == analysis_id], key=lambda n: (n['created_at'], n['id']))

    def review_path(self, image_id, analysis_id):
        return self.path(f"reviews/{image_id}__{analysis_id or 'original'}.json")

    def mark_reviewed(self, image_id, analysis_id, reviewed):
        if image_id not in {i['id'] for i in self.snapshot()['images']}:
            raise ValueError('图片不存在。')
        if analysis_id and image_id not in {i['id'] for i in read_json(self.path(f'analyses/{analysis_id}/record.json'))['inputs']}:
            raise ValueError('复核范围不匹配。')
        write_json(self.review_path(image_id, analysis_id), {'image_id': image_id, 'analysis_id': analysis_id,
                   'reviewed': bool(reviewed), 'updated_at': now(), 'meaning': 'review_progress_only'})

    def is_reviewed(self, image_id, analysis_id):
        path = self.review_path(image_id, analysis_id)
        return read_json(path)['reviewed'] if path.exists() else False


def summarize(run):
    """界面与报告唯一的统计入口；None表示无有效结果，不能改成0。"""
    counts = {s: sum(i['status'] == s for i in run['items']) for s in ('pending', 'running', 'success', 'failed')}
    if sum(counts.values()) != len(run['inputs']):
        raise ValueError('分析清单与状态数量不一致。')
    valid = [i for i in run['items'] if i['status'] == 'success']
    for item in valid:
        if not isinstance(item['candidate_count'], int) or item['candidate_count'] < 0:
            raise ValueError('成功项必须具有真实的非负计数。')
    return dict(total=len(run['inputs']), **counts, finished=counts['success'] + counts['failed'],
                candidate_detections=sum(i['candidate_count'] for i in valid) if valid else None,
                classification_status='not_integrated', class_counts=None,
                unclassified_candidates=sum(i['candidate_count'] for i in valid) if valid else None,
                deduplication='not_performed', quality='unassessed')
