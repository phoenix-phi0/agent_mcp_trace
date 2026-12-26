# 零件设计流程（part_design_workflow.wf）的加零件入口：给已有的一套零件加零件：设计新增的件，或把约定里计划中的件（detail=planned）写全，别的已有条目不改；跑完接进约定。
# 这里不做零件。顺序：新建先 run_part_new.zs 再 run_part_make.zs，加零件先 run_part_add.zs 再 run_part_make.zs。
# run_part_make.zs 只做最近一次设计的件：上一次设计的件先做完，再来加零件。
# 项目里要有 CONTRACT.json（run_part_new.zs 或上一次加零件写的）；确实要改已有件的，流程记进 contract_notes 交人决定。
# 设 x = 值 的值里不能有空格（严格模式会把第一个词当动词）。想在评审会上发言就在 review_attendees 里加 HUMAN。
# 启动：workflow.start(workflow_demo, entry=run_part_add.zs, mode=auto, vars={"content": "要加什么零件", "project": "parts1"})
# 参数：project content? spec? complib? materials? goal? review_attendees? moderator? part_architect?
# content 不写，架构师就参考素材统计（还有哪些素材没参考过）自己挑下一块。materials 是素材目录，part_architect 是设计零件的卡，同 run_part_new.zs。
# 上面这些参数启动时可以用 vars 传；不传就用下面「或」后面的默认值。
用包 workflow
如果 {content 或} 为空
    设 content = 没有写范围
结束
如果 {project 或} 为空
    终止 失败 没有写project：给work下的哪个项目加零件
结束
设 spec = {spec 或 work/component_decomp3/findings/interface_spec.json}
设 complib = {complib 或 work/complib_v2/components}
设 materials = {materials 或 work/component_decomp3/findings/normalized}
设 goal = {goal 或 只做零件，不做基座和装配；不要部署脚本}
设 review_attendees = {review_attendees 或 DISCUSS_FABLE,REVIEWER_GPT,REVIEWER_GEMINI}
设 plan_format = part_plan
设 contract = 读约定 work/{project}/CONTRACT.json
如果 {contract.architecture 或} 为空
    终止 失败 work/{project}/CONTRACT.json不存在：先用run_part_new.zs设计一套零件，再加零件
结束
设 base = {contract.architecture}
设 contract_notes = {contract.contract_notes}
编排执行 part_design_workflow.wf
# 新增的条目接进约定，写全的件换掉原来计划中的那一条，裁决换成这次流程结束时的（原有的 + 这次新加的）；别的已有条目原样保留
合并约定 work/{project}/CONTRACT.json plan contract_notes 零件流程加零件
如果 {plan.change_requests 或} 不为空
    打印 有要改已有零件的请求等人决定，见work/{project}/CHANGE_REQUESTS.json（contract_notes里按零件名也记了）
结束
打印 {workflow_trace}
