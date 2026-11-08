# LVtoC Agent 工作入口

@AGENTS.md

本目录是应用根 `LVtoC_agent/`，不等同于父级 Git 根。阅读、搜索或修改源码前，必须直接阅读
[当前项目代码流程](docs/项目架构文档/当前项目代码流程.md)和
[当前项目代码说明](docs/项目架构文档/当前项目代码说明.md)。每次项目变更按实际影响同步架构/流程图、
README/运行说明、配置/API 合同及现状计划，文档增删维护目录和引用；具体影响表以架构工作流为准。
同一任务完成正文同步并按批次登记[项目更新文档](docs/项目更新文档.md)，无正文变化写核对范围与理由；
不能用追加日志替代相关正文更新。提交准备时优先阅读该记录。

- 源码分析/修改：使用[架构工作流](docs/文档治理/skills/project-architecture-workflow/SKILL.md)。
- 提交准备：使用[提交准备工作流](docs/文档治理/skills/prepare-project-commit/SKILL.md)；未获明确授权不 commit/push。

具体一致性、测试和临时文件规则以 [AGENTS.md](AGENTS.md) 为单一规范来源。
开发验证/打包中间文件按每轮完成且实际占用释放及时清理，交付前核对保留清单和回收结果；
不能只写入output后长期遗留，不能盲删未知资料或用Temp转存代替清理。
不得用 shell、委派或历史 loop 指令绕过流程与权限拒绝。当前没有自动检查 Hook，
不能宣称 Skills 已实现工具级强制拦截；未被客户端发现时直接阅读对应 Skill 执行步骤。

便携阅读导航使用上述现行项目Skill副本；已核对与原生Skill正文一致，仅相对导航基址不同。原生Skill源位于Git根的 .claude/skills/project-architecture-workflow/SKILL.md 与 .claude/skills/prepare-project-commit/SKILL.md，客户端按其实际配置加载。此导航不创建Hook或更改授权。
