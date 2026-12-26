# 通用「计划—调度—执行」流程 v6（task_v6.wf）的入口：流程文件里没有任何任务领域的东西，领域（卡、检查命令、说明字段、记录目录）全在这里传。
# 流程见 task_v6.wf 开头；v4 / v5 的入口不动（在跑的流程照旧），新运行用这个。
# 启动：workflow.start(workflow_demo, entry=run_task_v6.zs, mode=auto, vars={"content": "...", "project": "rig", "budget": "..."})
# 参数：content? project? exp_root? budget? planner? dispatcher? subplanner? executor? acceptor? senior? final? scribe? check_cmd? records_dir? plan_fmt? next_fmt? step_fmt? spend_fmt? ledger_fmt? accept_fmt? note_fmt?
# planner（规划、收尾）/ dispatcher（一级调度）/ subplanner（二级调度）/ executor（默认执行卡，调度没指定 step.agent 时用）/
#   acceptor（验收、子目标验收）/ senior（升档验收、卡住裁决）/ final（整体验收）/ scribe（写报告）：换卡用，默认是现在实验那套卡
#   （EXP_PLANNER / EXP_DISPATCHER / EXP_PLANNER / EXP_ENGINEER / ACCEPTOR / ACCEPTOR_SENIOR / ACCEPTOR / SCRIBE）。
#   整体验收默认用 ACCEPTOR（sol）：ACCEPTOR_SENIOR（astra）额度开销大，只留给升档验收和卡住裁决。
# check_cmd：执行后检查（和抽查依据）用的命令表命令名，默认「无」不检查；流程用「指令 {check_cmd} …」跑它，命令要在命令表里放行 workflow。
# 执行卡的说明固定取格式 step_fmt 里的 summary 字段；机器人步骤不要求说明（有 data.说明 就记下）。
# records_dir：每件子任务的记录文件目录（要在 work/ 下），默认 work/{project}/records，文件是 <records_dir>/<运行记录名>/<步号>.json。
# exp_root：目录的上一层（绝对路径，测试用）；dir = {exp_root}/{project}。
# 格式名由这里传给流程（流程里写 格式 {plan_fmt} 等）：默认 exp_plan / task_next / exp_step / exp_spend_v4 / exp_ledger / accept_check / record_note，
#   格式文件都在 workflow_demo/formats/ 下；只有 task_next 是 v6 专用（调度的下一步，含 step.commands），其余沿用实验流程的格式
#   （花钱确认必须是 exp_spend_v4：exprun 的 confirm 只认它）。测试用的最小格式见 tests/tools/test_wf_task_v6.py 的 TASK_FORMATS。
用包 workflow
设 content = {content 或 读 README，按里面写的下一步规划并做一轮}
设 project = {project 或 rig}
设 exp_root = {exp_root 或 }
如果 {exp_root} 为空
    设 exp_root = {仓库根}/workflow_demo/work
结束
设 dir = {exp_root}/{project}
设 budget = {budget 或 本机和免费额度优先；花钱的步骤每步先问人}
设 planner = {planner 或 EXP_PLANNER}
设 dispatcher = {dispatcher 或 EXP_DISPATCHER}
设 subplanner = {subplanner 或 EXP_PLANNER}
设 executor = {executor 或 EXP_ENGINEER}
设 acceptor = {acceptor 或 ACCEPTOR}
设 senior = {senior 或 ACCEPTOR_SENIOR}
设 final = {final 或 ACCEPTOR}
设 scribe = {scribe 或 SCRIBE}
设 check_cmd = {check_cmd 或 无}
设 plan_fmt = {plan_fmt 或 exp_plan}
设 next_fmt = {next_fmt 或 task_next}
设 step_fmt = {step_fmt 或 exp_step}
设 spend_fmt = {spend_fmt 或 exp_spend_v4}
设 ledger_fmt = {ledger_fmt 或 exp_ledger}
设 accept_fmt = {accept_fmt 或 accept_check}
设 note_fmt = {note_fmt 或 record_note}
设 records_dir = {records_dir 或 无}
如果 {records_dir} == 无
    设 records_dir = work/{project}/records
结束
编排执行 task_v6.wf
打印 {workflow_trace}
