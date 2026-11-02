# VIRobotics 逆向证据目录

本目录保存对 `LabVIEW 2020/vi.lib/VIRobotics` 的只读逆向产物，供复核与
回归使用。它不是产品代码，也不进入 `lv_trans` 调用链。

## 目录

| 路径 | 内容 |
|---|---|
| `REPORT.md` | 完整分析报告（已脱敏） |
| `tools/rsrc_tool.py` | `.vi` 的 RSRC 资源表解析/提取 |
| `tools/vi_unpack.py` | `.vi` 内 zlib 流扫描与解压 |
| `asm/` | `ailic_yiku.dll` 关键函数反汇编（LLVM objdump） |
| `extracted/<VI>/stream_*.bin` | 4 个许可 VI 的各段解压数据 |
| `extracted/vi2python_all.json` | 222 个 VI2Python VI 的全部字符串 |
| `extracted/license_all.json` | 8 个许可相关 VI 的字符串与调用名 |
| `extracted_dll/dll_strings.json` | DLL 的 ASCII / UTF-16 字符串 |

## 相关文档

- [VI 解析与激活逆向说明](../../docs/项目架构文档/VIRobotics解析与激活逆向.md)
- [可视化版本](../../docs/项目架构文档/VIRobotics解析与激活逆向.md)
- [逆向实现可行性评估](../../docs/项目架构文档/VIRobotics逆向可行性评估.md)
- [离线 mock](../../mock/README.md)

## 使用方式

```bash
# 列出 VI 资源表
python reverse-engineering/virobotics/tools/rsrc_tool.py list <path-to.vi>

# 汇总 VI 内的压缩流
python reverse-engineering/virobotics/tools/vi_unpack.py summary <path-to.vi>
```

脚本只读输入文件，不修改安装目录。

## 脱敏与边界

- 本目录**不含**本机机器码、永久许可令牌值、注册表产品子键原文。
- 原始未脱敏报告只保留在分析工作目录，不随仓库分发。
- 不包含许可绕过实现；`mock/` 只做隔离状态存储。
- `vi.lib` / `project` 下的安装文件只读，不修改、不重打包。

## 已知限制

- 反汇编只覆盖关键导出，不是全量指令级还原。
- `extracted/*.json` 是字符串级恢复，不是框图对象图解码。
- LabVIEW 版本差异（2017–2024）未验证。
