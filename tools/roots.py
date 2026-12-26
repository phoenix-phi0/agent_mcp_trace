"""仓库根与几个可配置的外部目录。写进 cmd_table.json、角色卡里的 ${AGENT_MCP_*} 占位在这里展开。

AGENT_MCP_ROOT       仓库根，默认由本文件位置推出
AGENT_MCP_WORKROOT   指令可读写范围的上层目录（也找 colab_cli/ 等外部工具），默认 = 仓库根
AGENT_MCP_PW_PYTHON  装了 playwright 的解释器（前端检查指令用），默认 = 仓库根的 .venv
"""
import os
from pathlib import Path

ROOT = Path(os.environ.get("AGENT_MCP_ROOT") or Path(__file__).resolve().parents[1]).resolve()


def expand(text):
    values = {"AGENT_MCP_ROOT": str(ROOT),
              "AGENT_MCP_WORKROOT": os.environ.get("AGENT_MCP_WORKROOT") or str(ROOT),
              "AGENT_MCP_PW_PYTHON": os.environ.get("AGENT_MCP_PW_PYTHON") or str(ROOT / ".venv/bin/python")}
    for key, value in values.items():
        text = text.replace("${%s}" % key, value)
    return text
