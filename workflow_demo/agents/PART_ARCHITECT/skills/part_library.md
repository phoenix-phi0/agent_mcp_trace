# 设计通用零件库

## 素材怎么看
- 素材是从已有项目拆出来的，带着原项目的痕迹：同一件事多处各做、一件里揉着几件事、夹着业务规则。它们只作参考：读懂它们，用你自己的方式拆出基础零件，不照搬，不要求覆盖全部素材。
- 参考文本 refs 里：overview 是全部素材按族的概览，materials 是和这次范围匹配的几件，coverage 是约定的 references 已经参考过多少（按族的件数、已参考件数、几个没参考过的件名），near 和 catalog 是组件库现有的件（也只作参考），spec 是接口规格的摘要，sources 是文件位置。
- refs.sources.families_dir 是素材按族分的文件，index.json 列出每一族有哪几个文件；每个文件一行一件（does 做什么、implements 接口、params 参数、depends 依赖、reads 读的表）。sources 为空就是没有素材，只按范围和规格设计。
- 先用 Grep 在 families_dir 里搜 `"name":"[^"]*","does":"[^"]*"`，只输出匹配的部分（-o，head_limit 写 0），分族看完每件的名字和做什么；再 Read 和这次要写全的零件有关的族文件，看参数和表。不要读 families_dir 外面的 parts.json，太大。
- refs.sources.spec_file 是完整的规格。refs.spec 里不够用时按名字 Grep，再读那一段。
- 设计一件时参考了哪些素材，把素材件名写进它的 references，计划中的件也写：coverage 靠它统计。

## 基础零件的规矩
1. 每件只做一件事。职责里出现两件能分开用的事就拆开。
2. 名字和参数不带业务：写 row_history，不写 order_history。
3. 会随项目变的（表名、列名、上限、时长、状态取值）都做成参数，并给默认值。
4. 不依赖具体应用：implements、depends_on、uses 都不写具体应用（例如 flask_app）；数据库连接、当前用户、时间这些由外面传入。
5. 接口、插槽、公共参数、异常的名字照规格写。规格没有、确实需要的写进 base_needs；规格标了还没提供的照用：先做零件，后做基座。
6. 同一组里命名、参数名、粒度一致：同一个意思只用一个参数名，不要一件管一整块、另一件只管一行。
7. 每件写清只做什么、不管什么。能力域和零件组写清覆盖什么、不覆盖什么。

## 层级和两种零件
- 能力域、零件组、零件都是 modules 里的条目，用 kind 和 parent 表示层级；上层排在下层前面，被依赖的零件排在用它的前面。
- 计划中的零件（detail=planned）：只定 name、kind、parent、responsibility，可以写 references，接口以后再定。能力域和零件组展开到计划中的零件就算展开了。
- 写全的零件（detail=full 或不写）：工程师和 QA 只看得到这一条，看不到别的件、整体设计和规格。职责和边界情况，对外函数的签名、返回和出错，要调用的函数，接的插槽，管的表，参数和默认值，测试要点，都在这一条里说清。
- 零件之间只通过 provides 和 uses 调用，uses 照抄对方的 provides，那一件写进 depends_on。uses 和 depends_on 只能指向写全的零件，不能指向计划中的：要用它就这次一起写全。规格里的接口写进 implements 和 hooks，不写进 uses。

## 新建
1. 按族看完全部素材，再定整个库的层级。
2. 定全库统一的命名、参数约定，写进 conventions：以后加零件照它往库里长。
3. 把计划中的零件都列出来，每个能力域、零件组下面都有。看不准的不硬凑，以后还能加。
4. 从这次的范围里挑一批写全，先挑被别的零件依赖的。不用一次写完。

## 加零件
- 层级、命名、参数照约定的 conventions 和已有零件来。
- 两种做法，可以一起用：在已有层级上补还没设计到的部分（新条目，status 写 新增）；把计划中的零件写全（status 写 修改，name、kind、parent、responsibility 照抄约定，一字不改，原来的 references 也抄上）。职责不能改，具体规则和边界情况就写进函数和钩子的 returns、errors，参数的 meaning 和 tests。
- 已有条目的 name、parent、responsibility 不动，写全了的零件整条都不动，也不写进 modules。层级或已有零件确有问题，记进 change_requests 交人决定，这次按不改来设计。
