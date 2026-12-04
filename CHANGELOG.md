# RuyiTuner 版本变更记录

## 1.0版本

- 1.0版本位于分支v1.0上；
- lib目录下只有一个libAutophase_21_1_8.so；它是在utils/common.py中去调用的，用来计算指令数的；
- utils下边有三个common.py、GA.py、PassSyner.py三个脚本文件；scripts目录下有train.py和run.py，这是这个工具的主要两个阶段执行的命令，它们会调用utils下边的三个脚本；
- train.py是为了寻找pass序列对，文件里的内容，主要是处理参数和写文件，核心的函数是syner.FindSynerPasses(output_file)，具体实现是位于utils/PassSyner.py中；
- run.py是使用遗传算法根据优化序列对，去做最终的优化，找到优化序列；核心函数LeverageSyner_GA_codesize()是在utils/GA.py中；
- 6.utils/common.py文件包含了公用工具函数get_inst_count、fix_loop_nesting和get_instrcount；get_inst_count函数中用到了lib目录下唯一的一个libAutophase_21_1_8.so；
- passes.txt中的pass序列是通过Opt print-passes选项输出之后，进行手工筛选了之后的内容。

## 1.x版本
- 1.x版本位于分支v1.x上，是基于1.0版本进行的后续开发；
- 1.x系列的所有版本，按照小小版本号来记录变更日志。

### 1.1版本变更
- datasets下的.ll测试文件，都是x86架构的，将它们移动到datasets/x86下；
- 目前的passes.txt中的pass序列为LLVM21.1.8版本的，将passes.txt改为passes_21.1.8.txt，删除里边一些无法识别的pass和对缩减代码体积无益的stub类pass；添加LLVM22.1.0版本的pass序列文件passes_22.1.0.txt；
- 增加了脚本gen_passlist.py，它可以根据所使用的LLVM版本生成passes_XXX.txt的脚本，这样使得ruyituner能被更多版本的LLVM来使用；经过测试，生成的pass列表更加完整和高效，会自动去除对代码体积无益的stub等pass；
- 使用脚本gen_passlist.py生成了针对LLVM 21.1.8的passes_2118-gen.txt和针对LLVM 22.1.0的passes_2210-gen.txt；
- 将所有passes_XXX.txt移动到新建目录passes_examples下；
- 更新utils/common.py，增加了异常和错误处理代码，还增加了libAutophase处理前的准备代码，去除了一些libAutophase无法识别的LLVM22引入的新语法；
- 根据上述变动，更新Readme文件；同时，更新Readme中一些与代码不符的内容；

### 1.2版本变更
- 指令计数不再依赖lib/libAutophase_21_1_8.so,改为直接使用opt对IR文本统计，移除了ctypes加载代码和LLVM22新语法的预处理代码，也不再要求GLIBC_2.38；这种方式解决了lib/libAutophase_21_1_8.so对LLVM版本限制较多的情况；
- gen_passlist.py的解析检查相应改为用opt重新解析输出IR，并剔除输出为空模块(0条指令)的pass；
- 增加了新的统计方式，使用opt instcount stats（-passes=instcount -stats，需LLVM_FORCE_ENABLE_STATS=ON构建）进行指令计数，并且优先使用这种方式，失败时自动回退文本统计；
- run.py/train.py的输出信息中新增一行展示当前使用的指令计数方式（opt-stats或text）；
- 更新Readme中`环境要求`部分的 `LLVM 工具链`的内容。

### 1.3版本变更
- 将gen_passlist.py的功能合并进scripts/train.py并删除原脚本，pass列表生成与训练由同一脚本完成；
- train.py的--passfile参数改为可选：提供时直接使用，不提供时自动生成与--llvm_tools_path匹配的pass列表后再训练（默认不写文件，除非指定--passlist_output）；
- 新增--gen_passlist_only参数：仅生成pass列表并退出，不进行训练（该模式下--dataset可不提供）；
- train.py的--output_dir参数改为可选：未指定时自动创建并使用项目根目录下的output目录，并输出提示信息（训练示例注释同步说明--output_dir可省略）；
- 新增pass列表生成相关参数：--passlist_output（指定生成文件路径）、--no_parse_check（跳过输出IR解析检查）、--keep_instrumentation（保留插桩类pass）、--extra_exclude（额外排除规则）；
- 新增ruyituner.py入口脚本，一次调用依次完成训练(train.py)与优化(run.py)两个阶段，支持--only_train/--only_run单独执行；
- 将utils工具模块移动到scripts目录下，并更新相关脚本中的路径引用；
- 训练阶段不再保存中间文件，空列表行的过滤在写入时直接完成，输出文件由3个减少为2个，并重新编号为Step1_FindSynerPairs.csv与Step2_EnumeratedPairs.csv；
- 更新Readme中`环境要求`部分对两种指令计数方式的描述：由"结果一致"改为"结果基本一致"（text与opt-stats在部分pass上计数存在细微差异，后续再排查）；
- 根据上述修改，更新Readme，包含合并`使用方法`部分的`准备阶段`与`训练阶段`，更新参数列表等内容。

### 1.4版本变更
- 新增RISC-V训练数据集datasets/riscv：使用面向RISC-V的交叉clang从C++源码生成10个.ll文件（clang++ -O0 -S -emit-llvm --target=riscv64-unknown-linux-gnu），覆盖整数运算/数组/矩阵/字符串switch/位操作/双精度浮点/结构体/排序查找/递归等类别，每个文件含main+scanf/printf I/O与多个C++修饰名函数，并内嵌riscv64的target triple与datalayout，风格与datasets/x86一致；
- 数据集生成的clang命令使用`-Xclang -disable-O0-optnone`，避免-O0默认的optnone/noinline属性导致opt跳过所有pass（表现为单pass指令数不减少、训练找不到协同对）；
- 修复utils/common.py中-Oz评分分支的目标参数问题：原--target=...是clang的参数，LLVM 21.x/22.x各build目录下的opt均不支持（实测均只接受-mtriple），导致--isriscv时-Oz评分静默回退为原始IR计数；该分支现不再附加任何目标参数，目标架构由IR内嵌的target triple决定；
- 移除--isriscv参数：ruyituner.py/train.py/run.py删除该命令行参数，utils/common.py、utils/GA.py、utils/PassSyner.py删除参数定义与透传，架构信息由每个.ll文件自身的内嵌target triple决定，天然支持RISC-V、x86及混合架构数据集；
- utils/GA.py新增防御处理：协同对列表为空时直接返回空路径与0分，避免GA在空协同对图上崩溃（IndexError）；
- train.py的pass列表生成默认剔除module(internalize)：opt独立运行该pass时会连同main一起internalize，随后清理类pass会清空整个模块，导致GA得分虚高为1.0（假胜利）；已在生成pass列表时默认排除，无需再手动加--extra_exclude；
- utils/common.py中opt执行失败的逐条报错([opt failed])默认静默输出，避免优化阶段大量pass组合崩溃信息淹没整体输出；设置环境变量`RUYITUNER_SHOW_OPT_FAILURES=1`可重新开启以便排查；
- scripts/run.py中0分文件的输出信息补充空行，避免与下一个文件的优化结果混排；
- 根据上述修改，更新Readme中对应参数说明。

### 1.5版本变更
- 新增--opt-level参数（ruyituner.py/run.py，默认Oz）：GA基线评分原来写死-Oz，现可由O0/O1/O2/O3/Os/Oz控制；utils/common.py的优化等级分支相应泛化，同时支持-Ox与default<Ox>两种写法；
- 将Readme中的版本变更记录拆分为独立的CHANGELOG.md，并按独立文件重新分级标题层级；Readme的版本章节改为指向CHANGELOG.md的链接，并注明新增条目追加到最新版本段；
- Readme细节更新：精简标题tagline；项目结构树修正（README.md改为Readme.md、去除根目录不存在的passes_XXX.txt条目、新增CHANGELOG.md）；训练示例的passfile路径改为passes_examples/passes_2210-gen.txt；环境要求补充pandas安装命令与RUYITUNER_SHOW_OPT_FAILURES环境变量说明；--num_workers描述改为"并行工作线程数"；项目简介按主题拆分段落并加粗关键词；增加参考文献，添加引用论文；
- Readme新增"注意事项"小节：小数据集上-Os/-Oz基线可能相同需更大真实程序、.ll文件需内嵌target triple且不带optnone（否则opt跳过pass）、RISC-V数据集需搭配面向RISC-V的交叉编译工具链opt；
- 使用方法补充细节说明：训练阶段补充协同对的发现过程（单Pass筛选+两两配对）、优化阶段补充GA算法简介/整体优化过程/评分标准与真实输出示例；
- 新增架构一致性校验：utils/common.py中check_dataset_arch_matches_opt在训练/优化前校验数据集.ll文件内嵌target triple的架构与opt默认目标架构一致（train.py/run.py均已接入），防止用x86目标架构的opt处理riscv数据（反之亦然）；文件缺失triple或架构不匹配时直接报错退出；
- Readme整体介绍改为突出Pass协同效应分析：标题tagline、项目简介与工作流程以协同效应为定位，遗传算法保留为搜索方法的描述（基于遗传算法搜索最优Pass序列），优化阶段对遗传算法的描述保持不变；
- 项目简介的使用方式中补充输入输出说明，并添加指向使用说明的跳转链接；
- scripts/run.py中0分文件的输出改为与正分文件相同的格式（统一输出Path/Score/Mean三行，0分时Path输出为空；Mean仍只统计正分文件、正分文件为空时记0.0；此前0分文件仅打印一行提示）；
- train.py生成pass列表时，被剔除pass的具体清单与原因默认不打印（仅输出剔除数量），设置环境变量`RUYITUNER_SHOW_EXCLUDED_PASSES=1`可恢复逐条输出；Readme`环境要求`同步补充该环境变量说明；

### 1.6版本变更
- 新增 `--count_mode` 参数（可选，默认auto）：控制训练/优化阶段的代码大小统计口径，支持 auto/opt-stats/text/obj-size 四种取值；参数已从 ruyituner.py 一路穿透到 train.py、run.py、utils/GA.py、utils/PassSyner.py 与 utils/common.py（GA评分与协同对发现统一受控）；
- utils/common.py 新增 `get_object_size` 函数：调用 `llc -filetype=obj` 把 IR 编译为 .o 目标文件，再用 llvm-size 解析并返回其中 .text 段的字节大小（不含符号表/重定位等 ELF 结构开销；临时目录存放、用后清理；llc/llvm-size 缺失或失败返回 None）；
- `get_inst_count` 新增 `count_mode` 参数开关：'obj-size' 方式即调用 `get_object_size` 返回 .o 字节大小；显式指定 opt-stats/obj-size 而不可用时抛 RuntimeError 快速失败，auto 保持原有 opt-stats→text 回退逻辑；
- `get_inst_count_method` 同步支持 count_mode，train.py/run.py 启动时展示的计数方式与实际口径一致；
- `--count_mode obj-size` 统计 .o 文件的 .text 段字节大小，要求工具链同时包含 opt、llc 与 llvm-size；Readme 补充该参数说明、四种计数方式的用法与示例；
- train.py 的 pass 列表生成默认剔除 pseudo-probe 类插桩 pass：其输出在 RISC-V 上 llc -filetype=obj 无法汇编（.sleb128 expression is not absolute），会使 obj-size 口径的训练中断；
- obj-size 口径下个别 IR 编译失败（llc/llvm-size 返回非 0 或解析失败）不再中断整个流程：与 opt 崩溃的处理一致，回退统计原始 IR（该序列视为无收益）；工具链本身缺失时仍直接报错快速失败；
- run.py 的优化结果输出改为百分数并保留两位小数：Score 更名为英文表述 Code Size Reduction Rate，Mean 更名为 Mean Reduction Rate；Readme 输出示例同步更新；
- GA 仅在最终输出时加非负约束：最优个体得分为负时返回空路径与 0 分（负的缩减率与比 -Oz 还差的路径没有意义）；适应度计算与选择过程保持不变；
- 曾尝试并放弃"失败回退按 Oz 基线计分 + 选择时非负约束"方案：失败个体得 0 分后在选择阶段反超负分个体、抢占前 10% 父代名额，种群被失败路径污染，导致 datasets/riscv/1_08.ll 的缩减率从 7.47% 降为 0%，故回退该方案，仅保留输出时的非负约束；
- utils/GA.py 的基线变量由 Oz 重命名为 baseline_count：原变量名与优化等级 Oz 重复易混淆，该变量实际含义是采用用户指定的 opt_level 优化后的指令数/代码大小；
- 平均缩减率的计算改为按所有文件的基线大小与优化后大小加权汇总：整体平均缩减率 = (Σ基线 − Σ优化后) / Σ基线；缩减率为 0 的文件同样计入分母，会拉低整体平均缩减率（原实现只对正分文件求平均，0 分文件不影响平均分）；GA 返回值相应扩展为 (最优路径, 得分, 基线大小, 优化后大小)；
- GA 返回的优化后大小增加不变量约束：得分为 0（含浮点误差下的微小负值）时优化后大小与基线一致，保证不反超基线，平均缩减率不会被边界情况拉负；
- Readme 的评分标准重写：弃用"得分"表述，统一使用 Code Size Reduction Rate 与 Mean Reduction Rate，并补充 Mean Reduction Rate 的加权汇总公式与 0 缩减文件计入分母的说明；
- 新增7个x86架构测试用例datasets/x86/1_27.ll~1_33.ll：风格与已有数据集一致（x86_64 target triple与datalayout、clang 21.1.8的TBAA/循环元数据、main+scanf/printf I/O），内容相对更复杂，覆盖矩阵转置（二维数组GEP、嵌套循环）、斐波那契求和（递归+迭代双函数、奇偶分支）、GCD/LCM（多函数、while辗转相除）、埃氏筛（三层循环、bool数组）、快速幂（while+位运算、i64乘法与截断）、矩阵乘法（三个二维数组、三层嵌套循环）、数位处理（switch跳转表、多case合并）等类别；上述7个测试用例均通过llvm-as解析、opt -passes=verify校验与clang -c -O2代码生成验证；

### 1.7版本变更
- datasets/x86目录结构调整：原先平铺在datasets/x86下的12个.ll测试用例（1_17、1_18、1_24~1_33）整体移动到子目录datasets/x86/1_x_ll/，文件名保持不变，为后续c源码类数据集与.ll数据集并存做准备；
- 新增C源码数据集datasets/x86/c_files/csibe-v2.1.1：引入CSiBE v2.1.1基准测试套件源码（共3586个文件，其中.c/.h文件3171个，其余为Makefile/脚本/文档/图片等），包含bzip2-1.0.2、cg_compiler_opensrc、jpeg-6b、libpng-1.2.5、zlib-1.1.4、linux-2.4.23-pre3-testplatform等19个benchmark，为后续--input_type c的处理路径准备数据；
- ruyituner.py新增--input_type必选参数（choices: ll/c）：ll走原有训练+GA优化路径；c类型先用clang（优先--llvm_tools_path下的clang，回退系统PATH）以`-O0 -S -emit-llvm -Xclang -disable-O0-optnone`把数据集目录下所有.c文件编译为.ll（保持相对目录结构、多线程并行编译；编译失败的.c文件告警跳过，全部失败则报错退出），生成的.ll放入临时IR缓存目录（tempfile.mkdtemp）并作为--dataset传给后续训练与优化，流程结束自动清理缓存目录（提前退出也会清理）；脚本启动时打印当前输入文件类型（[ruyituner] 输入文件类型: xxx）；文档字符串中的用法示例同步补充该参数；
- utils/GA.py 基线大小为 0 时的提示不再打印整个 .ll 文件内容，改为只输出“<优化等级> 优化后为 0, 跳过该文件”（文件名已由 run.py 的 Current File 行显示）；
- 在Readme.md中添加工作流程图；
- ruyituner.py新增--c_std可选参数（如--c_std gnu89）：以-std=<值>传给clang，仅--input_type c时生效，不提供时不传-std参数；解决CSiBE中compiler等旧式C代码（K&R/C89）因隐式函数声明在C99+下报错而无法生成.ll的问题；
- ruyituner.py新增--c_flags可选参数（如--c_flags '-DHAVE_CONFIG_H'）：按空白拆分后原样追加到clang命令，仅--input_type c时生效，不提供时不传；解决flex等依赖autoconf宏的基准无法生成.ll的问题（flexdef.h在HAVE_CONFIG_H未定义时不include标准头，FILE/jmp_buf等类型未知导致大量文件编译失败）；
- 修复--c_flags以-开头的值（如'-DHAVE_CONFIG_H'）被argparse误认为选项而报"expected one argument"的问题：解析前把"--c_flags <值>"合并为"--c_flags=<值>"，两种写法均可；
- Readme结构重排：`环境要求`小节移动到`项目简介`之后，`使用说明`更名为`详细说明`，两条环境变量说明合并为一条；Readme工具链需求按输入类型与计数方式分别描述：输入为LLVM IR（`--input_type ll`）仅需opt，输入为C源码（`--input_type c`）还需clang，使用`--count_mode obj-size`还需llc与llvm-size；ruyituner.py使用演示精简：obj-size示例与三个C输入示例合并为一个flex示例（注释合并总结），并补充--count_mode obj-size；注意事项的RISC-V条目补充"在x86环境下"；贡献者补充RuyiTuner V1.x开发者信息；
- 按照csibe/src/CSiBE-v2.1.1/CSiBE/src目录下的文件内容，完全对应到ruyi-tuner/datasets/x86/c_files/CSiBE-v2.1.1目录下。
- ruyituner.py 的 C 输入路径新增 .i 文件支持：.i 为预处理后的 C 源码（cc -E 输出），clang 直接按预处理输入编译，无需额外参数；同名 .c 与 .i 并存时优先 .c；CSiBE 的 lwip-0.5.3.preproc 等纯 .i 数据集现可直接作为 --input_type c 的输入（旧式代码建议搭配 --c_std gnu89）；Readme 同步更新工具链需求、参数说明、注意事项与 lwip 使用示例。
- scripts/run.py 的每文件评分输出新增编号 [i/N]（Current File [i/N]: xxx），结束时打印评分文件总数（Done: N files scored in total.），便于一眼确认共处理了多少文件；Readme 输出示例同步更新。
- ruyituner.py 的 C→IR 编译提示区分 .c 与 .i：仅 .c 时输出"找到 N 个 .c 文件"、仅 .i 时输出"找到 N 个 .i 文件"、两者并存时输出"找到 N 个 .c 与 M 个 .i 文件"，不再笼统输出".c/.i 文件"。
- 修复 --c_flags 中相对路径的解析问题：clang 子进程现在在数据集根目录下执行，相对 -I 路径（如 -Iinclude）以数据集根目录为基准解析；此前相对路径被解析为启动目录下的路径，导致 mpeg2dec 等 autoconf 工程除个别文件外全部因找不到 config.h 而编译失败（修复后 mpeg2dec 29 个文件中 28 个成功，仅 video_out_sdl.c 因缺少系统 SDL 头文件而跳过）；Readme 的 --c_flags 说明同步补充。
- ruyituner.py 的 C→IR 编译增加数据集目录存在性检查：目录不存在时直接提示"数据集目录不存在: xxx"并终止，不再笼统提示"未找到任何 .c 或 .i 文件"，便于发现路径大小写写错等问题（如把 CSiBE-v2.1.1 误写成小写 csibe-v2.1.1）。
- ruyituner.py 的 C→IR 编译增加 .i 片段识别：被其他源文件 #include 的 .i 文件（如 jikespg 的 src/lpgact.i 被 lpgparse.c 包含，它只是语法动作片段、引用包含方定义的全局变量）不再单独编译，改为跳过并提示，避免误报为编译失败。
- scripts/run.py 的结束输出在 Done 行后新增整体汇总：输出全部评分文件的优化前总大小（Total Baseline Size）、优化后总大小（Total Optimized Size）与整体缩减比例（Overall Reduction Rate），便于一眼看到本次优化的总收益。
- datasets目录结构调整：riscv与x86的.ll文件分别移入datasets/ll_files/riscv与datasets/ll_files/x86，CSiBE源码移入datasets/c_files/CSiBE-v2.1.1；Readme与ruyituner.py使用示例中的路径同步更新。
- 新增RunCSiBE.md：记录CSiBE v2.1.1下19个benchmark在x86与riscv工具链上的运行命令与实测平均优化率（含各项目所需的--c_std gnu89与--c_flags参数，以及linux-2.4.23-pre3-testplatform等项目的编译失败统计与说明）。
- scripts/run.py 的每文件评分输出在 Code Size Reduction Rate 前新增两行：基线大小（`<优化等级> Baseline Size`，按用户指定的 --opt-level，默认 Oz）与 RuyiTuner 优化后大小（`RuyiTuner Optimized Size`）；Readme 输出示例同步更新。
- 修复 RuyiTuner Optimized Size 显示带小数尾巴的问题：utils/GA.py 中由得分反推的优化后大小改为取整（代码大小本身是整数，此前 `baseline_count * (1.0 - best_cost)` 会产生 13127.0 这类浮点值）；run.py 的整体汇总（Total Baseline Size / Total Optimized Size）累加时同样取整，保证汇总行不带小数。
- Readme新增`输入支持：LLVM IR 与 C 源码`小节（详细说明第5节）：说明--input_type ll/c两类输入的数据集布局（datasets/ll_files与datasets/c_files）、工具链需求与处理流程，并添加指向RunCSiBE.md的链接。

### 1.8版本变更
- 新增 --search_scope 参数（ruyituner.py/run.py，默认 file）：控制为每个文件各找一个最优 pass 序列（file，走现有流程）还是为整个项目找一个（project）；project 模式尚未实现，目前仅输出"尚未实现"提示后退出；Readme 参数说明同步更新。
- 实现 --search_scope project 模式（聚合适应度 GA 方案）：utils/GA.py 抽出通用 GA 搜索核心 _ga_search，并新增 LeverageSyner_GA_codesize_project——适应度改为按文件大小加权的整体缩减率 (Σ基线−Σ优化后)/Σ基线，序列在个别文件上 opt 失败时回退原始 IR 计数，另加 (文件,序列)→大小 缓存减少重复 opt 运行；run.py 的 project 分支输出公共 pass 序列、总基线/优化后大小与整体缩减率；ruyituner.py 移除"尚未实现"提示，project 模式可走完训练+优化全流程；Readme 参数说明与优化阶段描述同步更新。
- utils/GA.py 的单文件 GA 函数 LeverageSyner_GA_codesize 更名为 LeverageSyner_GA_codesize_file，与项目模式的 LeverageSyner_GA_codesize_project 对应；run.py 的调用同步更新。
- RunCSiBE.md 补充 --search_scope 说明：文中命令默认 file 模式（平均优化率为全部文件加权汇总的整体缩减率），并给出追加 --search_scope project 的示例命令。
- 新增 --max-path-length 参数（ruyituner.py/run.py，默认 2）：控制 GA 初始种群中 pass 序列的最大长度；此前 utils/GA.py 中写死 MAX_PATH_LENGTH=2，现作为参数穿透到两个 GA 入口函数；该值仅约束初始种群，交叉/变异产生的后代不重新施加该上限；Readme 参数说明同步更新。
- 新增 scripts/ruyi-cc.sh 编译器包装脚本：把 RuyTuner 找到的最优 pass 序列应用到项目的正常编译流程（真实clang -O0 -emit-llvm → opt -passes=<序列> → llc -filetype=obj），作为 CC 使用即可（make CC=scripts/ruyi-cc.sh）；序列按评分口径自动做 fix_loop_nesting 嵌套处理，-O 优化等级被忽略、管线完全由序列决定；链接/预处理/依赖生成等场景直通真实 clang，opt 失败回退无序列编译；-fPIC/-mcmodel 等代码生成选项同步转发给 llc，并默认使用 pic 重定位模型（llc 默认 static，与 clang 在 x86_64 上默认 pic 不一致，可用 RUYITUNER_RELOC_MODEL 覆盖）；相关环境变量：RUYITUNER_LLVM_BIN、RUYITUNER_PASS_SEQ、RUYITUNER_C_STD、RUYITUNER_C_FLAGS、RUYITUNER_REAL_CC；已在 bzip2-1.0.2 上验证全量编译、链接与压缩/解压功能正常。

### 1.9版本变更
- C 输入（`--input_type c`）且 `--count_mode obj-size` 时，GA 评分基线改用真实编译口径：直接用 clang 以 `--opt-level` 指定优化等级把源文件编译为 .o 并统计 .text 大小（`clang -O<level> -c`），不再走 C→IR（前端）→opt→llc 的中间过程，更贴近实际编译；训练与 GA 优化过程完全不变，仅变更基线数据来源；
- ruyituner.py 的 C→IR 编译在缓存目录下生成基线清单 baseline_manifest.json（映射 .ll 相对路径→原始 .c/.i 源文件，并记录数据集根目录与 --c_std/--c_flags），经 run.py 新增的 --baseline_manifest 参数传入优化阶段；只收录成功生成出 .ll 的源文件，编译失败的源文件不参与评分；
- utils/common.py 新增 get_c_object_size 函数：调用 clang -O<level> -c 把 C 源码编译为 .o 并用 llvm-size 解析 .text 大小（与 get_object_size 共用新的 _parse_obj_text_size 解析逻辑）；utils/GA.py 新增基线计算入口 _compute_baseline，两个 GA 函数（单文件/项目模式）新增 baseline_src/baseline_srcs 参数；
- 基线口径的回退与边界：clang 直接编译失败时回退原 IR 口径基线并提示；--count_mode 为 text/opt-stats/auto（非 obj-size）时基线维持 IR 口径不变（run.py 会打印提示）；未提供 --baseline_manifest 时行为与旧版本完全一致。
- C 输入的 C→IR 编译不再固定 -O0：改用 `--opt-level` 指定的优化等级（默认 Oz，`clang -<level> -S -emit-llvm`）生成 .ll，训练与优化都在该优化等级的 IR 上进行；仅 `--opt-level O0` 时附加 `-Xclang -disable-O0-optnone`（其余优化等级前端不会产生 optnone 属性）；ruyituner.py 提示行/帮助文本与 Readme 的 `--input_type` 参数说明、输入支持小节、注意事项同步更新。
- 基线为 0 时的跳过提示改为"<优化等级> 基线为 0, 跳过该文件"（原"优化后为 0"是旧 IR 基线的表述；新口径下基线为 0 通常来自纯数据源文件，如 bzip2 的 randtable.c 编译出的 .o 无 .text 代码），单文件与项目模式的提示同步更新。
- `--search_scope project` 时把最优 pass 序列写入 output/Step3_<项目名>_PassList.csv（每行一个 pass、保持序列顺序，可直接逗号连接后用于实际编译；序列为空时不写文件）：run.py 新增 --project_name/--output_dir 参数（默认分别取数据集目录名与项目根目录下 output/），ruyituner.py 透传原始数据集目录名；Readme 输出说明同步更新。
- ruyituner.py 新增实际编译对比流程（取代原 scripts/ruyi-cc.sh 包装脚本）：`--input_type c` 且 `--search_scope project` 时，GA 优化之后新增实际编译对比阶段——序列直接读 output/Step3_<项目名>_PassList.csv，基线复用前一步写出的 Step3_<项目名>_Result.json（run.py 项目模式新增写出，不重新计算），其余参数（工具链/--c_std/--c_flags/--opt-level/并行数）直接取自 ruyituner.py，源文件列表取 C→IR 阶段的基线清单；编译管线与评分口径一致（clang -<level> 前端 → opt 序列 → llc pic，失败回退 clang 直通编译），.o 输出到 output/<项目名>/ 目录，最终输出实际编译后总大小与实际代码体积缩减率；utils/common.py 新增 get_object_file_text_size（解析已有 .o 的 .text 大小）；阶段标题相应变为 1/3、2/3、3/3；Readme 同步更新。
- 删除 scripts/ruyi-cc.sh 编译器包装脚本及其相关说明：该脚本的实际编译能力已并入 ruyituner.py 的实际编译对比阶段，独立包装脚本不再需要；Readme 与脚本内引用同步清理。
- utils/common.py 的 get_object_size 改为默认 pic 重定位模型（`llc -relocation-model=pic`）：与 clang 在 x86_64/riscv64 Linux 上的默认代码生成、C 输入基线（clang -O<level> -c）以及实际编译对比阶段的编译口径一致；此前 llc 默认 static 少算 PLT/GOT 间接寻址开销，使 GA 评分相对实际编译偏乐观（bzip2 实测同一序列 static 口径 29.13% vs pic/实际 28.80%）；改后 GA 逐文件计数与实际编译产物完全一致（差值 0）。
- 实际编译对比阶段不再重复生成 .ll：前端 IR 直接复用 C→IR 阶段生成到缓存目录的 .ll（按基线清单取相对路径），管线变为 缓存 .ll → opt 序列 → llc pic，省去一遍 clang 前端；opt/llc 失败时仍回退 clang -<level> -c 直通编译（在数据集根目录下执行）；ruyituner.py 的 real_compile_with_seq 参数相应改为 (src_root, ll_items, ...)，Readme 说明同步更新。
- 新增 scripts/extract_tuner_data.py 数据抽取辅助脚本：从 ruyituner 运行日志中抽取各项目在 x86/riscv 两种架构下的实际编译对比数据（基线大小、实际编译后总大小、实际代码体积缩减率），生成 CSV/TSV；输出文件后缀决定列分隔符（.tsv 用制表符、其余用逗号，也可用 --delimiter 显式指定），缩减率数值带 % 号，日志中只有项目名没有数据的项目不写入；Readme 补充脚本使用说明并在项目结构树中新增条目。
- 修复实际编译对比阶段缺少阶段标题的问题：该阶段现输出 `[ruyituner] 阶段 3/3: 实际编译对比 ...`，与训练、GA 优化阶段的 `阶段 1/3`、`阶段 2/3` 标题格式一致（阶段总数经参数传入）。
- 训练阶段不再保存 Step1_FindSynerPairs.csv：协同对查找结果改在内存中传递（utils/PassSyner.py 的 FindSynerPasses 不再写文件而是返回结果列表），只输出 Step2_EnumeratedPairs.csv；ruyituner.py 顶部说明与 Readme 相应更新。
- 输出文件与产出阶段重新对应编号：训练阶段输出的协同对枚举文件由 Step2_EnumeratedPairs.csv 改为 Step1_EnumeratedPairs.csv；GA 优化阶段写出的 Step3_<项目名>_PassList.csv / Step3_<项目名>_Result.json 改为 Step2_ 前缀（对应阶段 2/3）；ruyituner.py/run.py/train.py 中的文件名、提示与帮助文本及 Readme 相应更新。
- Step1 协同对枚举文件命名改为 Step1_<项目名>_EnumeratedPairs.csv（与 Step2 系列命名模式一致）：数据集为目录时取目录名，为单个 .ll 文件时取文件名；train.py 新增 --project_name 参数（ruyituner.py 自动传入，C 输入时保证命名取源数据集目录名而非 IR 缓存目录名），并支持单文件数据集；utils/common.py 新增 dataset_output_name 函数；ruyituner.py 的 --paircsv 默认路径、run.py 的 --project_name 透传（单文件数据集下项目名由文件名去后缀）与 Readme 相应更新。
- ruyituner.py 的 --dataset 支持单个 .c/.i 源文件（--input_type c）：compile_c_dataset_to_ir 单文件时以其所在目录为数据集根、只编译该文件，训练/优化/GA 走正常流程，Step1 枚举文件按文件名命名；ruyituner.py/train.py 的 --dataset 帮助文本与 Readme 相应更新。
- 把实际编译对比阶段从 ruyituner.py 拆分为独立脚本 scripts/real_compile.py（与 train.py/run.py 一致，由 ruyituner.py 以子进程调用）：ruyituner.py 删除 run_real_compile_stage/real_compile_with_seq 函数，find_clang 移入 utils/common.py 供两个入口复用；输出格式不变；Readme 项目结构树与相关说明更新。
- 更新工作流程图到V2.0版本，并且在`工作流程在实现上可以分为三个阶段`部分添加了实现和流程图的中环节的对应关系。
- 新增 scripts/run_csibe.py 批量运行脚本：自动解析 RunCSiBE.md 中各 benchmark 的 x86/riscv 运行命令（以 `## N.项目名` 标题定项目名、`x86:`/`riscv:` 行定架构、`python3 ruyituner.py` 开头行为命令），把占位工具链路径替换为 `--x86_path`/`--riscv_path` 指定的实际路径、`/home/XXX/ruyi-tuner` 替换为项目根目录，并在每条命令末尾自动追加 `--search_scope project`；逐个运行后从输出中截取实际编译对比阶段（阶段 3/3）的内容，按 "项目名：架构名：输出信息" 格式汇总写入 output/CSiBE_Step3_summary.txt；支持 `--only_arch` 只跑一个架构、`--projects` 指定项目、`--dry_run` 只打印将执行的命令；ruyituner.py 以 `-u` 无缓冲方式调用，避免其自身 print 因块缓冲与子脚本输出错位（此前会导致横幅/阶段标题冲到最后、污染阶段 3/3 截取）；修正 RunCSiBE.md 中 OpenTCP-1.0.4 riscv 命令 `--llvm_tools_path` 的双斜杠笔误；Readme 项目结构树与使用说明同步更新。
- scripts/extract_tuner_data.py 输入改为实际编译对比汇总文件：默认读取 output/CSiBE_Step3_summary.txt（输入参数可省略，也兼容旧版运行日志），按 "项目名：架构名：" 段落标题定位项目与架构后抽取基线大小、实际编译后总大小与实际代码体积缩减率；输出列与分隔符规则不变；Readme 使用说明同步更新。
- scripts/extract_tuner_data.py 输出末尾新增“合计”行：x86/riscv 的基线大小与实际编译后总大小列分别求和，缩减率按 (1 − 实际编译后总大小合计/基线大小合计) 换算为百分比（保留两位小数）；基线合计为 0 时该列留空；Readme 说明同步更新。
- 明确 scripts/run_csibe.py 需在项目根目录下运行：RunCSiBE.md 中的命令按项目根目录组织相对路径（datasets/、--c_flags 的 -Ixxx 等），从其它目录运行会解析错误；Readme 使用说明与脚本顶部文档同步补充该说明。
- Readme 补充实际编译环节介绍：项目简介的总体介绍中增加"对 C 源码项目用最优序列实际编译并输出真实口径缩减率"的说明；详细说明新增"实际编译对比阶段（scripts/real_compile.py）"小节（触发条件、输入来源、编译管线、输出说明，附使用演示与 bzip2-1.0.2 真实输出示例），原第 4~7 小节顺延为第 5~8 小节。
- 新增 --ir-opt-level 参数（ruyituner.py，可选，缺省与 --opt-level 一致）：控制 C 输入（--input_type c）时 clang 把 .c/.i 编译为 .ll 所用的优化等级（clang -<level> -S -emit-llvm），仅 C→IR 转换环节生效，GA 基线评分与实际编译对比仍使用 --opt-level；ruyituner.py 提示行/帮助文本与 Readme 参数说明、输入支持小节同步更新。
- 实际编译对比阶段的输出信息更新：基线行改为 "clang -<优化等级> 基线大小 (来自前一步 GA 输出)"、优化后行改为 "按优化序列实际编译后总大小"（scripts/real_compile.py）；scripts/extract_tuner_data.py 的解析正则同步兼容新旧两种标签；Readme 输出示例与相关说明同步更新。
- 实际编译对比阶段的回退编译等级改为 --ir-opt-level：序列在某文件 opt/llc 失败时回退 `clang -<ir-opt-level> -c` 直通编译（与 C→IR 转换的优化等级一致，缺省仍与 --opt-level 相同），不再使用基线优化等级 --opt-level；scripts/real_compile.py 新增 --ir_opt_level 参数（ruyituner.py 透传；--opt_level 仅用于基线标签显示），Readme 相关说明同步更新。
- scripts/run_csibe.py 新增 --opt-level/--ir-opt-level 参数（可选，缺省不追加）：把基线优化等级与 C→IR 转换优化等级统一透传到每条 ruyituner.py 命令末尾（md 命令中已带同名参数时不重复追加）；Readme 批量运行脚本小节同步更新。
- 修复 utils/common.py 中 get_opt_default_arch 的正则跨行误匹配：默认目标为空的 opt 构建（如仅编 ARM 系后端的交叉工具链 build-aarch64-22.1.0，clang 默认 triple 为 unknown）会把下一行 "Host CPU" 的 "Host" 误当默认目标架构，导致架构一致性校验误报 "IR 目标架构 aarch64 与 opt 默认目标 Host 不一致"；改为只匹配同一行的空格/制表符，默认目标为空时正确返回 None 并跳过校验；已用该工具链配合 --c_flags '--target=aarch64-unknown-linux-gnu' 跑通 bzip2-1.0.2 全流程（整体缩减率 21.33%）。
- RunCSiBE.md 全面更新：所有命令改为 project 模式（每条命令末尾都带 --search_scope project，开头说明相应改为 project 模式口径）；为全部项目新增 aarch64 架构命令（使用 build-aarch64 工具链并在 --c_flags 中显式加 --target=aarch64-unknown-linux-gnu，工具链说明更新为 x86/RISC-V/AArch64）；删除各项目实测的平均优化率行与 "--count_mode obj-size 与 --input_type c" 说明段；libmspack 命令删去多余的 -I mspack 路径（所有头文件与被编译的 .c 同目录，引号形式 include 无需额外包含路径），并统一清理命令行的多余空格与行尾空格。
- scripts/run_csibe.py 新增 aarch64 支持：新增 --aarch64_path 参数、/home/XXX/llvm-project/build-aarch64/bin 占位路径替换与 aarch64 架构行解析，默认三套架构全跑（--only_arch 可选值同步增加 aarch64），汇总文件头写入 aarch64 工具链信息；同时去掉命令末尾自动追加 --search_scope project 的逻辑（RunCSiBE.md 命令已自带该参数）。
- scripts/extract_tuner_data.py 新增 aarch64 列：段落标题与旧日志架构行的解析正则支持 aarch64，输出表头、数据行与合计行在 riscv 之后增加 aarch64 基线大小、实际编译后总大小与实际代码体积缩减率三列，合计行缩减率计算口径与 x86/riscv 一致。
- scripts/run_csibe.py 去掉任务结束后的阶段 3/3 重印块：此前 ruyituner 输出的阶段 3/3 先实时回显一遍，任务结束后又由 run_csibe 以 `[run_csibe] ------------ 阶段 3/3 输出 ------------` 标题重印一遍，终端上同一内容出现两次；现在仅保留实时回显（内容照旧写入汇总文件），未截取到阶段 3/3 时改为打印一行警告提示。
- 输出命名新增架构后缀：项目输出名改为“项目名_架构名”（架构取自数据集 .ll 内嵌 target triple，归一为 x86/riscv/aarch64；项目名已含架构名或取不到架构时保持原名），Step1 协同对枚举文件、Step2 Pass 列表/结果 json 与实际编译对比的 .o 输出目录（output/<项目名>_<架构>/）均随之区分架构，不同架构多次运行时数据不再互相覆盖；utils/common.py 新增 dataset_arch_name 函数，ruyituner.py 据此计算项目输出名并统一透传给 train.py/run.py/real_compile.py 的 --project_name；Readme 相关命名说明与输出示例同步更新，项目结构树的 output 条目补充 Step2 文件、.o 输出目录、CSiBE 汇总与数据表格等各阶段输出说明，工作流程的训练阶段与优化阶段说明也补充了各自输出产物。
- scripts/extract_tuner_data.py 合并进 scripts/run_csibe.py：批量运行全部项目后自动从汇总文件中抽取各架构数据并生成制表符分隔的数据表格 output/CSiBE_data_summary.tsv（新增 --data_output 参数，默认名如前述；列为项目名称 + x86/riscv/aarch64 各三列并带合计行，口径与原脚本一致）；原独立脚本删除，Readme 删除“数据抽取辅助脚本”小节，批量运行脚本小节的说明、使用演示与参数列表相应更新（含三套工具链与 --data_output）。
- 实际编译对比阶段的“按优化序列实际编译后总大小”标签改为“按优化序列实际编译后总大小（.ll 由 clang -<等级> 生成）”，注明前端 .ll 生成所用的 --ir-opt-level 优化等级（scripts/real_compile.py 屏幕输出与留存文件同步，留存函数新增对应参数）；scripts/run_csibe.py 的解析正则兼容新旧标签；Readme 输出说明与示例同步更新。
- scripts/real_compile.py 新增本阶段数据留存：单个项目跑完后，把实际编译对比阶段的关键数据（阶段标题、基线大小、实际编译后总大小、缩减率及回退/失败信息）写入 output/Step3_<项目名>_<架构>_data.txt（项目名已含架构后缀，多架构结果互不覆盖，内容与屏幕输出一致），便于单项目运行后回看；Readme 项目结构树与相关阶段说明同步更新。
- scripts/run_csibe.py 新增不参与运行的项目过滤：testdata 与 linux-2.4.23-pre3-testplatform 即使出现在 RunCSiBE.md 解析结果或 --projects 参数中也会被跳过并提示（testdata 为测试数据；linux 的 .c 文件几乎都不能被 clang 独立编译，RunCSiBE.md 已说明该目录不处理）。
- 新增 scripts/run_csibe_auto.py：自动从 GitHub Release 下载 CSiBE v2.1.1 官方源码包到 output/csibe_cache/（output 已被 git 忽略，与仓库跟踪的 datasets/c_files/CSiBE-v2.1.1 分开），解压后的数据集放 output/csibe_cache/CSiBE-v2.1.1/（先清空再写入、与源码包完全一致；testdata 与 linux-2.4.23-pre3-testplatform 两个目录不解压；tar 已存在时跳过下载直接重新解压覆盖，--force 强制重下，--no_download 跳过下载与解压），再以项目根目录为工作目录调用 scripts/run_csibe.py 批量运行（自动把命令中的数据集路径替换为缓存目录，其余命令行参数原样透传，--dry_run 同样生效）；Readme 项目结构树与批量运行脚本小节同步更新。
- scripts/run_csibe.py 新增 --dataset_dir 参数：把 RunCSiBE.md 命令中的 datasets/c_files/CSiBE-v2.1.1 数据集路径替换为指定目录（缺省不替换保持原路径），供 run_csibe_auto.py 把命令指向 output/csibe_cache/CSiBE-v2.1.1；Readme 参数说明同步更新。
- 修复 scripts/run_csibe.py 中只跑一个架构（--only_arch）且未提供其余架构路径时 build_command 报错的问题：未提供的架构路径此前仍参与 str.replace，None 导致 TypeError；现改为路径为 None 的架构跳过占位符替换。
- 新增 scripts/run_csibe_build.py：运行 CSiBE v2.1.1 的新路径，不依赖 RunCSiBE.md 中写死的命令，直接解析每个项目源码目录下自带的 Makefile.in（CSiBE 官方构建系统的配置模板），展开 $(VAR) 变量引用（CCOPT 置空、VPATH 置为该 Makefile 所在目录），从 CFLAGS 中提取 -D/-U/-I 编译参数拼成 --c_flags（-I 相对路径解析为绝对路径，不存在的头文件目录丢弃并提示，-w/-ansi/-fno-builtin 等不传，重复去重），为 17 个项目分别构造 x86/riscv/aarch64 三套 ruyituner 命令批量运行（均带 --search_scope project；aarch64 追加 --target=aarch64-unknown-linux-gnu，riscv 的 libmspack 追加 --sysroot=/opt/riscv/sysroot，可用 --riscv_sysroot/--riscv_sysroot_projects 调整）；脚本自成一体：源码包下载/解压（缓存 output/csibe_cache/，--no_download 跳过，--dataset_dir 可指向其它数据集副本）、任务运行/汇总与 TSV 数据表格的逻辑均在本文件内实现，不 import scripts/run_csibe.py 与 scripts/run_csibe_auto.py，外部脚本只以子进程方式调用 ruyituner.py；汇总与 TSV 格式与 run_csibe.py 一致，默认输出 output/CSiBE_build_summary.txt 与 output/CSiBE_build_data.tsv（与 RunCSiBE.md 路径的输出互不覆盖）；Readme 项目结构树与新增使用小节同步更新。
- 把原先单一工具链拆分为基线工具链与优化工具链：基线工具链参数由 --llvm_tools_path 更名为 --baseline_tools_path（旧名 --llvm_tools_path 兼容保留、argparse 隐藏），用于基线的直接编译/统计（obj-size 口径下 clang -O<level> -c 编译源码成 .o，其余口径用其 opt 计算基线）；新增 --opt_tools_path 为优化工具链，用于 clang/opt/llc 三段过程（C→IR 转换、训练、GA 评分与实际编译对比），缺省与基线工具链相同（只传 --baseline_tools_path 时行为与旧版完全一致）；ruyituner.py 在两工具链不同时打印 "工具链: 基线 xxx / 优化 xxx"；run.py 分别接收并透传两条工具链路径（utils/GA.py 的两个 GA 函数与 _compute_baseline 新增 baseline_tools_path 参数：基线计算全程用基线工具链，候选序列评分用优化工具链），train.py 与 real_compile.py 的参数由 --llvm_tools_path 改为 --opt_tools_path（收到的是优化工具链路径）；utils/common.py 架构不匹配的报错提示同步改用 --opt_tools_path；Readme 参数说明与输入支持小节同步更新。
- RunCSiBE.md 全面改用 --baseline_tools_path：51 条命令（17 项目 × 3 架构）与顶部示例中的 --llvm_tools_path 全部改为 --baseline_tools_path，并在引言补充说明（如需基线/优化工具链分开，可用批量脚本追加 --opt_x86_path/--opt_riscv_path/--opt_aarch64_path，对应架构命令自动追加 --opt_tools_path）。
- scripts/run_csibe.py 新增 --opt_x86_path/--opt_riscv_path/--opt_aarch64_path 参数：指定后对应架构命令末尾自动追加 --opt_tools_path（缺省不追加，由 ruyituner 用基线工具链）；build_command 新增 opt_paths 参数；--x86_path/--riscv_path/--aarch64_path 帮助文本明确为基线工具链；汇总文件头记录各架构的优化工具链信息。
- scripts/run_csibe_build.py 同步支持基线/优化工具链分离：build_command 中写死的 --llvm_tools_path 改为 --baseline_tools_path，新增 --opt_x86_path/--opt_riscv_path/--opt_aarch64_path 参数与 --opt_tools_path 追加逻辑，汇总文件头记录优化工具链信息；scripts/run_csibe_auto.py 把各架构基线/优化共 6 个工具链参数显式声明到 argparse（--help 可见）并透传给 run_csibe.py，其余参数仍经 parse_known_args 原样透传。
- ruyituner.py 新增 CSiBE 项目编译参数自动解析（抽取逻辑移植自 scripts/run_csibe_build.py）：`--input_type c` 且数据集目录含 Makefile.in 时，自动解析其中 CFLAGS 的 -D/-U/-I 参数并透传给 clang（-I 相对路径按该 Makefile.in 所在目录解析为绝对路径，不存在的头文件目录丢弃并提示，-w/-ansi/-fno-builtin 等不传），免去手工维护 --c_flags；未显式提供 --c_std 时自动默认 gnu89（与 CSiBE 官方构建的 -ansi 口径一致）；显式传 --c_flags/--c_std 时自动参数在前、用户参数追加在后，可覆盖自动抽取结果；Readme 的 --c_std/--c_flags 参数说明同步更新。
- scripts/run_csibe_build.py 不再自行抽取编译参数：Makefile.in 的 -D/-U/-I 抽取上收至 ruyituner.py，脚本删除 read_makefile_variables/expand_make_variables/extract_project_flags 函数与 build_command 的 flags 参数，命令中不再带 --c_std gnu89，--c_flags 只保留架构差异参数（aarch64 的 --target=aarch64-unknown-linux-gnu 与 riscv 的 --sysroot）；Readme 批量运行脚本小节的 Makefile.in 解析规则说明同步更新。
- Readme 批量运行脚本小节的架构差异说明扩写：补充 aarch64 --target 与 riscv --sysroot 两个交叉工具链特殊参数的成因说明（aarch64 工具链默认 triple 为 unknown；riscv 工具链默认头文件是裸机 newlib、缺 glibc 头文件）与手工单项目运行 ruyituner.py 的示例命令，并说明这两个参数为何放在批量脚本统一追加而不进 ruyituner.py 自动处理（保持其架构无关的通用性）。
- Readme 第 8 节清理：删除已不适用的“Makefile.in 解析规则”段落（抽取逻辑已上收至 ruyituner.py，解析规则与参数覆盖说明在第 1 节参数说明中已有，此处仅剩历史说明），批量运行示例注释改为“编译参数由 ruyituner 自动解析 Makefile.in”的表述。
- ruyituner.py 改为行缓冲输出（sys.stdout.reconfigure(line_buffering=True)）：print 接入管道时默认块缓冲，会把 ruyituner 自身的横幅/阶段标题排在子脚本 (train.py/run.py/real_compile.py) 输出之后，重定向日志时顺序错乱；改为行缓冲后与子脚本输出顺序一致（run_csibe.py 以 -u 调用、不受影响）。
- 修复 scripts/run_csibe_build.py 与 scripts/run_csibe.py 数据表格列与 --only_arch 不一致的问题：write_data_table 的表头/数据行/合计行原来写死 x86/riscv/aarch64 三组列，--only_arch 只跑一个架构时表格仍列出未运行架构的空列；改为按本次实际运行的架构列表动态生成（表头、数据行与合计行只列参与运行的架构）；Readme 批量运行脚本小节的数据表格列说明同步补充。
- 删除 scripts/run_csibe.py 与 scripts/run_csibe_auto.py：批量运行与数据表格生成统一由 scripts/run_csibe_build.py 承接（该脚本自成一体、只以子进程调用 ruyituner.py，编译参数由 ruyituner.py 自动解析 Makefile.in）；Readme 删除原第 7 节“CSiBE 批量运行脚本（scripts/run_csibe.py）”全文与项目结构树中两个脚本及 CSiBE_Step3_summary.txt/CSiBE_data_summary.tsv 条目，原第 8 节顺延为第 7 节并更新对已删除脚本的引用；RunCSiBE.md 引言中 run_csibe.py 的引用改为 run_csibe_build.py。
- scripts/run_csibe_build.py 数据表格列名更新：TSV 表头由“<架构>实际编译后总大小 / <架构>实际代码体积缩减率(%)”改为“<架构>优化后大小 / <架构>代码体积缩减率(%)”（与 GA 优化阶段输出的 Optimized Size / Reduction Rate 口径一致），write_data_table 的 docstring 同步更新。
- 新增工具子进程超时与进度输出：opt/llc/clang/llvm-size 统一加超时（默认 180 秒，`RUYITUNER_TOOL_TIMEOUT` 可覆盖），超时按失败回退，防止个别 pass/序列挂起导致批量任务永久阻塞；训练阶段维护超时 pass 黑名单（同一 pass 超时一次后本文件不再重复尝试）；GA 搜索打印代数级进度；Readme 环境变量说明同步更新。
- 项目模式（--search_scope project）GA 搜索新增“全文件可用”硬约束：最优序列若在个别文件上 opt 失败（此前真实编译阶段只能对这些文件回退 clang 直通编译，项目内出现混合编译口径），会自动加硬约束重搜一条对所有文件都可用的公共序列（以空序列兜底），找不到时保持原序列并提示；utils/common.py 的 get_instrcount 与 _count_after_opt 新增 ok_out 参数透出 opt 管线是否实际执行成功，utils/GA.py 的 _ga_search 新增 seed_paths 参数（硬约束重搜以空序列兜底、进度输出对不可行个体显示“不可行”），Readme 优化阶段 project 模式说明同步更新。
- 项目模式硬约束重搜改进为“干净图重搜”：最优序列在个别文件上 opt 失败时，先逐个在失败文件上单独运行该序列中的 pass 定位元凶（单独运行即崩溃的 pass），把这些 pass 从搜索图中剔除后再按“全文件可用”硬约束重搜（无法定位元凶或剔除后图为空时保持原有回退行为），避免全图重搜种群被含崩溃 pass 的不可行个体稀释而陷入劣解；重搜前把软约束最优序列（含失败文件的解）按最终 Path 行同格式一并输出，便于对照重搜前后的序列变化；utils/GA.py 新增 _find_crashing_passes 与 _graph_without 辅助函数；Readme 优化阶段 project 模式说明同步更新。
- 项目模式 GA 搜索把崩溃 pass 剔除提前到搜索中途：适应度评估不再丢弃 opt 失败信息（aggregate_fitness 把失败观测去重后记录到共享列表），_ga_search 每代评估后检查新观测，一旦出现即定位单独运行即崩溃的元凶 pass 并从搜索图中剔除，在干净图上重建种群、代数从头计数继续搜索（图被完全剔空时提前结束）；_find_crashing_passes 泛化为多失败观测 + probe 缓存（复用 GA 评分的 (文件, 序列) 结果缓存、多线程探测），原“最优序列失败再定位元凶 + 硬约束重搜”兜底保留（组合性崩溃仍由它处理）；generate_population 的随机种子改为每次 GA 搜索开始时固定一次（图重建不再反复重置随机数生成器）；Readme 优化阶段 project 模式说明同步更新。
- 训练阶段协同对查找新增失败 pass 剔除：对每个 .ll 文件先逐个运行单 Pass，单独运行即失败（opt 崩溃或输出无法统计）的 pass 按文件加入失败黑名单，不再参与该文件的 Pass 对组合测试（其计数本就会回退为原始 IR、不可能产生收益，提前剔除可省去大量无效的组合尝试），与既有超时黑名单逻辑并行；两个 pass 单独可用但组合后 opt 失败的组合只跳过、不剔除任何 pass（单独运行无元凶、无法安全归因），并输出组合级失败计数；被剔除 pass 的具体清单默认不打印（仅输出数量），设置 `RUYITUNER_SHOW_EXCLUDED_PASSES=1` 可恢复输出；Readme 训练阶段与环境变量说明同步更新。
- 训练阶段新增 --search_scope 参数（train.py，默认 file，ruyituner.py 透传）：协同对查找的失败 pass 剔除从按文件扩展到 project 模式全局——把"在任一文件上单独运行即失败"的 pass 汇总成全局黑名单，各文件的协同对在写入 Step1 前统一剔除含黑名单 pass 的条目（这些 pass 必然使 project 模式的公共序列在对应文件上崩溃，优化阶段不再遭遇它们的崩溃；file 模式行为不变）；utils/PassSyner.py 的 _process_file 返回每文件的失败集合、FindSynerPasses 汇总并过滤；全局剔除数量默认打印、具体清单由 `RUYITUNER_SHOW_EXCLUDED_PASSES=1` 控制；Readme 训练阶段与参数说明同步更新。
- 协同对查找的剔除/跳过提示改为带文件路径：按文件的提示由"本文件剔除/跳过…"改为"<文件路径>: 剔除/跳过…"，与 Processing、协同对数量等按文件输出行一致，便于定位崩溃 pass 所属文件。
- 协同对查找中被剔除 pass 的提示改为直接打印具体名称：按文件与 project 模式全局的剔除提示不再由 `RUYITUNER_SHOW_EXCLUDED_PASSES` 控制是否显示清单，统一直接输出 pass 名（如 "<文件路径>: 剔除 1 个单独运行即失败的 pass: ['function(unify-loop-exits)']"）；Readme 环境变量说明同步更新。
- 新增协同对复用功能：ruyituner.py 新增 --reuse_pairs 布尔开关（默认 false，传入即复用已有 Step1 协同对跳过训练、直接进行 GA 优化），复用文件由优化工具链架构与项目名自动匹配——候选架构依次取优化工具链 opt 的默认目标架构与数据集 .ll 内嵌 triple 的架构（utils/common.py 新增 opt_default_arch_name 归一化 opt 默认目标架构，aarch64 等默认目标为空的工具链靠数据集架构兑底），按 Step1_<项目名>_<架构>_EnumeratedPairs.csv 命名在 --pair_library 指定目录（默认项目根目录下新建的 pair_library/，已保存 output 中 CSiBE 各项目三架构共 51 个协同对文件）与 output/ 中依次查找；--reuse_pairs 与 --paircsv 不能同时使用。
- 实际编译对比阶段新增计数口径检查：GA 基线只有按 obj-size 口径（.o 的 .text 字节数）统计时才能与本阶段按字节计的实际编译后总大小直接比较，scripts/real_compile.py 读 Step2 Result.json 中的 count_mode，非 obj-size（text/opt-stats/auto，基线为指令数）时打印警告提示改用 --count_mode obj-size，避免输出无意义甚至为负的缩减率；Readme 实际编译对比阶段说明同步补充该要求。
- ruyituner.py/train.py/run.py 的 --count_mode 默认值统一改为 obj-size（file 与 project 两种搜索范围一致，单独运行 train.py/run.py 时也生效）：GA 基线与协同对发现按 .o 的 .text 字节数统计，与实际编译对比阶段口径一致、可直接比较，此前漏加 --count_mode obj-size 会拿指令数基线对比字节数导致缩减率为负；显式指定 --count_mode 时以用户为准；帮助文本与 Readme 参数说明、计数方式小节同步更新。
- 复用前的一致性检查：check_reused_paircsv 核对协同对中的 pass 是否都存在于当前优化工具链 opt 的注册表（不存在的 pass 相关序列在 GA 评分时按 opt 失败处理）、协同对文件名架构后缀与当前数据集架构、以及伴随元数据中的 opt 版本，不一致时打印警告（协同对全部 pass 均不存在于当前 opt 时报错退出，防止工具链完全错配时静默产出劣质结果）。
- train.py 写 Step1 协同对 CSV 时同步写出伴随元数据 Step1_<项目名>_<架构>_EnumeratedPairs.meta.json（记录 opt 版本/优化工具链路径/passfile/计数方式/搜索范围/数据集路径/生成时间），供 --reuse_pairs 校验工具链一致性；旧协同对文件无元数据，复用时提示人工确认。
- run.py 读取协同对 CSV 的解析由 eval 改为 ast.literal_eval：utils/common.py 新增 read_paircsv_pairs 安全解析函数（只接受字面量、校验每行为二元组、格式不符时报错退出），避免复用外部 CSV 时执行任意代码；run.py 不再依赖 pandas。
- Readme 更新：参数说明补充 --reuse_pairs/--pair_library 与复用注意事项，项目结构树新增 pair_library/ 条目，使用演示新增协同对复用示例。
- scripts/run_csibe_build.py 更名为 scripts/run_csibe.py（脚本内文档与日志前缀、Readme 项目结构树与第 7 节、RunCSiBE.md 的引用同步更新），并新增 --reuse_pairs 参数：指定后每条 ruyituner 命令自动追加 --reuse_pairs，复用 pair_library/ 或 output/ 中已有的 Step1 协同对跳过训练、直接进行 GA 优化（适合已生成过协同对的后续批量运行）；汇总文件头同步记录协同对来源（复用或本次训练生成）；构造命令时不再显式追加 --count_mode obj-size（ruyituner.py 默认口径已是 obj-size）。
- Readme 补充 --reuse_pairs 复用流程说明：第一次运行（不带 --reuse_pairs）训练后获得的 Step1 协同对文件可留在 output/ 不动，也可保存到 pair_library/ 协同对库长期留存，第二次运行加 --reuse_pairs 即可跳过训练直接复用。
- C→IR 转换改为失败即停：`--input_type c` 时任一源文件 clang 编译失败立即停止整个转换并输出详细错误信息（失败文件、完整命令、退出码与完整 stderr），未启动的并行编译任务全部取消、不再等待在跑任务结果，不再沿用"失败告警跳过、全部失败才退出"的旧行为（此前个别文件编译失败会静默跳过、用剩余文件继续训练/优化，掩盖了数据集或编译参数问题）；ruyituner.py 的 compile_c_dataset_to_ir 失败信息由单行末句改为完整上下文，main() 在失败数大于 0 时即清理 IR 缓存并退出；Readme 参数说明、第 6 节 C 源码输入与注意事项同步更新。
- Makefile.in 自动解析修正 -I 处理：`-I` 路径统一先转绝对路径再归一化（修复相对 `--dataset` 下 `-I$(VPATH)` 与 Makefile 目录二次拼接导致的误丢弃），解析后位于数据集目录之外的目录（如 mpeg2dec 各子目录 Makefile 的 `-I../../include` 指向的 CSiBE 共享 include 目录）不再直接丢弃、改为 `-idirafter` 追加——系统头文件优先使其中的旧式兼容头（inttypes.h 等）不再与 glibc 冲突导致 clang 编译失败，而 SDL/SDL.h 等系统缺失的头仍能找到（mpeg2dec 的 video_out_sdl.c 可正常编译）；实测 mpeg2dec 29/29、libmspack 25/25 个源文件全部编译通过，RunCSiBE.md 中 mpeg2dec 手工 `--c_flags '-Iinclude'` 不再必需；Readme 参数说明同步更新。
- C→IR 失败即停新增自动跳过例外：`.i` 预处理文件因编译器已废弃内建导致的编译失败（clang 报 "unknown builtin '__builtin_xxx'"，如远古 GCC 预处理展开的 `__builtin_next_arg`）不再终止整个转换，改为跳过该文件并提示后继续（此类文件无法被现代 clang 编译，无参数可救）；其余任何编译失败仍立即停止并输出完整错误信息。实测 CSiBE 全 17 项目仅 replaypc-0.4.0.preproc 的 httpfsclient.i 命中该例外（16 项目全过），修复后 replaypc 其余 38 个文件正常生成 .ll；Readme 参数说明与第 6 节 C 源码输入同步更新。
- pair_library/ 协同对库已补齐 CSiBE v2.1.1 全部 17 个项目 × 3 架构（x86/riscv/aarch64）共 51 个 Step1 协同对文件（每个 CSV 配一个 .meta.json 元数据），全部由 LLVM 22.1.0-rc2 工具链以 --count_mode obj-size、--search_scope project 口径生成（三套构建目录名为 build-x86-22.1.0、build-riscv-22.1.0、build-aarch64-22.1.0，opt --version 均报告 22.1.0-rc2），协同对合计 20026 条（x86 6750、riscv 7457、aarch64 5819），可直接配合 --reuse_pairs 跳过训练复用。
- Readme 同步更新 pair_library/ 说明：项目结构树、--reuse_pairs/--pair_library 参数说明、协同对复用示例注释、注意事项与批量运行脚本的 --reuse_pairs 条目均明确标注协同对库为 CSiBE v2.1.1 全部 17 个项目 × 3 架构共 51 个协同对、由 LLVM 22.1.0-rc2 生成，复用时应搭配同版本的三套优化工具链。
- 训练阶段并行日志输出修正：多文件并行处理时各线程各自 `print` 多个参数、分多次写入标准输出，不同文件的输出会在同一行内相互穿插（如 `Processing:Processing: a.ll`）；`utils/common.py` 新增线程安全输出函数 `_log_line`（模块级线程锁内拼好整行后一次写出并刷新），`PassSyner._process_file` 的进度行与结果行全部改经它输出、统一加 `[序号/总数]` 前缀且结果行带文件名便于对照，`FindSynerPasses` 开头新增“共 N 个 `.ll` 文件、并行线程 M 个”的起始行；`_report_opt_failure` 的 stderr 输出同样在锁内整行写出；Readme 训练阶段说明同步更新。
- 协同对分析阶段补充总量输出：`FindSynerPasses` 在所有文件处理完后打印“协同对生成总数: N 个（各文件求和，未去重）”（位于 project 模式全局剔除提示之前，便于与剔除数量对照），结束行改为同时给出保留协同对数与去重后的唯一协同对数（`协同对查找完成: X 个文件找到协同 pass 对，保留 A 个协同对，去重后 B 个唯一协同对.`）；`train.py` 写完 Step1 CSV 后新增“协同对枚举完成: 去重后共 B 个唯一协同对，已写入 <CSV 路径>”，与 `.meta.json` 中的 `pair_count` 一致；Readme 训练阶段说明同步更新。
- pass 列表生成阶段新增已知误编译类剔除：`function(structurizecfg)` 与观察/调试类、插桩类、`internalize` 等无益 Pass 一起在初始 Pass 列表生成时直接剔除，不再参与后续协同对查找与 GA 搜索（该 Pass 会让 bzip2/zlib/libpng/jpeg-6b/flex/jikespg/compiler 等项目产生功能错误的优化）。该 Pass 本质是 AMDGPU 专用的 CFG 结构化 Pass，不是普通的代码体积优化 Pass：AMDGPU 后端会在 `StructurizeCFG` 之前依次运行 `LowerSwitch`、`AMDGPUUnifyDivergentExitNodes`、`FixIrreducible`、`UnifyLoopExits`，单独执行 `function(structurizecfg)` 时这些前置条件均不存在，`switch`、不可规约 CFG、多出口 region 都会被错误处理——bzip2 的 `switch` 会被改成 `br i1 false`，仅加 `lower-switch` 仍会出现压缩数据损坏，需再配合 `fix-irreducible` 与 `unify-loop-exits` 才能正确工作。
- pass 列表生成阶段新增“CFG 结构化/规范化类”初始剔除：`unify-loop-exits` 与“已知误编译类”的 `structurizecfg` 分开归类，在初始 Pass 列表生成时直接剔除，不再参与协同对查找与 GA 搜索（该 Pass 要求 CFG 中所有终结指令为直接 `br`，遇到 `switch`/`indirectbr` 会 assert，Release 构建下实测 SIGSEGV；单独用于 bzip2/bzlib 时 `.text` 反而增加约 1.6%~1.9%，不是代码体积优化 Pass）。
- `passes_examples/` 下的预生成 Pass 列表同步移除上述两个 Pass（`passes_2118-gen.txt`、`passes_2210-gen.txt`、`passes_21.1.8.txt`、`passes_22.1.0.txt`），避免通过 `--passfile` 直接使用旧列表时又把它们带回来。
- 协同对库（`pair_library/`）按剔除 `structurizecfg`、`unify-loop-exits` 后的新 Pass 列表重新生成：51 个 Step1 协同对（CSV 与 `.meta.json` 成对）全部刷新，协同对合计由 20026 条变为 19120 条（x86 6524、riscv 6992、aarch64 5604），新库中不再包含这两个 Pass 的协同对（旧库各 CSV 中有 1~62 处不等）；48 份 CSV 内容更新，compiler（x86/riscv）与 jikespg-1.3（x86）共 3 份内容不变、仅元数据刷新；工具链仍为 LLVM 22.1.0-rc2、obj-size 口径、project 搜索范围，元数据同步更新协同对数量、数据集临时路径与生成时间；Readme 中 `--pair_library` 参数说明的协同对规模与分架构数量同步更新。
- pass 列表生成阶段新增“GPU/加速器专用类”剔除：`hipstdpar-interpose-alloc`、`hipstdpar-math-fixup`、`hipstdpar-select-accelerator-code`、`kernel-info` 与观察/调试类、插桩类、CFG 结构化/规范化类、已知误编译类、`internalize` 一样在初始 Pass 列表生成时直接剔除，不再参与后续协同对查找与 GA 搜索——本工具只做 CPU 代码体积优化，`hipstdpar-select-accelerator-code` 会把非加速器代码整段移除、等于直接制造“代码没了所以体积小了”的退化解，`hipstdpar-interpose-alloc`/`hipstdpar-math-fixup` 会改写分配与数学库调用（HIP stdpar 的 offload 语义，CPU 上不需要），`kernel-info` 只给函数打 GPU kernel 元数据；规则同时兜住 `amdgpu-*`/`amdgcn-*`/`si-*`/`nvptx-*`/`nvvm-*`/`gpu-*` 前缀，当前 x86/riscv/aarch64 工具链只构建各自后端、不会注册这些 pass，换用带 GPU 后端的工具链时会从注册表中冒出来并被同样剔除。`passes_examples/` 下的 `passes_2118-gen.txt`、`passes_2210-gen.txt` 同步移除上述 4 个 Pass（`passes_21.1.8.txt`、`passes_22.1.0.txt` 本就不含），Readme 训练阶段说明同步更新。
- 候选管线中的 instcombine 放宽为不校验收敛：LLVM 的 instcombine 收敛自检会在“最后一轮之后仍有改动”时直接 `report_fatal_error`（`Instruction Combining on <函数> did not reach a fixpoint after 1 iterations`），整个 opt 退出；触发它的 IR 本身合法（verify 通过），官方 opt 跑同一条管线同样会挂，属于 LLVM 自身健壮性问题。实测本仓库 x86 数据集 `-passes='module(iroutliner),function(instcombine)'` 在 1_29.ll 上即命中，此前这类候选会被当成 opt 失败——训练阶段记为组合级失败并跳过、GA 阶段计数回退原始 IR 视为无收益，合法协同对/序列被白丢。`utils/common.py` 新增 `relax_instcombine_fixpoint`（把未带参数的 `function(instcombine)`/`instcombine` 改写为 `function(instcombine<no-verify-fixpoint>)`，只影响收敛自检、输出 IR 依旧合法，`RUYITUNER_RELAX_INSTCOMBINE=0` 可关闭），`get_instrcount` 构造自定义序列管线时在 `fix_loop_nesting` 之前调用；`real_compile.py` 实际编译阶段同步套用同一改写，保证评分与真实编译口径一致；Readme 环境变量说明同步更新。
- `fix-irreducible` 归入“CFG 结构化/规范化类”初始剔除（与 `unify-loop-exits` 合并为 `^(?:unify-loop-exits|fix-irreducible)$`）：两者都要求 CFG 中所有终结指令为直接 `br`，遇到 `switch`/`indirectbr` 会 assert/崩溃（实测 CSiBE bzip2-1.0.2 的 `decompress.ll` 上单跑 `fix-irreducible` 即 SIGSEGV，x86 与 riscv 工具链均为 rc=139），且都不是代码体积优化 Pass；它在定长合成测试 IR 上能通过运行时验证，若不在此阶段剔除就会进入协同对查找与 GA 搜索图，只能靠搜索中途的元凶剔除兜底。`passes_examples/` 四个预生成列表同步移除该 Pass，Readme 训练阶段说明同步更新。
- 新增 `--reuse_seq`：复用已有的 Step2 pass 序列跳过训练与 GA 优化、直接重做实际编译对比。复用文件按优化工具链架构与项目名自动匹配（`Step2_<项目名>_<架构>_PassList.csv`，依次在 `--seq_library` 与 `output/` 中查找；`--seq_library` 无默认值，不传时只搜 `output/`）；仅 `--input_type c` 且 `--search_scope project` 可用（只有该流程会写出 Step2 序列），与 `--reuse_pairs`/`--only_train`/`--only_run` 互斥；复用前检查序列中的 pass 是否仍注册在当前 opt、文件名架构后缀与数据集架构是否一致、以及配套 Result.json 的优化等级/序列内容/文件数/opt 版本（全部 pass 均不存在时报错退出，其余只警告）。`ruyituner.py` 把复用文件匹配抽成 `_reuse_name_candidates`/`_find_reuse_file`，供协同对与 pass 序列共用（`--reuse_pairs` 行为不变）；`scripts/real_compile.py` 新增 `--seq_csv`（显式指定待实际编译的序列）与 `--baseline_tools_path`，基线优先复用配套 Result.json，缺失、无法解析或优化等级与本次 `--opt-level` 不一致时按基线清单现场用 `clang -O<level> -c` 重算（与 GA 评分口径一致），Step3 留存文件与屏幕输出的基线行标注来源“来自前一步 GA 输出”/“本次现场重算”（批量脚本的指标解析兼容两种写法）；`scripts/run_csibe.py` 新增 `--reuse_seq`/`--seq_library` 透传并在汇总文件头标注 pass 序列来源；Readme 用法示例、参数说明、实际编译对比阶段说明与注意事项同步更新。
- 新增回归测试体系：`tests/test_ruyituner.py` 基于标准库 `unittest`，共 54 个用例，运行 `python3 -m unittest discover -s tests -v` 约 3 秒完成，**不依赖任何 LLVM 工具链**——pass 列表生成流程在临时目录里放一个假 `opt` 脚本（按参数返回预设的 `--print-passes`/IR/退出码），其余外部依赖（pass 注册表、opt 版本）用 `mock` 替换。覆盖：pass 列表生成（分类解析与 section 顺序、观察/插桩/内部化/CFG 结构化/GPU/已知误编译六类剔除及各类剔除数量、运行时失败与空模块剔除、`--keep_instrumentation`/`--extra_exclude`/`--no_parse_check`、`RUYITUNER_SHOW_EXCLUDED_PASSES`）、复用文件匹配与一致性检查（`_reuse_name_candidates` 的架构候选与去重、`find_reuse_paircsv`/`find_reuse_passlist` 的库目录优先与找不到时的报错、`check_reused_passlist`/`check_reused_paircsv` 的注册表/架构/Result.json/`.meta.json` 检查）、`fix_loop_nesting`/`relax_instcombine_fixpoint`、`get_inst_count` 文本口径、`dataset_output_name`/`dataset_arch_name`、`build_train_cmd`/`build_real_compile_cmd`，以及 `run_csibe.py --dry_run` 对 `--reuse_seq`/`--seq_library`/`--reuse_pairs` 的透传；Readme 项目结构树与新增“运行测试”一节同步更新。
- 优化阶段新增搜索空间扩展：GA 节点从“仅协同对端点”扩展为“协同对端点 + 当前优化工具链生成并验证过的完整 pass 列表 + `default<O1>`/`default<O2>`/`default<O3>`/`default<Os>`/`default<Oz>` 五个整条默认管线别名”，后两部分没有协同对边，以孤立节点形式进入种群（可作单元素序列或序列起点），使未形成协同对的 pass 以及“在已优化 IR 上再跑一整轮默认管线”这类候选也能被搜索到。`utils/GA.py` 新增 `_merge_nodes`，两个 GA 入口（`LeverageSyner_GA_codesize_file`/`LeverageSyner_GA_codesize_project`）新增 `extra_nodes` 参数；`run.py` 新增 `--passfile`（指定 pass 列表，缺省时现场调用 `train.py --gen_passlist_only` 生成到临时目录，实测约 1 秒）、`--no_expand_nodes`（关闭扩展、退回旧行为）与 `--num_workers`，启动时打印扩展后的节点规模；`ruyituner.py` 把训练用的 `--passfile` 透传给 `run.py`，避免优化阶段重复生成。`check_reused_passlist` 把 `default<Ox>` 视为已知写法（它不在 `opt --print-passes` 注册表中），复用含该元素的序列时不再误报未知 pass。冒烟实测：`datasets/ll_files/x86/1_17.ll` 上扩展后最优 `cgscc(attributor-cgscc)` 得 0.93%（关闭扩展为 0%）；两文件 project 模式最优序列直接是 `default<Os>`，整体缩减率 7.22%。测试新增 `_merge_nodes`、`default<Ox>` 复用检查与 `run.py --help` 新参数共 6 个用例（合计 60 个）；Readme 工作流程、优化阶段与参数说明同步更新。
- 优化阶段允许序列内重复 pass 并给交叉/变异加长度上限：`utils/GA.py` 新增模块级常量 `GA_MAX_SEQ_LEN=60` 与两个算子函数——`_ga_crossover(parent1, parent2, max_len)` 以两父代共有的 pass 为切点交换尾部、超过上限时从尾部截断（避免"更长→略优→被选中→交叉更长"的棘轮效应把序列推到几百个 pass），`_ga_mutate(path, mutation_rate, nodes, graph, max_seq_len)` 不再强制去重（部分项目的最优序列本身就是"同一段 pass 反复执行"，如 lwip/jikespg，去重会让这类解无法表示），并从"沿协同对图扩展 / 追加 / 删除 / 替换 / 交换 / 截断"6 种算子中按权重随机施加 1~2 个；`_ga_search` 新增 `max_seq_len` 参数，每代以"当前最优序列长度（不少于初始种群长度）"作为交叉子代上限；两个 GA 入口新增 `max_seq_len` 参数，`run.py` 新增 `--max-seq-length`（默认 60）。算子抽成模块级函数后可用 mock 精确制造随机选择，测试新增 12 个用例（`GA_MAX_SEQ_LEN` 取值、交叉截断/无共同节点、变异未触发、append 允许重复、append/extend 受长度上限约束、delete/replace/swap/truncate/extend 各算子，合计 72 个）；Readme 遗传算法简介、新增"交叉与变异"段落与参数说明同步更新。
- 优化阶段增加初始种群种子与已有序列热身：`utils/GA.py` 新增 `_rank_single_pass_seeds`（把候选 pass 按“在最大的几个文件上单独执行”的缩减率排名，单 pass 取前 16 名、两两组合在不超过 4 个文件上试算后取前 8 名，作为初始种群前排的种子）、`_is_better_cost`/`_prefer_warm_sequence`（带 5e-5 容差的比优）与 `_ga_search(init_paths=...)`（重建种群时同样使用种子），两个 GA 入口因此不再完全依赖随机游走碰运气；`--search_scope project` 新增跨架构热身：`utils/common.py` 新增 `ARCH_SUFFIXES` 与 `collect_warm_candidates`，按 `Step2_<项目名>_<架构>_PassList.csv` 匹配同名项目已有序列（先本架构、再其它架构、最后无架构后缀的名字；目录先 `--seq_library` 再输出目录；内容相同的序列只保留一条），pass 名与架构无关故其它架构搜到的序列可直接迁移，每条都在全部文件上评分并作为种子，GA 结束后再与它们比优——新结果缩减率领先不足 5e-5 时保留 GA 结果，已有序列更优时直接采用并回写，保证热身序列不因 GA 随机性丢分；`scripts/run.py` 新增 `--seq_library` 并在 project 模式提前确定输出目录与项目名以收集热身候选。冒烟实测：两文件 project 模式以 `default<Os>`（7.22%）为种子搜到 10.48%，再用该 10.48% 序列作热身、限制 `--no_expand_nodes --max-seq-length 1` 使 GA 只到 5.04% 时正确打印“已有序列更优”并采用热身序列。测试新增 `_is_better_cost`/`_prefer_warm_sequence`/`_rank_single_pass_seeds`/`collect_warm_candidates` 与 `run.py --help` 新参数共 7 个用例（合计 79 个）；Readme 优化阶段新增“初始种群与已有序列热身”段落与 `--seq_library` 参数说明。
- 新增顶层 `--sysroot` 参数：等价于在 `--c_flags` 中追加 `--sysroot=<路径>`，用于交叉工具链缺头文件的场景（如 RISC-V 裸机 newlib 缺 `dirent`/`lstat`/`utime`，需指向 `/opt/riscv/sysroot`），免得手工拼 `--c_flags`。`ruyituner.py` 新增 `merge_clang_flags`（Makefile.in 自动解析参数 → `--sysroot` → 用户显式 `--c_flags`，用户参数放最后，与 clang “后者覆盖”语义一致，显式 `--c_flags` 中的 `--sysroot` 仍可覆盖本参数），`--sysroot` 相对路径统一转为绝对路径（C→IR 与实际编译都在数据集根目录下执行，相对路径会以数据集根为基准解析），并打印实际使用的 sysroot、路径不存在时告警、`--input_type ll` 时提示该参数被忽略；合并后的参数串随基线清单与实际编译对比阶段一并生效（`real_compile.py` 的直通回退编译与基线现场重算都用同一串参数，评分与真实编译口径一致）。`scripts/run_csibe.py` 的 riscv sysroot 改为用顶层 `--sysroot` 追加（aarch64 的 `--target` 仍走 `--c_flags`）。实测 RISC-V 工具链编译含 `#include <dirent.h>` 的源码：不带 sysroot 失败（newlib 无 dirent.h），加 `--sysroot /opt/riscv/sysroot` 后成功生成 .ll；单文件项目端到端训练流程跑通。测试新增 `merge_clang_flags`（空、仅自动参数、sysroot 转绝对路径与顺序、用户参数优先）与 `ruyituner.py --help`/`run_csibe --dry_run` 的 `--sysroot` 用例共 6 个（合计 85 个）；Readme 参数说明、交叉工具链示例与批量脚本说明同步更新。
