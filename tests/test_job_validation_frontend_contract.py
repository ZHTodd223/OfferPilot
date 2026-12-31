"""岗位验证前端竞态保护的接线回归。

前端没有独立的组件测试运行器；这里锁定 JobsView/JobDetailPanel 中已经实现的
互斥、序列号和状态展示接线，防止后续重构静默删除竞态保护。
"""
from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


class FrontendVerificationRaceContractTests(unittest.TestCase):
    def test_verify_completion_invalidates_in_flight_match_and_blocks_parallel_start(self) -> None:
        view = _read("frontend/src/views/JobsView.vue")
        self.assertIn("if (!item || controller.matching) return;", view)
        self.assertIn("++matchSeq;", view)
        self.assertIn("verifyingIdentities.size > 0", view)
        self.assertIn(':matching="controller.matching"', view)
        self.assertIn("selectedIdentity.value !== identity", view)

    def test_closed_job_can_recheck_but_expired_and_mock_stay_disabled(self) -> None:
        panel = _read("frontend/src/components/jobs/JobDetailPanel.vue")
        self.assertIn("isAvailabilityExpired", panel)
        self.assertIn("props.matching", panel)
        self.assertIn("const verifyDisabled", panel)
        self.assertIn('closedForAi.value ? "实时复检"', panel)
        self.assertIn("verifyDisabled", panel)


if __name__ == "__main__":
    unittest.main()
