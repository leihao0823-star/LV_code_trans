"""Unit tests for desktop Agent mode and model controls."""

import tkinter as tk

import pytest

from lv_trans.desktop.action_policy import AgentMode
from lv_trans.desktop.ui_components import AgentControlBar
from lv_trans.llm.contracts import EffortLevel


def _root():
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip("Tk display is unavailable: {}".format(exc))
    root.withdraw()
    return root


def test_agent_control_bar_modes_model_effort_and_thinking():
    root = _root()
    try:
        modes_called = []
        models_called = []
        efforts_called = []
        thinking_called = []
        settings_called = []

        bar = AgentControlBar(
            root,
            on_mode_change=modes_called.append,
            on_model_change=models_called.append,
            on_effort_change=efforts_called.append,
            on_thinking_change=thinking_called.append,
            on_open_settings=lambda: settings_called.append(True),
        )
        bar.pack()
        bar.sync(
            mode=AgentMode.AUTO.value,
            model="deepseek-chat",
            effort=EffortLevel.HIGH.value,
            thinking_enabled=True,
        )

        assert bar.current_mode == "auto"
        assert bar.current_model == "deepseek-V4-flash"
        assert bar.current_effort == "high"
        assert "DeepSeek-V4-Flash" in bar.model_button.cget("text")
        assert "High" in bar.model_button.cget("text")

        bar.set_mode("manual")
        bar.set_model("gpt5.6-sol")
        bar.set_effort("xhigh")
        bar.set_thinking(False)

        assert modes_called == ["manual"]
        assert models_called == ["gpt5.6-sol"]
        assert efforts_called == ["xhigh"]
        assert thinking_called == [False]
        assert "Manual" in bar.mode_button.cget("text")
        assert "Extra high" in bar.model_button.cget("text")
        assert "Think" not in bar.model_button.cget("text")

        bar._open_settings()
        assert settings_called == [True]
    finally:
        root.destroy()


def test_agent_control_bar_popovers_expose_all_modes_and_models():
    root = _root()
    try:
        bar = AgentControlBar(root)
        bar.pack()
        root.update_idletasks()

        bar.open_mode_popup()
        assert bar._popup is not None
        mode_text = "\n".join(
            str(child.cget("text"))
            for child in bar._popup.winfo_children()
            if isinstance(child, tk.Button)
        )
        assert "Manual" in mode_text
        assert "Edit automatically" in mode_text
        assert "Plan" in mode_text
        assert "Auto" in mode_text

        bar.open_model_popup()
        assert bar._popup is not None
        model_text = "\n".join(
            str(child.cget("text"))
            for child in bar._popup.winfo_children()
            if isinstance(child, tk.Button)
        )
        assert "GLM-5" in model_text
        assert "DeepSeek-V4-Flash" in model_text
        assert "GPT-5.6-Sol" in model_text
    finally:
        root.destroy()
