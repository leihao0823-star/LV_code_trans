# LVtoC Agent 文档入口

现状只读[架构更新现状与后续计划](项目架构文档/架构优化阶段总结与剩余工作.md)；阅读源码前先读[代码流程](项目架构文档/当前项目代码流程.md)和[代码说明](项目架构文档/当前项目代码说明.md)。日常操作见[运行与开发](文档治理/运行与开发.md)，历史变更见[项目更新文档](项目更新文档.md#history)。设计合同不代表已实现或真实环境已验收。

## 全部保留文件及独立用途

2026-10-30逐份复核后的28文件：15份Markdown、11份JSON、1份HTML及1份冻结算法数据。当前目录只在此维护，不另设重复目录页。

| 文件 | 使用场景 |
|---|---|
| [README.md](README.md) | 维护者阅读入口及唯一逐文件用途目录。 |
| [历史验收/2026-10/更新记录-01.md](历史验收/2026-10/更新记录-01.md) | 文档检查器使用的完整历史字节重建夹具；混合原日期，非现行changelog。 |
| [可重入审计工具设计说明.html](可重入审计工具设计说明.html) | 独立审计工具的操作/设计可视化说明，无等价Markdown，供该工具维护者使用。 |
| [归档/本轮清理索引.json](归档/本轮清理索引.json) | 唯一恢复目录：原路径、SHA、外部原件与逐轮移除结果。 |
| [文档治理/documents.json](文档治理/documents.json) | 检查器读取的Markdown角色、版本、历史基址和冻结字节登记。 |
| [文档治理/evidence/manifest.json](文档治理/evidence/manifest.json) | 限定11项离线分析材料/源码/夹具的精确SHA，防止替换历史证据。 |
| [文档治理/evidence/provenance.json](文档治理/evidence/provenance.json) | 三组分析的来源、原路径与缺席raw边界，避免把重放当实机验收。 |
| [文档治理/evidence/readiness-noise-retest01-v2-analysis.json](文档治理/evidence/readiness-noise-retest01-v2-analysis.json) | 噪声复测不合格输入的离线分析夹具，保留失败而非挑选成功。 |
| [文档治理/evidence/readiness01-v2-analysis.json](文档治理/evidence/readiness01-v2-analysis.json) | CV超过门槛的readiness分析夹具，供阈值重放验证。 |
| [文档治理/evidence/run_architecture_benchmark-f1e68b6c12.py.txt](文档治理/evidence/run_architecture_benchmark-f1e68b6c12.py.txt) | 冻结旧分析算法数据，用于还原历史判据；非可启动性能协议。 |
| [文档治理/evidence/smoke06-v2-analysis.json](文档治理/evidence/smoke06-v2-analysis.json) | smoke功能统计与performance=false区分的分析夹具。 |
| [文档治理/generated-inventory.json](文档治理/generated-inventory.json) | 检查器对照实际源码的命令、路由、DTO、配置与依赖声明清单。 |
| [文档治理/historical-references.json](文档治理/historical-references.json) | 冻结原字节中失效链接的逐项解释和当前替代入口；不改写历史。 |
| [文档治理/history-slices.json](文档治理/history-slices.json) | 历史完整字节的边界和SHA合同，供静态检查及正式回归使用。 |
| [文档治理/history-views.json](文档治理/history-views.json) | 现有检查器的空派生视图登记，明确不再生成重复历史阅读页。 |
| [文档治理/skills/prepare-project-commit/SKILL.md](文档治理/skills/prepare-project-commit/SKILL.md) | 便携提交准备规则，要求读更新记录、核对diff及暂存范围，不授予提交。 |
| [文档治理/skills/project-architecture-workflow/SKILL.md](文档治理/skills/project-architecture-workflow/SKILL.md) | 便携架构工作流规则，约束先读导读、定向验证和文档同步。 |
| [文档治理/运行与开发.md](文档治理/运行与开发.md) | 环境、API、故障、分层执行、发行迁移和证据维护的日常手册。 |
| [项目更新文档.md](项目更新文档.md) | 唯一当前changelog：实际变更、重要决定、更正、验证限制和恢复导航。 |
| [项目架构文档/VIRobotics解析与激活逆向.md](项目架构文档/VIRobotics解析与激活逆向.md) | 独立用户研究的实际观察、推断和未知边界，非运行授权或实现承诺。 |
| [项目架构文档/VIRobotics逆向可行性评估.md](项目架构文档/VIRobotics逆向可行性评估.md) | 比较离线/黑盒/Advisor路线的成本与前置条件，与观察原件用途不同。 |
| [项目架构文档/代码生成与测试交付门禁设计.md](项目架构文档/代码生成与测试交付门禁设计.md) | 可信源证明、独立oracle、隔离runner和唯一发布屏障的规范合同。 |
| [项目架构文档/前后端工作台开发设计.md](项目架构文档/前后端工作台开发设计.md) | 工作台生命周期、SQLite、HTTP/SSE、安全和UI的规范合同。 |
| [项目架构文档/当前项目代码流程.md](项目架构文档/当前项目代码流程.md) | 实际入口与调用链、阶段恢复、提交及失败处理的代码导航。 |
| [项目架构文档/当前项目代码说明.md](项目架构文档/当前项目代码说明.md) | 实际模块职责、配置和数据合同、测试层次的代码导航。 |
| [项目架构文档/架构优化W2可执行详细设计.md](项目架构文档/架构优化W2可执行详细设计.md) | 跨层DTO、宿主端口、配置捕获、资源所有权的具体接口合同。 |
| [项目架构文档/架构优化阶段总结与剩余工作.md](项目架构文档/架构优化阶段总结与剩余工作.md) | 唯一当前实现/未实现/待验证矩阵和P1–P3材料、动作、完成标准。 |
| [项目架构文档/项目架构级审计与升级方案.md](项目架构文档/项目架构级审计与升级方案.md) | A01–A19/W0–W8原需求与迁移、性能、兼容退出条件，含旧专项有效约束。 |

## 原件与校验

已替代的提案、审计/实施过程、重复展示与索引已迁入[外部恢复目录](归档/本轮清理索引.json)。该索引列出每份原路径、SHA、迁移去向及完整恢复位置；归档不随克隆自动交付，Temp也不是永久保管承诺，长期保存应由维护者转存并校验。

历史字节文件保留原路径是检查器兼容需要，内容包含多个原日期，不能按2026-10目录推定全部发生日期。它是正式静态校验/回归的数据依赖，不是第二份现行日志；五段合一后完整原始SHA不变。六份evidence材料同为离线分析消费者的必要输入，不能用它们宣称真实测量通过。

运行 `python -B scripts/check_project_docs.py --check` 检查活动引用、锚点、注册覆盖、源码声明清单、历史字节和证据hash；外部URL只识别协议，不联网确认。正常检查不先运行生成覆盖基线。完整旧材料的使用及当前限制见手册。
