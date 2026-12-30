"""Deployment paths, CLI surface and operator documentation."""
import os
from pathlib import Path
import re
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import refresh

class DeploymentTests(unittest.TestCase):
    def test_only_core_modules(self):
        core={"agy","store","board","cfuse","cfuse_worker","worker_budget","subagent","notify","observe","refresh"}
        self.assertEqual({p.name for p in SCRIPTS.iterdir() if p.name!="__pycache__"},{name+".py" for name in core})
        self.assertTrue(os.access(SCRIPTS/"refresh.py",os.X_OK))
        for path in SCRIPTS.rglob("*.py"):
            self.assertNotRegex(path.read_text(),r"legacy_compat|local_checks|TB1|TA1",path.name)

    def test_command_surface(self):
        commands="""boot running worker audit resolve submit add update cancel abort-round reopen
                    plan project brief find history check lead codex agy prompt batch refresh""".split()
        parser=refresh.command_parser()
        self.assertEqual(set(refresh.COMMANDS),set(commands))
        for cmd in commands:
            self.assertEqual(parser.parse_args([cmd]).action,cmd)
        for cmd in "role show list note archive review bind take inbox spec contexts capture evidence usage exception autoroute".split():
            with self.assertRaises(ValueError):
                parser.parse_args([cmd])
        for old,replacement in (("role","boot"),("show","brief"),("list","find"),("note","update"),("archive","cancel")):
            self.assertIn(replacement,refresh.cli_error([old],ValueError("invalid choice")))
        common=set("工作区 标准 本轮 范围 输入 执行级别 本轮类型 推理强度 复用 核对依据".split())
        self.assertEqual(refresh.cfuse.FIELDS,dict(worker=common|{"外发","验收策略","参考任务"},
                                                  audit=common|{"轮次","上次验收"}))
        sub_common=set("工作区 标准 本轮 范围 输入 执行级别 本轮类型 复用 核对依据".split())
        self.assertEqual(refresh.subagent.FIELDS,dict(worker=sub_common|{"验收策略","参考任务"},
                                                      audit=sub_common|{"轮次","上次验收"}))
        self.assertNotIn("capture", parser.format_help())
        self.assertIn("原因、轮次", refresh.cli_error(["abort-round"], ValueError("缺参数")))
        for command in ("worker", "audit"):
            message = refresh.cli_error([command],ValueError("缺参数"))
            for field in ("清单", "缺口", "条件", "预派验收", "交付模式", "承接测试", "local-checks"):
                self.assertNotIn(field,message)
            for field in ("本轮", "范围", "输入", "执行级别", "复用"):
                self.assertIn(field,message)

    def test_documented_commands_and_dispatch_fields(self):
        index=(ROOT/"SKILL.md").read_text().split("## 命令索引")[1]
        columns=re.findall(r"^\| [^|]+ \| ([^|]+) \|",index,re.M)
        self.assertCountEqual(re.findall(r"`([\w-]+)`"," ".join(columns)),refresh.COMMANDS)
        guide=(ROOT/"references/worker-dispatch.md").read_text()
        for action,fields in refresh.subagent.FIELDS.items():
            row=re.search(rf"^\| `{action}` \| `([^`]+)` \|$",guide,re.M)
            self.assertIsNotNone(row, action)
            self.assertCountEqual(row[1].split(),fields)
        for doc in (ROOT/"SKILL.md", *(ROOT/"references").glob("*.md")):
            self.assertNotRegex(doc.read_text(),r"legacy_compat|local_checks|TB1|TA1|验收表|旧单|exception")
        for path in (ROOT/"SKILL.md", *(ROOT/"agents").glob("*"), *(ROOT/"references").glob("*.md"), *(SCRIPTS).glob("*.py")):
            if path.is_file():
                username = Path.home().name
                if username and username not in ("root", "user", "test"):
                    self.assertNotRegex(path.read_text(), rf"\b{re.escape(username)}\b", path.name)
                self.assertNotRegex(path.read_text(), r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", path.name)

    def test_skill_links_and_anchors(self):
        for doc in (ROOT/"SKILL.md", *(ROOT/"references").glob("*.md")):
            for link in re.findall(r"\]\(([^)]+)\)",doc.read_text()):
                path,_,anchor=link.partition("#")
                target=(doc.parent/path).resolve() if path else doc
                self.assertTrue(target.is_relative_to(ROOT) and target.is_file(),link)
                if anchor:
                    self.assertIn(anchor,re.findall(r"^#+ (.+)$",target.read_text(),re.M))
