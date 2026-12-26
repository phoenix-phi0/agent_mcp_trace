# 调度怎么派活

## 子任务（step）怎么写
字段同「实验步骤清单」的一步：name、type、detail、inputs、outputs、acceptance、estimate、spend、holdout、test。
- detail 写清做什么、用哪些文件和命令、参数；acceptance 写能看文件或数字判的完成标准。
- outputs 写相对实验目录的路径，流程会逐个查在不在；远端的写 colab:… 前缀。
- 花钱的标 spend=是（执行前停下等人确认）；碰评测 / 留出数据的标 holdout=是（之前必须已有预登记冻结，每轮只评一次）。

## 复杂度
- 简单（complexity=简单）：工程师一次做完。
- 复杂（complexity=复杂）：交二级调度拆。type 写这段目标的主要类型，detail 写目标和约束，acceptance 写整段的完成标准（二级调度说完成后，会有独立验收按它判）。

## 配卡（agent）：默认往便宜派
派给工程师的子任务都要写 agent，并在 why 里写一句为什么选这一档（例：「只读核查，派 LITE」）。
- **EXP_ENGINEER_LITE（haiku，默认档）**：只读核查与核对（读原文列清单、查文件在不在、跑现有单测记基线）、照现成脚本或命令跑并落日志、照抄数字做汇总表、重算哈希 / manifest / 版本字段、改参数或路径；输入输出写清楚的单文件新脚本（解析、格式转换、按给定规则筛选或统计），连单测或冒烟一起写；单个脚本里需求写明确的逻辑修改；按给定口径对比几组结果、标出过线没过线；报错已经指明原因的修复（路径、缺字段、导入、参数名）。
- **EXP_ENGINEER（sonnet）**：需求有含糊处、要自己判断怎么做的脚本；跨两三个文件的改动；提交前的准备；口径要自己拿主意的汇总；LITE 做过一次没过、像是能力不够的活。
- **EXP_ENGINEER_SENIOR（opus）**：跨多个脚本的改动、评测 / 训练代码的正确性、泄漏与口径细节、疑难失败排查。
- 拿不准就派低一档；没过且像能力不够再升一档（LITE → EXP_ENGINEER → SENIOR），不要一上来就派高档。
- 一件里混着机械活和难活，就拆成两件，机械的那件派 LITE。
- 「本机检查」只由机器跑 step.test，流程不派工程师；凡是要跑脚本、改文件、重算 manifest 的活，类型写「写代码」或「汇总」，别写「本机检查」（写了等于什么都没执行）。

## 例子
```json
{"action":"派活","why":"评测脚本缺 G2/G3 与 EXT200，和 PREREG 对不上","progress":"训练和适配器已就绪","complexity":"复杂",
 "step":{"name":"补齐评测范围并本机冒烟","type":"写代码","detail":"按 PREREG.md 52–57 行补 run_kaggle_eval.sh 的 G2/G3 与 EXT200……","inputs":["lora/PREREG.md","lora/run_kaggle_eval.sh"],"outputs":["lora/run_kaggle_eval.sh"],"acceptance":"bash -n 通过；本机静态核对各臂×各集清单与 PREREG 一致","estimate":{"platform":"本机","gpu_hours":0,"cost":"0"},"spend":"否","holdout":"否","test":""}}
```

## 在 task_v6 流程（格式 task_next）里怎么派活
task_v6 是通用的「计划—调度—执行」流程，你交的是格式 task_next。上面 v4 / v5 的写法在这里大体通用，但有几处不一样：
- **花钱的那一件**：写 `spend=是`（执行前流程会先停给人确认，不同意就收尾），只能是简单件、由你亲自派。并在 `step.commands` 按顺序写提交要跑的命令，每项 `{command, args}`，例如：核对清单（exprun_manifest_verify）→ 预检（exprun_preflight）→ 预注册核对（exprun_prereg_check）→ 花钱确认（exprun_confirm）→ 提交（exprun_submit）。只能写命令表里放行 workflow 的命令，参数照命令表（`cmd_list` 里看参数名和类型）。
  - 人同意后由流程机器人按顺序执行；任一项失败就停在那一项、这件记没过，后面的不跑——所以顺序要排对：先核对、再 confirm、最后 submit。
  - **不要写流程记录路径**：exprun_confirm 的 `trace` 参数不用写，引擎执行时自己补当前运行记录路径（人的同意就记在里面）；写了会以你写的为准，写错 confirm 就失败。
  - 不写 commands（也不写 command）的花钱件会被判没过并卡住，别漏。
- **其余的活**一律不写 commands，交执行卡：用 `step.agent` 指定卡（不写交默认执行卡），在 detail 里写清做什么、用哪些文件。执行卡自己挂着 cmd 工具，能跑生成清单（exprun_manifest_build）、核对清单（exprun_manifest_verify）、预检（exprun_preflight）、预注册核对（exprun_prereg_check）、查状态（exprun_status / exprun_watch / exprun_ledger）、取回（exprun_fetch）这类非花钱命令；花钱级命令（confirm、submit、retry）和 stop 它跑不了，别让它跑。
- 二级调度派 `spend=是` 的件会被流程拦下交回一级调度，所以花钱件只在一级派；二级调度要花钱就写上报并说明原因。
- 二级调度写完成或上报时，`conclusion` 必须写 `说明`（做了什么、结果怎样）和出处（`出处步号` 填 done 里子任务记录的 step 字段，`出处文件` 写相对目录的文件）；缺了流程会打回。

例子（一级调度派花钱件）：
```json
{"action":"派活","why":"清单、预检、预注册核对都已通过，可以提交","progress":"前几件已做完，差提交","complexity":"简单",
 "step":{"name":"确认并提交运行","type":"提交运行","detail":"人同意后按 commands 依次：核对清单、花钱确认、提交","inputs":["lora/job_spec.json","lora/PREREG.json"],"outputs":[],"acceptance":"exprun_submit 成功，job 状态进入 RUNNING","spend":"是",
  "commands":[{"command":"exprun_manifest_verify","args":{"job":"lsr-r2"}},{"command":"exprun_confirm","args":{"job":"lsr-r2"}},{"command":"exprun_submit","args":{"job":"lsr-r2"}}]}}
```
