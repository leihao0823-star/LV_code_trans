"""Unified token usage tracking and aggregation across LLM roles."""

from __future__ import annotations

import threading
from typing import Dict, List, Optional

from lv_trans.llm.contracts import ModelRole, TokenUsage


class UsageTracker:
    """Thread-safe aggregator for token consumption per role and overall."""

    def __init__(self):
        self._lock = threading.RLock()
        self._role_usages: Dict[ModelRole, TokenUsage] = {
            role: TokenUsage() for role in ModelRole
        }
        self._records: List[Dict[str, object]] = []

    def record(
        self,
        role: ModelRole,
        usage: TokenUsage,
        model: str = "",
        request_id: str = "",
    ) -> None:
        with self._lock:
            existing = self._role_usages.get(role, TokenUsage())
            self._role_usages[role] = existing.add(usage)
            self._records.append(
                {
                    "role": role.value,
                    "model": model,
                    "request_id": request_id,
                    "usage": usage.to_dict(),
                }
            )

    def get_role_usage(self, role: ModelRole) -> TokenUsage:
        with self._lock:
            return self._role_usages.get(role, TokenUsage())

    def get_total_usage(self) -> TokenUsage:
        with self._lock:
            total = TokenUsage()
            for u in self._role_usages.values():
                total = total.add(u)
            return total

    def reset(self) -> None:
        with self._lock:
            self._role_usages = {role: TokenUsage() for role in ModelRole}
            self._records.clear()

    def get_summary(self) -> Dict[str, object]:
        with self._lock:
            total = self.get_total_usage()
            return {
                "total": total.to_dict(),
                "roles": {
                    role.value: usage.to_dict()
                    for role, usage in self._role_usages.items()
                },
                "record_count": len(self._records),
            }


_global_tracker: Optional[UsageTracker] = None


def get_usage_tracker() -> UsageTracker:
    global _global_tracker
    if _global_tracker is None:
        _global_tracker = UsageTracker()
    return _global_tracker
