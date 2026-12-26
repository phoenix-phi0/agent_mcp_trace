# 零件制作流程（part_make_workflow.wf）的入口：照项目里已经定下的约定做零件，新建和加零件都用它。
# 顺序：新建先 run_part_new.zs 再 run_part_make.zs，加零件先 run_part_add.zs 再 run_part_make.zs。
# 要做哪些件看定稿 PLAN.json 的 make（最近一次设计写全的件，计划中的件不做）；已经留了零件包（parts/<件>/ecr_request.json）的件跳过，做到一半停了再跑一次就接着做。
# 约定的 architecture 不改，跑完只把这次新增的补充说明写回 contract_notes；spec 和 complib 要和设计时用的一样。
# 设 x = 值 的值里不能有空格（严格模式会把第一个词当动词）。
# 启动：workflow.start(workflow_demo, entry=run_part_make.zs, mode=auto, vars={"project": "parts1"})
# 参数：project spec? complib? engineer? part_qa?
# 上面这些参数启动时可以用 vars 传；不传就用下面「或」后面的默认值。
用包 workflow
如果 {project 或} 为空
    终止 失败 没有写project：做work下哪个项目的零件
结束
设 spec = {spec 或 work/component_decomp3/findings/interface_spec.json}
设 complib = {complib 或 work/complib_v2/components}
设 contract = 读约定 work/{project}/CONTRACT.json
如果 {contract.architecture 或} 为空
    终止 失败 work/{project}/CONTRACT.json不存在：先跑设计（新建用run_part_new.zs，加零件用run_part_add.zs），再做零件
结束
设 base = {contract.architecture}
设 contract_notes = {contract.contract_notes}
编排执行 part_make_workflow.wf
# architecture 原样写回，裁决换成这次流程结束时的（原有的 + 这次新加的）
存约定 work/{project}/CONTRACT.json contract.architecture contract_notes 零件流程制作
打印 {workflow_trace}
