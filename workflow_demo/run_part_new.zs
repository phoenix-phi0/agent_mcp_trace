# 零件设计流程（part_design_workflow.wf）的新建入口：自上而下设计一个通用零件库，定整个库的层级、列出计划中的件、写全第一批零件，跑完把约定写进项目的 CONTRACT.json，约定就定下了。
# 这里不做零件。顺序：新建先 run_part_new.zs 再 run_part_make.zs，加零件先 run_part_add.zs 再 run_part_make.zs。
# 以后要加零件用 run_part_add.zs，不用整套重新设计。每次新建换一个空的 project 目录。
# 设 x = 值 的值里不能有空格（严格模式会把第一个词当动词）。想在评审会上发言就在 review_attendees 里加 HUMAN。
# 启动：workflow.start(workflow_demo, entry=run_part_new.zs, mode=auto, vars={"content": "这次设计哪个范围", "project": "parts1"})
# 参数：content project spec? complib? materials? goal? review_attendees? moderator? part_architect?
# materials 是素材目录（从已有项目拆出来的零件，parts.json 和 families/index.json），只作参考；没有这个目录也能跑。
# part_architect 是设计零件的卡，默认 PART_ARCHITECT（只读，自己去素材目录里看素材）。
# 上面这些参数启动时可以用 vars 传；不传就用下面「或」后面的默认值。
用包 workflow
如果 {content 或} 为空
    终止 失败 没有写content：要做哪些零件
结束
如果 {project 或} 为空
    终止 失败 没有写project：产出放在work下的哪个目录
结束
设 spec = {spec 或 work/component_decomp3/findings/interface_spec.json}
设 complib = {complib 或 work/complib_v2/components}
设 materials = {materials 或 work/component_decomp3/findings/normalized}
设 goal = {goal 或 只做零件，不做基座和装配；不要部署脚本}
设 review_attendees = {review_attendees 或 DISCUSS_FABLE,REVIEWER_GPT,REVIEWER_GEMINI}
设 plan_format = part_architecture
编排执行 part_design_workflow.wf
存约定 work/{project}/CONTRACT.json plan contract_notes 零件流程新建
打印 {workflow_trace}
