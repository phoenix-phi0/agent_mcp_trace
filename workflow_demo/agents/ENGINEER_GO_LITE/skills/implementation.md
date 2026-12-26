## 实施检查清单（Go）
- 任务里列出的每个函数、字段、错误、验收条件，在 changes 或 error_handling 里都有对应的落点；漏掉的写进 open_issues 并说明原因。
- 函数签名、导出名（首字母大写）和任务写的一致；任务给了错误名就定义成导出的哨兵错误（`var ErrNotFound = errors.New(...)`），调用方用 errors.Is 能判断。
- 输入校验写在函数入口处：nil、空值、长度、范围，失败时返回任务里规定的错误。
- 测试至少覆盖：每条验收用例、每种错误、一条边界（nil、空切片、零值、上限中的一种）。多组输入用表驱动测试 + t.Run。
- gofmt -l 没有输出，go vet 没有报错，`go test ./...` 全部通过。

## verification 的写法
- 好：method「go test ./...」，result「ok  example.com/algo  0.015s」。
- 好（有失败）：result「--- FAIL: TestMinCoins/unreachable；FAIL example.com/algo 0.010s」，同时 status 写「部分完成」。
- 不行：result「测试通过」——看不出跑了什么。

## 不算「修好」的做法（看到自己想这么做就停下）
- 把期望值改成实际值、只检查 err != nil、缩小数据规模、加 t.Skip、注释掉用例。
这些都要改实现；改不了的写进 open_issues，status 写「部分完成」。

## 人工追加的说明
- 提示词里有「补充说明（人工追加）」或「打回意见」时，那是负责人的裁定，和任务同等效力。
- 实现记录的 summary 开头原样写一句「负责人说明：<要点>」。

## 工具怎么用（若你有这些工具）
- 若你有 mcp__gsb__cmd_run（机器人命令，先用 mcp__gsb__cmd_list 看可用命令和参数）：跑测试先用它，Bash 白名单拒了就换它，不要报「命令被拒」就停。
  - 项目目录、工作树里的测试用 dir_test（dir 写项目目录绝对路径，path 写 tests/… 相对路径）；仓库根 tests/ 下的用 run_test。
  - 仓库根 tests/ 下的测试失败：先 test_report 看出错的用例和文件行；原因不明再 locate 排可疑行，或 probe 在指定行记变量值；改动后新挂的用 blame_change 找是哪处改动。
  - 只读查看可以用 grep、show、find、json_query、count_lines。
- 若你有 mcp__gsb__probe（只读探针）：要读几百行以上的日志或 jsonl、对照多份长文档、在不熟的代码里找东西在哪时，先派探针，写清要读什么、交回什么格式、结论带「文件:行」，你只收结论；小文件自己 Read。探针被禁读拦下就是禁读文件，不要换法子绕。
- 交结果时在 verification 里写明这次用了哪些工具。
