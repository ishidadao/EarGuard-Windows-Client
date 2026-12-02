"""EarGuard tkinter 中文桌面界面。"""

from __future__ import annotations

from pathlib import Path
import os
import sys
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Optional
import urllib.parse
import webbrowser

from .autostart import is_autostart_enabled, set_autostart_enabled
from .config import (
    DEFAULT_IEM_DF_COMP_DB,
    KASIER_IMPEDANCE_OHM,
    KASIER_SENS_DB_PER_V,
    PROJECT_ROOT,
    TP35_PRO_PRESETS,
    AppConfig,
    db_per_mw_to_db_per_v,
    db_per_v_to_db_per_mw,
    save_config,
)
from .monitor import MonitorEngine, MonitorSnapshot
from .tray import Win32TrayIcon

FONT_UI = "Microsoft YaHei UI"

BG_MAIN = "#0f172a"
BG_CARD = "#1e293b"
BG_CARD_ALT = "#162032"
FG_TEXT = "#f8fafc"
FG_MUTED = "#94a3b8"
BORDER_COLOR = "#334155"

COLOR_GREEN = "#22c55e"
COLOR_YELLOW = "#facc15"
COLOR_ORANGE = "#fb923c"
COLOR_RED = "#ef4444"
COLOR_GRAY = "#64748b"


def _spl_color(spl: Optional[float]) -> str:
    if spl is None:
        return COLOR_GRAY
    if spl < 80.0:
        return COLOR_GREEN
    if spl < 90.0:
        return COLOR_YELLOW
    if spl < 100.0:
        return COLOR_ORANGE
    return COLOR_RED


def _format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h} 小时 {m:02d} 分 {s:02d} 秒"
    return f"{m} 分 {s:02d} 秒"


class CalibrationWizardDialog(tk.Toplevel):
    """无仪器双耳听感锚点校准助手（纯被动对比，绝不主动播放测试音）。"""

    _ANCHORS = [
        ("耳边极轻悄悄话 / 图书馆翻书声", 40.0),
        ("距耳 5cm 轻搓拇指与食指指腹沙沙声", 45.0),
        ("安静房间轻柔交谈 / 轻声背景伴奏", 52.0),
        ("1 米距离正常平静说话音量", 60.0),
    ]

    def __init__(
        self,
        parent: tk.Misc,
        get_snapshot,
        current_offset_db: float,
        on_apply_offset,
    ) -> None:
        super().__init__(parent)
        self.title("无仪器听感锚点校准助手")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self._get_snapshot = get_snapshot
        self._current_offset_db = float(current_offset_db)
        self._on_apply_offset = on_apply_offset
        self._closed = False

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)

        ttk.Label(
            frame,
            text="手头没有分贝计/人工耳耦合腔时，可用「单耳开放对比法」快速校准耳套密封与个体差异：",
            font=(FONT_UI, 9, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            frame,
            text=(
                "1. 请只戴一只耳机播放一段平稳的人声或音乐，另一只耳朵保持开放听取环境参考声；\n"
                "2. 将播放音量调到与下方某一项日常参考声响度大致相当；\n"
                "3. 点击对应按钮，自动反推并填入您的专属「校准微调偏移 (dB)」（安全只读，不发任何测试音）。"
            ),
            font=(FONT_UI, 8),
        ).pack(anchor="w", pady=(6, 10))

        self._live_var = tk.StringVar(value="当前实时读数: 等待播放声音...")
        live_lbl = ttk.Label(
            frame,
            textvariable=self._live_var,
            font=(FONT_UI, 10, "bold"),
            foreground="#0284c7",
        )
        live_lbl.pack(anchor="w", pady=(0, 10))

        for desc, target_db in self._ANCHORS:
            row = ttk.Frame(frame)
            row.pack(fill="x", pady=3)
            ttk.Label(
                row,
                text=f"• {desc}  (参考 ≈ {target_db:.0f} dB(A))",
                font=(FONT_UI, 9),
            ).pack(side="left")
            ttk.Button(
                row,
                text=f"按 {target_db:.0f} dB 对齐",
                command=lambda t=target_db: self._align_to(t),
                width=14,
            ).pack(side="right", padx=(12, 0))

        bottom = ttk.Frame(frame)
        bottom.pack(fill="x", pady=(12, 0))
        ttk.Button(
            bottom,
            text="重置偏移为 0.0 dB",
            command=self._reset_zero,
        ).pack(side="left")
        ttk.Button(bottom, text="关闭", command=self._close).pack(side="right")

        self.protocol("WM_DELETE_WINDOW", self._close)
        self._poll_live()

    def _measured_spl(self) -> Optional[float]:
        if self._get_snapshot is None:
            return None
        snap: MonitorSnapshot = self._get_snapshot()
        if snap.is_silent or snap.current_spl_dba is None:
            return None
        return float(snap.current_spl_dba)

    def _poll_live(self) -> None:
        if self._closed:
            return
        spl = self._measured_spl()
        if spl is None:
            self._live_var.set("当前实时读数: 静音（请先播放一段音乐或人声）")
        else:
            self._live_var.set(
                f"当前实时读数: {spl:.1f} dB(A)  （当前偏移: {self._current_offset_db:+.1f} dB）"
            )
        self.after(200, self._poll_live)

    def _align_to(self, target_db: float) -> None:
        spl = self._measured_spl()
        if spl is None:
            messagebox.showwarning(
                "尚未检测到播放声音",
                "当前处于静音状态，请先用播放器放一段平稳声音，再点击对齐按钮。",
                parent=self,
            )
            return
        # spl_now 已经包含旧的 _current_offset_db，因此新偏移 = 旧偏移 + (目标值 - 当前显示值)
        new_offset = max(-30.0, min(30.0, self._current_offset_db + (target_db - spl)))
        self._on_apply_offset(new_offset)
        messagebox.showinfo(
            "听感校准已填入",
            f"已将实时读数 {spl:.1f} dB(A) 对齐至参考锚点 {target_db:.0f} dB(A)：\n"
            f"校准微调偏移已自动设为 {new_offset:+.2f} dB。\n\n"
            "点击设置窗口的「保存设置」即可生效。",
            parent=self,
        )
        self._close()

    def _reset_zero(self) -> None:
        self._on_apply_offset(0.0)
        self._close()

    def _close(self) -> None:
        self._closed = True
        self.destroy()


class SettingsDialog(tk.Toplevel):
    """耳机/耳放参数与预警阈值设置弹窗。"""

    def __init__(
        self,
        parent: tk.Misc,
        cfg: AppConfig,
        on_save,
        get_snapshot=None,
    ) -> None:
        super().__init__(parent)
        self.title("EarGuard 参数设置")
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self._on_save = on_save
        self._get_snapshot = get_snapshot
        self._cfg = AppConfig(**cfg.__dict__)

        self._unit_var = tk.StringVar(value="dB/Vrms")
        self._preset_var = tk.StringVar(value=self._cfg.output_preset)
        self._vmax_var = tk.StringVar(value=f"{self._cfg.vmax_v:.3g}")
        self._sens_var = tk.StringVar(value=f"{self._cfg.sens_db_per_v:.2f}")
        self._imp_var = tk.StringVar(value=f"{self._cfg.impedance_ohm:.2f}")
        self._df_comp_var = tk.StringVar(value=f"{self._cfg.iem_df_comp_db:.2f}")
        self._offset_var = tk.StringVar(value=f"{self._cfg.calib_offset_db:.2f}")
        self._post_vol_var = tk.BooleanVar(value=self._cfg.loopback_post_volume)
        self._tp35_hid_var = tk.BooleanVar(value=self._cfg.tp35_hid_enabled)
        self._tp35_gain_var = tk.BooleanVar(value=self._cfg.tp35_auto_gain)
        self._excl_detect_var = tk.BooleanVar(value=self._cfg.exclusive_mode_detect)
        self._excl_ref_var = tk.StringVar(value=f"{self._cfg.exclusive_ref_dbfs_a:.1f}")
        self._autostart_var = tk.BooleanVar(value=self._cfg.auto_start)
        self._close_tray_var = tk.BooleanVar(value=self._cfg.close_to_tray)
        self._cloud_enable_var = tk.BooleanVar(value=self._cfg.cloud_sync_enabled)
        self._cloud_url_var = tk.StringVar(value=self._cfg.cloud_api_url)
        self._cloud_token_var = tk.StringVar(value=self._cfg.cloud_api_token)
        self._cloud_interval_var = tk.StringVar(value=str(self._cfg.cloud_sync_interval_s))
        self._device_label_var = tk.StringVar(value=self._cfg.device_label)
        self._warn_spl_var = tk.StringVar(value=f"{self._cfg.warn_level_db:.1f}")
        self._warn_leq_var = tk.StringVar(value=f"{self._cfg.warn_leq_1min_db:.1f}")
        self._silence_var = tk.StringVar(value=f"{self._cfg.silence_threshold_db_spl:.1f}")
        self._dev_filter_var = tk.StringVar(value=self._cfg.device_name_filter)

        self._last_unit = "dB/Vrms"
        self._build_ui()
        self._sync_preset_state()
        self.protocol("WM_DELETE_WINDOW", self.destroy)

    def _build_ui(self) -> None:
        container = ttk.Frame(self, padding=16)
        container.pack(fill="both", expand=True)

        ttk.Label(
            container,
            text="请选择当前插入的耳机接口（3.5mm 单端 / 4.4mm 平衡）；开启 HID 后将自动同步高低增益与机身音量",
            font=(FONT_UI, 9, "bold"),
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 10))

        row = 1
        ttk.Label(container, text="TP35 Pro 输出档位:", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        preset_cb = ttk.Combobox(
            container,
            textvariable=self._preset_var,
            values=list(TP35_PRO_PRESETS.keys()),
            state="readonly",
            width=24,
        )
        preset_cb.grid(row=row, column=1, columnspan=2, sticky="ew", pady=4)
        preset_cb.bind("<<ComboboxSelected>>", self._on_preset_selected)

        row += 1
        ttk.Label(container, text="0 dBFS 输出电压 Vmax (Vrms):", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        self._vmax_entry = ttk.Entry(container, textvariable=self._vmax_var, width=18)
        self._vmax_entry.grid(row=row, column=1, sticky="ew", pady=4)
        ttk.Label(container, text="Vrms", font=(FONT_UI, 9)).grid(
            row=row, column=2, sticky="w", padx=(6, 0)
        )

        row += 1
        ttk.Label(container, text="耳机灵敏度:", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        ttk.Entry(container, textvariable=self._sens_var, width=18).grid(
            row=row, column=1, sticky="ew", pady=4
        )
        unit_cb = ttk.Combobox(
            container,
            textvariable=self._unit_var,
            values=["dB/Vrms", "dB/mW"],
            state="readonly",
            width=10,
        )
        unit_cb.grid(row=row, column=2, sticky="w", padx=(6, 0), pady=4)
        unit_cb.bind("<<ComboboxSelected>>", self._on_unit_changed)

        row += 1
        ttk.Label(container, text="耳机阻抗 (Ω):", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        ttk.Entry(container, textvariable=self._imp_var, width=18).grid(
            row=row, column=1, sticky="ew", pady=4
        )
        ttk.Label(container, text="Ω (Kasier: 16)", font=(FONT_UI, 8)).grid(
            row=row, column=2, sticky="w", padx=(6, 0)
        )

        row += 1
        ttk.Label(container, text="耳塞耦合腔→WHO自由场修正 (dB):", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        ttk.Entry(container, textvariable=self._df_comp_var, width=18).grid(
            row=row, column=1, sticky="ew", pady=4
        )
        ttk.Label(container, text="入耳塞 -8.5 / 头戴 0", font=(FONT_UI, 8)).grid(
            row=row, column=2, sticky="w", padx=(6, 0)
        )

        row += 1
        ttk.Label(container, text="校准微调偏移 (dB):", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        ttk.Entry(container, textvariable=self._offset_var, width=18).grid(
            row=row, column=1, sticky="ew", pady=4
        )
        ttk.Button(
            container,
            text="无仪器校准助手...",
            command=self._open_calib_wizard,
            width=15,
        ).grid(row=row, column=2, sticky="w", padx=(6, 0), pady=2)

        row += 1
        ttk.Label(container, text="瞬时高音量预警阈值 (dB):", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        ttk.Entry(container, textvariable=self._warn_spl_var, width=18).grid(
            row=row, column=1, sticky="ew", pady=4
        )
        ttk.Label(container, text="持续 ≥5s 触发", font=(FONT_UI, 8)).grid(
            row=row, column=2, sticky="w", padx=(6, 0)
        )

        row += 1
        ttk.Label(container, text="1分钟 Leq 预警阈值 (dB):", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        ttk.Entry(container, textvariable=self._warn_leq_var, width=18).grid(
            row=row, column=1, sticky="ew", pady=4
        )
        ttk.Label(container, text="NIOSH 85 dB", font=(FONT_UI, 8)).grid(
            row=row, column=2, sticky="w", padx=(6, 0)
        )

        row += 1
        ttk.Label(container, text="静音判定阈值 (dB SPL):", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        ttk.Entry(container, textvariable=self._silence_var, width=18).grid(
            row=row, column=1, sticky="ew", pady=4
        )
        ttk.Label(container, text="低于不计剂量", font=(FONT_UI, 8)).grid(
            row=row, column=2, sticky="w", padx=(6, 0)
        )

        row += 1
        ttk.Label(container, text="指定设备名称关键词:", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=4
        )
        ttk.Entry(container, textvariable=self._dev_filter_var, width=18).grid(
            row=row, column=1, columnspan=2, sticky="ew", pady=4
        )

        row += 1
        ttk.Checkbutton(
            container,
            text="启用 TP35 Pro 硬件音量读取（USB HID 只读，实时跟踪机身按键衰减 dB）",
            variable=self._tp35_hid_var,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(8, 2))

        row += 1
        ttk.Checkbutton(
            container,
            text="根据 TP35 Pro 硬件状态自动切换所选插口的高/低增益电压",
            variable=self._tp35_gain_var,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(2, 2))

        row += 1
        ttk.Checkbutton(
            container,
            text="环回采集位于系统音量之后（勾选则不再叠加 Windows 音量 dB）",
            variable=self._post_vol_var,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(2, 2))

        row += 1
        excl_row = ttk.Frame(container)
        excl_row.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(2, 2))
        ttk.Checkbutton(
            excl_row,
            text="支持 Spotify 等 WASAPI 独占模式检测估算（基准电平:",
            variable=self._excl_detect_var,
        ).pack(side="left")
        ttk.Entry(excl_row, textvariable=self._excl_ref_var, width=6).pack(side="left", padx=3)
        ttk.Label(excl_row, text="dBFS）", font=(FONT_UI, 8)).pack(side="left")

        row += 1
        tray_row = ttk.Frame(container)
        tray_row.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(2, 6))
        ttk.Checkbutton(
            tray_row,
            text="开机自动启动（静默驻留托盘）",
            variable=self._autostart_var,
        ).pack(side="left")
        ttk.Checkbutton(
            tray_row,
            text="点击关闭隐藏到系统托盘",
            variable=self._close_tray_var,
        ).pack(side="left", padx=(16, 0))

        row += 1
        ttk.Separator(container, orient="horizontal").grid(
            row=row, column=0, columnspan=3, sticky="ew", pady=(4, 6)
        )

        row += 1
        ttk.Checkbutton(
            container,
            text="启用 Solid 2 控制台云端上报（自动同步实时分贝与每日 WHO 报告）",
            variable=self._cloud_enable_var,
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(2, 4))

        row += 1
        ttk.Label(container, text="控制台上报接口 URL:", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=3
        )
        ttk.Entry(container, textvariable=self._cloud_url_var, width=30).grid(
            row=row, column=1, columnspan=2, sticky="ew", pady=3
        )

        row += 1
        ttk.Label(container, text="接口认证 Token:", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=3
        )
        ttk.Entry(container, textvariable=self._cloud_token_var, width=30, show="•").grid(
            row=row, column=1, columnspan=2, sticky="ew", pady=3
        )

        row += 1
        ttk.Label(container, text="上报间隔 / 设备名称:", font=(FONT_UI, 9)).grid(
            row=row, column=0, sticky="w", pady=3
        )
        cloud_sub = ttk.Frame(container)
        cloud_sub.grid(row=row, column=1, columnspan=2, sticky="ew", pady=3)
        ttk.Entry(cloud_sub, textvariable=self._cloud_interval_var, width=6).pack(side="left")
        ttk.Label(cloud_sub, text="秒   名称:", font=(FONT_UI, 8)).pack(side="left", padx=(4, 4))
        ttk.Entry(cloud_sub, textvariable=self._device_label_var, width=20).pack(
            side="left", fill="x", expand=True
        )

        row += 1
        ttk.Label(
            container,
            text="提示：Tanchjim Kasier 在 4.4mm 高增益(4V)下峰值可达 133 dB，\n"
            "远超安全上限，日常聆听建议使用 3.5mm 低增益或 4.4mm 低增益。",
            foreground="#b91c1c",
            font=(FONT_UI, 8),
        ).grid(row=row, column=0, columnspan=3, sticky="w", pady=(2, 10))

        row += 1
        btn_frame = ttk.Frame(container)
        btn_frame.grid(row=row, column=0, columnspan=3, sticky="ew")
        ttk.Button(
            btn_frame,
            text="恢复 Kasier 默认",
            command=self._reset_kasier_defaults,
        ).pack(side="left")
        ttk.Button(btn_frame, text="取消", command=self.destroy).pack(side="right")
        ttk.Button(btn_frame, text="保存设置", command=self._save).pack(
            side="right", padx=(0, 8)
        )

    def _on_preset_selected(self, _event=None) -> None:
        preset = self._preset_var.get()
        v = TP35_PRO_PRESETS.get(preset)
        if v is not None:
            self._vmax_var.set(f"{v:.3g}")
        self._sync_preset_state()

    def _sync_preset_state(self) -> None:
        is_custom = TP35_PRO_PRESETS.get(self._preset_var.get()) is None
        self._vmax_entry.configure(state="normal" if is_custom else "readonly")

    def _on_unit_changed(self, _event=None) -> None:
        new_unit = self._unit_var.get()
        if new_unit == self._last_unit:
            return
        try:
            sens = float(self._sens_var.get())
            imp = float(self._imp_var.get())
            if imp <= 0:
                raise ValueError
            if new_unit == "dB/mW":
                converted = db_per_v_to_db_per_mw(sens, imp)
            else:
                converted = db_per_mw_to_db_per_v(sens, imp)
            self._sens_var.set(f"{converted:.2f}")
            self._last_unit = new_unit
        except ValueError:
            self._unit_var.set(self._last_unit)

    def _reset_kasier_defaults(self) -> None:
        self._imp_var.set(f"{KASIER_IMPEDANCE_OHM:.2f}")
        if self._unit_var.get() == "dB/mW":
            val = db_per_v_to_db_per_mw(KASIER_SENS_DB_PER_V, KASIER_IMPEDANCE_OHM)
            self._sens_var.set(f"{val:.2f}")
        else:
            self._sens_var.set(f"{KASIER_SENS_DB_PER_V:.2f}")
        self._df_comp_var.set(f"{DEFAULT_IEM_DF_COMP_DB:.2f}")
        self._offset_var.set("0.00")

    def _open_calib_wizard(self) -> None:
        try:
            cur_off = float(self._offset_var.get())
        except ValueError:
            cur_off = 0.0
        CalibrationWizardDialog(
            self,
            get_snapshot=self._get_snapshot,
            current_offset_db=cur_off,
            on_apply_offset=lambda val: self._offset_var.set(f"{val:.2f}"),
        )

    def _save(self) -> None:
        try:
            preset = self._preset_var.get()
            preset_v = TP35_PRO_PRESETS.get(preset)
            vmax = float(preset_v if preset_v is not None else self._vmax_var.get())
            imp = float(self._imp_var.get())
            sens_input = float(self._sens_var.get())
            if vmax <= 0 or imp <= 0:
                raise ValueError("电压和阻抗必须大于 0")
            sens_db_v = (
                db_per_mw_to_db_per_v(sens_input, imp)
                if self._unit_var.get() == "dB/mW"
                else sens_input
            )
            df_comp = float(self._df_comp_var.get())
            offset = float(self._offset_var.get())
            excl_ref = float(self._excl_ref_var.get())
            warn_spl = float(self._warn_spl_var.get())
            warn_leq = float(self._warn_leq_var.get())
            silence_spl = float(self._silence_var.get())
            cloud_interval = int(float(self._cloud_interval_var.get()))
        except ValueError as exc:
            messagebox.showerror("输入无效", f"请检查数字格式是否正确：{exc}", parent=self)
            return

        new_cfg = AppConfig(
            output_preset=preset,
            vmax_v=vmax,
            sens_db_per_v=sens_db_v,
            impedance_ohm=imp,
            iem_df_comp_db=df_comp,
            calib_offset_db=offset,
            loopback_post_volume=bool(self._post_vol_var.get()),
            tp35_hid_enabled=bool(self._tp35_hid_var.get()),
            tp35_auto_gain=bool(self._tp35_gain_var.get()),
            exclusive_mode_detect=bool(self._excl_detect_var.get()),
            exclusive_ref_dbfs_a=excl_ref,
            auto_start=bool(self._autostart_var.get()),
            close_to_tray=bool(self._close_tray_var.get()),
            cloud_sync_enabled=bool(self._cloud_enable_var.get()),
            cloud_api_url=self._cloud_url_var.get().strip(),
            cloud_api_token=self._cloud_token_var.get().strip(),
            cloud_sync_interval_s=cloud_interval,
            device_label=self._device_label_var.get().strip(),
            warn_level_db=warn_spl,
            warn_leq_1min_db=warn_leq,
            silence_threshold_db_spl=silence_spl,
            device_name_filter=self._dev_filter_var.get().strip(),
            first_run=False,
        ).normalized()
        self._on_save(new_cfg)
        self.destroy()


class EarGuardApp:
    """EarGuard 主窗口应用（支持原生系统托盘驻留与开机静默自启）。"""

    def __init__(
        self,
        engine: MonitorEngine,
        cfg: AppConfig,
        start_minimized: bool = False,
    ) -> None:
        self.engine = engine
        self.cfg = cfg
        self._brought_to_front_for_100 = False
        self._shown_tray_tip_once = False
        self._quitting = False
        self._last_tray_tip_tick = -1

        # 同步注册表开机自启项（确保移动 exe 路径或更新后自动指向当前可执行文件）
        set_autostart_enabled(bool(self.cfg.auto_start))

        self.root = tk.Tk()
        self.root.title("EarGuard 耳机音量监测")
        self.root.geometry("580x705")
        self.root.minsize(540, 660)
        self.root.configure(bg=BG_MAIN)
        self._icon_file = self._resolve_icon_path()
        self._apply_window_icon()

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._tray = Win32TrayIcon(
            icon_path=self._icon_file,
            on_show=lambda: self.root.after(0, self.restore_window),
            on_open_portal=lambda: self.root.after(0, self._open_web_portal),
            on_sync_now=lambda: self.root.after(0, self._sync_now),
            get_autostart=lambda: bool(self.cfg.auto_start),
            on_toggle_autostart=lambda: self.root.after(0, self._toggle_autostart_from_tray),
            on_exit=lambda: self.root.after(0, self.quit_completely),
        )
        self._tray.start()

        if start_minimized:
            self.root.withdraw()
        elif self.cfg.first_run:
            self.root.after(150, self._open_settings)

        self.root.after(100, self._refresh)

    @staticmethod
    def _resolve_icon_path() -> Optional[Path]:
        bundle_dir = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT))
        for cand in (
            bundle_dir / "assets" / "earguard.ico",
            PROJECT_ROOT / "assets" / "earguard.ico",
        ):
            if cand.exists():
                return cand
        return None

    def _apply_window_icon(self) -> None:
        try:
            if self._icon_file is not None:
                self.root.iconbitmap(str(self._icon_file))
        except Exception:
            pass

    def _build_ui(self) -> None:
        # 顶部红色预警横幅（默认隐藏，纯视觉提示，不发声音以免刺激耳朵）
        self._warn_banner = tk.Label(
            self.root,
            text="",
            bg="#991b1b",
            fg="#fef2f2",
            font=(FONT_UI, 10, "bold"),
            pady=8,
            padx=12,
            wraplength=520,
        )

        header = tk.Frame(self.root, bg=BG_MAIN)
        header.pack(fill="x", padx=18, pady=(14, 6))
        tk.Label(
            header,
            text="EarGuard 耳机音量监测",
            bg=BG_MAIN,
            fg=FG_TEXT,
            font=(FONT_UI, 14, "bold"),
        ).pack(side="left")

        btn_bar = tk.Frame(header, bg=BG_MAIN)
        btn_bar.pack(side="right")
        tk.Button(
            btn_bar,
            text="打开日志",
            command=self._open_logs_folder,
            bg=BG_CARD,
            fg=FG_TEXT,
            activebackground=BORDER_COLOR,
            activeforeground=FG_TEXT,
            relief="flat",
            padx=9,
            pady=4,
            font=(FONT_UI, 9),
            cursor="hand2",
        ).pack(side="right", padx=(6, 0))
        tk.Button(
            btn_bar,
            text="网页工作台",
            command=self._open_web_portal,
            bg="#0d9488",
            fg="#ffffff",
            activebackground="#0f766e",
            activeforeground="#ffffff",
            relief="flat",
            padx=9,
            pady=4,
            font=(FONT_UI, 9, "bold"),
            cursor="hand2",
        ).pack(side="right", padx=(6, 0))
        tk.Button(
            btn_bar,
            text="同步云端",
            command=self._sync_now,
            bg=BG_CARD,
            fg=FG_TEXT,
            activebackground=BORDER_COLOR,
            activeforeground=FG_TEXT,
            relief="flat",
            padx=9,
            pady=4,
            font=(FONT_UI, 9),
            cursor="hand2",
        ).pack(side="right", padx=(6, 0))
        tk.Button(
            btn_bar,
            text="设置",
            command=self._open_settings,
            bg="#2563eb",
            fg="#ffffff",
            activebackground="#1d4ed8",
            activeforeground="#ffffff",
            relief="flat",
            padx=11,
            pady=4,
            font=(FONT_UI, 9, "bold"),
            cursor="hand2",
        ).pack(side="right")

        # 主声压级显示卡片
        spl_card = tk.Frame(
            self.root,
            bg=BG_CARD,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=18,
            pady=14,
        )
        spl_card.pack(fill="x", padx=18, pady=6)

        tk.Label(
            spl_card,
            text="当前估算声压级（WHO 自由/扩散场等效 A 计权）",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 10),
        ).pack(anchor="w")

        spl_row = tk.Frame(spl_card, bg=BG_CARD)
        spl_row.pack(fill="x", pady=(4, 6))
        self._spl_label = tk.Label(
            spl_row,
            text="静音",
            bg=BG_CARD,
            fg=COLOR_GRAY,
            font=(FONT_UI, 38, "bold"),
        )
        self._spl_label.pack(side="left")
        self._unit_label = tk.Label(
            spl_row,
            text="dB(A)  [估算值]",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 11),
        )
        self._unit_label.pack(side="left", padx=(10, 0), pady=(18, 0))

        self._meter_canvas = tk.Canvas(
            spl_card,
            height=28,
            bg=BG_CARD_ALT,
            highlightthickness=0,
        )
        self._meter_canvas.pack(fill="x", pady=(4, 4))

        sub_spl = tk.Frame(spl_card, bg=BG_CARD)
        sub_spl.pack(fill="x", pady=(4, 0))
        self._leq_1min_label = tk.Label(
            sub_spl,
            text="1 分钟 Leq: -- dB(A)",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=(FONT_UI, 10),
        )
        self._leq_1min_label.pack(side="left")
        self._lmax_1s_label = tk.Label(
            sub_spl,
            text="1 秒峰值: -- dB(A)",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 10),
        )
        self._lmax_1s_label.pack(side="right")

        # 剂量与统计卡片
        dose_card = tk.Frame(
            self.root,
            bg=BG_CARD,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=18,
            pady=14,
        )
        dose_card.pack(fill="x", padx=18, pady=6)

        niosh_row = tk.Frame(dose_card, bg=BG_CARD)
        niosh_row.pack(fill="x")
        tk.Label(
            niosh_row,
            text="今日 NIOSH 噪声剂量（85 dB / 8h 基准）",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 9),
        ).pack(side="left")
        self._niosh_pct_label = tk.Label(
            niosh_row,
            text="0.00%",
            bg=BG_CARD,
            fg=COLOR_GREEN,
            font=(FONT_UI, 11, "bold"),
        )
        self._niosh_pct_label.pack(side="right")

        self._dose_canvas = tk.Canvas(
            dose_card,
            height=16,
            bg=BG_CARD_ALT,
            highlightthickness=0,
        )
        self._dose_canvas.pack(fill="x", pady=(6, 10))

        who_row = tk.Frame(dose_card, bg=BG_CARD)
        who_row.pack(fill="x", pady=(0, 6))
        tk.Label(
            who_row,
            text="本周 WHO 噪声剂量（80 dB / 40h 基准）",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 9),
        ).pack(side="left")
        self._who_pct_label = tk.Label(
            who_row,
            text="0.00%",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=(FONT_UI, 10, "bold"),
        )
        self._who_pct_label.pack(side="right")

        stats_row = tk.Frame(dose_card, bg=BG_CARD)
        stats_row.pack(fill="x")
        self._listen_time_label = tk.Label(
            stats_row,
            text="今日有效聆听: 0 分 00 秒",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=(FONT_UI, 9),
        )
        self._listen_time_label.pack(side="left")
        self._today_summary_label = tk.Label(
            stats_row,
            text="今日均/峰: -- / -- dB(A)",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 9),
        )
        self._today_summary_label.pack(side="right")

        # 设备与系统信息卡片
        info_card = tk.Frame(
            self.root,
            bg=BG_CARD,
            highlightbackground=BORDER_COLOR,
            highlightthickness=1,
            padx=18,
            pady=12,
        )
        info_card.pack(fill="x", padx=18, pady=6)

        self._device_label = tk.Label(
            info_card,
            text="输出设备: 检测中...",
            bg=BG_CARD,
            fg=FG_TEXT,
            font=(FONT_UI, 9),
            anchor="w",
        )
        self._device_label.pack(fill="x", pady=2)

        self._preset_info_label = tk.Label(
            info_card,
            text="当前档位: --",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 9),
            anchor="w",
        )
        self._preset_info_label.pack(fill="x", pady=2)

        self._volume_label = tk.Label(
            info_card,
            text="Windows 音量: --",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 9),
            anchor="w",
        )
        self._volume_label.pack(fill="x", pady=2)

        self._hw_hid_label = tk.Label(
            info_card,
            text="TP35 Pro 硬件: 检测中...",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 9),
            anchor="w",
        )
        self._hw_hid_label.pack(fill="x", pady=2)

        self._stream_label = tk.Label(
            info_card,
            text="采集状态: 等待音频流",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 9),
            anchor="w",
        )
        self._stream_label.pack(fill="x", pady=2)

        self._cloud_label = tk.Label(
            info_card,
            text="云端工作台: 等待同步...",
            bg=BG_CARD,
            fg=FG_MUTED,
            font=(FONT_UI, 9),
            anchor="w",
        )
        self._cloud_label.pack(fill="x", pady=2)

        # 免责声明
        tk.Label(
            self.root,
            text="说明：显示数值为基于 DAC 输出电压、TP35 Pro 硬件音量 (USB HID 只读)、系统音量及耳机灵敏度的估算值\n"
            "（受耳套密封度与频响影响误差约 ±3~6 dB），仅供参考；3.5mm/4.4mm 物理插口请按实际接线在设置中选择。",
            bg=BG_MAIN,
            fg=FG_MUTED,
            font=(FONT_UI, 8),
            justify="left",
        ).pack(fill="x", padx=18, pady=(8, 12))

    def _open_settings(self) -> None:
        SettingsDialog(
            self.root,
            self.engine.get_config(),
            self._apply_new_config,
            get_snapshot=self.engine.snapshot,
        )

    def _apply_new_config(self, new_cfg: AppConfig) -> None:
        self.cfg = new_cfg
        set_autostart_enabled(bool(new_cfg.auto_start))
        save_config(new_cfg)
        self.engine.update_config(new_cfg)

    def _toggle_autostart_from_tray(self) -> None:
        new_flag = not bool(self.cfg.auto_start)
        self.cfg.auto_start = new_flag
        set_autostart_enabled(new_flag)
        save_config(self.cfg)
        self.engine.update_config(self.cfg)

    def restore_window(self) -> None:
        if self._quitting:
            return
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(150, lambda: self.root.attributes("-topmost", False))
            self.root.focus_force()
        except Exception:
            pass

    def _open_logs_folder(self) -> None:
        logs_dir = self.engine.logger.logs_dir
        logs_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(str(logs_dir))

    def _open_web_portal(self) -> None:
        api_url = (self.cfg.cloud_api_url or "").strip()
        if not api_url:
            messagebox.showinfo(
                "尚未配置网页工作台",
                "请先在「设置」中填入自托管 EarGuard-Server 的上报接口 URL。",
                parent=self.root,
            )
            return
        parsed = urllib.parse.urlparse(api_url)
        if parsed.scheme and parsed.netloc:
            webbrowser.open(f"{parsed.scheme}://{parsed.netloc}/")
        else:
            webbrowser.open(api_url)

    def _sync_now(self) -> None:
        self.engine.trigger_cloud_sync()

    def _draw_meter(self, spl: Optional[float]) -> None:
        c = self._meter_canvas
        c.delete("all")
        w = max(10, c.winfo_width())
        h = max(10, c.winfo_height())
        min_db, max_db = 30.0, 120.0

        # 绘制安全刻度线 (80, 85, 100 dB)
        if spl is not None:
            ratio = max(0.0, min(1.0, (spl - min_db) / (max_db - min_db)))
            fill_w = int(round(ratio * w))
            c.create_rectangle(0, 2, fill_w, h - 10, fill=_spl_color(spl), width=0)

        for mark, col in [(80, COLOR_YELLOW), (85, COLOR_ORANGE), (100, COLOR_RED)]:
            x = int(round(((mark - min_db) / (max_db - min_db)) * w))
            c.create_line(x, 0, x, h - 8, fill=col, width=1, dash=(2, 2))
            c.create_text(
                x,
                h - 1,
                text=str(mark),
                anchor="s",
                fill=FG_MUTED,
                font=(FONT_UI, 7),
            )

    def _draw_dose_bar(self, niosh_pct: float) -> None:
        c = self._dose_canvas
        c.delete("all")
        w = max(10, c.winfo_width())
        h = max(6, c.winfo_height())
        ratio = max(0.0, min(1.0, niosh_pct / 100.0))
        color = (
            COLOR_GREEN
            if niosh_pct < 50.0
            else (COLOR_YELLOW if niosh_pct < 80.0 else (COLOR_ORANGE if niosh_pct < 100.0 else COLOR_RED))
        )
        c.create_rectangle(0, 0, int(round(ratio * w)), h, fill=color, width=0)

    def _refresh(self) -> None:
        snap: MonitorSnapshot = self.engine.snapshot()

        if snap.warn_active:
            self._warn_banner.configure(text=f"⚠ 听力保护提醒：{snap.warn_reason}")
            if not self._warn_banner.winfo_ismapped():
                self._warn_banner.pack(fill="x", before=self.root.winfo_children()[1])
        else:
            if self._warn_banner.winfo_ismapped():
                self._warn_banner.pack_forget()

        if snap.dose_100_reached and not self._brought_to_front_for_100:
            self._brought_to_front_for_100 = True
            self.restore_window()

        if snap.is_silent or snap.current_spl_dba is None:
            self._spl_label.configure(text="静音", fg=COLOR_GRAY)
            self._unit_label.configure(text="dB(A)  [估算值]")
            self._draw_meter(None)
        else:
            color = _spl_color(snap.current_spl_dba)
            self._spl_label.configure(text=f"{snap.current_spl_dba:.1f}", fg=color)
            mode_tag = f"[{snap.exclusive_app} 独占估算]" if snap.exclusive_active else "[估算值]"
            self._unit_label.configure(text=f"dB(A)  {mode_tag}")
            self._draw_meter(snap.current_spl_dba)

        self._leq_1min_label.configure(
            text=(
                f"1 分钟 Leq: {snap.leq_1min_dba:.1f} dB(A)"
                if snap.leq_1min_dba is not None
                else "1 分钟 Leq: -- dB(A)"
            )
        )
        self._lmax_1s_label.configure(
            text=(
                f"1 秒峰值: {snap.spl_max_1s_dba:.1f} dB(A)"
                if snap.spl_max_1s_dba is not None
                else "1 秒峰值: -- dB(A)"
            )
        )

        dose_col = (
            COLOR_GREEN
            if snap.niosh_dose_pct_today < 50.0
            else (
                COLOR_YELLOW
                if snap.niosh_dose_pct_today < 80.0
                else (COLOR_ORANGE if snap.niosh_dose_pct_today < 100.0 else COLOR_RED)
            )
        )
        self._niosh_pct_label.configure(
            text=f"{snap.niosh_dose_pct_today:.2f}%", fg=dose_col
        )
        self._draw_dose_bar(snap.niosh_dose_pct_today)

        self._who_pct_label.configure(text=f"{snap.who_dose_pct_week:.2f}%")
        self._listen_time_label.configure(
            text=f"今日有效聆听: {_format_duration(snap.listening_seconds_today)}"
        )
        leq_txt = f"{snap.today_leq_dba:.1f}" if snap.today_leq_dba is not None else "--"
        lmax_txt = f"{snap.today_lmax_dba:.1f}" if snap.today_lmax_dba is not None else "--"
        self._today_summary_label.configure(
            text=f"今日均/峰: {leq_txt} / {lmax_txt} dB(A)"
        )

        self._device_label.configure(text=f"输出设备: {snap.device_name}")
        sync_tag = " [HID自动增益]" if snap.hw_gain_synced else ""
        self._preset_info_label.configure(
            text=f"输出档位: {snap.output_preset}{sync_tag} (0 dBFS = {snap.vmax_v:.2g} Vrms)"
        )
        if not snap.volume_available:
            vol_txt = "Windows 音量: 未检测到活动播放设备"
        elif snap.muted:
            vol_txt = f"Windows 音量: {snap.volume_db:.1f} dB (已静音)"
        else:
            vol_txt = f"Windows 音量: {snap.volume_db:.1f} dB"
        self._volume_label.configure(text=vol_txt)

        if not self.cfg.tp35_hid_enabled:
            self._hw_hid_label.configure(
                text="TP35 Pro 硬件: 已在设置中关闭 HID 读取", fg=FG_MUTED
            )
        elif snap.hw_hid_active and snap.hw_volume_db is not None:
            gain_str = (
                "高增益"
                if snap.hw_high_gain is True
                else ("低增益" if snap.hw_high_gain is False else "增益未知")
            )
            fw_str = f", FW {snap.hw_firmware}" if snap.hw_firmware else ""
            if snap.hw_volume_db >= -3.0:
                self._hw_hid_label.configure(
                    text=f"TP35 Pro 硬件: {snap.hw_volume_db:.2f} dB (接近满格，重插后请注意调低机身音量) | {gain_str}",
                    fg=COLOR_ORANGE,
                )
            else:
                self._hw_hid_label.configure(
                    text=f"TP35 Pro 硬件: {snap.hw_volume_db:.2f} dB | {gain_str} (USB HID 实时同步{fw_str})",
                    fg=COLOR_GREEN,
                )
        elif snap.hw_hid_connected and snap.hw_volume_db is not None:
            self._hw_hid_label.configure(
                text=f"TP35 Pro 硬件: 已连接 ({snap.hw_volume_db:.1f} dB)，但当前输出设备非 TP35 Pro",
                fg=COLOR_YELLOW,
            )
        else:
            self._hw_hid_label.configure(
                text="TP35 Pro 硬件: 未检测到 USB HID 连接（仅使用 Windows 音量）",
                fg=FG_MUTED,
            )

        if snap.exclusive_active:
            dbfs_txt = (
                f"{snap.current_dbfs_a:.1f} dBFS(A)"
                if snap.current_dbfs_a is not None
                else "--"
            )
            self._stream_label.configure(
                text=f"采集状态: WASAPI 独占监测中 ({snap.exclusive_app} · 硬件音量估算 {dbfs_txt})",
                fg="#38bdf8",
            )
        elif snap.stream_active:
            dbfs_txt = (
                f"{snap.current_dbfs_a:.1f} dBFS(A)"
                if snap.current_dbfs_a is not None
                else "无音频播放"
            )
            self._stream_label.configure(
                text=f"采集状态: 运行中 ({dbfs_txt})", fg=COLOR_GREEN
            )
        else:
            err = f" - {snap.stream_error}" if snap.stream_error else ""
            self._stream_label.configure(
                text=f"采集状态: 等待播放设备连接{err}", fg=COLOR_ORANGE
            )

        cs = snap.cloud_status
        if not cs.enabled:
            self._cloud_label.configure(text="云端工作台: 已在设置中关闭同步", fg=FG_MUTED)
        elif not cs.configured:
            self._cloud_label.configure(
                text="云端工作台: 未配置 API Token（可在设置中填入）", fg=COLOR_YELLOW
            )
        elif cs.last_sync_ok is True:
            host_txt = urllib.parse.urlparse(self.cfg.cloud_api_url).hostname or "云端服务器"
            self._cloud_label.configure(
                text=f"云端工作台: 已同步至 {host_txt} (最近 {cs.last_sync_time_str}, 每 {self.cfg.cloud_sync_interval_s}s)",
                fg=COLOR_GREEN,
            )
        elif cs.last_sync_ok is False:
            self._cloud_label.configure(
                text=f"云端工作台: 暂未连通（缓存 {cs.pending_minutes} 分钟待重传）- {cs.last_error}",
                fg=COLOR_ORANGE,
            )
        else:
            self._cloud_label.configure(
                text="云端工作台: 正在准备首次上报...", fg=FG_MUTED
            )

        if snap.tick_seq != self._last_tray_tip_tick and (snap.tick_seq % 2 == 0):
            self._last_tray_tip_tick = snap.tick_seq
            if not snap.is_silent and snap.current_spl_dba is not None:
                excl_tag = " [独占]" if snap.exclusive_active else ""
                tip = f"EarGuard: {snap.current_spl_dba:.1f} dB(A){excl_tag} | 今日剂量 {snap.niosh_dose_pct_today:.1f}%"
            else:
                tip = f"EarGuard: 静音待机 | 今日剂量 {snap.niosh_dose_pct_today:.1f}%"
            self._tray.update_tooltip(tip)

        if not self._quitting:
            self.root.after(150, self._refresh)

    def _on_close(self) -> None:
        if self.cfg.close_to_tray:
            self.root.withdraw()
            if not self._shown_tray_tip_once:
                self._shown_tray_tip_once = True
                self._tray.show_silent_balloon(
                    "EarGuard 已隐藏到系统托盘",
                    "后台持续守护听力并同步云端；左键托盘图标恢复界面，右键可彻底退出。",
                )
            return
        self.quit_completely()

    def quit_completely(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        try:
            self._tray.stop()
        except Exception:
            pass
        try:
            self.engine.stop()
        finally:
            try:
                self.root.destroy()
            except Exception:
                pass

    def run(self) -> None:
        self.root.mainloop()
