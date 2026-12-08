"""清晰度采集与评估；仅明确启动采集后调用现有单向Z程序。"""
from pathlib import Path
import hashlib
import io
import json
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog
import webbrowser

from PIL import Image, ImageTk

BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
import focus_eval_core as core
import focus_capture


class ImagePane(ttk.Frame):
    def __init__(self, parent, title):
        super().__init__(parent)
        self.original = None
        self.photo = None
        self.roi = [.1, .1, .9, .9]
        self.full_size = False
        self.empty_title = title
        self.caption = ttk.Label(self, text=title, anchor='center')
        self.caption.grid(row=0, column=0, columnspan=2, sticky='ew', pady=4)
        self.canvas = tk.Canvas(self, background='#202733', highlightthickness=0)
        self.canvas.grid(row=1, column=0, sticky='nsew')
        horizontal = ttk.Scrollbar(self, orient='horizontal', command=self.canvas.xview)
        vertical = ttk.Scrollbar(self, orient='vertical', command=self.canvas.yview)
        self.canvas.configure(xscrollcommand=horizontal.set, yscrollcommand=vertical.set)
        horizontal.grid(row=2, column=0, sticky='ew')
        vertical.grid(row=1, column=1, sticky='ns')
        self.rowconfigure(1, weight=1)
        self.columnconfigure(0, weight=1)
        self.canvas.bind('<Configure>', lambda event: self.draw())
        self.canvas.bind('<ButtonPress-1>', lambda event: self.canvas.scan_mark(event.x, event.y))
        self.canvas.bind('<B1-Motion>', lambda event: self.canvas.scan_dragto(event.x, event.y, gain=1))

    def show(self, frame, roi):
        self.roi = roi
        self.canvas.xview_moveto(0)
        self.canvas.yview_moveto(0)
        if frame is None:
            self.original = None
            self.caption.configure(text=self.empty_title)
            self.draw()
            return
        raw = Path(frame['path']).read_bytes()
        if hashlib.sha256(raw).hexdigest() != frame['sha256']:
            raise ValueError('这张源图已改变，不能继续当作原来的评估照片：' + frame['name'])
        with Image.open(io.BytesIO(raw)) as image:
            self.original = image.convert('RGB')
        self.caption.configure(text=frame['name'])
        self.draw()

    def draw(self):
        self.canvas.delete('all')
        if self.original is None:
            self.canvas.create_text(20, 25, text='导入照片后在此查看', fill='#cbd5e1', anchor='nw')
            return
        w, h = self.original.size
        available_w, available_h = max(50, self.canvas.winfo_width() - 20), max(50, self.canvas.winfo_height() - 20)
        factor = 1 if self.full_size else min(available_w / w, available_h / h, 1)
        size = (max(1, round(w * factor)), max(1, round(h * factor)))
        image = self.original if factor == 1 else self.original.resize(size, Image.Resampling.LANCZOS)
        self.photo = ImageTk.PhotoImage(image)
        self.canvas.create_image(10, 10, image=self.photo, anchor='nw')
        left, top, right, bottom = self.roi
        self.canvas.create_rectangle(10 + left * size[0], 10 + top * size[1],
                                     10 + right * size[0], 10 + bottom * size[1],
                                     outline='#38bdf8', width=2)
        self.canvas.configure(scrollregion=(0, 0, size[0] + 20, size[1] + 20))


class ConfigDialog(tk.Toplevel):
    def __init__(self, parent):
        super().__init__(parent)
        self.title('新建评估记录：先固定评分方案')
        self.transient(parent)
        self.resizable(False, False)
        self.result = None
        self.algorithm = tk.StringVar(value='Tenengrad')
        self.phase = tk.StringVar(value='开发')
        self.objective = tk.StringVar(value='4×')
        self.region = tk.StringVar(value='0.1, 0.1, 0.9, 0.9')
        body = ttk.Frame(self, padding=18)
        body.pack(fill='both', expand=True)
        ttk.Label(body, text='每份记录使用一套固定方案。换方案时新建记录。').grid(row=0, column=0, columnspan=2, pady=(0, 15))
        for row, (label, variable, choices) in enumerate([
            ('主算法', self.algorithm, ['Tenengrad', 'Laplacian']),
            ('本批用途', self.phase, ['开发', '独立验证']),
        ], 1):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky='w', pady=7)
            ttk.Combobox(body, textvariable=variable, values=choices, state='readonly', width=32).grid(row=row, column=1)
        ttk.Label(body, text='物镜 / 成像条件标签').grid(row=3, column=0, sticky='w', pady=7)
        ttk.Entry(body, textvariable=self.objective, width=35).grid(row=3, column=1)
        ttk.Label(body, text='评分区域：左,上,右,下').grid(row=4, column=0, sticky='w', pady=7)
        ttk.Entry(body, textvariable=self.region, width=35).grid(row=4, column=1)
        ttk.Label(body, text='坐标为0～1。默认中央80%；整图填 0,0,1,1。\n蓝框仅显示评分区域，原图不会裁剪或改写。', foreground='#475569').grid(row=5, column=0, columnspan=2, pady=10)
        ttk.Button(body, text='确定并选择记录保存位置', command=self.submit).grid(row=6, column=0, columnspan=2, pady=8)
        self.grab_set()
        self.protocol('WM_DELETE_WINDOW', self.destroy)

    def submit(self):
        try:
            config = {'algorithm': self.algorithm.get(), 'phase': self.phase.get(),
                      'objective': self.objective.get().strip(),
                      'roi': [float(v.strip()) for v in self.region.get().replace('，', ',').split(',')]}
            core.validate_config(config)
            if config['phase'] == '独立验证' and not messagebox.askyesno('确认验证样本',
                    '这批视野应未用于调整评分方案，也没有预先看过算法排名。\n软件无法自行证明样本独立性。已满足这些条件吗？', parent=self):
                return
            self.result = config
            self.destroy()
        except Exception as error:
            messagebox.showerror('设置有误', str(error), parent=self)


class CaptureLogs(tk.Toplevel):
    FILES = ('SDK进程输出.txt', '相机进程日志.txt', '对焦采集结果.json', '清晰度记录.csv', '运行参数快照.json')

    def __init__(self, parent, folder):
        super().__init__(parent)
        self.title('采集日志')
        self.geometry('850x530')
        self.folder = Path(folder)
        self.file = tk.StringVar(value=self.FILES[0])
        self.location = tk.StringVar(value=str(self.folder))
        toolbar = ttk.Frame(self, padding=8)
        toolbar.pack(fill='x')
        selector = ttk.Combobox(toolbar, state='readonly', values=self.FILES, textvariable=self.file, width=23)
        selector.pack(side='left')
        selector.bind('<<ComboboxSelected>>', lambda event: self.load())
        ttk.Button(toolbar, text='刷新', command=self.load).pack(side='left', padx=8)
        ttk.Button(toolbar, text='打开其他轮次', command=self.choose).pack(side='left')
        ttk.Entry(self, textvariable=self.location, state='readonly').pack(fill='x', padx=8)
        body = ttk.Frame(self, padding=8)
        body.pack(fill='both', expand=True)
        self.content = tk.Text(body, wrap='word', state='disabled')
        scroll = ttk.Scrollbar(body, orient='vertical', command=self.content.yview)
        self.content.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.content.pack(side='left', fill='both', expand=True)
        self.load()

    def choose(self):
        folder = filedialog.askdirectory(parent=self, initialdir=self.folder.parent,
                                        title='选择一次采集的输出文件夹')
        if folder:
            self.folder = Path(folder)
            self.location.set(str(self.folder))
            self.load()

    def load(self):
        try:
            with (self.folder / self.file.get()).open(encoding='utf-8-sig', errors='replace') as stream:
                text = stream.read(1_000_001)
            if len(text) > 1_000_000:
                text = text[:1_000_000] + '\n（此窗口只显示前 100 万字）'
        except FileNotFoundError:
            text = '这份文件尚未生成。采集进行中时，可以稍后点击「刷新」。'
        except OSError as error:
            text = f'读取日志失败：{error}'
        self.content.configure(state='normal')
        self.content.delete('1.0', 'end')
        self.content.insert('1.0', text)
        self.content.configure(state='disabled')


class LiveCameraWindow(tk.Toplevel):
    def __init__(self, parent, feed, on_close):
        super().__init__(parent)
        self.title('实时画面')
        self.geometry(f'{min(850, self.winfo_screenwidth()-80)}x{min(720, self.winfo_screenheight()-100)}')
        self.feed = feed
        self.on_close = on_close
        self.status = ttk.Label(self, text='正在打开相机……', wraplength=680)
        self.status.pack(fill='x', padx=10, pady=8)
        self.image = ttk.Label(self, anchor='center')
        self.image.pack(fill='both', expand=True)
        self.version = None
        self.photo = None
        self.timer = None
        self.protocol('WM_DELETE_WINDOW', on_close)
        self.update_frame()

    def update_frame(self):
        try:
            error = self.feed.error()
            if error:
                self.status.configure(text=error)
                self.image.configure(image='')
                self.version = None
            else:
                self.draw_latest()
        except (OSError, ValueError) as error:
            self.status.configure(text=f'等待实时画面 · {error}')
        self.timer = self.after(160, self.update_frame)

    def draw_latest(self):
        try:
            stamp = self.feed.frame.stat().st_mtime_ns
        except FileNotFoundError:
            stamp = None
        if stamp is None or time.time_ns() - stamp > 3_000_000_000:
            self.status.configure(text='等待相机新画面……')
            self.image.configure(image='')
            self.version = None
            return
        version = (stamp, self.image.winfo_width(), self.image.winfo_height())
        if version != self.version:
            with Image.open(io.BytesIO(self.feed.frame.read_bytes())) as image:
                image.thumbnail((max(20, version[1] - 8), max(20, version[2] - 8)), Image.Resampling.BILINEAR)
                self.photo = ImageTk.PhotoImage(image)
            self.image.configure(image=self.photo)
            self.status.configure(text='实时预览 · 正式照片按原分辨率保存')
            self.version = version

    def destroy(self):
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None
        super().destroy()


class CaptureDialog(tk.Toplevel):
    def __init__(self, parent, on_import, *, slide=None):
        super().__init__(parent)
        self.slide = slide
        self.adaptive = adaptive = slide is not None
        self.title('单视野自动对焦' if adaptive else '单向采集一组')
        self.transient(parent)
        self.geometry(f'{min(900, self.winfo_screenwidth()-80)}x{min(720, self.winfo_screenheight()-100)}')
        self.on_import = on_import
        self.runner = None
        self.active = False
        self.info = None
        self.result = None
        self.events = queue.Queue()
        self.preview = None
        self.preview_window = None
        self.capture_preview = False
        self.entry_path = tk.StringVar(value=str(BASE.parent / '自动扫描拍照_试接版' / '对焦采集.py'))
        self.name = tk.StringVar(value='视野_' + core.now()[:19].replace('-', '').replace(':', '').replace('T', '_'))
        self.end = tk.StringVar()
        self.count = tk.StringVar(value='9')
        saved = slide.record if adaptive else None
        self.safety_high = tk.StringVar(value=str(saved['low']) if saved else '')
        self.margin = tk.StringVar(value=str(saved['clearance']) if saved else '' if adaptive else '1')
        self.slide_text = tk.StringVar()
        self.confirmed = tk.BooleanVar(value=False)
        self.state = tk.StringVar(value='先保持设备静止，退出占用相机/串口的软件，再读取当前Z。')
        self.current = tk.StringVar(value='尚未读取当前Z')
        self.plan_text = tk.StringVar(value='请填写本次允许的终点Z。')
        footer = ttk.Frame(self, padding=10)
        footer.pack(side='bottom', fill='x')
        buttons = ttk.Frame(footer)
        buttons.pack(fill='x')
        self.start_button = ttk.Button(buttons, text='开始自动对焦' if adaptive else '开始单向采集', command=self.start)
        self.start_button.pack(side='left', padx=4)
        self.stop_button = ttk.Button(buttons, text='请求停止', command=self.stop)
        self.stop_button.pack(side='left', padx=4)
        self.import_button = ttk.Button(buttons, text='将已采照片加入评估', command=self.finish)
        if adaptive:
            ttk.Button(buttons, text='实时画面', command=self.show_preview).pack(side='left', padx=4)
            ttk.Button(buttons, text='查看日志', command=self.show_logs).pack(side='left', padx=4)
            self.compare_button = ttk.Button(buttons, text='比较候选图和复拍图', command=self.compare)
            self.compare_button.pack(side='left', padx=4)
            self.accept_button = ttk.Button(buttons, text='用本轮焦点作参考', command=self.accept_first_focus)
            self.accept_button.pack(side='left', padx=4)
        else:
            self.import_button.pack(side='left', padx=4)
        ttk.Button(buttons, text='关闭', command=self.close).pack(side='right')
        ttk.Label(footer, textvariable=self.state, wraplength=820).pack(fill='x', pady=(8, 0))
        form = ttk.Frame(self, padding=12)
        form.pack(fill='x')
        ttk.Label(form, text='使用已有采集入口；不修改电机文件、速度、模式、零点或限位。').grid(row=0, column=0, columnspan=3, sticky='w', pady=(0, 8))
        ttk.Label(form, text='采集入口').grid(row=1, column=0, sticky='w', pady=5)
        entry = ttk.Entry(form, textvariable=self.entry_path)
        entry.grid(row=1, column=1, sticky='ew', padx=8)
        self.browse_button = ttk.Button(form, text='选择对焦采集.py', command=self.browse)
        self.browse_button.grid(row=1, column=2)
        ttk.Label(form, text='本组名称').grid(row=2, column=0, sticky='w', pady=5)
        name_entry = ttk.Entry(form, textvariable=self.name)
        name_entry.grid(row=2, column=1, columnspan=2, sticky='ew', padx=8)
        self.read_button = ttk.Button(form, text='① 读取当前Z（不移动）', command=self.read)
        self.read_button.grid(row=3, column=0, pady=8, sticky='w')
        ttk.Label(form, textvariable=self.current).grid(row=3, column=1, columnspan=2, sticky='w', padx=8)
        ranges = ttk.Frame(form)
        ranges.grid(row=4, column=0, columnspan=3, sticky='ew', pady=6)
        self.inputs = [entry, name_entry]
        fields = [('本次允许终点Z', self.end, 18), ('候选点数', self.count, 7), ('回读边界余量', self.margin, 7)]
        self.slide_inputs = []
        if adaptive:
            fields = [('安全高位 Z', self.safety_high, 15), ('制动留量', self.margin, 10)]
        for label, variable, width in fields:
            ttk.Label(ranges, text=label).pack(side='left', padx=(0, 5))
            widget = ttk.Entry(ranges, textvariable=variable, width=width)
            widget.pack(side='left', padx=(0, 16))
            (self.slide_inputs if adaptive else self.inputs).append(widget)
        shift = 1 if adaptive else 0
        if adaptive:
            slide_controls = ttk.Frame(form)
            slide_controls.grid(row=5, column=0, columnspan=3, sticky='ew', pady=4)
            self.resume_button = ttk.Button(slide_controls, text='继续上次玻片', command=self.resume_slide)
            self.resume_button.pack(side='left', padx=4)
            self.new_button = ttk.Button(slide_controls, text='新玻片', command=self.new_slide)
            self.new_button.pack(side='left', padx=4)
            ttk.Label(slide_controls, textvariable=self.slide_text).pack(side='left', padx=8)
        ttk.Label(form, textvariable=self.plan_text, wraplength=820, foreground='#174b77').grid(row=5+shift, column=0, columnspan=3, sticky='w', pady=8)
        self.check = ttk.Checkbutton(form, variable=self.confirmed,
            text=('已确认本片安全高位、制动留量以及到 Z=0 一侧的可用行程' if adaptive else
                  '已确认当前Z、终点及显示的回读边界在现场可用，XYZ已静止，方向可工作'), command=self.refresh)
        self.check.grid(row=6+shift, column=0, columnspan=3, sticky='w', pady=5)
        instructions = ('本机最低位为 Z=0，抬升时 Z 变小。步距由程序调整。\n'
                        '安全范围须覆盖当前 Z，边界留量须覆盖制动和超调。'
                        if adaptive else '同一组保持XY、物镜和照明不变。候选目标只朝一个方向发送；按实际停稳Z拍照，重复高度跳过。\n不回起点、不回最佳点；不清除或屏蔽限位。拍完先人工选图，再揭示分数。')
        ttk.Label(form, text=instructions, foreground='#475569', wraplength=820).grid(
            row=7+shift, column=0, columnspan=3, sticky='w', pady=6)
        form.columnconfigure(1, weight=1)
        self.log = tk.Text(self, height=8, state='disabled', wrap='word', font=('Microsoft YaHei UI', 9))
        self.log.pack(fill='both', expand=True, padx=12, pady=6)
        for variable in (self.end, self.count, self.margin, self.safety_high):
            variable.trace_add('write', self.range_changed)
        self.entry_path.trace_add('write', self.entry_changed)
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.grab_set()
        self.refresh()
        self.poll_id = self.after(100, self.poll)

    def entry_changed(self, *args):
        self.close_preview_window()
        self.info = None
        self.confirmed.set(False)
        self.current.set('入口改变，请重新读取当前Z')
        self.refresh()

    def range_changed(self, *args):
        self.confirmed.set(False)
        self.refresh()

    def browse(self):
        path = filedialog.askopenfilename(parent=self, title='选择现场现有的对焦采集.py', filetypes=[('Python入口', '*.py')])
        if path:
            self.entry_path.set(path)

    def show_preview(self):
        if self.preview_window is not None:
            self.preview_window.lift()
            return
        if self.active and not self.capture_preview:
            messagebox.showinfo('实时画面', '本轮采集未开启实时预览。采集结束后可打开。', parent=self)
            return
        try:
            if self.preview is None:
                focus_capture.CameraPreview.adapter(self.entry_path.get())
                self.preview = focus_capture.CameraPreview()
            if not self.active and not (self.runner and self.runner.running):
                self.preview.start(self.entry_path.get())
            self.preview_window = LiveCameraWindow(self, self.preview, self.close_preview_window)
        except (OSError, KeyError, ValueError) as error:
            messagebox.showerror('无法打开实时画面', str(error), parent=self)

    def close_preview_window(self):
        if self.preview_window is not None:
            self.preview_window.destroy()
            self.preview_window = None
        if self.preview is not None and self.preview.process is not None:
            self.preview.stop()

    def show_logs(self):
        folder = self.runner.output if self.runner else None
        if folder is None:
            try:
                _, root = focus_capture.inspect_entry(self.entry_path.get())
                default = root / '对焦采集' / '采集'
            except (OSError, ValueError, KeyError):
                default = BASE.parent
            chosen = filedialog.askdirectory(parent=self, title='选择一次采集的输出文件夹',
                                             initialdir=default if default.is_dir() else BASE.parent)
            if not chosen:
                return
            folder = Path(chosen)
        CaptureLogs(self, folder)

    def append(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', focus_capture.redact_score(text) + '\n')
        if int(self.log.index('end-1c').split('.')[0]) > 600:
            self.log.delete('1.0', '100.0')
        self.log.see('end')
        self.log.configure(state='disabled')

    def plan(self):
        if self.info is None:
            raise ValueError('先读取当前Z')
        if self.adaptive:
            saved = self.slide.record
            if self.slide.pending:
                raise ValueError('请先选择「继续上次玻片」或「新玻片」')
            if saved:
                if saved['signature'] != self.slide.signature(self.info, self.entry_path.get()):
                    raise ValueError('设备入口或 Z 设置已变，请点「新玻片」重新确认')
                return focus_capture.adaptive_plan(self.info, saved['low'], 0, saved['clearance'], 24, -1,
                                                   reference=saved['reference'])
            fields = [('安全高位 Z', self.safety_high), ('制动留量', self.margin)]
            values = []
            for label, field in fields:
                try:
                    values.append(int(field.get()))
                except ValueError:
                    raise ValueError(f'请填写「{label}」的整数值') from None
            return focus_capture.adaptive_plan(self.info, values[0], 0, values[1], 24, -1)
        try:
            end = int(self.end.get())
        except ValueError:
            raise ValueError('终点Z请填写整数') from None
        try:
            count = int(self.count.get())
            margin = float(self.margin.get())
        except ValueError:
            raise ValueError('候选点数须为整数，回读余量须为数值') from None
        return focus_capture.make_plan(self.info, end, count, margin)

    def refresh(self):
        blocked = self.active or bool(self.runner and self.runner.running)
        plan = None
        try:
            plan = self.plan()
            if self.adaptive:
                self.plan_text.set(plan['summary'])
            else:
                self.plan_text.set(f'从当前附近 Z={plan["start"]} 向终点 {plan["end"]}，{plan["direction"]}；'
                f'回读允许 {plan["read_bounds"]}。候选 {plan["count"]} 个，实际高度不要求等间隔。')
        except (ValueError, KeyError, TypeError) as error:
            self.plan_text.set('请核对找焦参数：' + str(error) if self.adaptive else '请核对采集参数：' + str(error))
        for widget in self.inputs:
            widget.configure(state='disabled' if blocked else 'normal')
        self.browse_button.configure(state='disabled' if blocked else 'normal')
        saved = self.slide.record if self.adaptive else None
        if saved:
            self.confirmed.set(not self.slide.pending)
        self.check.configure(state='disabled' if blocked or saved else 'normal')
        self.read_button.configure(state='normal' if not blocked and self.result is None else 'disabled')
        self.start_button.configure(state='normal' if not blocked and self.result is None and plan and (saved or self.confirmed.get()) else 'disabled')
        self.stop_button.configure(state='normal' if blocked else 'disabled')
        eligible = bool(self.result and self.result.get('stop_verified') and len(self.result.get('verified_names', [])) >= 2)
        self.import_button.configure(state='normal' if not blocked and eligible else 'disabled')
        if self.adaptive:
            successful = bool(self.result and self.result['success'] and self.result['stop_verified'])
            self.compare_button.configure(state='normal' if not blocked and successful else 'disabled')
            need_reference = saved and saved['reference'] is None
            self.accept_button.configure(state='normal' if not blocked and successful and need_reference else 'disabled')
            for widget in self.slide_inputs:
                widget.configure(state='disabled' if blocked or saved else 'normal')
            self.resume_button.configure(state='normal' if self.slide.pending and not blocked else 'disabled')
            self.new_button.configure(state='normal' if saved and not blocked else 'disabled')
            if self.slide.pending:
                status = '重开后请先确认是否仍为同一片'
            elif need_reference:
                status = '首点拍清楚后，点「用本轮焦点作参考」'
            elif saved:
                status = f'已记录上一轮焦点 Z={saved["reference"]:g}'
            else:
                status = ''
            self.slide_text.set(status)

    def resume_slide(self):
        if messagebox.askokcancel('继续上次玻片', '确认玻片、物镜和 Z 零点均未改变，且上次的安全范围和制动留量仍适用。',
                                  parent=self):
            self.slide.pending = False
            self.refresh()

    def new_slide(self):
        if not messagebox.askokcancel('新玻片', '清除本片的安全设置和参考焦点，重新读取 Z 后设置新玻片。', parent=self):
            return
        try:
            self.slide.new()
        except OSError as error:
            messagebox.showerror('无法重设玻片', str(error), parent=self)
            return
        self.result = None
        self.info = None
        self.safety_high.set('')
        self.margin.set('')
        self.confirmed.set(False)
        self.current.set('尚未读取当前Z')
        self.state.set('先读取当前 Z，再设置这张玻片。')
        self.refresh()

    def accept_first_focus(self):
        if self.save_focus(approve_first=True):
            self.state.set('已记住本片首个焦点。换好视野后重新打开自动对焦即可。')
            self.refresh()

    def save_focus(self, *, approve_first=False):
        try:
            return self.slide.accept_result(self.result, approve_first=approve_first)
        except (KeyError, TypeError, ValueError, OSError) as error:
            self.append(f'保存本片焦点失败：{error}')
        return False

    def launch(self, mode, arguments, *, slide_plan=None):
        try:
            if self.adaptive and mode == 'capture':
                entry = Path(self.entry_path.get())
                source = entry.read_text(encoding='utf-8-sig')
                if "'FOCUS-STACK-9'" not in source or not entry.with_name('focus_search.py').is_file():
                    raise ValueError('请同步新版对焦采集.py 和 focus_search.py')
                if self.preview_window is not None and '--实时预览文件' not in source:
                    raise ValueError('请同步支持实时画面的新版对焦采集.py')
            runner = focus_capture.CaptureRunner(self.entry_path.get())
            if slide_plan is not None and not self.slide.record:
                low, clearance = slide_plan['safety']
                self.slide.start(low, clearance, self.info, self.entry_path.get())
            if self.adaptive and mode == 'capture' and self.preview_window is not None:
                self.preview.stop()
                arguments = [*arguments, '--实时预览文件', str(self.preview.frame)]
        except Exception as error:
            messagebox.showerror('无法启动', str(error), parent=self)
            return
        self.runner = runner
        self.capture_preview = mode == 'capture' and self.preview_window is not None
        self.active = True
        self.refresh()
        self.state.set('正在只读连接XYZ……' if mode == 'read' else '正在执行；需要停止请点击“请求停止”，等待停止回读。')
        def work():
            try:
                result = runner.run(arguments, lambda line: self.events.put(('line', mode, line)))
                self.events.put(('done', mode, result))
            except Exception as error:
                self.events.put(('error', mode, str(error)))
        threading.Thread(target=work, daemon=True).start()

    def read(self):
        self.info = None
        self.confirmed.set(False)
        self.current.set('正在读取当前Z……')
        self.launch('read', ['--模式', '读取'])

    def start(self):
        try:
            if not (self.adaptive and self.slide.record or self.confirmed.get()) or not self.name.get().strip():
                raise ValueError('请填写组名并确认现场范围')
            plan = self.plan()
        except Exception as error:
            messagebox.showerror('采集参数未确认', str(error), parent=self)
            return
        self.launch('capture', plan['arguments'] if self.adaptive else focus_capture.capture_arguments(plan),
                    slide_plan=plan if self.adaptive else None)

    def stop(self):
        if self.runner:
            try:
                self.runner.request_stop()
                self.state.set('已提交停止请求，等待设备进程退出和停止回读；请勿重复启动。')
            except Exception as error:
                self.state.set(str(error))
                self.append(str(error))

    def poll(self):
        try:
            while True:
                event, mode, payload = self.events.get_nowait()
                if event == 'line':
                    self.append(payload)
                    continue
                self.active = False
                self.capture_preview = False
                if event == 'error':
                    self.state.set('任务失败：' + payload)
                    self.append(payload)
                elif mode == 'read':
                    report = payload['report']
                    if payload['success'] and report.get('Z轴读取'):
                        self.info = report['Z轴读取']
                        z = self.info['XYZ回读']['Z']['位置']
                        self.current.set(f'当前Z={z:g}；单位因子={self.info["Z单位因子"]:g}；模式={self.info["Z工作模式"]}')
                        self.state.set('读取完成。请核对本片信息和起始目标。' if self.adaptive else
                                       '读取完成。填写这次已确认可用的终点，核对边界后再开始。')
                    else:
                        self.state.set('读取未通过：' + report.get('错误', '查看过程日志，未启动采集'))
                else:
                    self.result = payload
                    count = len(payload['verified_names'])
                    self.state.set(('采集完成' if payload['success'] else '采集未完整完成') +
                        f'；已核对照片 {count} 张；{payload["stop_state"]}。输出：{payload["out"]}')
                    if self.adaptive and payload['success']:
                        self.save_focus()
                        self.compare()
                    if self.preview_window is not None and payload['report'].get('相机清理成功'):
                        try:
                            self.preview.start(self.entry_path.get())
                        except (OSError, KeyError, ValueError) as error:
                            self.append(f'恢复实时预览失败：{error}')
                    if payload['report'].get('错误'):
                        self.append(payload['report']['错误'])
                    for warning in payload['file_warnings']:
                        self.append('照片核对：' + warning)
                    if count < 2:
                        self.append('有效照片不足2张，不能作为比较组导入；已有照片保留在输出目录。')
                    if not payload['stop_verified']:
                        self.append('采集未获得Z停止验证，不自动转入评估；请现场核对设备状态。')
                    if payload['file_warnings']:
                        self.append('有照片未通过核对；加入评估时仅包含已核对的照片。')
                self.refresh()
        except queue.Empty:
            pass
        if self.runner and self.runner.running and not self.active and self.runner.process.poll() is not None:
            self.runner.running = False
            self.append('设备进程已退出；若没有停止验证，仍需现场核对实际停止。')
            self.refresh()
        self.poll_id = self.after(100, self.poll)

    def compare(self):
        report = self.result['report']
        try:
            pairs = []
            for title, key in (('候选图', '焦点候选'), ('回位复拍图', '回位复拍')):
                row = report[key]
                name = row['文件名']
                if name not in self.result['verified_names']:
                    raise ValueError('照片未通过文件核对')
                path = Path(self.result['out']) / '照片' / name
                pairs.append((f'{title} · 实际Z={row["实际Z"]:g}',
                              {'path': path, 'name': name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}))
            dialog = tk.Toplevel(self)
            dialog.title(f'候选与复拍 · 回位误差 {report["回位误差Z"]:g}')
            dialog.geometry(f'{min(1200, self.winfo_screenwidth()-100)}x{min(650, self.winfo_screenheight()-120)}')
            for title, frame in pairs:
                pane = ImagePane(dialog, title)
                pane.pack(side='left', fill='both', expand=True)
                pane.show(frame, [.1, .1, .9, .9])
                pane.caption.configure(text=title)
        except (OSError, KeyError, ValueError) as error:
            messagebox.showerror('无法比较照片', str(error), parent=self)

    def destroy(self):
        if self.preview is not None:
            self.close_preview_window()
            self.preview.close()
        if getattr(self, 'poll_id', None):
            self.after_cancel(self.poll_id)
            self.poll_id = None
        super().destroy()

    def finish(self):
        if self.result and not self.active and not self.runner.running and self.result['stop_verified']:
            self.on_import(self.result, self.name.get().strip())
            self.destroy()

    def close(self):
        if self.active or self.runner and self.runner.running:
            self.stop()
            return
        self.destroy()


class FocusCurveDialog(tk.Toplevel):
    def __init__(self, parent, group, result, on_select):
        super().__init__(parent)
        self.title('焦点曲线 · ' + group['name'])
        self.transient(parent)
        self.geometry(f'{min(900,self.winfo_screenwidth()-80)}x{min(580,self.winfo_screenheight()-100)}')
        self.analysis = core.analyze_focus_curve(group, result)
        self.on_select = on_select
        self.locations = []
        self.hint = tk.StringVar(value='横轴为Z数值，纵轴为清晰度分数；点击圆点查看对应照片。')
        footer = ttk.Frame(self, padding=12)
        footer.pack(side='bottom', fill='x')
        ttk.Label(footer, textvariable=self.hint, wraplength=830).pack(anchor='w')
        ttk.Label(footer, text='同一Z有多帧时，曲线取该高度分数中位数。候选范围不自动下发电机；跨视野复用前仍需验证。', wraplength=830, foreground='#475569').pack(anchor='w', pady=6)
        ttk.Button(footer, text='关闭', command=self.destroy).pack(anchor='e')
        ttk.Label(self, text=core.focus_description(self.analysis), wraplength=830,
                  padding=12, foreground='#174b77').pack(fill='x')
        self.canvas = tk.Canvas(self, background='white', highlightthickness=0)
        self.canvas.pack(fill='both', expand=True, padx=12, pady=5)
        self.canvas.bind('<Configure>', lambda event:self.draw())
        self.canvas.bind('<Button-1>', self.select)
        self.canvas.bind('<Motion>', self.hover)
        self.grab_set()

    def draw(self):
        c = self.canvas
        c.delete('all')
        self.locations = []
        points = self.analysis['points']
        if not points:
            c.create_text(25,35,text='没有可绘制的完整Z记录；仍可在主窗口查看分数排名。',anchor='nw')
            return
        w,h = max(300,c.winfo_width()),max(180,c.winfo_height())
        left,right,top,bottom = 75,w-35,30,h-55
        xmin,xmax = points[0]['z'],points[-1]['z']
        ymax = max(p['score'] for p in points) or 1
        for i in range(5):
            y = bottom-(bottom-top)*i/4
            c.create_line(left,y,right,y,fill='#e2e8f0')
            c.create_text(left-8,y,text=f'{ymax*i/4:.1f}',anchor='e')
        c.create_line(left,top,left,bottom,right,bottom,fill='#64748b')
        coords=[]
        for point in points:
            x=left+(point['z']-xmin)/(xmax-xmin or 1)*(right-left)
            y=bottom-point['score']/ymax*(bottom-top)
            self.locations.append((x,y,point))
            coords.extend((x,y))
        if len(coords)>=4:c.create_line(*coords,fill='#2563eb',width=2)
        for x,y,point in self.locations:
            winner=point['z']==self.analysis.get('best_sample_z')
            color='#c2410c' if winner else '#2563eb'
            c.create_oval(x-5,y-5,x+5,y+5,fill=color,outline='white',width=1)
        for i in range(5):
            x=left+(right-left)*i/4
            z=xmin+(xmax-xmin)*i/4
            c.create_text(x,bottom+17,text=f'{z:g}')
        c.create_text((left+right)/2,h-12,text='Z数值（横轴按实际间距绘制）')
        c.create_text(left,12,text='清晰度分数',anchor='w')

    def nearest(self, event):
        return next((point for x,y,point in self.locations if (x-event.x)**2+(y-event.y)**2<=100),None)

    def hover(self, event):
        point=self.nearest(event)
        self.canvas.configure(cursor='hand2' if point else '')
        if point:self.hint.set(f'Z={point["z"]:g}；分数={point["score"]:.3f}；该高度{point["count"]}张。点击查看照片。')

    def select(self, event):
        point=self.nearest(event)
        if point:self.on_select(point['image_id'])


class App:
    def __init__(self, root):
        self.root = root
        self.root.title('清晰度评估 · ' + core.TOOL_VERSION)
        # Respect the logical screen size on Windows with display scaling.
        # A fixed 880px height can otherwise put the result/status below the taskbar.
        width = min(1360, max(760, self.root.winfo_screenwidth() - 60))
        height = min(880, max(540, self.root.winfo_screenheight() - 100))
        self.root.geometry(f'{width}x{height}')
        self.root.minsize(min(1020, width), min(720, height))
        self.project = None
        self.project_path = None
        self.group = None
        self.selected_best = set()
        self.busy = False
        self.events = queue.Queue()
        self.drafts = {}
        self.capture_dialog = None
        self.slide_focus = None
        self.kind = tk.StringVar(value='best')
        self.confirmed = tk.BooleanVar(value=False)
        self.scale = tk.StringVar(value='适应窗口')
        self.status = tk.StringVar(value='先新建评估记录，再导入同一视野、不同Z的一组照片。')
        self.build()
        self.root.after(100, self.poll)
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.refresh_buttons()

    def build(self):
        style = ttk.Style()
        if 'vista' in style.theme_names():
            style.theme_use('vista')
        self.toolbar = ttk.Frame(self.root, padding=8)
        self.toolbar.pack(fill='x')
        self.buttons = {}
        for text, command in [('新建评估记录', self.new), ('打开评估记录', self.open),
                              ('导入一组照片', self.add), ('单向采集一组', self.capture_group), ('自动对焦', lambda: self.capture_group(adaptive=True)), ('导出HTML报告', self.export)]:
            button = ttk.Button(self.toolbar, text=text, command=command)
            button.pack(side='left', padx=4)
            self.buttons[text] = button
        ttk.Label(self.toolbar, text='查看比例').pack(side='left', padx=(20, 4))
        zoom = ttk.Combobox(self.toolbar, textvariable=self.scale, values=['适应窗口', '100%原图'], width=12, state='readonly')
        zoom.pack(side='left')
        zoom.bind('<<ComboboxSelected>>', self.zoom)
        self.config_label = ttk.Label(self.root, padding=(12, 3), text='导入照片离线评估，或明确启动单向Z采集；不自动回溯。')
        self.config_label.pack(fill='x')
        self.summary_label = ttk.Label(self.root, padding=(12, 5), text='尚未建立评估记录')
        self.summary_label.pack(fill='x')
        # Allocate the decision controls before the expandable image workspace.
        # Otherwise Tk's packer can use all available height for the images.
        footer = ttk.Frame(self.root)
        footer.pack(side='bottom', fill='x')
        workspace = ttk.Panedwindow(self.root, orient='horizontal')
        workspace.pack(fill='both', expand=True, padx=10, pady=5)
        lists = ttk.Frame(workspace, width=285)
        workspace.add(lists, weight=0)
        ttk.Label(lists, text='评估组（每组算一次选图测试）').pack(anchor='w')
        self.groups = ttk.Treeview(lists, columns=('state',), height=4)
        self.groups.heading('#0', text='组名')
        self.groups.column('#0', width=172, minwidth=100)
        self.groups.heading('state', text='状态')
        self.groups.column('state', width=75, stretch=False)
        self.groups.pack(fill='x', pady=(4, 12))
        self.groups.bind('<<TreeviewSelect>>', self.choose_group)
        ttk.Label(lists, text='照片：先看图并标注，后显示分数').pack(anchor='w')
        sample_list = ttk.Frame(lists)
        sample_list.pack(fill='both', expand=True, pady=4)
        self.frames = ttk.Treeview(sample_list, columns=('human', 'score'), selectmode='browse', height=6)
        self.frames.heading('#0', text='文件名')
        self.frames.column('#0', width=155, minwidth=100)
        self.frames.heading('human', text='人工')
        self.frames.column('human', width=42, stretch=False, anchor='center')
        self.frames.heading('score', text='主分数')
        self.frames.column('score', width=75, stretch=False, anchor='e')
        self.frames.pack(side='left', fill='both', expand=True)
        sample_scroll = ttk.Scrollbar(sample_list, orient='vertical', command=self.frames.yview)
        sample_scroll.pack(side='right', fill='y')
        self.frames.configure(yscrollcommand=sample_scroll.set)
        self.frames.bind('<<TreeviewSelect>>', self.choose_frame)
        nav = ttk.Frame(lists)
        nav.pack(fill='x', pady=4)
        ttk.Button(nav, text='上一张', command=lambda: self.navigate(-1)).pack(side='left', expand=True, fill='x')
        ttk.Button(nav, text='下一张', command=lambda: self.navigate(1)).pack(side='left', expand=True, fill='x')
        ttk.Label(lists, text='100%模式下按住图像拖动查看细节。\n评分使用原始分辨率，界面缩放不影响分数。', wraplength=270, foreground='#475569').pack(pady=7)
        viewers = ttk.Panedwindow(workspace, orient='horizontal')
        workspace.add(viewers, weight=1)
        self.current_image = ImagePane(viewers, '当前照片')
        self.reference_image = ImagePane(viewers, '对照图：选一张后点击“设为对照”')
        viewers.add(self.current_image, weight=1)
        viewers.add(self.reference_image, weight=1)
        decisions = ttk.Frame(footer, padding=(12, 5))
        decisions.pack(fill='x')
        self.mark_button = ttk.Button(decisions, text='标记 / 取消当前图为最佳或近似最佳', command=self.toggle_best)
        self.mark_button.pack(side='left', padx=(0, 8))
        self.reference_button = ttk.Button(decisions, text='将当前图设为右侧对照', command=self.set_reference)
        self.reference_button.pack(side='left')
        self.chosen_label = ttk.Label(decisions, text='人工认可：0张')
        self.chosen_label.pack(side='left', padx=14)
        annotation = ttk.Frame(footer, padding=(12, 3))
        annotation.pack(fill='x')
        self.radios = []
        for text, value in [('选中了最佳 / 近似最佳', 'best'), ('整组都没有清楚照片', 'none'), ('暂无法判断', 'uncertain')]:
            radio = ttk.Radiobutton(annotation, text=text, value=value, variable=self.kind, command=self.change_kind)
            radio.pack(side='left', padx=(0, 18))
            self.radios.append(radio)
        self.confirm_box = ttk.Checkbutton(footer, text='已确认本组为同一视野、同一物镜，拍摄条件可比', variable=self.confirmed, command=self.refresh_buttons)
        self.confirm_box.pack(anchor='w', padx=12, pady=3)
        self.note_label = ttk.Label(footer, text='人工判断备注（关注什么细节、哪里不确定）')
        self.note_label.pack(anchor='w', padx=12)
        self.note = tk.Text(footer, height=2, wrap='word', font=('Microsoft YaHei UI', 10))
        self.note.pack(fill='x', padx=12, pady=3)
        action = ttk.Frame(footer, padding=(12, 4))
        action.pack(fill='x')
        self.save_annotation_button = ttk.Button(action, text='① 保存人工判断', command=self.save_annotation)
        self.save_annotation_button.pack(side='left', padx=(0, 8))
        self.score_button = ttk.Button(action, text='② 计算并显示算法结果', command=self.calculate)
        self.score_button.pack(side='left', padx=(0, 8))
        self.curve_button = ttk.Button(action, text='③ 查看焦点曲线', command=self.show_focus_curve)
        self.curve_button.pack(side='left', padx=(0, 8))
        self.save_notes_button = ttk.Button(action, text='保存复核备注', command=self.save_notes)
        self.save_notes_button.pack(side='left')
        self.result_label = ttk.Label(footer, text='算法结果在保存人工判断后计算。', padding=(12, 6), foreground='#174b77', wraplength=980)
        self.result_label.pack(fill='x')
        self.root.bind('<Configure>', lambda event:self.result_label.configure(wraplength=max(400,event.width-24))
                       if event.widget is self.root else None, add='+')
        ttk.Label(footer, textvariable=self.status, anchor='w', padding=7, relief='sunken').pack(fill='x')

    def fail(self, error):
        messagebox.showerror('需要处理', str(error), parent=self.root)
        self.status.set(str(error))

    def persist(self):
        core.save_project(self.project_path, self.project)

    def new(self):
        if self.busy:
            return
        dialog = ConfigDialog(self.root)
        self.root.wait_window(dialog)
        if dialog.result is None:
            return
        path = filedialog.asksaveasfilename(parent=self.root, title='选择这一批评估记录的保存位置',
            initialdir=str(BASE), initialfile='清晰度评估记录.json', defaultextension='.json', filetypes=[('评估记录', '*.json')])
        if not path:
            return
        try:
            project = core.new_project(dialog.result)
            core.save_project(path, project)
            self.install_project(project, path)
        except Exception as error:
            self.fail(error)

    def open(self):
        path = filedialog.askopenfilename(parent=self.root, title='打开评估记录', initialdir=str(BASE), filetypes=[('评估记录', '*.json')])
        if path:
            try:
                self.install_project(core.load_project(path), path)
            except Exception as error:
                self.fail(error)

    def install_project(self, project, path):
        self.project, self.project_path = project, Path(path)
        self.group = None
        self.drafts = {}
        self.groups.delete(*self.groups.get_children())
        self.frames.delete(*self.frames.get_children())
        self.current_image.show(None, project['config']['roi'])
        self.reference_image.show(None, project['config']['roi'])
        self.root.title('清晰度评估 · ' + core.TOOL_VERSION + ' · ' + self.project_path.name)
        c = project['config']
        self.config_label.configure(text=f'{c["phase"]} | 物镜 {c["objective"]} | 主算法 {c["algorithm"]} | 固定区域 {c["roi"]} | {self.project_path}')
        self.refresh_groups()
        self.refresh_summary()
        self.refresh_buttons()
        self.status.set('记录已打开；每组先保存人工判断，再计算分数。原图只读。')

    def run_task(self, kind, task):
        self.busy = True
        self.refresh_buttons()
        self.status.set('正在处理，请稍候……')
        def execute():
            try:
                result = task()
                self.events.put(('done', kind, result))
            except Exception as error:
                self.events.put(('error', kind, str(error)))
        threading.Thread(target=execute, daemon=True).start()

    def poll(self):
        try:
            while True:
                event, kind, payload = self.events.get_nowait()
                if event == 'progress':
                    self.status.set(f'正在评分：{payload[0]} / {payload[1]}；原图未修改')
                    continue
                self.busy = False
                if event == 'error':
                    self.fail(payload)
                else:
                    try:
                        if kind == 'import':
                            core.add_group(self.project, payload)
                            self.persist()
                            self.refresh_groups(payload['id'])
                            self.status.set('已导入；照片按打乱顺序展示，未计算分数。请先人工判断。')
                        elif kind == 'score':
                            group_id, result = payload
                            group = next(g for g in self.project['groups'] if g['id'] == group_id)
                            group['result'] = result
                            self.persist()
                            self.refresh_groups(group_id)
                            self.load_group(group)
                            self.status.set('评分完成，人工判断已锁定；可查看排名并记录失败原因。')
                        elif kind == 'export':
                            self.status.set('报告已保存：' + str(payload))
                            if messagebox.askyesno('报告已导出', '是否用浏览器打开这份本地报告？', parent=self.root):
                                webbrowser.open(Path(payload).resolve().as_uri())
                    except Exception as error:
                        self.fail(error)
                self.refresh_summary()
                self.refresh_buttons()
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def add(self):
        if not self.project:
            return
        folder = filedialog.askdirectory(parent=self.root, title='选择一组同视野不同Z照片；可选含“照片”子文件夹的采集目录')
        if not folder:
            return
        name = simpledialog.askstring('组名', '为这一个视野起一个名字：', initialvalue=Path(folder).name, parent=self.root)
        if name is None:
            return
        self.run_task('import', lambda: core.import_group(folder, name.strip() or Path(folder).name))

    def capture_group(self, *, adaptive=False):
        if self.busy or (not adaptive and not self.project):
            return
        if adaptive and self.slide_focus is None:
            try:
                self.slide_focus = focus_capture.SlideFocus(BASE.parent / '本片对焦状态.json')
            except (OSError, ValueError) as error:
                messagebox.showerror('无法读取本片对焦状态', str(error), parent=self.root)
                return
        self.capture_dialog = CaptureDialog(self.root, self.import_capture, slide=self.slide_focus if adaptive else None)

    def import_capture(self, result, name):
        def task():
            group = core.import_group(result['out'], name, verified_names=result['verified_names'])
            group['capture'] = {'out': result['out'], 'success': result['success'],
                'stop_state': result['stop_state'], 'returncode': result['returncode'],
                'error': result['report'].get('错误'), 'only_one_direction': True}
            return group
        self.run_task('import', task)

    def refresh_groups(self, select_id=None):
        self.groups.delete(*self.groups.get_children())
        if not self.project:
            return
        for group in self.project['groups']:
            result = group.get('result')
            state = ('命中' if result['hit'] is True else '未命中' if result['hit'] is False else '不计入') if result else ('已标注' if group.get('annotation') else '未标注')
            self.groups.insert('', 'end', iid=group['id'], text=group['name'], values=(state,))
        if select_id:
            self.groups.selection_set(select_id)
            self.groups.see(select_id)

    def choose_group(self, event=None):
        if self.busy or not self.project or not self.groups.selection():
            return
        group_id = self.groups.selection()[0]
        if self.group and self.group['id'] == group_id:
            return
        if self.group and not self.group.get('result'):
            self.drafts[self.group['id']] = (self.kind.get(), set(self.selected_best), self.note.get('1.0', 'end-1c'), self.confirmed.get())
        self.load_group(next(g for g in self.project['groups'] if g['id'] == group_id))

    def load_group(self, group):
        self.group = group
        annotation = group.get('annotation')
        self.selected_best = set(annotation['selected']) if annotation else set()
        self.kind.set(annotation['kind'] if annotation else 'best')
        self.confirmed.set(bool(annotation))
        text = group.get('notes', '') if group.get('result') else annotation.get('note', '') if annotation else ''
        if not group.get('result') and group['id'] in self.drafts:
            kind, selected, text, confirmed = self.drafts[group['id']]
            self.kind.set(kind)
            self.selected_best = selected
            self.confirmed.set(confirmed)
        self.note.delete('1.0', 'end')
        self.note.insert('1.0', text)
        self.note_label.configure(text='复核备注（原人工标签锁定，备注不改变命中结果）' if group.get('result') else '人工判断备注（关注什么细节、哪里不确定）')
        self.reference_image.show(None, self.project['config']['roi'])
        self.refresh_frames()
        result = group.get('result')
        if result:
            frame = next(f for f in group['images'] if f['id'] == result['winner'])
            verdict = '命中人工认可范围' if result['hit'] is True else '未命中人工认可范围' if result['hit'] is False else '人工判无清楚样本 / 无法判断，本组不计入命中率'
            focus = core.analyze_focus_curve(group, result)
            self.result_label.configure(text=f'{verdict}；主算法首选：{frame["name"]}。\n' + core.focus_description(focus))
        else:
            self.result_label.configure(text='尚未显示算法分数。请先比较照片，选择最佳/近似最佳，再保存人工判断。')
        first = self.frames.get_children()
        if first:
            self.frames.selection_set(first[0])
            self.frames.see(first[0])
        self.refresh_buttons()

    def refresh_frames(self):
        self.frames.delete(*self.frames.get_children())
        if not self.group:
            return
        result = self.group.get('result')
        images = {frame['id']: frame for frame in self.group['images']}
        scores = {row['image_id']: row for row in result['scores']} if result else {}
        order = result['ranking'] if result else self.group['display_order']
        for key in order:
            mark = '✓' if key in self.selected_best else ''
            score = f'{scores[key][result["algorithm"]]:.2f}' if result else '隐藏'
            self.frames.insert('', 'end', iid=key, text=images[key]['name'], values=(mark, score))
        self.chosen_label.configure(text=f'人工认可：{len(self.selected_best)}张')

    def frame(self):
        selected = self.frames.selection()
        return next((f for f in self.group['images'] if selected and f['id'] == selected[0]), None) if self.group else None

    def choose_frame(self, event=None):
        if self.busy:
            return
        frame = self.frame()
        if frame:
            try:
                self.current_image.show(frame, self.project['config']['roi'])
            except Exception as error:
                self.fail(error)
        self.refresh_buttons()

    def navigate(self, direction):
        if self.busy:
            return
        order = self.frames.get_children()
        selected = self.frames.selection()
        if order:
            position = order.index(selected[0]) if selected else 0
            key = order[max(0, min(len(order) - 1, position + direction))]
            self.frames.selection_set(key)
            self.frames.see(key)

    def toggle_best(self):
        frame = self.frame()
        if not frame or self.busy or self.group.get('result'):
            return
        self.kind.set('best')
        key = frame['id']
        self.selected_best.symmetric_difference_update({key})
        self.refresh_frames()
        self.frames.selection_set(key)
        self.refresh_buttons()

    def change_kind(self):
        if self.kind.get() != 'best':
            self.selected_best.clear()
            self.refresh_frames()
        self.refresh_buttons()

    def set_reference(self):
        frame = self.frame()
        if frame:
            try:
                self.reference_image.show(frame, self.project['config']['roi'])
            except Exception as error:
                self.fail(error)

    def zoom(self, event=None):
        for pane in (self.current_image, self.reference_image):
            pane.full_size = self.scale.get() == '100%原图'
            pane.draw()

    def save_annotation(self):
        if not self.group or not self.confirmed.get():
            self.fail('请先确认本组同一视野、同一物镜，拍摄条件可比')
            return
        try:
            core.annotate(self.group, self.kind.get(), self.selected_best, self.note.get('1.0', 'end-1c'))
            self.drafts.pop(self.group['id'], None)
            self.persist()
            self.refresh_groups(self.group['id'])
            self.refresh_buttons()
            self.status.set('人工判断已保存，现在可以计算本组分数。')
        except Exception as error:
            self.fail(error)

    def calculate(self):
        if not self.group or self.busy:
            return
        annotation = self.group.get('annotation')
        if not annotation or annotation['kind'] != self.kind.get() or set(annotation['selected']) != self.selected_best:
            self.fail('请先保存当前人工判断')
            return
        project = json.loads(json.dumps(self.project))
        group = next(g for g in project['groups'] if g['id'] == self.group['id'])
        def task():
            result = core.evaluate(project, group, lambda done, total: self.events.put(('progress', 'score', (done, total))))
            return group['id'], result
        self.run_task('score', task)

    def save_notes(self):
        if self.group and self.group.get('result'):
            self.group['notes'] = self.note.get('1.0', 'end-1c')
            try:
                self.persist()
                self.status.set('复核备注已保存，原人工标签与命中结果不变。')
            except Exception as error:
                self.fail(error)

    def show_focus_curve(self):
        if self.busy or not self.group or not self.group.get('result'):
            return
        group = self.group
        def select(image_id):
            if self.group is not group:
                self.load_group(group)
                self.groups.selection_set(group['id'])
            self.frames.selection_set(image_id)
            self.frames.see(image_id)
            self.choose_frame()
        return FocusCurveDialog(self.root, group, group['result'], select)

    def export(self):
        if not self.project or self.busy:
            return
        path = filedialog.asksaveasfilename(parent=self.root, title='导出一份可离线打开的评估报告',
            initialdir=str(self.project_path.parent), initialfile=self.project_path.stem + '_报告.html',
            defaultextension='.html', filetypes=[('HTML报告', '*.html')])
        if path:
            snapshot = json.loads(json.dumps(self.project))
            def task():
                core.export_html(snapshot, path)
                return path
            self.run_task('export', task)

    def refresh_summary(self):
        if self.project:
            stats = core.summary(self.project)
            percent = '—' if stats['rate'] is None else f'{stats["rate"]:.1%}'
            self.summary_label.configure(text=f'按组统计：命中 {stats["hits"]}/{stats["eligible"]}（{percent}）  |  未命中 {stats["misses"]}  |  待评分 {stats["unscored"]}  |  整组无清楚图 {stats["no_clear"]}  |  无法判断 {stats["uncertain"]}')

    def refresh_buttons(self):
        enabled = not self.busy
        for name, button in self.buttons.items():
            allowed = enabled and (self.project is not None or name in ('新建评估记录', '打开评估记录', '自动对焦'))
            button.configure(state='normal' if allowed else 'disabled')
        group = self.group
        labeled = bool(group and group.get('annotation'))
        unlocked = bool(group and not group.get('result'))
        same_label = bool(labeled and group['annotation']['kind'] == self.kind.get()
                          and set(group['annotation']['selected']) == self.selected_best)
        self.mark_button.configure(state='normal' if enabled and unlocked else 'disabled')
        self.save_annotation_button.configure(state='normal' if enabled and unlocked else 'disabled')
        self.score_button.configure(state='normal' if enabled and unlocked and same_label else 'disabled')
        self.curve_button.configure(state='normal' if enabled and group and group.get('result') else 'disabled')
        self.save_notes_button.configure(state='normal' if enabled and group and group.get('result') else 'disabled')
        self.reference_button.configure(state='normal' if enabled and group else 'disabled')
        self.confirm_box.configure(state='normal' if enabled and unlocked else 'disabled')
        for radio in self.radios:
            radio.configure(state='normal' if enabled and unlocked else 'disabled')

    def close(self):
        if self.capture_dialog is not None and self.capture_dialog.winfo_exists():
            if self.capture_dialog.active or self.capture_dialog.runner and self.capture_dialog.runner.running:
                self.capture_dialog.close()
                return
            self.capture_dialog.destroy()
        if self.busy and not messagebox.askyesno('正在处理', '关闭会丢弃未完成的评分，已保存标注和原图不受影响。现在关闭吗？', parent=self.root):
            return
        self.root.destroy()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == '__main__':
    main()
