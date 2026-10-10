"""Configuration for LabVIEW vi_advisor integration."""

import os
from pathlib import Path

# Parent of vi_advisor in the 64-bit NI AI Agent bundle.
_NI_TOOLS_ROOT = Path(
    r"C:\Program Files\National Instruments\LabVIEW 2020\examples\VIRobotics\AI Agent\tools",
)


def _resolve_tools_root() -> Path:
    """Use LV_TOOLS_ROOT or the NI install path, without a repo fallback.

    ViAdvisorClient's explicit tools_root overrides this default mapping.
    """
    env = os.environ.get("LV_TOOLS_ROOT")
    if env:
        return Path(env)
    return _NI_TOOLS_ROOT


# Override via LV_TOOLS_ROOT env var.
DEFAULT_LV_TOOLS_ROOT = _resolve_tools_root()

VI_ADVISOR_ROOT = DEFAULT_LV_TOOLS_ROOT / "vi_advisor"

TOOL_VIS = {
    "get_labview_vi_content": VI_ADVISOR_ROOT / "get_labview_vi_content" / "get_labview_vi_content.vi",
    "get_subvi_info": VI_ADVISOR_ROOT / "get_subvi_info" / "get_subvi_info.vi",
    "get_vis_of_a_folder": VI_ADVISOR_ROOT / "get_vis_of_a_folder" / "get_vis_of_a_folder.vi",
    "get_labview_example_folder": VI_ADVISOR_ROOT / "get_labview_example_folder" / "get_labview_example_folder.vi",
}

# Output terminal on vi_advisor tool VIs (LabVIEW 2020 AI Agent build uses "result").
OUTPUT_TERMINALS = {
    "get_labview_vi_content": "result",
    "get_subvi_info": "result",
    "get_vis_of_a_folder": "result",
    "get_labview_example_folder": "result",
}

# Legacy names kept for fallback probing.
OUTPUT_TERMINALS_LEGACY = {
    "get_labview_vi_content": "vi_content",
    "get_subvi_info": "subvi_info",
    "get_vis_of_a_folder": "folder_info",
    "get_labview_example_folder": "example_folder",
}
