"""计划受理协调功能的便捷导入别名。

主实现位于 :mod:`app.plan_coordination`；本模块保留 ``router`` / ``service``
等入口，方便按 ``app.coordination`` 路径集成或被测试直接导入。
"""
from __future__ import annotations

from app.plan_coordination import (
    CoordinationError,
    PlanCoordinationService,
    create_router,
    register_routes,
    service,
    store,
)

router = create_router("/api/coordination")

__all__ = [
    "CoordinationError",
    "PlanCoordinationService",
    "create_router",
    "register_routes",
    "router",
    "service",
    "store",
]
