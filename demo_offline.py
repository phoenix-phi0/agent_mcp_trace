"""离线跑通 workflow_demo/run.zs（设计 → 实现 → 验收）：不调任何模型，每步结果用测试里的预设剧本。

    .venv/bin/python demo_offline.py
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests/tools")]

from dsl.client import ScriptClient  # noqa: E402
from tools import workflow_ctl as wc  # noqa: E402
from wf_fixtures import REPLIES  # noqa: E402

client = ScriptClient(list(REPLIES))
client.offline = True
s = wc.start(ROOT / "workflow_demo", mode="auto", client=client)
print("状态：", s["status"])
for step in s["steps"]:
    print(f"  {step.get('step')}. {step.get('role')}: {step.get('status')}")
print("记录：", s["run"])
