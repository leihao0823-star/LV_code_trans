"""Workbench HTTP API 层（设计 §6/§7；D3）。

本包依赖 fastapi/starlette/pydantic（optional extra ``desktop-web``），
**不**被 ``lv_trans.workbench.__init__`` 引用——核心包在未安装依赖的
环境里必须保持可导入（CLI/Batch 永不依赖本包，§3 规则 4）。
"""
