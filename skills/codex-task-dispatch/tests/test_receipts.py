"""Strict JSON decoding for CodeFuse worker and audit receipts."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cfuse


class ReceiptTests(unittest.TestCase):
    def test_only_one_outer_fence_is_allowed(self):
        job=dict(角色="worker")
        raw=json.dumps(dict(状态="完成",结论="已核实",证据=["记录一","记录二"],风险=[]),indent=2)
        fence="```json\n"+raw+"\n```"
        for value in (fence, fence.replace("json",""), fence.replace("\n","\r\n")):
            self.assertEqual(cfuse.decode(job,value),cfuse.decode(job,raw))
        with_meta=json.dumps(dict(状态="完成",结论="已核实",证据=["记录一","记录二"],风险=[],
                                  已用工具数=10,输出预算="接近上限，已提前收尾"))
        self.assertEqual(cfuse.decode(job,with_meta),cfuse.decode(job,raw))
        for value in ("正文"+fence,fence+"\n正文",fence+"\n"+fence,"```\n"+fence+"\n```",
                      fence.replace("json","python"),fence.replace("{", '{"状态":"完成",'),
                      fence.replace('[]','false'),
                      json.dumps(dict(状态="完成",结论="已核实",证据=["记录一"],风线=[])),
                      json.dumps(dict(状态="完成",结论="已核实",额外=True))):
            with self.subTest(raw=value),self.assertRaises(ValueError):
                cfuse.decode(job,value)

    def test_required_evidence_for_completion_and_audit(self):
        self.assertEqual(cfuse.decode(dict(角色="worker"),json.dumps(dict(状态="受阻",结论="受阻",证据="无",风险=[])))["证据"],"无")
        self.assertEqual(cfuse.decode(dict(角色="audit"),json.dumps(dict(状态="通过",结论="核验通过",证据=["a.py"],风险=[])))["决定"],"通过")
        for role,state in (("worker","完成"),("worker","阶段完成"),("audit","通过"),("audit","阶段通过")):
            with self.subTest(role=role,state=state),self.assertRaises(ValueError):
                cfuse.decode(dict(角色=role),json.dumps(dict(状态=state,结论="缺证",证据="无",风险=[])))
