"""fault_fix：五指山字段/匹配、代码查证、门禁、case 与 Gerrit push。"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fault_fix import evidence, git_ops, ispace, rdc, repair_state, workflow


def _cp(stdout: str, rc: int = 0):
    return subprocess.CompletedProcess(["edw"], rc, stdout, "")


class TestIspace(unittest.TestCase):
    def test_parse_work_item_reads_discoverer(self):
        item = rdc.parse_work_item({"fields": [
            {"key": "System_Id", "value": "TCF-1"},
            {"key": "System_CreatedBy", "value": "王孟10121812"},
            {"key": "Discoverer", "value": {"nameZh": "罗豆", "employeeNo": "10333119"}},
        ]})
        self.assertEqual(item["creator"], "王孟10121812")
        self.assertEqual(item["discoverer"], "罗豆")

    def test_parse_page_fields_and_human_conclusion(self):
        md = (
            "| **故障状态** | 待审核 |\n"
            "| **故障定界** | 环境问题 |\n"
            "| **人工确认最终结论** | tecs登录非常慢，耗时70s<br>![](http://x.png) |\n"
            "| **对应故障单**（选填） | TCF-100 |\n"
            "| **五指山定界定位是否成功** | AI定位成功 |\n"
        )
        fields = ispace.parse_page_fields(md)
        self.assertEqual(fields["人工确认最终结论"], "tecs登录非常慢，耗时70s<br>![](http://x.png)")
        self.assertEqual(fields["对应故障单"], "TCF-100")
        text = (
            f"id='p1' spaceId='{ispace.DEFAULT_SPACE_ID}' title='第52周-2026-12-21-蔡佳慧00102651' "
            f"contentBody={md!r} createBy='五指山80046402' createDate='2026-12-21 16:46:33' "
            "updateBy='刘英豪10342595' updateDate='2026-12-21 17:00:00'"
        )
        page = ispace.parse_page_detail(text)
        self.assertEqual(page["id"], "p1")
        self.assertNotIn("create_by", page)
        self.assertEqual(page["fields"]["人工确认最终结论"], "tecs登录非常慢，耗时70s")
        self.assertTrue(page["has_human_conclusion"])
        self.assertTrue(page["human_conclusion_clear"])
        self.assertIn("/wiki/page/p1/view", page["url"])

    def test_parse_multiline_ai_fields(self):
        md = (
            "| **人工确认最终结论** | 空间满了 |\n"
            "| **五指山定界结论** | <br>## 故障定界结论<br>归属组件：环境 |\n"
            "| **五指山定界定位详情** | <br>详细分析过程\n"
            "## 详细分析\n"
            "1. 磁盘写满导致 entrypoint 配置恢复失败\n"
            "| \n"
            "| **五指山定界定位是否成功** | AI定位成功 |\n"
            "| **故障状态** | 已关闭 |\n"
        )
        text = (
            "id='p1' spaceId='s1' title='t' "
            f"contentBody={md!r} createDate='2026-12-21 10:00:00' "
            "updateBy='' updateDate=''"
        )
        page = ispace.parse_page_detail(text)
        self.assertIn("归属组件", page["fields"]["五指山定界结论"])
        self.assertIn("磁盘写满导致", page["fields"]["五指山定界定位详情"])
        self.assertEqual(page["fields"]["五指山定界定位是否成功"], "AI定位成功")
        self.assertEqual(page["fields"]["故障状态"], "已关闭")
        self.assertTrue(page["ai_localization_success"])
        self.assertTrue(page["ai_reference_allowed"])

    def test_clear_conclusion_blocks_ai_reference(self):
        page = {
            "has_human_conclusion": True,
            "human_conclusion": "空间满了导致配置恢复失败，需要清理 offline 目录",
            "fields": {"五指山定界定位是否成功": "AI定位成功"},
        }
        self.assertTrue(ispace.human_conclusion_is_clear(page["human_conclusion"]))
        self.assertFalse(ispace.ai_reference_allowed(page))
        vague = {
            "has_human_conclusion": True,
            "human_conclusion": "空间满了",
            "fields": {"五指山定界定位是否成功": "AI定位失败"},
        }
        self.assertFalse(ispace.human_conclusion_is_clear(vague["human_conclusion"]))
        self.assertFalse(ispace.ai_reference_allowed(vague))

    def test_placeholder_conclusion_is_not_accepted(self):
        page = ispace.parse_page_detail(
            "id='p1' title='t' contentBody='| **人工确认最终结论** | 不涉及 |' "
            "createBy='' createDate='2026-12-21 10:00:00' updateBy='' updateDate=''"
        )
        self.assertFalse(page["has_human_conclusion"])

    def test_wrapped_repr_content_is_rejoined(self):
        md = (
            "| **故障状态** | 已关闭 |\n"
            "| **人工确认最终结论** | 根因是连接池 |\n"
        )
        text = (
            f"id='p1' spaceId='{ispace.DEFAULT_SPACE_ID}' title='t' contentBody={md!r} "
            "createBy='bot' createDate='2026-12-21 10:00:00' updateBy='' updateDate=''"
        )
        # 模拟 edw 输出在字符串内部插入的真实折行
        text = text.replace("已关闭 |\\n| **人工", "已关闭 \n|\\n| **人工")
        page = ispace.parse_page_detail(text)
        self.assertEqual(page["fields"]["故障状态"], "已关闭")
        self.assertEqual(page["human_conclusion"], "根因是连接池")
        self.assertTrue(page["has_human_conclusion"])

    def test_ticket_id_is_not_used_for_page_matching(self):
        page = {
            "id": "p1", "title": "TCF-100 故障页",
            "fields": {"对应故障单": "TCF-100", "人工确认最终结论": "x"},
            "_match_text": "一些无关内容",
        }
        match = ispace.match_page(page, {"id": "TCF-100", "title": "t"})
        self.assertNotIn("explicit_ticket", match)
        self.assertFalse(match["is_match"])
        bad = {"id": "p2", "title": "购物清单", "fields": {}, "_match_text": "苹果 香蕉"}
        self.assertFalse(ispace.match_page(bad, {"id": "TCF-100", "title": "数据库连接超时"})["is_match"])

    def test_match_page_uses_fault_info_and_rejects_unrelated_page(self):
        md = (
            "| **故障信息** | 【问题描述】：daisy无法登录18080页面问题。12.18号offline目录打爆过。 |\n"
            "| **问题涉及功能** | daisyweb登录失败 |\n"
            "| **故障定界** | 环境问题 |\n"
            "| **人工确认最终结论** | 空间满了 |\n"
        )
        text = (
            f"id='p1' spaceId='{ispace.DEFAULT_SPACE_ID}' "
            "title='第52周-2026-12-21-刘立国10244505' "
            f"contentBody={md!r} createBy='五指山80046402' "
            "createDate='2026-12-21 15:45:53' updateBy='刘英豪10342595' "
            "updateDate='2026-12-21 18:26:06'"
        )
        page = ispace.parse_page_detail(text)
        self.assertIn("daisy无法登录18080", page["_match_text"])
        work = {
            "id": "TCF-6658637",
            "title": (
                "【环境升级-R88】/Paasdata/offline空间被打满导致daisy无法登录，"
                "但是空间被清理后，daisy未自愈，一直无法登录"
            ),
            "description": "容器重启后配置盘写满，daisy 写入配置失败，confgen NoSectionError，登录 18080 页面失败。",
        }
        match = ispace.match_page(page, work)
        self.assertTrue(match["is_match"])
        self.assertGreaterEqual(match["score"], ispace.MATCH_THRESHOLD)
        unrelated = {
            "id": "p2", "title": "第52周-2026-12-21-刘立国10244505-1",
            "fields": {},
            "_match_text": "场景2 daisy安装失败 aic rpm selinux 另一个故障",
        }
        self.assertFalse(ispace.match_page(unrelated, work)["is_match"])
        similar = {
            "id": "p3", "title": "第52周-2026-12-21-唐鑫宇6396001171",
            "fields": {},
            "_match_text": (
                "第52周-2026-12-21-唐鑫宇6396001171 环境原本是8.24.30.06F20版本"
                "升级到V8.26.40.06后回退回去了，现在要升级到V8.26.10.06F10版本"
                "（旧版本），vtask上显示TCF已经升级成功了，但是TCF升级后检查一直不过，"
                "而且现在daisy页面也连不上显示502 Bad Gateway 一键式升级 "
                "之前的daisy升级失败后，没有规避，直接忽略，导致daisy资源没有退出维护模式，"
                "一键式升级重启后，daisy容器没有被拉起来 用户操作问题"
            ),
        }
        self.assertFalse(ispace.match_page(similar, work)["is_match"])

    def test_search_uses_title_content_keywords_and_time_window(self):
        from datetime import datetime, timedelta, timezone
        tz = timezone(timedelta(hours=8))
        pages = [
            {"id": "in", "title": "第52周-蔡佳慧00102651", "create_date": "2026-12-21 10:00:00"},
            {"id": "out", "title": "第1周-蔡佳慧00102651", "create_date": "2025-01-01 10:00:00"},
        ]

        def fake_search(keyword, **kwargs):
            return pages if keyword == "daisy" else []

        with mock.patch.object(ispace, "search_pages", side_effect=fake_search) as search:
            got = ispace.search_pages_for_ticket(
                {"id": "TCF-1", "title": "daisy 登录失败", "creator": "蔡佳慧00102651",
                 "created": "2026-12-22T10:00:00+08:00"}
            )
        self.assertEqual([p["id"] for p in got], ["in"])
        self.assertEqual(got[0]["match_source"], "content")
        daisy_calls = [
            call for call in search.call_args_list
            if call.args and call.args[0] == "daisy"
        ]
        self.assertTrue(daisy_calls)
        self.assertEqual(daisy_calls[0].kwargs["match_scope"], "all")
        title_calls = [
            call for call in search.call_args_list
            if call.kwargs.get("match_scope") == "title"
        ]
        self.assertTrue(title_calls)

    def test_search_prefers_creator_or_discoverer_title_then_content_fallback(self):
        person_page = {
            "id": "person", "title": "第52周-2026-12-21-刘立国10244505",
            "create_date": "2026-12-21 10:00:00",
        }
        content_page = {
            "id": "content", "title": "第52周-2026-12-21-唐鑫宇6396001171",
            "create_date": "2026-12-21 11:00:00",
        }
        wrong_id_page = {
            "id": "wrong-id", "title": "第52周-2026-12-21-刘立国99999999",
            "create_date": "2026-12-21 09:00:00",
        }

        def fake_search(keyword, **kwargs):
            if kwargs.get("match_scope") == "title" and keyword == "刘立国":
                return [wrong_id_page, person_page]
            if keyword == "nosectionerror" and kwargs.get("match_scope") == "all":
                return [content_page]
            return []

        with mock.patch.object(ispace, "search_pages", side_effect=fake_search) as search:
            got = ispace.search_pages_for_ticket(
                {"id": "TCF-1", "title": "连接超时",
                 "creator": "王孟10121812", "discoverer": "刘立国10244505",
                 "description": "confgen 报 NoSectionError",
                 "created": "2026-12-22T10:00:00+08:00"}
            )
        self.assertEqual([p["id"] for p in got], ["person", "content"])
        self.assertEqual(got[0]["match_source"], "person")
        self.assertEqual(got[0]["matched_person"], "刘立国10244505")
        self.assertEqual(got[1]["match_source"], "content")
        keywords = [call.args[0] for call in search.call_args_list if call.args]
        self.assertNotIn("TCF-1", keywords)
        self.assertIn("王孟", keywords)
        self.assertIn("刘立国", keywords)
        self.assertIn("nosectionerror", keywords)
        person_calls = [call for call in search.call_args_list
                        if call.kwargs.get("match_scope") == "title"]
        self.assertTrue(person_calls)
        self.assertTrue(all(call.args[0] in ("王孟", "刘立国") for call in person_calls))

    def test_search_result_time_is_normalized_to_local(self):
        rows = ispace._extract_results({"results": [{
            "id": "p1", "title": "t", "createBy": "五指山80046402",
            "createDate": "2026-12-21 07:45:53", "updateBy": "",
            "updateDate": "2026-12-21 08:00:00",
        }]})
        self.assertEqual(rows[0]["create_date"], "2026-12-21 15:45:53")
        self.assertNotIn("create_by", rows[0])


class TestEvidence(unittest.TestCase):
    def test_activity_ids_only_returns_chg_activity(self):
        ev = {"related_links": [
            {"id": "TCF-2", "relation": "son", "type": "chgActivity"},
            {"id": "TCF-3", "relation": "son", "type": "chgRequest"},
            {"id": "TCF-2", "relation": "son", "type": "chgActivity"},
        ]}
        self.assertEqual(evidence.activity_ids(ev), ["TCF-2"])

    def test_abandoned_does_not_count_as_submitted(self):
        row = ("proj~dev https://x/c/123 TCF-1 fix  zhangsan 12345 1 z@x ABANDONED")
        with mock.patch.object(evidence.edw, "edw_retry", side_effect=[
                _cp(json.dumps([{"relatedWorkItemId": "TCF-2"}])), _cp(row)]):
            ev = evidence.collect_evidence("TCF-1")
        self.assertEqual(ev["state"], "no_commit")
        self.assertEqual(ev["ignored"][0]["status"], "ABANDONED")

    def test_new_change_is_submitted(self):
        row = ("proj~dev https://x/c/123 TCF-1 fix  zhangsan 12345 1 z@x NEW")
        with mock.patch.object(evidence.edw, "edw_retry", side_effect=[
                _cp("[]"), _cp(row)]):
            ev = evidence.collect_evidence("TCF-1")
        self.assertEqual(ev["state"], "submitted_pending_merge")
        self.assertEqual(ev["by_status"]["NEW"], 1)

    def test_wrapped_tsv_rows_are_parsed(self):
        wrapped = "\n".join([
            "日志配置失败: xxx",
            "TCF%2Flcm%2Fdaisy~v7.25.40_dev~Iabc",
            "https://x/c/123  BUG:TCF-1 ",
            "标题跨了两行  ",
            "张三 10342595 10342595        z@x  NEW",
            "TCF%2Flcm%2Fdaisy~v7.25.40_dev~Idef",
            "https://x/c/124  BUG:TCF-1 ",
            "另一条  ",
            "李四 10342596 10342596        l@x  ABANDONED",
        ])
        with mock.patch.object(evidence.edw, "edw_retry", side_effect=[
                _cp("[]"), _cp(wrapped)]):
            ev = evidence.collect_evidence("TCF-1")
        self.assertEqual(ev["state"], "submitted_pending_merge")
        self.assertEqual(ev["scanned_rows"], 2)
        self.assertEqual(ev["by_status"], {"NEW": 1, "ABANDONED": 1})
        self.assertTrue(ev["ignored"][0]["subject"].startswith("BUG:TCF-1"))

    def test_zero_rows_retry_exhausted(self):
        with mock.patch.object(evidence.edw, "edw_retry", side_effect=[_cp("[]"), _cp("")]), \
                mock.patch.object(evidence.time, "sleep"):
            ev = evidence.collect_evidence_with_retry("TCF-1")
        self.assertEqual(ev["attempts"], 3)
        self.assertTrue(ev["retry_exhausted"])
        self.assertIsNone(ev["state"])


class TestWorkflowGates(unittest.TestCase):
    def _item(self, **kw):
        item = {
            "id": "TCF-1", "title": "tecs登录非常慢", "state": "实施中",
            "major_type": "故障", "creator": "蔡佳慧00102651",
            "created": "2026-12-22T10:00:00+08:00", "assigned_to": "我",
            "bug_confirmer": "我",
        }
        item.update(kw)
        return item

    def _ev(self, **kw):
        ev = {"state": "no_commit", "attempts": 1, "matched": [],
              "related_ids": [], "related_links": []}
        ev.update(kw)
        return ev

    def _page(self, **kw):
        p = {
            "id": "p1", "space_id": ispace.DEFAULT_SPACE_ID, "title": "第52周-蔡佳慧00102651",
            "url": "https://i.zte.com.cn/x", "fields": {"人工确认最终结论": "根因是连接池"},
            "human_conclusion": "根因是连接池", "has_human_conclusion": True,
            "_match_text": "tecs登录非常慢", "create_date": "2026-12-21 10:00:00",
        }
        p.update(kw)
        return p

    def test_evidence_anomaly_is_manual_evidence_review(self):
        ev = self._ev(state=None, anomaly="gerrit 变更列表查询失败", retry_exhausted=True)
        with mock.patch.object(workflow.evidence_mod, "collect_evidence_with_retry", return_value=ev):
            res = workflow.evaluate_ticket(work_item=self._item())
        self.assertEqual(res["decision"], "manual_evidence_review")
        self.assertFalse(res["eligible"])

    def test_submitted_ticket_is_not_modified(self):
        ev = self._ev(state="submitted_pending_merge", suggest_text="代码已提交，待评审")
        with mock.patch.object(workflow.evidence_mod, "collect_evidence_with_retry", return_value=ev):
            res = workflow.evaluate_ticket(work_item=self._item())
        self.assertEqual(res["decision"], "already_submitted")
        self.assertFalse(res["eligible"])

    def test_no_ispace_page_does_not_modify(self):
        with mock.patch.object(workflow.evidence_mod, "collect_evidence_with_retry", return_value=self._ev()), \
                mock.patch.object(workflow.ispace, "search_pages_for_ticket", return_value=[]):
            res = workflow.evaluate_ticket(work_item=self._item())
        self.assertEqual(res["decision"], "no_ispace_page")
        self.assertFalse(res["eligible"])

    def test_matched_page_without_human_conclusion_blocks(self):
        page = self._page(has_human_conclusion=False, human_conclusion="",
                          fields={"人工确认最终结论": ""})
        with mock.patch.object(workflow.evidence_mod, "collect_evidence_with_retry", return_value=self._ev()), \
                mock.patch.object(workflow.ispace, "search_pages_for_ticket", return_value=[page]), \
                mock.patch.object(workflow.ispace, "fetch_page", return_value=page), \
                mock.patch.object(workflow.ispace, "match_page", return_value={"is_match": True}):
            res = workflow.evaluate_ticket(work_item=self._item())
        self.assertEqual(res["decision"], "no_human_conclusion")
        self.assertFalse(res["eligible"])

    def test_matched_page_with_conclusion_ready(self):
        page = self._page()
        with mock.patch.object(workflow.evidence_mod, "collect_evidence_with_retry", return_value=self._ev()), \
                mock.patch.object(workflow.ispace, "search_pages_for_ticket", return_value=[page]), \
                mock.patch.object(workflow.ispace, "fetch_page", return_value=page), \
                mock.patch.object(workflow.ispace, "match_page", return_value=
                                  {"is_match": True, "score": 0.5}):
            res = workflow.evaluate_ticket(work_item=self._item())
        self.assertEqual(res["decision"], "ready")
        self.assertTrue(res["eligible"])
        self.assertEqual(res["ispace"]["human_conclusion"], "根因是连接池")

    def test_manual_page_selection_requires_conclusion(self):
        page = self._page()
        with mock.patch.object(workflow.evidence_mod, "collect_evidence_with_retry", return_value=self._ev()), \
                mock.patch.object(workflow.ispace, "fetch_page", return_value=page):
            res = workflow.evaluate_ticket(work_item=self._item(), page_id="p1")
        self.assertEqual(res["decision"], "ready")

    def test_prepare_writes_case_only_when_ready(self):
        page = self._page()
        blocked = {"decision": "no_human_conclusion", "eligible": False, "reason": "x"}
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(workflow, "WORK_ROOT", Path(td)), \
                    mock.patch.object(workflow, "AUDIT_FILE", Path(td) / "audit.jsonl"), \
                    mock.patch.object(workflow, "evaluate_ticket", return_value=blocked):
                out = workflow.prepare_ticket("TCF-1")
            self.assertFalse(out["prepared"])
            self.assertFalse((Path(td) / "TCF-1").exists())
            ready = {
                "decision": "ready", "eligible": True,
                "ticket": self._item(),
                "evidence": self._ev(),
                "ispace": {"space_id": ispace.DEFAULT_SPACE_ID, "page_id": "p1",
                           "selected_page": page, "human_conclusion": "根因是连接池",
                           "match": {"is_match": True}},
            }
            with mock.patch.object(workflow, "WORK_ROOT", Path(td)), \
                    mock.patch.object(workflow, "AUDIT_FILE", Path(td) / "audit.jsonl"), \
                    mock.patch.object(workflow, "evaluate_ticket", return_value=ready):
                out = workflow.prepare_ticket("TCF-1")
            self.assertTrue(out["prepared"])
            case = json.loads((Path(td) / "TCF-1" / "case.json").read_text())
            self.assertEqual(case["decision"], "ready")
            self.assertEqual(case["ispace"]["human_conclusion"], "根因是连接池")
            ctx = (Path(td) / "TCF-1" / "context.md").read_text()
            self.assertIn("人工确认最终结论", ctx)

    def _prepare_with_page(self, page):
        ready = {
            "decision": "ready", "eligible": True,
            "ticket": self._item(),
            "evidence": self._ev(),
            "ispace": {"space_id": ispace.DEFAULT_SPACE_ID, "page_id": "p1",
                       "selected_page": workflow.public_page(page),
                       "human_conclusion": page["human_conclusion"],
                       "match": {"is_match": True}},
        }
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(workflow, "WORK_ROOT", Path(td)), \
                    mock.patch.object(workflow, "AUDIT_FILE", Path(td) / "audit.jsonl"), \
                    mock.patch.object(workflow, "evaluate_ticket", return_value=ready):
                out = workflow.prepare_ticket("TCF-1")
            case = out["case"]
            ctx = (Path(td) / "TCF-1" / "context.md").read_text()
        return case, ctx

    def test_prepare_includes_ai_reference_only_when_conclusion_vague(self):
        page = self._page(
            human_conclusion="空间满了",
            fields={
                "人工确认最终结论": "空间满了",
                "五指山定界定位是否成功": "AI定位成功",
                "五指山定界结论": "AI 定界结论内容",
                "五指山定界定位详情": "AI 详细分析内容",
            },
        )
        case, ctx = self._prepare_with_page(page)
        self.assertTrue(case["ispace"]["ai_reference_used"])
        self.assertIn("五指山定界定位详情", case["ispace"]["selected_page"]["fields"])
        self.assertIn("五指山 AI 参考", ctx)
        self.assertIn("AI 详细分析内容", ctx)

    def test_prepare_requires_candidate_analysis(self):
        page = self._page(
            human_conclusion="空间满了",
            fields={
                "人工确认最终结论": "空间满了",
                "五指山定界定位是否成功": "AI定位成功",
                "五指山定界结论": "AI 定界结论内容",
                "五指山定界定位详情": "AI 详细分析内容",
            },
        )
        _, ctx = self._prepare_with_page(page)
        self.assertIn("候选方案", ctx)
        self.assertIn("选择理由", ctx)
        self.assertIn("被排除", ctx)

    def test_prepare_omits_ai_reference_when_conclusion_is_clear(self):
        conclusion = "空间满了导致配置恢复失败，需要清理 offline 目录"
        page = self._page(
            human_conclusion=conclusion,
            fields={
                "人工确认最终结论": conclusion,
                "五指山定界定位是否成功": "AI定位成功",
                "五指山定界结论": "AI 定界结论内容",
                "五指山定界定位详情": "AI 详细分析内容",
            },
        )
        case, ctx = self._prepare_with_page(page)
        self.assertFalse(case["ispace"]["ai_reference_used"])
        self.assertNotIn("五指山定界定位详情", case["ispace"]["selected_page"]["fields"])
        self.assertNotIn("AI 详细分析内容", ctx)
        self.assertIn("不查看、不引用五指山 AI 定界结论或分析过程", ctx)

    def test_submit_rechecks_and_requires_confirm(self):
        case = {
            "decision": "ready", "ticket": self._item(),
            "ispace": {"space_id": ispace.DEFAULT_SPACE_ID, "page_id": "p1",
                       "human_conclusion": "根因是连接池"},
        }
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(workflow, "case_dir", return_value=Path(td)), \
                    mock.patch.object(workflow, "evaluate_ticket", return_value={"eligible": False,
                              "decision": "no_human_conclusion", "reason": "结论没了"}), \
                    mock.patch.object(workflow, "AUDIT_FILE", Path(td) / "a.jsonl"):
                (Path(td) / "case.json").write_text(json.dumps(case))
                with self.assertRaises(RuntimeError):
                    workflow.submit_ticket("TCF-1", repo=td, branch="dev", confirm=True)

    def test_submit_requires_fix_notes(self):
        case = {
            "decision": "ready", "ticket": self._item(),
            "ispace": {"space_id": ispace.DEFAULT_SPACE_ID, "page_id": "p1",
                       "human_conclusion": "根因是连接池"},
        }
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(workflow, "case_dir", return_value=Path(td)), \
                    mock.patch.object(workflow, "AUDIT_FILE", Path(td) / "a.jsonl"), \
                    mock.patch.object(workflow, "evaluate_ticket", return_value={
                        "eligible": True,
                        "ispace": {"human_conclusion": "根因是连接池"},
                    }):
                (Path(td) / "case.json").write_text(json.dumps(case))
                with self.assertRaisesRegex(RuntimeError, "缺少修改思路"):
                    workflow.submit_ticket("TCF-1", repo=td, branch="dev", confirm=True)

    def test_resolve_activity_id_rejects_missing_multiple_and_request_id(self):
        with self.assertRaisesRegex(RuntimeError, "变更活动"):
            workflow.resolve_activity_id("TCF-1", {"related_links": []})
        multi = {"related_links": [
            {"id": "TCF-2", "type": "chgActivity"},
            {"id": "TCF-3", "type": "chgActivity"},
        ]}
        with self.assertRaisesRegex(RuntimeError, "多个变更活动"):
            workflow.resolve_activity_id("TCF-1", multi)
        self.assertEqual(workflow.resolve_activity_id("TCF-1", multi, "TCF-3"), "TCF-3")
        with self.assertRaisesRegex(RuntimeError, "不是故障单 TCF-1 关联的变更活动"):
            workflow.resolve_activity_id("TCF-1", multi, "TCF-9")
        with self.assertRaisesRegex(RuntimeError, "不能使用变更请求号"):
            workflow.resolve_activity_id("TCF-1", multi, "TCF-1")

    def test_submit_uses_chg_activity_id_and_activity_title(self):
        case = {
            "decision": "ready", "ticket": self._item(),
            "ispace": {"space_id": ispace.DEFAULT_SPACE_ID, "page_id": "p1",
                       "human_conclusion": "根因是连接池"},
            "evidence": {
                "related_ids": ["TCF-2"],
                "related_links": [{"id": "TCF-2", "relation": "son", "type": "chgActivity"}],
            },
        }
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(workflow, "case_dir", return_value=Path(td)), \
                    mock.patch.object(workflow, "AUDIT_FILE", Path(td) / "a.jsonl"), \
                    mock.patch.object(workflow.rdc, "get_work_item",
                                      return_value={"id": "TCF-2", "title": "活动\n标题"}), \
                    mock.patch.object(workflow.git_ops, "submit",
                                      return_value={"ok": True, "stage": "pushed"}) as submit:
                (Path(td) / "case.json").write_text(json.dumps(case, ensure_ascii=False))
                out = workflow.submit_ticket(
                    "TCF-1", repo=td, branch="dev", summary=["调整连接池回收条件"],
                    confirm=True, recheck=False,
                )
            submit.assert_called_once()
            call_args, call_kwargs = submit.call_args
            self.assertEqual(call_args[1], "TCF-2")
            self.assertEqual(call_kwargs["title"], "活动 标题")
            self.assertEqual(out["submission"]["activity_id"], "TCF-2")
            saved = json.loads((Path(td) / "case.json").read_text())
            self.assertEqual(saved["commit_ticket"], "TCF-2")

    def test_submit_rejects_request_id_when_no_activity(self):
        case = {
            "decision": "ready", "ticket": self._item(),
            "ispace": {"space_id": ispace.DEFAULT_SPACE_ID, "page_id": "p1",
                       "human_conclusion": "根因是连接池"},
            "evidence": {"related_links": [], "related_ids": []},
        }
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(workflow, "case_dir", return_value=Path(td)), \
                    mock.patch.object(workflow, "AUDIT_FILE", Path(td) / "a.jsonl"):
                (Path(td) / "case.json").write_text(json.dumps(case, ensure_ascii=False))
                with self.assertRaisesRegex(RuntimeError, "未找到.*变更活动"):
                    workflow.submit_ticket(
                        "TCF-1", repo=td, branch="dev", summary=["调整连接池回收条件"],
                        confirm=True, recheck=False,
                    )


class TestGitOps(unittest.TestCase):
    def test_commit_message_summary_and_limit(self):
        msg = git_ops.build_commit_message(
            "TCF-1", "故障标题", ["调整连接池回收条件", "补充失败重试日志"]
        )
        self.assertTrue(msg.startswith("BUG:TCF-1 故障标题\n\n- 调整连接池回收条件\n- 补充失败重试日志"))
        self.assertNotIn("自动提交：", msg)
        activity_msg = git_ops.build_commit_message("TCF-2", "活动\n标题", ["调整校验逻辑"])
        self.assertTrue(activity_msg.startswith("BUG:TCF-2 活动 标题\n\n- 调整校验逻辑"))
        punctuation_msg = git_ops.build_commit_message(
            "TCF-3", "清理后\n，未自愈", ["调整校验逻辑"]
        )
        self.assertTrue(punctuation_msg.startswith("BUG:TCF-3 清理后，未自愈\n\n"))
        self.assertNotIn("TCF-1", activity_msg)
        issues_msg = git_ops.build_commit_message(
            "TCF-1",
            "故障标题",
            ["调整连接池回收条件"],
            known_issues=["Shell 动态调用无法静态确认"],
        )
        self.assertNotIn("自动提交：", issues_msg)
        self.assertIn(
            "发现的问题：\n- Shell 动态调用无法静态确认",
            issues_msg,
        )
        self.assertTrue(
            issues_msg.endswith(
                "发现的问题：\n- Shell 动态调用无法静态确认"
            )
        )
        with self.assertRaisesRegex(RuntimeError, "超过 50 字"):
            git_ops.normalize_summary(["这" * 51])

    def test_worktree_prefers_remote_base_and_sets_upstream(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bare = base / "remote.git"
            repo = base / "base"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
            (repo / "a.txt").write_text("base\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "-M", "dev"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "push", "-u", "origin", "dev"],
                check=True, capture_output=True,
            )
            # 本地未推送的已有修复提交不应进入隔离 worktree
            (repo / "a.txt").write_text("local fix\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "local fix"], check=True, capture_output=True)

            wt = git_ops.prepare_worktree(str(repo), "TCF-2", "dev", path=str(base / "wt"))
            self.assertEqual(wt["base_ref"], "origin/dev")
            self.assertEqual(wt["target_branch"], "dev")
            self.assertEqual(wt["upstream"], "origin/dev")
            self.assertEqual((base / "wt" / "a.txt").read_text(), "base\n")

    def test_submit_uses_review_script_when_upstream_matches(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bare = base / "remote.git"
            repo = base / "base"
            script = base / "review.sh"
            args_log = base / "args.txt"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
            (repo / "a.txt").write_text("base\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "-M", "dev"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "push", "-u", "origin", "dev"],
                check=True, capture_output=True,
            )
            script.write_text(
                f"#!/bin/bash\necho \"$@\" > {args_log}\ngit push origin HEAD:refs/for/dev\n"
            )
            wt = git_ops.prepare_worktree(str(repo), "TCF-3", "dev", path=str(base / "wt"))
            (base / "wt" / "a.txt").write_text("fixed\n")
            with mock.patch.dict(os.environ, {"FAULT_FIX_GIT_REVIEW_SCRIPT": str(script)}):
                out = git_ops.submit(
                    wt["worktree"], "TCF-3", "dev", title="fix", summary=["调整校验逻辑"],
                    confirm=True, review_script=str(script),
                )
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["review_script"], str(script))
            self.assertIn("--no-reviewers --remote origin", args_log.read_text())
            self.assertIn("- 调整校验逻辑", out["message"])

    def test_worktree_and_gerrit_push_ref(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bare = base / "remote.git"
            repo = base / "base"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
            (repo / "a.txt").write_text("base\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "-M", "dev"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "push", "-u", "origin", "dev"],
                check=True, capture_output=True,
            )

            wt = git_ops.prepare_worktree(str(repo), "TCF-1", "dev", path=str(base / "wt"))
            self.assertTrue(Path(wt["worktree"]).is_dir())
            self.assertEqual(wt["branch"], "fault/TCF-1")
            (base / "wt" / "a.txt").write_text("fixed\n")
            with self.assertRaises(RuntimeError):
                git_ops.submit(wt["worktree"], "TCF-1", "dev", title="fix", confirm=False)
            out = git_ops.submit(wt["worktree"], "TCF-1", "dev", title="fix", confirm=True)
            self.assertTrue(out["ok"], out)
            self.assertEqual(out["ref"], "refs/for/dev")
            self.assertRegex(out["message"], r"Change-Id: I[0-9a-f]{40}")
            self.assertIn("TCF-1", out["message"])
            refs = subprocess.run(
                ["git", "--git-dir", str(bare), "for-each-ref", "refs/for/dev"],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertIn("refs/for/dev", refs)

    def test_prepare_worktree_reuses_and_resets_existing(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "base"
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
            (repo / "a.txt").write_text("base\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "-M", "dev"], check=True, capture_output=True)

            wt = git_ops.prepare_worktree(
                str(repo), "TCF-R", "dev", path=str(base / "wt"), fetch=False
            )
            (base / "wt" / "a.txt").write_text("dirty\n")
            (base / "wt" / "untracked.txt").write_text("new\n")
            reused = git_ops.prepare_worktree(
                str(repo), "TCF-R", "dev", path=str(base / "wt"), fetch=False
            )
            self.assertTrue(reused["reused"])
            self.assertEqual(reused["base_commit"], wt["base_commit"])
            self.assertEqual((base / "wt" / "a.txt").read_text(), "base\n")
            self.assertFalse((base / "wt" / "untracked.txt").exists())

    def test_reset_ticket_resets_worktree_and_clears_run_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "base"
            bare = root / "remote.git"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
            (repo / "a.txt").write_text("base\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "-M", "dev"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "push", "-u", "origin", "dev"],
                check=True, capture_output=True,
            )
            case_dir = root / "TCF-1"
            wt = git_ops.prepare_worktree(
                str(repo), "TCF-1", "dev", path=str(case_dir / "repo")
            )
            case_dir.mkdir(parents=True, exist_ok=True)
            (case_dir / "case.json").write_text(
                json.dumps({"ticket": {"id": "TCF-1"}, "worktree": wt}),
                encoding="utf-8",
            )
            repair_state.init_state(case_dir, "TCF-1", worktree=wt)
            (case_dir / "analysis.md").write_text("old analysis\n")
            (Path(wt["worktree"]) / "a.txt").write_text("dirty\n")
            (repo / "a.txt").write_text("latest\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "latest"], check=True, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(repo), "push", "origin", "dev"],
                check=True, capture_output=True,
            )
            latest = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            with mock.patch.object(workflow, "WORK_ROOT", root), \
                    mock.patch.object(workflow, "AUDIT_FILE", root / "audit.jsonl"):
                out = workflow.reset_ticket("TCF-1", clear_artifacts=True)
            self.assertTrue(out["ok"])
            self.assertEqual((Path(wt["worktree"]) / "a.txt").read_text(), "latest\n")
            self.assertEqual(out["fetch"]["commit"], latest)
            saved_case = json.loads((case_dir / "case.json").read_text())
            self.assertEqual(saved_case["worktree"]["base_commit"], latest)
            self.assertFalse((case_dir / "analysis.md").exists())
            state = json.loads((case_dir / "repair_state.json").read_text())
            self.assertEqual(state["phase"], "prepared")
            self.assertEqual(state["base_commit"], latest)

    def _remote_repo(self, root: Path) -> tuple[Path, Path, str]:
        bare = root / "remote.git"
        repo = root / "base"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
        (repo / "a.txt").write_text("base\n")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "branch", "-M", "dev"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "push", "-u", "origin", "dev"],
            check=True, capture_output=True,
        )
        return bare, repo, subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    def test_prepare_worktree_fetches_remote_latest_and_keeps_local_changes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, repo, _ = self._remote_repo(root)
            other = root / "other"
            subprocess.run(
                ["git", "clone", "-b", "dev", str(bare), str(other)],
                check=True, capture_output=True,
            )
            subprocess.run(["git", "-C", str(other), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(other), "config", "user.name", "Tester"], check=True)
            (other / "a.txt").write_text("remote-latest\n")
            subprocess.run(["git", "-C", str(other), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(other), "commit", "-m", "remote"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(other), "push", "origin", "dev"],
                check=True, capture_output=True,
            )
            latest = subprocess.run(
                ["git", "-C", str(other), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            (repo / "local.txt").write_text("local commit\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-m", "local"], check=True, capture_output=True
            )
            local_head = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            (repo / "a.txt").write_text("local dirty\n")
            wt = git_ops.prepare_worktree(
                str(repo), "TCF-2", "dev", path=str(root / "wt")
            )
            self.assertEqual(wt["base_commit"], latest)
            self.assertEqual((Path(wt["worktree"]) / "a.txt").read_text(), "remote-latest\n")
            self.assertFalse((Path(wt["worktree"]) / "local.txt").exists())
            self.assertEqual((repo / "a.txt").read_text(), "local dirty\n")
            self.assertEqual(
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "HEAD"],
                    capture_output=True, text=True, check=True,
                ).stdout.strip(),
                local_head,
            )

    def test_prepare_worktree_with_clean_local_branch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _, repo, latest = self._remote_repo(root)
            wt = git_ops.prepare_worktree(
                str(repo), "TCF-2", "dev", path=str(root / "wt")
            )
            self.assertEqual(wt["base_commit"], latest)
            self.assertEqual((Path(wt["worktree"]) / "a.txt").read_text(), "base\n")
            status = subprocess.run(
                ["git", "-C", str(repo), "status", "--porcelain"],
                capture_output=True, text=True, check=True,
            ).stdout
            self.assertEqual(status, "")

    def test_prepare_worktree_without_local_branch_fetches_remote(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare, _, latest = self._remote_repo(root)
            fresh = root / "fresh"
            subprocess.run(["git", "init", str(fresh)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(fresh), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(fresh), "config", "user.name", "Tester"], check=True)
            (fresh / "a.txt").write_text("other\n")
            subprocess.run(["git", "-C", str(fresh), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(fresh), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(fresh), "branch", "-M", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(fresh), "remote", "add", "origin", str(bare)], check=True)
            wt = git_ops.prepare_worktree(
                str(fresh), "TCF-3", "dev", path=str(root / "wt")
            )
            self.assertEqual(wt["base_commit"], latest)
            self.assertEqual(wt["branch"], "fault/TCF-3")
            self.assertFalse(
                subprocess.run(
                    ["git", "-C", str(fresh), "rev-parse", "--verify", "refs/heads/dev"],
                    capture_output=True, text=True,
                ).returncode == 0
            )

    def test_prepare_worktree_fetch_failure_does_not_fallback_to_local(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "base"
            subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
            (repo / "a.txt").write_text("base\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "branch", "-M", "dev"], check=True, capture_output=True)
            with self.assertRaisesRegex(RuntimeError, "拉取远端基线失败"):
                git_ops.prepare_worktree(str(repo), "TCF-4", "dev", path=str(root / "wt"))
            self.assertFalse((root / "wt").exists())


if __name__ == "__main__":
    unittest.main()
