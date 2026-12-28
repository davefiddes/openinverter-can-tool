#!/usr/bin/env python3
"""
OpenInverter CAN Tool GUI
A graphical interface for the oic tool functionality
"""

import argparse
import json
import os
import threading
import tkinter as tk
from importlib import resources
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Callable, List, Optional

import appdirs
import canopen
from can.exceptions import CanError, CanOperationError
from canopen import SdoAbortedError, SdoCommunicationError

from . import constants as oi
from .can_devices import (
    CanDeviceOption, DEFAULT_BITRATES, discover_can_devices
)
from .can_upgrade import CanUpgrader, State
from .fpfloat import fixed_to_float
from .map_persistence import CanMessage, export_json_map, import_json_map
from .mock_node import MockInverterServer
from .oi_node import Direction, OpenInverterNode
from .param_utils import ParamWriter
from .paramdb import (import_cached_database, import_database,
                      param_name_from_id, value_to_str)
from .scanner import scan_network

# Define a constant for connection exceptions which we want to handle
# in lots of places
CONNECTION_EXCEPTIONS = (
    SdoAbortedError,
    SdoCommunicationError,
    CanError,
    OSError)

# Disable docstring warnings as it would make the OICGui too verbose
# for little gain.
# pylint: disable=missing-function-docstring


def display_unit(item) -> str:
    """Return unit text for display, omitting value=text lists."""
    if item.value_descriptions or item.bit_definitions or "=" in item.unit:
        return ""
    return item.unit


def get_value_choices(item) -> tuple:
    """Return (choices, readonly) for parameters with value=text units."""
    if item.value_descriptions:
        return (list(item.value_descriptions.values()), True)
    if item.bit_definitions:
        return (list(item.bit_definitions.values()), False)
    return ([], False)


def require_connection(func):
    """
    Decorator to ensure the node is connected before executing a function.
    """

    def wrapper(self, *args, **kwargs):
        if self.node is None:
            messagebox.showerror("Error", "Not connected")
            return
        return func(self, *args, **kwargs)
    return wrapper


class OICGui:
    """Main GUI class for the OpenInverter CAN Tool"""

    def __init__(
        self,
        root: tk.Tk,
        mock_server: Optional[MockInverterServer] = None,
    ) -> None:
        self.root = root
        self.root.title("OpenInverter CAN Tool")
        self._icon_image: Optional[tk.PhotoImage] = None
        self._set_window_icon()

        # Settings
        self.mock_server = mock_server
        self.can_devices: List[CanDeviceOption] = []
        self.network = canopen.Network()
        self.node: Optional[OpenInverterNode] = None
        self.device_db: Optional[canopen.ObjectDictionary] = None
        self._inline_editor: Optional[tk.Widget] = None
        self._inline_commit: Optional[Callable[[], None]] = None

        # Create notebook for tabs
        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill='both', expand=True, padx=10, pady=10)

        # Create frames for each tab
        self.connection_frame = ttk.Frame(self.notebook)
        self.parameters_frame = ttk.Frame(self.notebook)
        self.spot_values_frame = ttk.Frame(self.notebook)
        self.control_frame = ttk.Frame(self.notebook)
        self.can_mapping_frame = ttk.Frame(self.notebook)
        self.upgrade_frame = ttk.Frame(self.notebook)
        self.error_frame = ttk.Frame(self.notebook)

        # Add tabs to notebook
        self.notebook.add(self.connection_frame, text="Connection")
        self.notebook.add(self.parameters_frame, text="Parameters")
        self.notebook.add(self.spot_values_frame, text="Spot Values")
        self.notebook.add(self.control_frame, text="Device Control")
        self.notebook.add(self.can_mapping_frame, text="CAN Mapping")
        self.notebook.add(self.upgrade_frame, text="Firmware Upgrade")
        self.notebook.add(self.error_frame, text="Error Log")

        # Initialize each tab
        self.init_connection_tab()
        self.init_parameters_tab()
        self.init_spot_values_tab()
        self.init_control_tab()
        self.init_can_mapping_tab()
        self.init_upgrade_tab()
        self.init_error_tab()

        # Status bar
        self.status_var = tk.StringVar()
        self.status_var.set("Not connected")
        self.status_bar = ttk.Label(
            root, textvariable=self.status_var, relief=tk.SUNKEN)
        self.status_bar.pack(side=tk.BOTTOM, fill=tk.X)

    def _set_window_icon(self) -> None:
        """Load and apply the bundled PNG application icon."""
        if not __package__:
            return
        try:
            icon_resource = resources.files(__package__).joinpath(
                "assets", "oic-gui.png"
            )
            if icon_resource.is_file():
                with resources.as_file(icon_resource) as icon_path:
                    self._icon_image = tk.PhotoImage(file=str(icon_path))
                    self.root.iconphoto(True, self._icon_image)
        except (OSError, tk.TclError):
            pass

    def init_connection_tab(self):
        # Connection settings
        connection_group = ttk.LabelFrame(
            self.connection_frame, text="Connection Settings", padding=10)
        connection_group.pack(fill='x', padx=10, pady=5)

        # CAN Device selector
        ttk.Label(connection_group, text="CAN Device:").grid(
            row=0, column=0, sticky='w', padx=5, pady=2)
        self.device_var = tk.StringVar()
        self.device_combo = ttk.Combobox(
            connection_group,
            textvariable=self.device_var,
            state='readonly',
            width=40,
        )
        self.device_combo.grid(row=0, column=1, sticky='ew', padx=5, pady=2)
        self.device_combo.bind(
            '<<ComboboxSelected>>', self._on_device_selected
        )
        self.refresh_devices_btn = ttk.Button(
            connection_group,
            text="Refresh",
            command=self.refresh_can_devices,
        )
        self.refresh_devices_btn.grid(row=0, column=2, padx=5, pady=2)

        # Bitrate (for direct SLCAN / hardware device selections)
        ttk.Label(connection_group, text="Bitrate:").grid(
            row=1, column=0, sticky='w', padx=5, pady=2)
        self.bitrate_var = tk.StringVar(value="500000")
        self.bitrate_combo = ttk.Combobox(
            connection_group,
            textvariable=self.bitrate_var,
            values=list(DEFAULT_BITRATES),
            width=12,
        )
        self.bitrate_combo.grid(row=1, column=1, sticky='w', padx=5, pady=2)

        # CAN Context
        ttk.Label(connection_group, text="CAN Context:").grid(
            row=2, column=0, sticky='w', padx=5, pady=2)
        self.context_var = tk.StringVar()
        self.context_entry = ttk.Entry(
            connection_group, textvariable=self.context_var, width=30)
        self.context_entry.grid(row=2, column=1, sticky='w', padx=5, pady=2)

        # Node ID
        ttk.Label(connection_group, text="Node ID:").grid(
            row=3, column=0, sticky='w', padx=5, pady=2)
        self.node_id_var = tk.StringVar(value="1")
        self.node_id_entry = ttk.Entry(
            connection_group, textvariable=self.node_id_var, width=10)
        self.node_id_entry.grid(row=3, column=1, sticky='w', padx=5, pady=2)

        # Timeout
        ttk.Label(connection_group, text="Timeout (s):").grid(
            row=4, column=0, sticky='w', padx=5, pady=2)
        self.timeout_var = tk.StringVar(value="1.0")
        self.timeout_entry = ttk.Entry(
            connection_group, textvariable=self.timeout_var, width=10)
        self.timeout_entry.grid(row=4, column=1, sticky='w', padx=5, pady=2)

        # Database path
        ttk.Label(connection_group, text="Database:").grid(
            row=5, column=0, sticky='w', padx=5, pady=2)
        self.database_var = tk.StringVar()
        self.database_entry = ttk.Entry(
            connection_group, textvariable=self.database_var, width=40)
        self.database_entry.grid(row=5, column=1, padx=5, pady=2)
        ttk.Button(connection_group,
                   text="Browse",
                   command=self.browse_database).grid(
            row=5, column=2, padx=5, pady=2)

        # Connect/Disconnect buttons
        button_frame = ttk.Frame(connection_group)
        button_frame.grid(row=6, column=0, columnspan=3, pady=10)

        self.connect_btn = ttk.Button(
            button_frame, text="Connect", command=self.connect)
        self.connect_btn.pack(side='left', padx=5)

        self.disconnect_btn = ttk.Button(
            button_frame,
            text="Disconnect",
            command=self.disconnect,
            state='disabled')
        self.disconnect_btn.pack(side='left', padx=5)

        self.scan_btn = ttk.Button(
            button_frame, text="Scan for Nodes", command=self.scan_nodes)
        self.scan_btn.pack(side='left', padx=5)

        # Output area
        output_group = ttk.LabelFrame(
            self.connection_frame, text="Output", padding=10)
        output_group.pack(fill='both', expand=True, padx=10, pady=5)

        self.output_text = scrolledtext.ScrolledText(output_group, height=10)
        self.output_text.pack(fill='both', expand=True)

        self.refresh_can_devices(log=False)

    def refresh_can_devices(self, log: bool = True) -> None:
        previous_label = self.device_var.get()
        if self.mock_server is not None:
            self.can_devices = [
                CanDeviceOption(
                    label=(
                        f"virtual: {self.mock_server.channel} (Mock Node)"
                    ),
                    interface="virtual",
                    channel=self.mock_server.channel,
                )
            ]
        else:
            self.can_devices = discover_can_devices()

        labels = [dev.label for dev in self.can_devices]
        self.device_combo.configure(values=labels)

        if previous_label in labels:
            self.device_var.set(previous_label)
        elif labels:
            self.device_var.set(labels[0])

        self._on_device_selected()
        if log:
            hw_count = sum(
                1 for d in self.can_devices if d.interface is not None
            )
            self.log_output(f"Found {hw_count} CAN device(s)")

    def _get_selected_can_device(self) -> Optional[CanDeviceOption]:
        selected_label = self.device_var.get()
        for dev in self.can_devices:
            if dev.label == selected_label:
                return dev
        return None

    def _on_device_selected(self, _event=None) -> None:
        if self.node is not None:
            return
        dev = self._get_selected_can_device()
        if dev is None or dev.interface is None:
            self.bitrate_combo.configure(state='disabled')
            if dev is not None and dev.context is not None:
                self.context_var.set(dev.context)
                self.context_entry.configure(state='disabled')
            else:
                self.context_entry.configure(state='normal')
        else:
            self.context_entry.configure(state='disabled')
            if dev.interface in ('socketcan', 'virtual'):
                self.bitrate_combo.configure(state='disabled')
            else:
                self.bitrate_combo.configure(state='normal')
                if dev.bitrate is not None and not self.bitrate_var.get():
                    self.bitrate_var.set(str(dev.bitrate))

    def _get_can_connect_kwargs(self) -> dict:
        if self.mock_server is not None:
            return {
                "channel": self.mock_server.channel,
                "interface": "virtual",
            }
        dev = self._get_selected_can_device()
        if dev is not None and dev.interface is not None:
            kwargs: dict = {
                "interface": dev.interface,
                "channel": dev.channel,
            }
            if dev.interface != "socketcan":
                bitrate_text = self.bitrate_var.get().strip()
                if bitrate_text:
                    kwargs["bitrate"] = int(bitrate_text)
            return kwargs

        if dev is not None and dev.context is not None:
            context: Optional[str] = dev.context
        else:
            context = self.context_var.get().strip() or None
        return {"context": context}

    def init_parameters_tab(self):
        # Parameter list
        list_frame = ttk.LabelFrame(
            self.parameters_frame, text="Parameters", padding=10)
        list_frame.pack(fill='both', expand=True, padx=10, pady=5)

        # Treeview for parameters
        self.param_tree = ttk.Treeview(list_frame, columns=(
            'value', 'unit', 'range'), show='tree headings')
        self.param_tree.heading('#0', text='Parameter')
        self.param_tree.heading('value', text='Value')
        self.param_tree.heading('unit', text='Unit')
        self.param_tree.heading('range', text='Range')

        scrollbar = ttk.Scrollbar(
            list_frame, orient='vertical', command=self._on_param_scroll)
        self.param_tree.configure(yscrollcommand=scrollbar.set)

        self.param_tree.bind('<Button-1>', self._on_param_click)
        self.param_tree.bind('<Double-1>', self._start_inline_edit)
        self.param_tree.bind('<Return>', self._start_inline_edit_selected)
        self.param_tree.bind('<F2>', self._start_inline_edit_selected)
        self.param_tree.bind('<MouseWheel>', self._close_inline_editor)
        self.param_tree.bind('<Button-4>', self._close_inline_editor)
        self.param_tree.bind('<Button-5>', self._close_inline_editor)
        self.param_tree.bind('<Configure>', self._close_inline_editor)

        self.param_tree.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')

        # Parameter control frame
        control_frame = ttk.LabelFrame(
            self.parameters_frame, text="Parameter Control", padding=10)
        control_frame.pack(fill='x', padx=10, pady=5)

        # Refresh and dump buttons
        button_frame2 = ttk.Frame(control_frame)
        button_frame2.pack(pady=5)

        ttk.Button(button_frame2, text="Refresh All",
                   command=self.refresh_parameters).pack(side='left', padx=5)
        ttk.Button(button_frame2, text="Load from File",
                   command=self.load_parameters).pack(side='left', padx=5)
        ttk.Button(button_frame2, text="Save to File",
                   command=self.save_parameters).pack(side='left', padx=5)

    def _on_param_scroll(self, *args):
        self._close_inline_editor()
        self.param_tree.yview(*args)

    def _on_param_click(self, _event=None):
        self._commit_active_inline_edit()

    def _is_combobox_popdown_open(self, combo: ttk.Combobox) -> bool:
        try:
            popdown = self.root.tk.call(
                'ttk::combobox::PopdownWindow', combo
            )
            return bool(int(self.root.tk.call('winfo', 'ismapped', popdown)))
        except tk.TclError:
            return False

    def _post_combobox(self, combo: ttk.Combobox) -> None:
        if self._inline_editor is combo and combo.winfo_exists():
            try:
                self.root.tk.call('ttk::combobox::Post', combo)
            except tk.TclError:
                pass

    def _commit_active_inline_edit(self, _event=None):
        commit_fn = self._inline_commit
        if commit_fn is not None:
            commit_fn()

    def _close_inline_editor(self, _event=None):
        self._inline_commit = None
        editor = self._inline_editor
        if editor is not None:
            self._inline_editor = None
            editor.destroy()

    def _start_inline_edit_selected(self, _event=None):
        selection = self.param_tree.selection()
        if selection:
            self._start_inline_edit(row_id=selection[0])

    def _start_inline_edit(self, event=None, row_id: Optional[str] = None):
        self._commit_active_inline_edit()

        if self.node is None or self.device_db is None:
            return

        if event is not None:
            region = self.param_tree.identify_region(event.x, event.y)
            if region not in ('tree', 'cell'):
                return
            row_id = self.param_tree.identify_row(event.y)

        if not row_id:
            return

        param_name = self.param_tree.item(row_id, 'text')
        param = self.device_db.names.get(param_name)
        if param is None or not param.isparam:
            return

        bbox = self.param_tree.bbox(row_id, '#1')
        if not bbox:
            return

        x, y, width, height = bbox
        original_val = self.param_tree.set(row_id, 'value')
        edit_var = tk.StringVar(value=original_val)

        def commit(_ev=None):
            self._commit_inline_edit(
                row_id, param_name, edit_var.get(), original_val
            )

        choices, readonly = get_value_choices(param)
        if choices:
            editor: tk.Widget = ttk.Combobox(
                self.param_tree,
                textvariable=edit_var,
                values=choices,
                state='readonly' if readonly else 'normal',
            )

            def on_combo_focus_out(_ev=None):
                def check_focus():
                    if self._inline_editor is not editor:
                        return
                    if self._is_combobox_popdown_open(editor):
                        return
                    focused = self.root.focus_get()
                    focused_str = str(focused) if focused is not None else ""
                    if (focused is editor or
                            focused_str.startswith(str(editor)) or
                            "popdown" in focused_str.lower()):
                        return
                    commit()

                self.root.after(10, check_focus)

            editor.bind('<<ComboboxSelected>>', commit)
            editor.bind('<Return>', commit)
            editor.bind('<KP_Enter>', commit)
            editor.bind('<FocusOut>', on_combo_focus_out)
            editor.bind('<Escape>', self._close_inline_editor)
        else:
            editor = ttk.Entry(self.param_tree, textvariable=edit_var)
            editor.select_range(0, tk.END)
            editor.icursor(tk.END)
            editor.bind('<Return>', commit)
            editor.bind('<KP_Enter>', commit)
            editor.bind('<FocusOut>', commit)
            editor.bind('<Escape>', self._close_inline_editor)

        editor.place(x=x, y=y, width=width, height=height)
        editor.focus_set()
        self._inline_editor = editor
        self._inline_commit = commit
        if isinstance(editor, ttk.Combobox):
            self.root.after_idle(lambda: self._post_combobox(editor))

    def _commit_inline_edit(
        self,
        row_id: str,
        param_name: str,
        new_value: str,
        original_value: str,
    ) -> None:
        if self._inline_editor is None:
            return
        self._close_inline_editor()

        if self.node is None or self.device_db is None:
            return

        new_value = new_value.strip()
        if not new_value or new_value == original_value:
            return

        errors: List[str] = []

        def log_error(message: str) -> None:
            errors.append(message)
            self.log_output(message)

        try:
            writer = ParamWriter(self.node, self.device_db, log_error)
            writer.write(param_name, new_value)
            if errors:
                messagebox.showerror("Invalid Value", errors[-1])
                return

            param = self.device_db.names[param_name]
            updated = value_to_str(
                param, fixed_to_float(self.node.sdo[param_name].raw)
            )
            self.param_tree.set(row_id, 'value', updated)
            self.log_output(f"Written {param_name} = {updated}")

        except CONNECTION_EXCEPTIONS as e:
            messagebox.showerror("Error", f"Failed to write parameter: {e}")

    def init_spot_values_tab(self):
        # Spot values list (read-only values where isparam is False)
        list_frame = ttk.LabelFrame(
            self.spot_values_frame, text="Spot Values", padding=10)
        list_frame.pack(fill='both', expand=True, padx=10, pady=5)

        # Treeview for spot values
        self.spot_tree = ttk.Treeview(
            list_frame, columns=('value', 'unit'), show='tree headings')
        self.spot_tree.heading('#0', text='Spot Value')
        self.spot_tree.heading('value', text='Value')
        self.spot_tree.heading('unit', text='Unit')

        scrollbar = ttk.Scrollbar(
            list_frame, orient='vertical', command=self.spot_tree.yview)
        self.spot_tree.configure(yscrollcommand=scrollbar.set)

        self.spot_tree.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')

        # Spot value control frame
        control_frame = ttk.LabelFrame(
            self.spot_values_frame, text="Spot Value Control", padding=10)
        control_frame.pack(fill='x', padx=10, pady=5)

        button_frame = ttk.Frame(control_frame)
        button_frame.pack(pady=5)

        ttk.Button(button_frame, text="Refresh All",
                   command=self.refresh_spot_values).pack(side='left', padx=5)

    def init_control_tab(self):
        # Device commands
        cmd_frame = ttk.LabelFrame(
            self.control_frame, text="Device Commands", padding=10)
        cmd_frame.pack(fill='x', padx=10, pady=5)

        # Start/Stop
        start_frame = ttk.Frame(cmd_frame)
        start_frame.pack(fill='x', pady=5)

        ttk.Label(start_frame, text="Start Mode:").pack(side='left', padx=5)
        self.start_mode_var = tk.StringVar(value="Normal")
        mode_combo = ttk.Combobox(
            start_frame,
            textvariable=self.start_mode_var,
            values=["Normal", "Manual", "Boost",
                    "Buck", "ACHeat", "Sine"],
            state="readonly", width=15)
        mode_combo.pack(side='left', padx=5)

        ttk.Button(start_frame, text="Start",
                   command=self.start_device).pack(side='left', padx=5)
        ttk.Button(start_frame, text="Stop", command=self.stop_device).pack(
            side='left', padx=5)

        # Save/Load/Reset
        ctrl_frame = ttk.Frame(cmd_frame)
        ctrl_frame.pack(fill='x', pady=5)

        ttk.Button(ctrl_frame, text="Save to Flash",
                   command=self.save_device).pack(side='left', padx=5)
        ttk.Button(ctrl_frame, text="Load from Flash",
                   command=self.load_device).pack(side='left', padx=5)
        ttk.Button(ctrl_frame, text="Load Defaults",
                   command=self.load_defaults).pack(side='left', padx=5)
        ttk.Button(ctrl_frame, text="Reset Device",
                   command=self.reset_device).pack(side='left', padx=5)

        # Serial number
        serial_frame = ttk.Frame(cmd_frame)
        serial_frame.pack(fill='x', pady=5)

        ttk.Button(serial_frame, text="Get Serial Number",
                   command=self.get_serial).pack(side='left', padx=5)
        self.serial_var = tk.StringVar()
        ttk.Label(serial_frame, textvariable=self.serial_var).pack(
            side='left', padx=10)

    def init_can_mapping_tab(self):
        # CAN mapping controls
        mapping_frame = ttk.LabelFrame(
            self.can_mapping_frame, text="CAN Mappings", padding=10)
        mapping_frame.pack(fill='both', expand=True, padx=10, pady=5)

        # Current mappings display
        self.mapping_text = scrolledtext.ScrolledText(mapping_frame, height=15)
        self.mapping_text.pack(fill='both', expand=True, pady=5)

        # Control buttons
        button_frame = ttk.Frame(mapping_frame)
        button_frame.pack(fill='x', pady=5)

        ttk.Button(button_frame, text="List Mappings",
                   command=self.list_mappings).pack(side='left', padx=5)
        ttk.Button(button_frame, text="Clear All",
                   command=self.clear_mappings).pack(side='left', padx=5)
        ttk.Button(button_frame, text="Import",
                   command=self.import_mappings).pack(side='left', padx=5)
        ttk.Button(button_frame, text="Export",
                   command=self.export_mappings).pack(side='left', padx=5)

    def init_upgrade_tab(self):
        # Firmware upgrade
        upgrade_frame = ttk.LabelFrame(
            self.upgrade_frame, text="Firmware Upgrade", padding=10)
        upgrade_frame.pack(fill='x', padx=10, pady=5)

        # Firmware file selection
        file_frame = ttk.Frame(upgrade_frame)
        file_frame.pack(fill='x', pady=5)

        ttk.Label(file_frame, text="Firmware File:").pack(side='left', padx=5)
        self.firmware_var = tk.StringVar()
        self.firmware_entry = ttk.Entry(
            file_frame, textvariable=self.firmware_var, width=40)
        self.firmware_entry.pack(side='left', padx=5, fill='x', expand=True)
        ttk.Button(file_frame, text="Browse",
                   command=self.browse_firmware).pack(side='left', padx=5)

        # Upgrade options
        options_frame = ttk.Frame(upgrade_frame)
        options_frame.pack(fill='x', pady=5)

        self.recover_var = tk.BooleanVar()
        ttk.Checkbutton(options_frame, text="Recovery Mode",
                        variable=self.recover_var).pack(side='left', padx=5)

        ttk.Label(options_frame, text="Serial (for recovery):").pack(
            side='left', padx=5)
        self.upgrade_serial_var = tk.StringVar()
        ttk.Entry(options_frame, textvariable=self.upgrade_serial_var,
                  width=15).pack(side='left', padx=5)

        # Upgrade button
        ttk.Button(upgrade_frame, text="Start Upgrade",
                   command=self.start_upgrade).pack(pady=10)

        # Progress
        self.progress_var = tk.StringVar(value="Ready")
        ttk.Label(upgrade_frame, textvariable=self.progress_var).pack(pady=5)

        self.progress_bar = ttk.Progressbar(upgrade_frame, mode='determinate')
        self.progress_bar.pack(fill='x', pady=5)

    def init_error_tab(self):
        # Device error log display
        error_frame = ttk.LabelFrame(
            self.error_frame, text="Error Log", padding=10)
        error_frame.pack(fill='both', expand=True, padx=10, pady=5)

        # Treeview for error log
        self.error_tree = ttk.Treeview(
            error_frame, columns=('time', 'error'), show='headings')
        self.error_tree.heading('time', text='Time')
        self.error_tree.column('time', width=200, minwidth=200, stretch=False)
        self.error_tree.heading('error', text='Error Message')

        scrollbar = ttk.Scrollbar(
            error_frame, orient='vertical', command=self.error_tree.yview)
        self.error_tree.configure(yscrollcommand=scrollbar.set)

        self.error_tree.pack(side='left', fill='both', expand=True)
        scrollbar.pack(side='right', fill='y')

        # Error control frame
        control_frame = ttk.LabelFrame(
            self.error_frame, text="Error Control", padding=10)
        control_frame.pack(fill='x', padx=10, pady=5)

        # Refresh button
        button_frame = ttk.Frame(control_frame)
        button_frame.grid(row=2, column=0, columnspan=3, pady=10)

        ttk.Button(button_frame, text="Refresh",
                   command=self.refresh_error_log).pack(side='left', padx=5)

    def log_output(self, message: str):
        self.output_text.insert(tk.END, message + "\n")
        self.output_text.see(tk.END)
        self.root.update_idletasks()

    def browse_database(self):
        filename = filedialog.askopenfilename(
            title="Select Parameter Database",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        if filename:
            self.database_var.set(filename)

    def browse_firmware(self):
        filename = filedialog.askopenfilename(
            title="Select Firmware File",
            filetypes=[("Binary files", "*.bin"), ("All files", "*.*")]
        )
        if filename:
            self.firmware_var.set(filename)

    def connect(self):
        assert self.network is not None
        assert self.node is None
        assert self.device_db is None

        try:
            node_id = int(self.node_id_var.get())
            timeout = float(self.timeout_var.get())
            database_path = self.database_var.get() or None
            connect_kwargs = self._get_can_connect_kwargs()

            # Connect to CAN (or in-process mock virtual bus)
            if self.mock_server is not None:
                node_id = self.mock_server.node_id
                self.network.connect(**connect_kwargs)
                self.device_db = self.mock_server.database
                status_label = f"Connected to mock node {node_id}"
            else:
                self.network.connect(**connect_kwargs)
                self.network.check()

                # Load database
                if database_path:
                    self.device_db = import_database(Path(database_path))
                else:
                    self.device_db = import_cached_database(
                        self.network,
                        node_id,
                        Path(appdirs.user_cache_dir(oi.APPNAME, oi.APPAUTHOR)),
                        timeout
                    )
                status_label = f"Connected to node {node_id}"

            self.node = OpenInverterNode(self.network, node_id, self.device_db)
            self.node.sdo.RESPONSE_TIMEOUT = timeout

            self.status_var.set(status_label)
            self.connect_btn.config(state='disabled')
            self.disconnect_btn.config(state='normal')
            self.device_combo.configure(state='disabled')
            self.refresh_devices_btn.configure(state='disabled')
            self.bitrate_combo.configure(state='disabled')
            self.context_entry.configure(state='disabled')

            self.log_output(status_label)
            self.refresh_parameters()
            self.refresh_spot_values()
            self.refresh_error_log()

        except (CONNECTION_EXCEPTIONS + (ValueError,)) as e:
            self.node = None
            self.device_db = None
            try:
                self.network.disconnect()
            except CanError:
                pass
            messagebox.showerror("Connection Error", str(e))
            self.log_output(f"Connection failed: {e}")

    def disconnect(self):
        assert self.network is not None
        assert self.node is not None
        assert self.device_db is not None

        try:
            self.node = None
            self.device_db = None
            self.network.disconnect()

            self.status_var.set("Not connected")
            self.connect_btn.config(state='normal')
            self.disconnect_btn.config(state='disabled')
            self.device_combo.configure(state='readonly')
            self.refresh_devices_btn.configure(state='normal')
            self._on_device_selected()

            self._close_inline_editor()
            self.param_tree.delete(*self.param_tree.get_children())
            self.spot_tree.delete(*self.spot_tree.get_children())
            self.error_tree.delete(*self.error_tree.get_children())
            self.log_output("Disconnected")

        except CONNECTION_EXCEPTIONS as e:
            messagebox.showerror("Disconnect Error", str(e))

    def on_closing(self):
        """Disconnect cleanly when the window closes."""
        try:
            self.node = None
            self.device_db = None
            self.network.disconnect()
        except CanOperationError:
            pass

        if self.mock_server is not None:
            self.mock_server.disconnect()

        self.root.destroy()

    def scan_nodes(self):
        try:
            connect_kwargs = self._get_can_connect_kwargs()
        except ValueError as e:
            messagebox.showerror("Connection Error", str(e))
            return

        def scan_thread():
            try:
                # If we are not connected then temporarily connect
                if self.node is None:
                    self.network.connect(**connect_kwargs)

                self.log_output("Scanning for nodes...")

                node_list = scan_network(self.network)

                if node_list:
                    for node_id in node_list:
                        self.log_output(
                            f"Found possible OpenInverter node: {node_id}")
                else:
                    self.log_output("No nodes found")

                # If we are not connected, disconnect now
                # to avoid leaving the network in an inconsistent state
                if self.node is None:
                    self.network.disconnect()

            except CONNECTION_EXCEPTIONS as e:
                self.log_output(f"Scan failed: {e}")
                if self.node is None:
                    try:
                        self.network.disconnect()
                    except CanError:
                        pass

        threading.Thread(target=scan_thread, daemon=True).start()

    @require_connection
    def refresh_parameters(self):
        try:
            self._close_inline_editor()
            self.param_tree.delete(*self.param_tree.get_children())

            for item in self.device_db.names.values():
                if not item.isparam:
                    continue

                unit_str = display_unit(item)
                try:
                    value_str = value_to_str(
                        item, fixed_to_float(self.node.sdo[item.name].raw))

                    range_str = ""
                    if item.min is not None and item.max is not None:
                        range_str = f"{fixed_to_float(item.min):g} - " + \
                            f"{fixed_to_float(item.max):g}"

                    self.param_tree.insert(
                        '', 'end', text=item.name,
                        values=(value_str, unit_str, range_str))

                except CONNECTION_EXCEPTIONS as e:
                    self.param_tree.insert(
                        '', 'end', text=item.name,
                        values=(f"Error: {e}", unit_str, ""))

            self.log_output("Parameters refreshed")

        except CONNECTION_EXCEPTIONS as e:
            self.log_output(f"Failed to refresh parameters: {e}")

    @require_connection
    def refresh_spot_values(self):
        try:
            self.spot_tree.delete(*self.spot_tree.get_children())

            for item in self.device_db.names.values():
                if item.isparam:
                    continue

                unit_str = display_unit(item)
                try:
                    value_str = value_to_str(
                        item, fixed_to_float(self.node.sdo[item.name].raw))

                    self.spot_tree.insert(
                        '', 'end', text=item.name,
                        values=(value_str, unit_str))

                except CONNECTION_EXCEPTIONS as e:
                    self.spot_tree.insert(
                        '', 'end', text=item.name,
                        values=(f"Error: {e}", unit_str))

            self.log_output("Spot values refreshed")

        except CONNECTION_EXCEPTIONS as e:
            self.log_output(f"Failed to refresh spot values: {e}")

    @require_connection
    def refresh_error_log(self):
        try:
            self.error_tree.delete(*self.error_tree.get_children())

            assert self.node
            errors = self.node.list_errors()

            if not errors:
                self.error_tree.insert('', tk.END,
                                       values=("", "(no errors)"))
            else:
                for error in errors:
                    self.error_tree.insert('', tk.END, values=error)

            self.log_output("Error log refreshed")

        except CONNECTION_EXCEPTIONS as e:
            if isinstance(e, SdoAbortedError) and e.code == 0x06020000:
                self.log_output("Error log not supported by device")
                self.error_tree.insert('', tk.END,
                                       values=("", "(not supported)"))
            else:
                self.log_output(f"Failed to refresh error log: {e}")

    @require_connection
    def load_parameters(self):
        filename = filedialog.askopenfilename(
            title="Load Parameters",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        if filename:
            try:
                with open(filename, 'r', encoding='utf-8') as f:
                    doc = json.load(f)

                assert self.node
                writer = ParamWriter(
                    self.node, self.device_db, self.log_output)

                count = 0
                for param_name, value in doc.items():
                    if isinstance(value, str):
                        value = float(value)
                    writer.write(param_name, value)
                    count += 1

                self.log_output(f"Loaded {count} parameters from {filename}")

            except CONNECTION_EXCEPTIONS as e:
                messagebox.showerror(
                    "Error", f"Failed to load parameters: {e}")

    @require_connection
    def save_parameters(self):
        filename = filedialog.asksaveasfilename(
            title="Save Parameters",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
            defaultextension=".json"
        )
        if filename:
            try:
                doc = {}
                count = 0
                for item in self.device_db.names.values():
                    if item.isparam:
                        doc[item.name] = fixed_to_float(
                            self.node.sdo[item.name].raw)
                        count += 1

                with open(filename, 'w', encoding='utf-8') as f:
                    json.dump(doc, f, indent=4)

                self.log_output(f"Saved {count} parameters to {filename}")

            except CONNECTION_EXCEPTIONS as e:
                messagebox.showerror(
                    "Error", f"Failed to save parameters: {e}")

    @require_connection
    def start_device(self):
        try:
            mode_map = {
                "Normal": oi.START_MODE_NORMAL,
                "Manual": oi.START_MODE_MANUAL,
                "Boost": oi.START_MODE_BOOST,
                "Buck": oi.START_MODE_BUCK,
                "Sine": oi.START_MODE_SINE,
                "ACHeat": oi.START_MODE_ACHEAT
            }

            mode = self.start_mode_var.get()
            self.node.start(mode_map[mode])
            self.log_output(f"Device started in {mode} mode")

        except CONNECTION_EXCEPTIONS as e:
            messagebox.showerror("Error", f"Failed to start device: {e}")

    @require_connection
    def stop_device(self):
        try:
            self.node.stop()
            self.log_output("Device stopped")

        except CONNECTION_EXCEPTIONS as e:
            messagebox.showerror("Error", f"Failed to stop device: {e}")

    @require_connection
    def save_device(self):
        try:
            self.node.save()
            self.log_output("Device parameters saved to flash")

        except CONNECTION_EXCEPTIONS as e:
            messagebox.showerror("Error", f"Failed to save to flash: {e}")

    @require_connection
    def load_device(self):
        try:
            self.node.load()
            self.log_output("Device parameters loaded from flash")

        except CONNECTION_EXCEPTIONS as e:
            messagebox.showerror("Error", f"Failed to load from flash: {e}")

    @require_connection
    def load_defaults(self):
        try:
            self.node.load_defaults()
            self.log_output("Device parameters reset to defaults")

        except CONNECTION_EXCEPTIONS as e:
            messagebox.showerror("Error", f"Failed to load defaults: {e}")

    @require_connection
    def reset_device(self):
        if messagebox.askyesno(
            "Confirm",
                "Are you sure you want to reset the device?"):
            try:
                self.node.reset()
                self.log_output("Device reset command sent")

            except CONNECTION_EXCEPTIONS as e:
                messagebox.showerror("Error", f"Failed to reset device: {e}")

    @require_connection
    def get_serial(self):
        try:
            serialno_data = self.node.serial_no()
            part_str = []
            for part in range(0, 12, 4):
                part_data = serialno_data[part:part+4]
                part_str.append("".join(format(x, "02X") for x in part_data))

            serial = f"{part_str[0]}:{part_str[1]}:{part_str[2]}"
            self.serial_var.set(serial)
            self.log_output(f"Serial Number: {serial}")

        except CONNECTION_EXCEPTIONS as e:
            messagebox.showerror("Error", f"Failed to get serial number: {e}")

    @require_connection
    def list_mappings(self):
        try:
            tx_map = self.node.list_can_map(Direction.TX)
            rx_map = self.node.list_can_map(Direction.RX)

            self.mapping_text.delete(1.0, tk.END)

            if not tx_map and not rx_map:
                self.mapping_text.insert(tk.END, "(no mappings)\n")
            else:
                self._print_can_map("tx", tx_map)
                self._print_can_map("rx", rx_map)

        except CONNECTION_EXCEPTIONS as e:
            messagebox.showerror("Error", f"Failed to list mappings: {e}")

    def _print_can_map(
        self,
        direction_str: str,
        can_map: List[CanMessage]
    ):
        msg_index = 0
        param_index = 0

        for msg in can_map:
            if msg.is_extended_frame:
                self.mapping_text.insert(tk.END, f"{msg.can_id:#010x}:\n")
            else:
                self.mapping_text.insert(tk.END, f"{msg.can_id:#x}:\n")

            for entry in msg.params:
                param_name = param_name_from_id(entry.param_id, self.device_db)
                self.mapping_text.insert(
                    tk.END,
                    f" {direction_str}.{msg_index}.{param_index} "
                    f"param='{param_name}' pos={entry.position} "
                    f"length={entry.length} gain={entry.gain} "
                    f"offset={entry.offset}\n")
                param_index += 1
            param_index = 0
            msg_index += 1

    @require_connection
    def clear_mappings(self):
        if messagebox.askyesno("Confirm", "Clear all CAN mappings?"):
            try:
                self.node.clear_map(Direction.TX)
                self.node.clear_map(Direction.RX)
                self.log_output("All CAN mappings cleared")
                self.list_mappings()

            except CONNECTION_EXCEPTIONS as e:
                messagebox.showerror("Error", f"Failed to clear mappings: {e}")

    @require_connection
    def import_mappings(self):
        filename = filedialog.askopenfilename(
            title="Import CAN Mappings",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")]
        )
        if filename:
            try:
                with open(filename, 'r', encoding='utf-8') as f:
                    tx_map, rx_map = import_json_map(f, self.device_db)

                self.node.add_can_map(Direction.TX, tx_map)
                self.node.add_can_map(Direction.RX, rx_map)

                self.log_output(f"CAN mappings imported from {filename}")
                self.list_mappings()

            except CONNECTION_EXCEPTIONS as e:
                messagebox.showerror(
                    "Error", f"Failed to import mappings: {e}")

    @require_connection
    def export_mappings(self):
        filename = filedialog.asksaveasfilename(
            title="Export CAN Mappings",
            filetypes=[("JSON files", "*.json"), ("All files", "*.*")],
            defaultextension=".json"
        )
        if filename:
            try:
                tx_map = self.node.list_can_map(Direction.TX)
                rx_map = self.node.list_can_map(Direction.RX)

                with open(filename, 'w', encoding='utf-8') as f:
                    export_json_map(
                        tx_map, rx_map, self.device_db, f)

                self.log_output(f"CAN mappings exported to {filename}")

            except CONNECTION_EXCEPTIONS as e:
                messagebox.showerror(
                    "Error", f"Failed to export mappings: {e}")

    @require_connection
    def start_upgrade(self):
        firmware_file = self.firmware_var.get()
        if not firmware_file:
            messagebox.showerror("Error", "Please select firmware file")
            return

        if not os.path.exists(firmware_file):
            messagebox.showerror("Error", "Firmware file does not exist")
            return

        def upgrade_thread():
            try:
                def progress_callback(update):
                    if update.state == State.START:
                        self.progress_var.set("Waiting for device...")
                        self.progress_bar['value'] = 0

                    elif update.state == State.HEADER:
                        serialno_str = "".join(format(x, "02x")
                                               for x in update.serialno)
                        self.progress_var.set(
                            f"Upgrading device {serialno_str}")

                    elif update.state in (State.UPLOAD, State.CHECK_CRC):
                        progress = update.progress
                        self.progress_var.set(
                            f"Upgrading: {progress:.1f}% complete")
                        self.progress_bar['value'] = progress

                    elif update.state == State.WAIT_FOR_DONE:
                        self.progress_var.set("Waiting for completion...")

                    elif update.state == State.FAILURE:
                        self.progress_var.set(
                            f"Upgrade failed: {update.failure}")

                    elif update.state == State.COMPLETE:
                        self.progress_var.set(
                            "Upgrade completed successfully!")
                        self.progress_bar['value'] = 100

                recover = self.recover_var.get()
                serial = self.upgrade_serial_var.get() or None

                if recover and serial and len(serial) != 8:
                    messagebox.showerror(
                        "Error", "Serial number must be 8 hex digits")
                    return

                recovery_serialno = None
                if recover and serial:
                    recovery_serialno = bytes.fromhex(serial)
                elif not recover and self.node:
                    recovery_serialno = self.node.serial_no()[:4]

                upgrader = CanUpgrader(self.network, recovery_serialno,
                                       Path(firmware_file), progress_callback)

                if not recover and self.node:
                    try:
                        self.node.reset()
                    except canopen.SdoCommunicationError:
                        pass

                success = upgrader.run(5.0)
                if not success:
                    self.progress_var.set("Upgrade timed out")

            except CONNECTION_EXCEPTIONS as e:
                self.progress_var.set(f"Upgrade error: {e}")
                messagebox.showerror("Error", f"Upgrade failed: {e}")

        threading.Thread(target=upgrade_thread, daemon=True).start()


def main():
    parser = argparse.ArgumentParser(
        description="OpenInverter CAN Tool GUI"
    )
    parser.add_argument(
        "--mock",
        nargs="?",
        const="",
        default=None,
        metavar="DB_JSON",
        help=(
            "Run against an in-process mock OpenInverter node, optionally "
            "loading parameters from DB_JSON"
        ),
    )
    args = parser.parse_args()

    mock_server = None
    if args.mock is not None:
        db_path = Path(args.mock) if args.mock else None
        mock_server = MockInverterServer(database_path=db_path)

    root = tk.Tk(className="oic-gui")
    app = OICGui(root, mock_server=mock_server)
    if mock_server is not None:
        app.connect()
    root.protocol("WM_DELETE_WINDOW", app.on_closing)
    root.mainloop()


if __name__ == "__main__":
    main()
