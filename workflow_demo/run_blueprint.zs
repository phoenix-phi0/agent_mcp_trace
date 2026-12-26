# 参数：content? project? blueprint? stack? goal?
# 可覆盖组件库路径 complib、generator_root、slots。
用包 workflow
用包 text
设 content = {content 或 做一个带登录的待办事项网站}
设 stack = {stack 或 Python3+Flask+SQLite+pytest}
设 goal = {goal 或 遵循蓝图的锁定层及专用件归属约定}
设 project = {project 或 blueprint_project}
设 blueprint = {blueprint 或}
设 complib = {complib 或 }
如果 {complib} 为空
    设 complib = {仓库根}/workflow_demo/work/complib_v2/components
结束
设 generator_root = {generator_root 或 }
如果 {generator_root} 为空
    设 generator_root = {仓库根}/workflow_demo/work/agent_mcp_pybase
结束
设 slots = {slots 或 }
如果 {slots} 为空
    设 slots = {仓库根}/workflow_demo/work/complib_v2/base/slots.py
结束
设 test_cmd = .venv/bin/python -m pytest -q
设 budget = 9
设 roles = ENGINEER_LITE,ENGINEER,ENGINEER_SENIOR,TEST_ENGINEER
编排执行 blueprint_workflow.wf
# 蓝图装配时的初始模块原样排在专用件前面，循环结束后再合并。
如果 {design.parts} 不为空
    设 combined = {assembled.data.architecture.modules}
    遍历 special_module 于 {arch.modules}
        设 combined = 列表加项 {combined} {special_module}
    结束
    设 arch.modules = {combined}
    存约定 work/{project}/CONTRACT.json arch contract_notes 蓝图流程
结束
打印 {workflow_trace}
