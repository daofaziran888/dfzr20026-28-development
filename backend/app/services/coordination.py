"""计划受理协调的领域服务入口。

完整实现位于 :mod:`app.plan_coordination`（HTTP 路由与 SQLite 持久化同在该模块）；
本模块把服务层对象再导出到 ``app.services`` 包下，方便领域层直接复用或被测试导入。
"""
from __future__ import annotations

from app.plan_coordination import (
    CoordinationError,
    PlanCoordinationService,
    PlanCoordinationStore,
    create_router,
    register_routes,
    service,
    store,
)

__all__ = [
    "CoordinationError",
    "PlanCoordinationService",
    "PlanCoordinationStore",
    "create_router",
    "register_routes",
    "service",
    "store",
]
