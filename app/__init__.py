"""归档取件服务（FastAPI）。

模块划分：
- ``app.storage``：持久卷上的目录树、SQLite 句柄/改名日志、原子上传与崩溃恢复。
- ``app.main``：FastAPI 路由与 /docs 演示入口。
"""

__version__ = "1.0.0"
