"""call_graph 路径抽取的回归测试（带空格路径，2026-09-02 案例）。"""

from lv_trans.graph.call_graph import parse_call_graph


def test_extract_vi_paths_tolerates_unquoted_paths_with_spaces():
    """带空格的无引号绝对路径必须完整抠出（Download model\\Mapping Trans\\…）。"""

    text = (
        r"主 VI 调用 C:\Users\hao.lei\Desktop\HIL_Next_HIL_Next_Dll\Subvi\TA\Download model\Mapping Trans\Mapping_Trans_PWM_Ref_Trans.vi 完成映射"
    )
    graph = parse_call_graph(text)
    assert graph.callee_paths == [
        "C:/Users/hao.lei/Desktop/HIL_Next_HIL_Next_Dll/Subvi/TA/Download model/"
        "Mapping Trans/Mapping_Trans_PWM_Ref_Trans.vi"
    ]


def test_extract_vi_paths_after_prefix_label_with_spaces():
    text = r"SubVI: C:\StarSim FPGA\Source\6020Trans\subVIs\ZynqIP_init_head.vi"
    graph = parse_call_graph(text)
    assert graph.callee_paths == [
        "C:/StarSim FPGA/Source/6020Trans/subVIs/ZynqIP_init_head.vi"
    ]


def test_extract_vi_paths_keeps_adjacent_paths_separate():
    """相邻两个带空格路径不得被贪婪合并成一个。"""

    text = r"C:\a b.vi 和 C:\c d.vi"
    graph = parse_call_graph(text)
    assert graph.callee_paths == ["C:/a b.vi", "C:/c d.vi"]


def test_extract_vi_paths_keeps_bare_names_after_prefix():
    """同目录裸名（无路径）依旧由前缀模式命中，供索引按名解析。

    带空格的裸名（SubVI: Child B.vi）刻意不放宽：无锚点的多词捕获会
    跨填充文本误吞远处的 .vi；这类引用由递归协调器的 AST dependencies
    合并兜底（见 test_resolve_callees_merges_parse_dependencies_with_spaces）。
    """

    graph = parse_call_graph("SubVI: ChildA.vi\n调用: Child B.vi")
    assert graph.callee_paths == ["ChildA.vi"]


def test_extract_vi_paths_rejects_vi_like_suffixes():
    """.vix / .vixx 不是 .vi 文件，右边界断言必须拦截。"""

    graph = parse_call_graph(r"日志 C:\logs\run.vix 与 C:\data\keep.vi2 备份")
    assert graph.callee_paths == []


def test_extract_vi_paths_quoted_paths_still_win():
    text = "'C:\\My Project\\Lib Tool.vi'"
    graph = parse_call_graph(text)
    assert graph.callee_paths == ["C:/My Project/Lib Tool.vi"]
