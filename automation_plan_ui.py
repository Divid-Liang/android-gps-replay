"""Native account-by-account plan editor. Saving writes a draft only.

This module never registers a timer, starts a process, contacts Android, reads
login credentials, or changes an instance's selected account or run settings.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tkinter as tk
from tkinter import messagebox, ttk

import automation_plan
import credential_store
import run_settings


PAGE_SIZE = 30
BACKGROUND = "#F4F6FB"


def _styles(root):
    style = ttk.Style(root)
    style.configure("Plan.TFrame", background=BACKGROUND)
    style.configure("Plan.Surface.TFrame", background="#FFFFFF")
    style.configure("Plan.TLabel", background="#FFFFFF", foreground="#19334F", font=("Microsoft YaHei UI", 10))
    style.configure("Plan.Muted.TLabel", background="#FFFFFF", foreground="#71839A", font=("Microsoft YaHei UI", 9))
    style.configure("Plan.Title.TLabel", background=BACKGROUND, foreground="#142C47", font=("Microsoft YaHei UI", 20, "bold"))
    style.configure("Plan.Caption.TLabel", background=BACKGROUND, foreground="#71839A", font=("Microsoft YaHei UI", 9))
    style.configure("Plan.Warning.TLabel", background="#FFF4DC", foreground="#925F18", padding=(12, 10), font=("Microsoft YaHei UI", 9))
    style.configure("Plan.Header.TLabel", background="#F1F5FC", foreground="#5F7691", padding=(8, 9), font=("Microsoft YaHei UI", 9, "bold"))
    style.configure("Plan.Check.TCheckbutton", background="#FFFFFF", foreground="#183A60", font=("Microsoft YaHei UI", 10))
    style.configure("Plan.TButton", font=("Microsoft YaHei UI", 9), padding=(10, 8))
    style.configure("Plan.Primary.TButton", font=("Microsoft YaHei UI", 10, "bold"), padding=(16, 9))
    style.map("Plan.Primary.TButton", foreground=[("!disabled", "#2559CC")])
    style.configure("Plan.TEntry", padding=(7, 6), font=("Microsoft YaHei UI", 10))
    style.configure("Plan.TCombobox", padding=(6, 6), font=("Microsoft YaHei UI", 10))


class PlanEditor:
    def __init__(self, parent, base, instances, *, on_saved=None):
        self.base, self.instances = Path(base), list(instances)
        self.on_saved = on_saved
        self.window = tk.Toplevel(parent)
        self.window.plan_editor = self
        self.window.title("自动计划设置 · 草稿")
        self.window.geometry("1120x760")
        self.window.minsize(880, 580)
        self.window.configure(background=BACKGROUND)
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self.request_close)
        _styles(self.window)
        self.rows, self.row_widgets = {}, {}
        self.page, self.revision = 0, None
        self.load_error, self.catalog_error = False, False
        self.daily_time = tk.StringVar()
        self.parallel = tk.StringVar(value="2")
        self.weekdays = [tk.BooleanVar(value=True) for _ in range(7)]
        self.search = tk.StringVar()
        self.summary = tk.StringVar()
        self.feedback = tk.StringVar(value="只保存草稿；未注册定时任务，也不会自动登录或运动。")
        self.page_text = tk.StringVar()
        self._building = True
        self._load()
        self._build()
        self._building = False
        self._baseline = self._raw_fingerprint()
        self.search.trace_add("write", lambda *_: self.filter_rows())
        self.daily_time.trace_add("write", self._changed)
        self.parallel.trace_add("write", self._changed)
        for variable in self.weekdays:
            variable.trace_add("write", self._changed)
        self.filter_rows()
        self.update_summary()

    def _load(self):
        try:
            loaded = automation_plan.load(self.base)
            config, self.revision = loaded["config"], loaded["revision"]
        except (automation_plan.PlanError, OSError, ValueError):
            config = automation_plan.default_config()
            self.load_error = True
            self.feedback.set("原计划暂时无法读取；请保留原文件。本窗口禁止保存，避免覆盖已有设置。")
        self.config = copy.deepcopy(config)
        self.daily_time.set(config["daily_time"])
        self.parallel.set(str(config["max_parallel"]))
        for day, variable in enumerate(self.weekdays):
            variable.set(day in config["weekdays"])
        try:
            catalog = credential_store.list_accounts(self.base)
            if not isinstance(catalog, list):
                raise ValueError()
            catalog = [{"id": row["id"], "label": row["label"]} for row in catalog]
        except (credential_store.CredentialStoreError, OSError, ValueError, TypeError, KeyError):
            catalog = []
            self.catalog_error = True
            self.feedback.set("共享账号列表暂时无法读取；原草稿仍保留。本窗口禁止保存，请稍后重新打开。")
        self.instance_ids = [item.identifier for item in self.instances]
        self.instance_paces, preferred = {}, {}
        for instance in self.instances:
            try:
                settings = run_settings.load_settings(instance.directory)
                pace = settings.get("pace_text") or run_settings.format_pace(settings["pace_seconds_per_km"])
                run_settings.parse_pace(pace)
                self.instance_paces[instance.identifier] = pace
            except (OSError, ValueError, KeyError, TypeError):
                self.instance_paces[instance.identifier] = ""
            try:
                account_id = credential_store.selected_account_id(instance.directory)
                if account_id and not credential_store.is_current_account(instance.directory):
                    preferred.setdefault(account_id, instance.identifier)
            except (credential_store.CredentialStoreError, OSError, ValueError):
                pass
        stored = {row["account_id"]: row for row in config["accounts"]}
        catalog_by_id = {row["id"]: row for row in catalog}
        identifiers = [row["id"] for row in catalog]
        identifiers += [identifier for identifier in stored if identifier not in catalog_by_id]
        first = self.instance_ids[0] if self.instance_ids else ""
        for identifier in identifiers:
            saved = stored.get(identifier)
            public = catalog_by_id.get(identifier)
            instance_id = saved["instance_id"] if saved else preferred.get(identifier, first)
            pace = (run_settings.format_pace(saved["pace_seconds_per_km"]) if saved else
                    self.instance_paces.get(instance_id, ""))
            pace_needs_review = not saved and not pace
            if pace_needs_review:
                pace = "5:20"
            if saved and pace == "5:20" and not self.instance_paces.get(instance_id):
                pace_needs_review = True
            available = public is not None
            row = {"id": identifier, "label": public["label"] if public else
                   "账号暂不可读取" if self.catalog_error else "已失效的保存账号",
                   "available": available, "selected": tk.BooleanVar(value=bool(saved and saved["selected"])),
                   "goal": tk.StringVar(value=str(saved["target_total_m"] // 1000) if saved else "60"),
                   "instance": tk.StringVar(value=instance_id), "pace": tk.StringVar(value=pace),
                   "pace_baseline": pace, "pace_needs_review": pace_needs_review,
                   "pace_note": tk.StringVar(value="配速读取失败，5:20为默认值；请重新填写核对后再纳入。" if pace_needs_review else "")}
            self.rows[identifier] = row
            for name in ("selected", "goal", "instance", "pace"):
                row[name].trace_add("write", self._changed)
            row["pace"].trace_add("write", lambda *_args, account_id=identifier: self._pace_changed(account_id))

    def _build(self):
        body = ttk.Frame(self.window, padding=(22, 18), style="Plan.TFrame")
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(5, weight=1)
        heading = ttk.Frame(body, style="Plan.TFrame")
        heading.grid(row=0, column=0, sticky="ew")
        ttk.Label(heading, text="自动计划设置", style="Plan.Title.TLabel").pack(side="left")
        ttk.Label(heading, text="草稿 · 尚未启用", style="Plan.Warning.TLabel").pack(side="right")
        ttk.Label(body, text="勾选需要纳入的账号，分别设置累计目标；每天时间由你决定。",
                  style="Plan.Caption.TLabel").grid(row=1, column=0, sticky="w", pady=(5, 13))

        schedule = ttk.Frame(body, padding=(14, 11), style="Plan.Surface.TFrame")
        schedule.grid(row=2, column=0, sticky="ew")
        ttk.Label(schedule, text="每天时间", style="Plan.TLabel").grid(row=0, column=0, sticky="w")
        self.time_entry = ttk.Entry(schedule, textvariable=self.daily_time, width=9, style="Plan.TEntry")
        self.time_entry.grid(row=0, column=1, sticky="w", padx=(8, 17))
        ttk.Label(schedule, text="上海时间；可留空待定", style="Plan.Muted.TLabel").grid(row=0, column=2, sticky="w", padx=(0, 16))
        ttk.Label(schedule, text="每次 6 公里", style="Plan.TLabel").grid(row=0, column=3, sticky="w", padx=(0, 16))
        ttk.Label(schedule, text="计划并发", style="Plan.TLabel").grid(row=0, column=4, sticky="w")
        ttk.Combobox(schedule, textvariable=self.parallel, values=("1", "2", "3"), width=4,
                     state="readonly", style="Plan.TCombobox").grid(row=0, column=5, sticky="w", padx=(7, 0))
        day_box = ttk.Frame(schedule, style="Plan.Surface.TFrame")
        day_box.grid(row=1, column=0, columnspan=6, sticky="w", pady=(10, 0))
        ttk.Label(day_box, text="运行日期", style="Plan.Muted.TLabel").pack(side="left", padx=(0, 8))
        for day, label in enumerate(("周一", "周二", "周三", "周四", "周五", "周六", "周日")):
            ttk.Checkbutton(day_box, text=label, variable=self.weekdays[day], style="Plan.Check.TCheckbutton").pack(side="left", padx=(0, 7))

        toolbar = ttk.Frame(body, padding=(0, 12, 0, 9), style="Plan.TFrame")
        toolbar.grid(row=3, column=0, sticky="ew")
        toolbar.columnconfigure(1, weight=1)
        ttk.Label(toolbar, text="账号备注", style="Plan.Caption.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.search_entry = ttk.Entry(toolbar, textvariable=self.search, width=23, style="Plan.TEntry")
        self.search_entry.grid(row=0, column=1, sticky="w")
        ttk.Button(toolbar, text="勾选筛选结果", style="Plan.TButton", command=lambda: self.select_filtered(True)).grid(row=0, column=2, padx=(8, 5))
        ttk.Button(toolbar, text="全部取消", style="Plan.TButton", command=lambda: self.select_all(False)).grid(row=0, column=3)

        table = ttk.Frame(body, style="Plan.Surface.TFrame")
        note = ttk.Label(body, text="累计目标是校园累计有效里程，不是额外新增里程；尾程不足6公里时需你确认。",
                         style="Plan.Caption.TLabel", wraplength=780)
        note.grid(row=4, column=0, sticky="w", pady=(0, 8))
        table.grid(row=5, column=0, sticky="nsew")
        table.columnconfigure(0, weight=1)
        table.rowconfigure(1, weight=1)
        columns = ttk.Frame(table, style="Plan.Surface.TFrame")
        columns.grid(row=0, column=0, sticky="ew")
        self._columns(columns)
        for column, text in enumerate(("纳入", "账号备注", "累计目标 km", "使用模拟器", "配速 / km", "校园进度")):
            ttk.Label(columns, text=text, style="Plan.Header.TLabel").grid(row=0, column=column, sticky="ew")
        canvas_holder = ttk.Frame(table, style="Plan.Surface.TFrame")
        canvas_holder.grid(row=1, column=0, sticky="nsew")
        canvas_holder.columnconfigure(0, weight=1)
        canvas_holder.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(canvas_holder, background="#FFFFFF", borderwidth=0, highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(canvas_holder, orient="vertical", command=self.canvas.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.canvas.configure(yscrollcommand=scrollbar.set)
        self.table_body = ttk.Frame(self.canvas, style="Plan.Surface.TFrame")
        self.body_window = self.canvas.create_window((0, 0), window=self.table_body, anchor="nw")
        self.table_body.bind("<Configure>", lambda _event: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(self.body_window, width=event.width))
        self.window.bind("<MouseWheel>", self._wheel)
        pages = ttk.Frame(table, padding=(8, 5), style="Plan.Surface.TFrame")
        pages.grid(row=2, column=0, sticky="ew")
        ttk.Label(pages, textvariable=self.page_text, style="Plan.Muted.TLabel").pack(side="left")
        self.next_button = ttk.Button(pages, text="下一页", command=lambda: self.turn_page(1), style="Plan.TButton")
        self.next_button.pack(side="right")
        self.previous_button = ttk.Button(pages, text="上一页", command=lambda: self.turn_page(-1), style="Plan.TButton")
        self.previous_button.pack(side="right", padx=(0, 5))

        footer = ttk.Frame(body, padding=(0, 10, 0, 0), style="Plan.TFrame")
        footer.grid(row=6, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        ttk.Label(footer, textvariable=self.summary, style="Plan.Caption.TLabel").grid(row=0, column=0, sticky="w")
        self.feedback_label = ttk.Label(footer, textvariable=self.feedback, wraplength=670, style="Plan.Caption.TLabel")
        self.feedback_label.grid(row=1, column=0, sticky="w", pady=(4, 0))
        controls = ttk.Frame(footer, style="Plan.TFrame")
        controls.grid(row=0, column=1, rowspan=2, sticky="se", padx=(12, 0))
        self.save_button = ttk.Button(controls, text="保存草稿", style="Plan.Primary.TButton", command=self.save)
        self.save_button.pack(side="left", padx=(0, 7))
        ttk.Button(controls, text="关闭", style="Plan.TButton", command=self.request_close).pack(side="left")
        if self.load_error or self.catalog_error:
            self.save_button.configure(state="disabled")
        self.window.bind("<Configure>", self._resize)

    @staticmethod
    def _columns(frame):
        for column, width in enumerate((47, 180, 113, 120, 105, 90)):
            frame.columnconfigure(column, minsize=width, weight=1 if column == 1 else 0)

    def _resize(self, event):
        if event.widget is self.window:
            self.feedback_label.configure(wraplength=max(330, event.width - 280))

    def _wheel(self, event):
        current = event.widget
        while current is not None:
            if current is self.table_body or current is self.canvas:
                self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")
                return
            current = getattr(current, "master", None)

    def _changed(self, *_):
        if not self._building:
            self.update_summary()

    def _raw_fingerprint(self):
        return json.dumps({"time": self.daily_time.get(), "parallel": self.parallel.get(),
                           "days": [variable.get() for variable in self.weekdays],
                           "accounts": [(key, *[row[name].get() for name in ("selected", "goal", "instance", "pace")])
                                        for key, row in self.rows.items()]}, ensure_ascii=False, sort_keys=True)

    @property
    def dirty(self):
        return self._raw_fingerprint() != self._baseline

    def update_summary(self):
        count = sum(row["selected"].get() for row in self.rows.values())
        time_text = self.daily_time.get().strip() or "时间待定"
        self.summary.set(f"已选 {count} / {len(self.rows)} 个账号 · {time_text} · 草稿未启用")

    def filtered_ids(self):
        text = self.search.get().strip().casefold()
        return [identifier for identifier, row in self.rows.items() if not text or text in row["label"].casefold()]

    def filter_rows(self):
        self.page = 0
        self.render_rows()

    def turn_page(self, change):
        maximum = max(0, (len(self.filtered_ids()) - 1) // PAGE_SIZE)
        self.page = max(0, min(maximum, self.page + change))
        self.render_rows()

    def render_rows(self):
        for widget in self.table_body.winfo_children():
            widget.destroy()
        self.row_widgets = {}
        identifiers = self.filtered_ids()
        start = self.page * PAGE_SIZE
        for index, identifier in enumerate(identifiers[start:start + PAGE_SIZE]):
            row = self.rows[identifier]
            frame = ttk.Frame(self.table_body, padding=(0, 5), style="Plan.Surface.TFrame")
            frame.pack(fill="x")
            self._columns(frame)
            check = ttk.Checkbutton(frame, variable=row["selected"], style="Plan.Check.TCheckbutton",
                                    command=lambda account_id=identifier: self._selection_changed(account_id))
            check.grid(row=0, column=0)
            if not row["available"] and not row["selected"].get():
                check.configure(state="disabled")
            label = ttk.Label(frame, text=row["label"], style="Plan.TLabel", wraplength=230)
            label.grid(row=0, column=1, sticky="w", padx=(8, 7))
            goal = ttk.Combobox(frame, textvariable=row["goal"], values=("50", "60"), width=8, style="Plan.TCombobox")
            goal.grid(row=0, column=2, sticky="w", padx=6)
            instance = ttk.Combobox(frame, textvariable=row["instance"], values=self.instance_ids,
                                    state="readonly", width=8, style="Plan.TCombobox")
            instance.grid(row=0, column=3, sticky="w", padx=6)
            instance.bind("<<ComboboxSelected>>", lambda _event, account_id=identifier: self._instance_changed(account_id))
            pace = ttk.Entry(frame, textvariable=row["pace"], width=8, style="Plan.TEntry")
            pace.grid(row=0, column=4, sticky="w", padx=6)
            ttk.Label(frame, text="未读取", style="Plan.Muted.TLabel").grid(row=0, column=5, sticky="w", padx=8)
            if not row["available"]:
                for widget in (goal, instance, pace):
                    widget.configure(state="disabled")
                ttk.Label(frame, text="已失效：取消勾选后才能保存，原目标会保留。", style="Plan.Muted.TLabel").grid(
                    row=1, column=1, columnspan=5, sticky="w", padx=8, pady=(4, 0))
            if row["pace_note"].get():
                ttk.Label(frame, textvariable=row["pace_note"], style="Plan.Muted.TLabel").grid(
                    row=2, column=1, columnspan=5, sticky="w", padx=8, pady=(4, 0))
            self.row_widgets[identifier] = {"frame": frame, "check": check, "goal": goal, "instance": instance, "pace": pace, "label": label}
        if not identifiers:
            ttk.Label(self.table_body, text="没有匹配账号；请调整搜索，或先在共享账号库新增保存。",
                      style="Plan.Muted.TLabel", padding=20).pack(anchor="w")
        end = min(len(identifiers), start + PAGE_SIZE)
        self.page_text.set(f"显示 {start + 1 if identifiers else 0}—{end} / {len(identifiers)} · 校园进度未查询")
        self.previous_button.configure(state="normal" if self.page else "disabled")
        self.next_button.configure(state="normal" if end < len(identifiers) else "disabled")
        self.canvas.yview_moveto(0)

    def _selection_changed(self, identifier):
        row = self.rows[identifier]
        if not row["available"] and not row["selected"].get():
            widgets = self.row_widgets.get(identifier)
            if widgets:
                widgets["check"].configure(state="disabled")
        self.update_summary()

    def _instance_changed(self, identifier):
        row = self.rows[identifier]
        # Keep a user's edited pace. Only the initial suggested pace follows
        # an emulator change; this never writes that emulator's settings.
        if row["pace"].get() == row["pace_baseline"]:
            suggestion = self.instance_paces.get(row["instance"].get(), "")
            row["pace_baseline"] = suggestion or "5:20"
            row["pace"].set(row["pace_baseline"])
            row["pace_needs_review"] = not bool(suggestion)
            row["pace_note"].set("配速读取失败，5:20为默认值；请重新填写核对后再纳入。" if not suggestion else "")
        self.feedback.set("配速初值来自所选模拟器；在计划中修改不会改写模拟器当前设置。")

    def _pace_changed(self, identifier):
        if not self._building:
            row = self.rows[identifier]
            row["pace_needs_review"] = False
            row["pace_note"].set("")

    def select_filtered(self, selected):
        for identifier in self.filtered_ids():
            row = self.rows[identifier]
            if row["available"]:
                row["selected"].set(bool(selected))
        self.update_summary()

    def select_all(self, selected):
        for identifier, row in self.rows.items():
            if row["available"] or not selected:
                row["selected"].set(bool(selected))
                self._selection_changed(identifier)
        self.update_summary()

    def collect_config(self):
        accounts = []
        for identifier, row in self.rows.items():
            if row["selected"].get() and not row["available"]:
                raise automation_plan.PlanError("有已失效的账号仍被勾选；请先取消勾选，原目标会保留。")
            if row["selected"].get() and row["pace_needs_review"]:
                raise automation_plan.PlanError("所选账号的配速为默认值，尚未核对；请重新填写配速后保存。")
            goal_text = row["goal"].get().strip()
            if not goal_text.isdecimal():
                raise automation_plan.PlanError("累计目标请填写1到1000之间的整公里数。")
            if row["instance"].get() not in self.instance_ids:
                raise automation_plan.PlanError("计划中的模拟器未配置；请重新选择对应模拟器。")
            try:
                pace = run_settings.parse_pace(row["pace"].get())
            except (ValueError, TypeError):
                raise automation_plan.PlanError("配速格式不正确，请按分:秒填写，例如5:20。") from None
            accounts.append({"account_id": identifier, "selected": bool(row["selected"].get()),
                             "instance_id": row["instance"].get(), "target_total_m": int(goal_text) * 1000,
                             "pace_seconds_per_km": pace})
        config = {"schema_version": 1, "status": "draft", "timezone": "Asia/Shanghai",
                  "daily_time": self.daily_time.get().strip(), "distance_m": 6000,
                  "max_parallel": int(self.parallel.get()),
                  "weekdays": [day for day, variable in enumerate(self.weekdays) if variable.get()],
                  "last_leg_policy": "review", "accounts": accounts}
        return automation_plan.validate_config(config)

    def save(self):
        if self.load_error or self.catalog_error:
            return False
        try:
            config = self.collect_config()
            # A profile may have been deleted in another editor while this
            # draft stayed open. Re-read public IDs, never login values.
            current = {row["id"] for row in credential_store.list_accounts(self.base)}
            if any(row["selected"] and row["account_id"] not in current for row in config["accounts"]):
                self.feedback.set("所选账号已从共享库移除；输入保留，请取消该账号或重新打开计划核对。")
                return False
            saved = automation_plan.save(self.base, config, expected_revision=self.revision)
            self.config, self.revision = saved["config"], saved["revision"]
            self._baseline = self._raw_fingerprint()
            self.feedback.set("草稿已保存；未启用定时，也未登录或开始运动。尾程不足6公里时待你确认。")
            if self.on_saved:
                try:
                    self.on_saved()
                except Exception:
                    self.feedback.set("草稿已保存；主窗口摘要稍后刷新。定时仍未启用。")
            return True
        except automation_plan.PlanConflict:
            self.feedback.set("计划已在其他窗口更新；本窗口输入保留，请关闭后重新核对，未覆盖新计划。")
        except (automation_plan.PlanError, credential_store.CredentialStoreError, OSError, ValueError, TypeError, KeyError):
            self.feedback.set("草稿未保存：请检查时间、日期、目标、配速及失效账号；原计划保持。")
        return False

    def request_close(self):
        if not self.window.winfo_exists():
            return True
        if self.dirty:
            choice = messagebox.askyesnocancel("保留计划修改", "计划还有未保存的修改。要先保存草稿吗？", parent=self.window)
            if choice is None or (choice and not self.save()):
                return False
        self.window.destroy()
        return True


def open_plan_editor(parent, base, instances, *, on_saved=None):
    return PlanEditor(parent, base, instances, on_saved=on_saved).window
