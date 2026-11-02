"""LabVIEW → Python/C 转换核心包。

公开 API：批处理、COM 桥、调用图、IR、增量 registry、类型与 VI 模式。
CLI 入口见 ``python -m lv_trans``。"""

from importlib import import_module

_EXPORTS = {
    'BatchConverter': ('.batch', 'BatchConverter'),
    'BatchResult': ('.batch', 'BatchResult'),
    'ConversionResult': ('.bridge', 'ConversionResult'),
    'ConversionTask': ('.bridge', 'ConversionTask'),
    'LvTransAgent': ('.bridge', 'LvTransAgent'),
    'TargetLanguage': ('.contracts.targets', 'TargetLanguage'),
    'ViAdvisorClient': ('.bridge', 'ViAdvisorClient'),
    'ViAdvisorError': ('.bridge', 'ViAdvisorError'),
    'CallGraph': ('.graph', 'CallGraph'),
    'ParsedSubvi': ('.graph', 'ParsedSubvi'),
    'ViInterface': ('.graph', 'ViInterface'),
    'parse_call_graph': ('.graph', 'parse_call_graph'),
    'parse_interface': ('.graph', 'parse_interface'),
    'parse_subvi_info': ('.graph', 'parse_subvi_info'),
    'IrModule': ('.ir', 'IrModule'),
    'build_ir': ('.ir', 'build_ir'),
    'compute_ir_hash': ('.ir', 'compute_ir_hash'),
    'optimize': ('.ir', 'optimize'),
    'ConversionRegistry': ('.registry', 'ConversionRegistry'),
    'ConvertedVI': ('.registry', 'ConvertedVI'),
    'ViMode': ('.types.vi_mode', 'ViMode'),
}

__all__ = [
    "BatchConverter",
    "BatchResult",
    "CallGraph",
    "ConversionRegistry",
    "ConvertedVI",
    "ConversionResult",
    "ConversionTask",
    "IrModule",
    "LvTransAgent",
    "ParsedSubvi",
    "TargetLanguage",
    "ViAdvisorClient",
    "ViAdvisorError",
    "ViInterface",
    "ViMode",
    "build_ir",
    "compute_ir_hash",
    "optimize",
    "parse_call_graph",
    "parse_interface",
    "parse_subvi_info",
]


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
    module_name, symbol = _EXPORTS[name]
    value = getattr(import_module(module_name, __name__), symbol)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
