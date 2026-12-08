# RuyiTuner

基于优化协同效应分析的 LLVM 调优工具，自动挖掘优化间的协同效应，搜索代码体积/性能最优的优化序列。

## 项目简介

RuyiTuner 是一款基于优化协同效应分析的 LLVM 编译优化调优工具，在目标架构的 LLVM IR 上自动搜索能够最大化缩减代码体积/提升性能的优化序列。与固定的传统优化流水线（如 -O3/-Oz）不同，RuyiTuner 通过实际运行数据、挖掘优化"协同效应"，找出一些优化组合——这些组合所产生的优化效果优于各优化的单独优化效果，并以这些协同对为搜索空间、基于遗传算法搜索最优的优化序列。对 C 源码项目（`--input_type c` 且 `--search_scope project`），还会用搜索到的最优序列实际编译源码（scripts/real_compile.py），输出真实编译口径下的按优化序列实际编译后总大小与实际代码体积缩减率，验证优化收益。

![工作流程图](./RuyiTuner-principle-diagramV2.0.png)

工作流程在实现上可以分为三个阶段：

1. **训练阶段** (train.py): 首先根据所用 LLVM 工具链版本自动生成匹配的 Pass 列表——从 `opt --print-passes` 读取注册表，剔除观察/调试类、插桩类、CFG 结构化/规范化类的 `unify-loop-exits` 与 `fix-irreducible`（两者都要求 CFG 中所有终结指令为 `br`，单独用于含 `switch`/`indirectbr` 的通用 IR 会 assert/崩溃——后者在 CSiBE bzip2 的 `decompress.ll` 上实测 SIGSEGV，且都不是代码体积优化 Pass，在合成测试 IR 上却能通过验证，所以必须在生成阶段就剔除）、GPU/加速器专用类的 `hipstdpar-interpose-alloc`/`hipstdpar-math-fixup`/`hipstdpar-select-accelerator-code`/`kernel-info` 等（本工具只做 CPU 代码体积优化：`select-accelerator-code` 会把非加速器代码整段移除、直接制造“代码没了所以体积小了”的退化解，其余分别改写分配与数学库调用、或只给函数打 GPU kernel 元数据；`amdgpu-*`/`amdgcn-*`/`si-*`/`nvptx-*`/`nvvm-*`/`gpu-*` 前缀一并兜住，换用带 GPU 后端的工具链时同样剔除）、已知会误编译的 `structurizecfg`（AMDGPU 专用 CFG 结构化 Pass，单独用于通用 IR 时缺少 `LowerSwitch`/`AMDGPUUnifyDivergentExitNodes`/`FixIrreducible`/`UnifyLoopExits` 等前置处理，会错误处理 `switch`、不可规约 CFG 和多出口 region）以及会清空整个模块的 `internalize` 等无益 Pass，并对每个候选 Pass 进行运行与输出可解析性双重验证；随后对数据集中的每个 .ll 文件逐一测试所有单 Pass 与 Pass 对组合，找出"组合效果严格优于单 Pass"的协同对；单独运行即失败（opt 崩溃或输出无法统计）的 Pass 按文件剔除、不再参与该文件的 Pass 对组合测试，两个 Pass 单独可用但组合后失败则只跳过该组合（该组合不计入协同对，不会出现在最终输出的协同对列表 `Step1_<项目名>_<架构>_EnumeratedPairs.csv` 中）；`--search_scope project` 时进一步把"在任一文件上单独运行即失败"的 Pass 汇总成全局黑名单，最终输出的协同对列表中不再含有这些 Pass（避免优化阶段为项目公共序列评分时再次触发它们的崩溃）。**输出产物**：`output/Step1_<项目名>_<架构>_EnumeratedPairs.csv`（全部文件协同对的去重枚举，供优化阶段使用；架构后缀取自数据集 .ll 内嵌 target triple，用于区分不同架构，项目名已含架构名或取不到架构时不追加）（对应工作流程图 1-3 部分）。

2. **优化阶段** (run.py): 以训练得到的协同对为有向图搜索空间（GA 节点 = 协同对端点 + 当前工具链的完整 pass 列表 + `default<O1..Oz>` 整条默认管线，后两者以孤立节点形式进入种群，使未形成协同对的 pass 也能进入候选序列；`--no_expand_nodes` 可退回只使用协同对端点），基于遗传算法搜索最优 Pass 序列；适应度定义为相对指定优化等级基线（`--opt-level`，默认 Oz）的指令数缩减比例 `(基线指令数 - 优化后指令数) / 基线指令数`，最终输出每个文件的最优 Pass 序列、代码缩减率与当前整体平均缩减率；`--search_scope project` 时改为按文件大小加权的整体缩减率 `(Σ基线 − Σ优化后) / Σ基线`，为全部文件寻找一条公共序列。**输出产物**：project 模式下把最优 pass 序列写入 `output/Step2_<项目名>_<架构>_PassList.csv`（每行一个 pass、保持顺序），并把基线/优化后大小与整体缩减率写入 `output/Step2_<项目名>_<架构>_Result.json`，供实际编译对比阶段复用；file 模式仅逐文件打印、不落盘（对应工作流程图 4-5 部分）。

3. **实际编译对比阶段** (real_compile.py): 仅 C 输入且项目模式（`--input_type c` 且 `--search_scope project`）时执行，由 ruyituner.py 调用——读取优化阶段写出的 `Step2_<项目名>_<架构>_PassList.csv` 与 `Step2_<项目名>_<架构>_Result.json`（`--reuse_seq` 时读取复用的序列文件；Result.json 缺失或其中优化等级与本次不一致时，按基线清单现场用 `clang -O<level> -c` 重算基线），用找到的最优序列实际编译源码（前端 IR 复用 C→IR 阶段生成的 .ll，管线 `opt 序列 → llc pic` 与评分口径一致，失败回退 clang 直通编译），.o 输出到 `output/<项目名>_<架构>/`，最终输出 clang 基线大小、按优化序列实际编译后总大小与实际代码体积缩减率，并把本阶段关键数据留存到 `output/Step3_<项目名>_<架构>_data.txt`（对应工作流程图 6 部分）。

**版本与架构无关**：RuyiTuner 不绑定特定 LLVM 版本或目标架构,目标架构完全由输入的LLVM目标架构决定，天然支持 x86、RISC-V 等架构。

## 环境要求

- Python 3.7+，依赖 pandas（安装：`pip install pandas`）
- LLVM 工具链
  - RuyiTuner 对 LLVM 版本没有硬性要求，较新版本的 LLVM 工具链均可使用，只需搭配与该版本匹配的 pass 列表（可手动构建，或由 train.py 自动生成，详见使用方法）。
  - 不同构建之间的区别仅在于指令计数方式：使用 `-DLLVM_FORCE_ENABLE_STATS=ON`（或 `-DLLVM_ENABLE_ASSERTIONS=ON`）构建的 opt 可通过 `opt -passes=instcount -stats` 进行指令计数；使用未启用统计（如默认 Release）构建的 opt 时，RuyiTuner 会自动回退为对 IR 文本的统计。两种方式计数结果基本一致，互不影响正确性。
  - RuyiTuner 支持基线/优化两条独立工具链：`--baseline_tools_path` 为基线工具链（用于基线的直接编译/统计），`--opt_tools_path` 为优化工具链（用于 clang/opt/llc 三段过程），缺省与基线工具链相同；原参数名 `--llvm_tools_path` 已更名为 `--baseline_tools_path`（旧名兼容保留）。
  - RuyiTuner 输入文件为 LLVM IR（`--input_type ll`）：优化工具链仅需 opt；输入文件为 C 源码（`--input_type c`，支持 .c 与预处理后的 .i）：优化工具链还需 clang（`ninja clang`），用于先将源文件编译为 .ll 再走后续训练与优化流程。计数方式使用 `--count_mode obj-size`（统计 .o 文件 .text 段字节大小）：优化工具链还需 llc 与 llvm-size（`ninja llc llvm-size`），基线工具链需 clang（直接编译源码成 .o 统计基线）。
- 环境变量（可选）：opt 执行失败时默认静默处理（自动回退为原始 IR 计数），设置 `RUYITUNER_SHOW_OPT_FAILURES=1` 可恢复逐条失败信息输出，便于排查崩溃的 pass 组合。生成 pass 列表时被剔除 pass 的具体清单与原因默认不打印（仅输出剔除数量），设置 `RUYITUNER_SHOW_EXCLUDED_PASSES=1` 可恢复逐条输出，便于排查被剔除的 pass；协同对查找中按文件剔除与 project 模式全局剔除的失败 pass 提示直接打印具体名称，不受该变量控制。opt/llc/clang/llvm-size 等工具子进程的超时秒数默认 180（`RUYITUNER_TOOL_TIMEOUT` 可覆盖），超时按失败回退，防止个别 pass/序列挂起导致批量任务永久阻塞；单次工具子进程的地址空间上限默认 6144 MB（`RUYITUNER_TOOL_MEMORY_MB` 可覆盖，0 表示不限制，通过 util-linux 的 `prlimit --as` 施加），避免个别 pass 组合让 opt 内存指数级膨胀后触发内核 OOM killer 连带杀掉并行进程；工具被信号杀死（负退出码，如内存超限 abort）时始终打印一行 `[tool error] <工具>: rc=-N`，同类提示最多 20 条，不受 `RUYITUNER_SHOW_OPT_FAILURES` 控制——这类失败 stderr 往往为空，静默后只剩一句难以定位的“计数不可用”；管线里的 `function(instcombine)` 默认改写为 `instcombine<no-verify-fixpoint>`（规避 instcombine 收敛自检导致的整条 opt 退出），设置 `RUYITUNER_RELAX_INSTCOMBINE=0` 可关闭该改写；训练阶段对超时的 pass 按文件维护黑名单（同一 pass 超时一次后本文件不再重复尝试），对单独运行即失败（opt 崩溃或输出无法统计）的 pass 同样按文件剔除、不再参与协同对的组合测试；GA 搜索逐代打印当前最优缩减率。GA 超参同样可用环境变量覆盖：`RUYITUNER_GA_POPULATION`（种群规模，默认 100）、`RUYITUNER_GA_GENERATIONS`（迭代代数，默认 10）、`RUYITUNER_GA_SAMPLE_FILES`（项目模式抽样评分的文件数上限，默认 24，0 表示不抽样）、`RUYITUNER_GA_JUMP_REVIEW`（置 0 关闭抽样评分下的全文件跳变复核）、`RUYITUNER_GA_JUMP_REVIEW_MAX`（复核次数上限，默认 5）、`RUYITUNER_GA_POLISH_ROUNDS`（GA 后局部搜索轮数，默认 3，0 关闭）、`RUYITUNER_GA_FULL_POLISH_ROUNDS`（硬约束重搜后的局部搜索轮数，默认 2）；非法值按默认值处理。C→IR 的临时缓存目录默认结束后删除（编译失败提前退出时也会删），设置 `RUYITUNER_KEEP_IR=1` 可保留该目录并打印路径，便于事后查看中间 IR。

## 项目结构

```
├── datasets/            # 测试数据集 (.ll IR 与 C 源码)
│   ├── ll_files/        # LLVM IR 数据集
│   │   ├── x86/         #   x86架构: clang从C++源码生成(含main+scanf/printf), 内嵌x86_64 target triple
│   │   └── riscv/       #   RISC-V架构: 交叉clang从C++源码生成, 内嵌riscv64 target triple+datalayout
│   └── c_files/         # C源码: CSiBE v2.1.1基准测试套件(供--input_type c使用)
├── output/              # 各阶段输出结果
│   ├── csibe_cache/                              # run_csibe.py: 下载的官方源码包与解压后的数据集(不进 git)
│   ├── Step1_<项目名>_<架构>_EnumeratedPairs.csv # 训练阶段: 枚举的所有协同对(项目名=目录名或单文件名, 架构取自数据集 .ll 的 target triple)
│   ├── Step2_<项目名>_<架构>_PassList.csv         # 优化阶段(project模式): 找到的最优 pass 序列, 每行一个 pass
│   ├── Step2_<项目名>_<架构>_Result.json          # 优化阶段(project模式): 基线/优化后大小与整体缩减率
│   ├── <项目名>_<架构>/                           # 实际编译对比阶段: 按最优序列实际编译出的 .o 文件
│   ├── Step3_<项目名>_<架构>_data.txt             # 实际编译对比阶段: 单项目跑完后留存的本阶段关键数据
│   ├── CSiBE_build_summary.txt                    # run_csibe.py 批量运行后各项目实际编译对比阶段输出的汇总
│   └── CSiBE_build_data.tsv                       # run_csibe.py 批量运行后自动生成的数据表格
├── pair_library/       # 协同对库: 保存训练得到的 Step1 协同对供 --reuse_pairs 复用 (当前含 CSiBE v2.1.1 全部 17 个项目 × 3 架构(x86/riscv/aarch64) 共 51 个协同对, 均由 LLVM 22.1.0-rc2 生成, 每个 CSV 配 .meta.json 元数据)
├── seq_library/        # 序列库: 保存优化阶段找到的 Step2 pass 序列供 --reuse_seq 复用 (当前含 CSiBE v2.1.1 全部 17 个项目 × 3 架构共 51 条 Os 序列, 均为 LLVM 22.1.0-rc2 的 build-*-22.1.0-opt 工具链生成, 每条 PassList.csv 配 Result.json 记录基线与缩减率)
├── passes_examples/    # pass列表的一些示例文件
│   ├── passes_21.1.8.txt              # 手动筛选的LLVM 21.1.8版本的pass列表
│   ├── passes_22.1.0.txt              # 手动筛选的LLVM 22.1.0版本的pass列表
│   ├── passes_2118-gen.txt            # 自动生成的LLVM 21.1.8版本的pass列表
│   ├── passes_2210-gen.txt            # 自动生成的LLVM 22.1.0版本的pass列表
├── ruyituner.py         # 一键入口：依次执行训练(train.py)与优化(run.py)
├── CHANGELOG.md         # 版本变更记录
├── scripts/             # 主要执行脚本
│   ├── train.py         # 训练脚本：发现协同Pass对（含pass列表自动生成）
│   ├── run.py           # 运行脚本：基于协同对使用GA优化代码
│   ├── real_compile.py  # 实际编译对比脚本：用GA找到的最优序列实际编译源码输出缩减率
│   ├── run_csibe.py       # 批量运行脚本：为CSiBE各项目构造三架构命令批量运行并汇总(编译参数由ruyituner自动解析Makefile.in)
│   └── utils/           # 工具模块
│       ├── GA.py        # 遗传算法实现
│       ├── PassSyner.py # Pass协同效应分析
│       └── common.py    # 公共工具函数
├── tests/               # 回归测试 (标准库 unittest, 不依赖 LLVM 工具链)
├── Readme.md            # 项目说明文档
```

## 详细说明

### 1. 一键完成训练与优化（ruyituner.py）

ruyituner.py 是对 train.py 和 run.py 的封装，一次调用即可依次完成训练与GA优化两个阶段；`--input_type c` 且 `--search_scope project` 时，GA 优化之后还会由 `scripts/real_compile.py` 用找到的最优序列实际编译源码（前端 IR 复用 C→IR 阶段生成的 .ll，管线与评分口径一致），与前面计算出的基线对比并输出实际代码体积缩减率。输入为数据集目录与 LLVM 工具链路径，输入文件类型由 `--input_type` 指定（ll=LLVM IR；c=C 源码，先用工具链中的 clang 生成 .ll 到临时缓存目录再走后续流程，结束后自动清理）；训练阶段输出协同 Pass 对 CSV（Step1），优化阶段输出每个文件的最优 Pass 序列与得分。全流程可由 ruyituner.py 一键完成，也支持单独训练（train.py）或单独优化（run.py）

**使用演示：**

```bash
# 完整流程：训练 → 用训练得到的协同Pass对做GA优化
python3 ruyituner.py \
    --dataset ./datasets/ll_files/x86 \
    --input_type ll \
    --baseline_tools_path /llvm_dir/build/bin

# 仅训练，不优化
python3 ruyituner.py \
    --dataset ./datasets/ll_files/x86 \
    --input_type ll \
    --baseline_tools_path /llvm_dir/build/bin \
    --only_train

# 仅优化（复用已有的Step1_x86_EnumeratedPairs.csv）
python3 ruyituner.py \
    --dataset ./datasets/ll_files/x86 \
    --input_type ll \
    --baseline_tools_path /llvm_dir/build/bin \
    --only_run \
    --paircsv ./output/Step1_x86_EnumeratedPairs.csv

# 复用已有协同对直接进行GA优化（跳过训练）：第一次不带--reuse_pairs运行训练后，
# output/下会生成Step1_<项目名>_<架构>_EnumeratedPairs.csv协同对文件；该文件可留在
# output/不动，也可保存（复制/移动）到pair_library/（协同对库目录）长期留存，供后续
# 多次复用；第二次运行加--reuse_pairs即跳过训练直接进行GA优化，复用文件由优化工具链
# 架构与项目名自动匹配（依次在pair_library/与output/中查找）；
# pair_library/当前保存的51个协同对均由LLVM 22.1.0-rc2生成，复用时应使用同版本优化工具链
python3 ruyituner.py \
    --dataset ./datasets/c_files/CSiBE-v2.1.1/bzip2-1.0.2 \
    --input_type c \
    --baseline_tools_path /llvm_dir/build/bin \
    --search_scope project \
    --reuse_pairs

# 复用已有 pass 序列直接做实际编译对比（跳过训练与GA优化）：某次 C 输入项目模式运行后，
# output/下会生成Step2_<项目名>_<架构>_PassList.csv与Step2_<项目名>_<架构>_Result.json；
# 加--reuse_seq即按项目名与架构自动匹配该序列（依次在--seq_library与output/中查找），
# 只重做实际编译对比；基线优先复用Result.json，缺失或优化等级不一致时现场用clang重算
python3 ruyituner.py \
    --dataset ./datasets/c_files/CSiBE-v2.1.1/bzip2-1.0.2 \
    --input_type c \
    --baseline_tools_path /llvm_dir/build/bin \
    --search_scope project \
    --reuse_seq

# 输入为C源码：先用clang生成.ll到临时缓存目录，训练+优化结束后自动清理；用 .o 文件的text部分大小作为评分口径（要求工具链同时包含opt与llc）;旧式C代码（K&R/C89，如CSiBE的compiler基准）需用--c_std指定C标准，否则隐式函数声明导致编译失败；依赖自定义编译宏的基准（如flex需-DHAVE_CONFIG_H，否则flexdef.h不包含标准头）可用--c_flags追加参数。
python3 ruyituner.py \
    --dataset ./datasets/c_files/CSiBE-v2.1.1/flex-2.5.31 \
    --input_type c \
    --baseline_tools_path /llvm_dir/build/bin \
    --count_mode obj-size \
    --c_std gnu89 \
    --c_flags '-DHAVE_CONFIG_H'

# 预处理后的C源码(.i)数据集（如lwip-0.5.3.preproc）同样支持；旧式代码需--c_std gnu89避免隐式声明报错
python3 ruyituner.py \
    --dataset ./datasets/c_files/CSiBE-v2.1.1/lwip-0.5.3.preproc \
    --input_type c \
    --baseline_tools_path /llvm_dir/build/bin \
    --count_mode obj-size \
    --c_std gnu89
```

**参数说明：**
- `--dataset`: 数据集目录或单个 .c/.i 源文件（必选，训练与优化共用）
- `--input_type`: 输入文件类型 ll/c（必选）；ll=LLVM IR，走原有训练+优化路径；c=C 源码，先用clang（优先优化工具链`--opt_tools_path`下的clang，回退系统PATH）以`--ir-opt-level`指定的优化等级（缺省与`--opt-level`一致，默认Oz，`clang -<level> -S -emit-llvm`）把数据集目录下所有.c文件（以及预处理后的.i文件）编译为.ll（保持相对目录结构、并行编译；`--ir-opt-level O0`时附加`-Xclang -disable-O0-optnone`避免optnone属性），生成的.ll放入临时缓存目录并作为数据集走后续训练+优化，结束后自动清理（`RUYITUNER_KEEP_IR=1` 可保留）；任一源文件编译失败立即停止并输出详细错误信息（失败文件、完整命令、退出码与clang的stderr），不跳过失败文件继续；仅`.i`预处理文件因编译器已废弃内建（如远古GCC预处理展开的`__builtin_next_arg`）导致的失败例外：该类文件无法被现代clang编译，跳过并提示后继续
- `--c_std`: (可选) 传给clang的C语言标准（如gnu89），仅`--input_type c`时生效；不提供时，若数据集为CSiBE等自带Makefile.in的项目则自动默认为gnu89（与CSiBE官方构建的-ansi口径一致），否则不传`-std`参数；旧式C代码（K&R/C89）需要它，否则clang会因隐式函数声明报错
- `--c_flags`: (可选) 传给clang的额外编译参数（如`-DHAVE_CONFIG_H`，支持空格分隔多个），仅`--input_type c`时生效；不提供时，若数据集为CSiBE等自带Makefile.in的项目则自动解析其中CFLAGS的`-D`/`-U`/`-I`参数（`-I`相对路径按该Makefile.in所在目录解析为绝对路径，不存在的头文件目录丢弃并提示，解析后位于数据集目录之外的目录改为`-idirafter`追加——系统头文件优先，避免旧式兼容头与glibc冲突，SDL等系统缺失的头仍可用，`-w`/`-ansi`/`-fno-builtin`等不传），无需手工提供；显式提供时追加在自动解析参数之后，可覆盖同类自动参数；依赖autoconf生成头文件的基准（如flex）需要它；相对路径（如`-Iinclude`）以数据集根目录为基准解析；值以-开头时`--c_flags=-DHAVE_CONFIG_H`与`--c_flags '-DHAVE_CONFIG_H'`两种写法均可
- `--sysroot`: (可选) C 编译使用的 sysroot 目录，等价于在 `--c_flags` 中追加 `--sysroot=<路径>`，仅`--input_type c`时生效；相对路径按当前目录解析后转为绝对路径（编译在数据集根目录下执行，不转绝对路径会以数据集根为基准解析）；与 `--c_flags` 同时给出时，`--c_flags` 里的 `--sysroot` 排在后面、按 clang “后者覆盖”语义优先生效；随基线清单与实际编译对比阶段一并生效（两处用同一串 clang 参数，保证评分与真实编译口径一致）；交叉工具链缺头文件时（如 RISC-V 裸机 newlib 缺 `dirent`/`lstat`/`utime`）用它比手写 `--c_flags '--sysroot=…'` 更省事
- `--baseline_tools_path`: 基线工具链路径（必选）；用于基线的直接编译/统计（obj-size 口径下 clang -O<level> -c 编译源码成 .o，其余口径用其 opt 计算基线）；缺省同时作为优化工具链；原参数名 `--llvm_tools_path` 已更名（旧名兼容保留）
- `--opt_tools_path`: (可选) 优化工具链路径；用于 clang/opt/llc 三段过程（C→IR 转换、训练、GA 评分与实际编译对比）；缺省与 `--baseline_tools_path` 相同
- `--output_dir`: (可选) 训练输出目录，默认项目根目录下的output/，自动创建
- `--passfile`: (可选) 训练用的pass列表文件；不提供时由train.py自动生成（默认不写文件）
- `--paircsv`: (可选) 优化用的协同对CSV，默认`<output_dir>/Step1_<项目名>_<架构>_EnumeratedPairs.csv`
- `--reuse_pairs`: (可选) 布尔开关（默认false），传入即复用已有协同对跳过训练、直接进行GA优化；首次运行（不带本开关）训练得到的 Step1 协同对文件可留在 `output/` 不动，也可保存到 `pair_library/` 协同对库长期留存，第二次运行加本开关即可复用；复用文件由优化工具链架构与项目名自动匹配——候选架构依次取优化工具链opt的默认目标架构与数据集.ll内嵌triple的架构，按`Step1_<项目名>_<架构>_EnumeratedPairs.csv`命名在`--pair_library`目录与`output/`中依次查找（`pair_library/` 当前保存 CSiBE v2.1.1 全部 17 个项目 × 3 架构共 51 个协同对，均由 LLVM 22.1.0-rc2 工具链生成）；与`--paircsv`不能同时使用；复用前会检查协同对中的pass是否都存在于当前优化工具链opt的注册表、文件名架构后缀与数据集架构是否一致、以及伴随元数据(.meta.json)中的opt版本，不一致时输出警告（全部pass均不存在时报错退出）；`--input_type c`时C→IR编译仍会执行（GA评分需要.ll与基线清单）
- `--pair_library`: (可选) 协同对库存放目录，默认`<项目根目录>/pair_library`（仅`--reuse_pairs`时使用）；仓库自带的该目录现含 CSiBE v2.1.1 全部 17 个项目 × 3 架构共 51 个 Step1 协同对（CSV 与 .meta.json 成对，由 LLVM 22.1.0-rc2 的 `build-{x86,riscv,aarch64}-22.1.0-opt` 优化工具链以 `--count_mode obj-size`、`--search_scope project`、`--opt-level Os` 口径生成，协同对合计 29531 条：x86 10765、riscv 10875、aarch64 7891）
- `--reuse_seq`: (可选) 布尔开关（默认false），传入即复用已有 Step2 pass 序列跳过训练与GA优化、直接重做实际编译对比（仅`--input_type c` 且 `--search_scope project`，因为只有该流程会写出 Step2 序列）；序列文件由优化工具链架构与项目名自动匹配——按`Step2_<项目名>_<架构>_PassList.csv`命名在`--seq_library`目录与`output/`中依次查找；基线优先复用同名配套的`Step2_<项目名>_<架构>_Result.json`，文件缺失、无法解析或其中`opt_level`与本次`--opt-level`不一致时，按基线清单现场用 `clang -O<level> -c` 重算（与GA评分口径一致）；复用前会检查序列中的pass是否都存在于当前优化工具链opt的注册表、文件名架构后缀与数据集架构是否一致、Result.json中的优化等级/序列内容/文件数与本次是否一致，不一致时输出警告（全部pass均不存在时报错退出）；与`--reuse_pairs`/`--only_train`/`--only_run`不能同时使用；C→IR编译仍会执行（实际编译对比需要.ll与基线清单）
- `--seq_library`: (可选) 优化序列库存放目录（仅`--reuse_seq`时使用，无默认值，不传时只在`output/`中查找）；仓库自带的 `seq_library/` 现含 CSiBE v2.1.1 全部 17 个项目 × 3 架构共 51 条 Step2 序列（`Step2_<项目名>_<架构>_PassList.csv` 与配套的 `_Result.json` 成对），全部由 `build-{x86,riscv,aarch64}-22.1.0-opt` 优化工具链在 `--opt-level Os`、`--count_mode obj-size`、`--search_scope project` 口径下生成；库内序列固定为 Os 口径，用其它 `--opt-level` 复用时基线会按该等级现场重算（并打印提示）
- `--num_workers`: (可选) 训练并行线程数，默认16
- `--opt-level`: (可选) GA基线评分的优化等级O0/O1/O2/O3/Os/Oz，默认Oz（透传给run.py）
- `--ir-opt-level`: (可选) C→IR转换时clang的优化等级O0/O1/O2/O3/Os/Oz，缺省与`--opt-level`一致；仅`--input_type c`时生效（GA基线评分与实际编译对比仍使用`--opt-level`）
- `--count_mode`: (可选) 指令计数方式开关 auto/opt-stats/text/obj-size，默认obj-size（按.o的.text字节数统计，与实际编译对比阶段口径一致；ruyituner.py/train.py/run.py 默认均为此值）；`--input_type c` 搭配 `obj-size` 时，评分基线直接用 clang 以 `--opt-level` 优化等级把源文件编译为 .o 统计（`clang -O<level> -c`，不再经过 C→IR→opt 中间过程），其余组合基线仍按 IR 统计
- `--search_scope`: (可选) 最优pass序列的搜索范围 file/project，默认file（为每个文件各找一个，走现有流程）；project=为整个项目找一条公共序列（聚合适应度GA，按文件大小加权的整体缩减率评分）
- `--max-path-length`: (可选) GA初始种群中pass序列的最大长度（pass个数），默认2；仅约束初始种群的序列长度，交叉与变异产生的后代不受该上限约束
- `--max-seq-length`: (可选) 交叉与变异产生的序列长度上限，默认60；防止序列在进化中无限增长拖慢评分（`opt`+`llc` 每代要评 100 个个体，成本随长度线性上升）
- `--passlist_output`/`--no_parse_check`/`--keep_instrumentation`/`--extra_exclude`: (可选) 透传给train.py的pass列表生成参数
- `--only_train`/`--only_run`: (可选) 仅执行训练/仅执行优化，两者不能同时使用

### 2. 训练阶段：生成pass列表并发现协同Pass对

训练需要一份与所使用LLVM版本匹配的pass列表（passes_XXXX.txt），可以手动选择构建，也可以由train.py自动生成；自动生成的pass列表会检查输出IR是否可以被opt重新解析，剔除不可用的pass，避免在训练和优化阶段出现问题。可自主添加LLVM Pass到passes_XXXX.txt文件中以及训练文件到datasets文件夹中作为补充。训练脚本会分析指定数据集中的 .ll 文件，识别具有协同效应的Pass组合，并输出协同对枚举 CSV 文件（Step1_<数据集名>_<架构>_EnumeratedPairs.csv）。

**协同对的发现过程：** 对数据集中的每个 .ll 文件分别执行以下两步：

- **单 Pass 筛选**：把候选 pass 列表中的每个 pass 单独作用于该文件（`opt -passes=<pass>`）并统计指令数；凡是比原始 IR 指令数更少的 pass，进入"有效 pass"集合；
- **两两配对**：对每个有效 pass 作为序列后段 B，与全部候选 pass 依次组成两段序列 `[A, B]`（A 在前、B 在后）运行并统计指令数；若 `[A, B]` 的指令数比 B 单独运行时更少（即加入 A 能带来额外收益），则把 `(A, B)` 记为协同对。

训练阶段按文件并行处理（`--num_workers`），屏幕上的进度行与结果行统一带 `[序号/总数]` 前缀并按整行输出，多文件并行时各文件输出不会相互穿插。

计数失败的处理分三档：某个 pass 单独运行就让 opt 崩掉或输出无法统计时，该 pass 记入本文件的失败黑名单（后续不再与任何 pass 组合尝试）；两个 pass 单独可用但组合后失败时只跳过该组合、不归因到某个 pass；连原始 IR 都统计不了（工具被内存上限终止、进程被杀、并发过高拿不到资源）时先重试一次原始 IR 计数，仍不行才快速失败并输出 `训练阶段计数不可用: <文件名> 的原始 IR 无法统计 (工具链: …)`——训练阶段拿不到基线就无法枚举协同对，快失败比默默算错安全。

所有文件找到的协同对汇总去重后，写入 Step1_<数据集名>_<架构>_EnumeratedPairs.csv（数据集为目录时取目录名，为单个 .ll 文件时取文件名；文件名后追加数据集 .ll 内嵌 target triple 的架构名，项目名已含架构名或取不到架构时不追加；枚举全部唯一协同对，供优化阶段的 GA 使用）。训练结束时会输出协同对生成总数（各文件求和、未去重）、project 模式的全局剔除跳过数量、保留数量与去重后的唯一协同对数量，以及实际写入 Step1 的条目数。

**使用演示：**

```bash
mkdir -p output
cd scripts

# 手动指定pass列表进行训练（--output_dir也可省略，默认使用项目根目录下的output/）
python3 train.py \
    --dataset ../datasets/ll_files/x86 \
    --opt_tools_path ../llvm_dir/build/bin \
    --output_dir ../output \
    --passfile ../passes_examples/passes_2210-gen.txt

# 不提供--passfile，自动生成与LLVM版本匹配的pass列表后进行训练（--output_dir也可省略,默认使用项目根目录下的output/；pass列表默认不写文件，除非指定--passlist_output）
python3 train.py \
    --dataset ../datasets/ll_files/x86 \
    --opt_tools_path ../llvm_dir/build/bin \
    --output_dir ../output

# 仅生成pass列表，不训练
python3 train.py \
    --gen_passlist_only \
    --opt_tools_path ../llvm_dir/build/bin \
    --passlist_output ../passes_XXXX.txt
```

**参数说明：**
- `--dataset`: 包含 .ll 文件的数据集目录（必选）
- `--opt_tools_path`: 优化工具链路径，包含opt（必选，由 ruyituner.py 传入；pass 枚举与协同对发现均属优化过程）
- `--output_dir`: (可选) 输出结果保存目录；未指定时自动创建并使用项目根目录下的output目录
- `--passfile`: (可选) LLVM Pass列表文件；不提供时自动生成与LLVM版本匹配的pass列表（默认不写文件）
- `--gen_passlist_only`: (可选) 仅生成pass列表并退出，不训练；该模式下--dataset/--output_dir可不提供
- `--passlist_output`: (可选) 指定时把自动生成的pass列表写入该文件；仅生成模式(--gen_passlist_only)未指定时默认写passes_<LLVM版本号>.txt
- `--no_parse_check`: (可选) 跳过输出IR的opt解析检查
- `--keep_instrumentation`: (可选) 保留插桩类pass（asan/tsan/pgo-*等，默认剔除）
- `--extra_exclude`: (可选) 额外的pass排除规则（正则表达式）
- `--num_workers`: (可选) 并行工作线程数，默认16
- `--count_mode`: (可选) 指令计数方式开关 auto/opt-stats/text/obj-size，默认obj-size
- `--search_scope`: (可选) 协同对查找范围 file/project，默认 file；project 时把在任一文件上单独运行即失败的 pass 全局剔除、最终协同对列表不再含有这些 pass（由 ruyituner.py 透传，与优化阶段的 `--search_scope` 保持一致）

**输出文件：**
- `Step1_<数据集名>_<架构>_EnumeratedPairs.csv`: 枚举所有协同对的最终结果（命名取数据集目录名；数据集为单个 .ll 文件时取文件名；末尾追加架构名区分不同架构，取不到架构时不追加）

### 3. 优化阶段：使用GA优化代码

优化阶段使用训练得到的协同Pass对，通过遗传算法(GA)搜索最优的Pass序列。

**遗传算法简介：** GA 模拟自然选择过程——把一条 Pass 序列当作"个体"，其适应度是该序列对代码体积的缩减程度；算法维护一个种群，每代通过选择(保留高适应度个体)、交叉(交换两条序列的片段)、变异(随机扩展序列)产生新种群，迭代若干代后输出最优个体。RuyiTuner 的默认参数为：种群规模 100、迭代 10 代、变异率 0.5、每代保留前 10% 精英个体、序列长度上限 60（`--max-seq-length` 可调）；种群规模与迭代代数可用环境变量 `RUYITUNER_GA_POPULATION`/`RUYITUNER_GA_GENERATIONS` 覆盖，不必改代码即可跑批调参（种群调得极小时选择阶段仍至少保留 2 个父代）。搜索全程记录历史最优，不只返回最后一代最优。

**整体优化过程：** 默认情况下，`--search_scope file`，以 Step1 中的协同对为有向边构建搜索图（节点是 Pass，边表示"先 A 后 B"的协同关系）；初始种群在图中随机游走生成长度不超过 2 的序列，之后通过多代交叉与变异不断进化。每个个体都会被真正执行一遍（`opt -passes=<序列>`）并按指令数打分。对数据集中的每个 .ll 文件独立运行一次 GA，输出该文件的最优 Pass 序列与得分。

**搜索空间扩展：** 协同对只能覆盖训练时两两组合有效的 Pass，未形成协同对的 Pass（以及"在已优化 IR 上再跑一整轮默认优化管线"这种整条管线候选）原本永远进不了候选序列。优化阶段因此把搜索空间扩展为三部分：Step1 协同对端点、当前优化工具链生成并验证过的完整 pass 列表（未提供 `--passfile` 时现场调用 `train.py --gen_passlist_only` 生成，约 1 秒，写入临时目录）、以及 `default<O1>`/`default<O2>`/`default<O3>`/`default<Os>`/`default<Oz>` 五个整条默认管线别名。后两部分中的节点没有协同对边，以孤立节点形式参与搜索（可作单元素序列或序列起点）。运行开始会打印实际节点规模，最优序列也可能是单个 `default<Ox>`；`--no_expand_nodes` 关闭扩展（退回旧行为），`--passfile` 可直接指定一份 pass 列表（ruyituner.py 会把训练用到的列表透传下来，避免重复生成）。

`--search_scope project` 时行为不同：为全部输入文件寻找一条公共的最优 Pass 序列——GA 适应度改为按文件大小加权的整体缩减率 `(Σ基线 − Σ优化后) / Σ基线`（与 Mean Reduction Rate 同口径），序列在个别文件上 opt 失败时回退原始 IR 计数（视为无收益，会被自然惩罚）；搜索中途每代评估后检查 opt 失败观测，一旦出现立即定位单独运行即崩溃的元凶 pass 并从搜索图中剔除，在干净图上重建种群继续搜索（图被剔空则提前结束）；若最优序列仍因组合性崩溃（没有单独运行的元凶）在个别文件上 opt 失败（真实编译阶段会回退直通编译、项目内出现混合编译口径），则定位元凶 pass 把这些 pass 从搜索图中剔除，再在剔除后的干净图上按“全文件可用”硬约束重搜一条对所有文件都适用的公共序列（找不到时保持原序列，失败文件按无收益计分）；最终输出公共 Pass 序列、总基线大小、总优化后大小与整体缩减率，不再逐文件输出。

**交叉与变异：** 交叉以两条父代共有的 pass 为切点交换尾部，子代长度上限取当前最优序列长度（不少于初始种群长度），避免"更长→略优→被选中→交叉更长"的棘轮效应把序列推到几百个 pass。变异不再强制去重——部分项目的最优序列本身就是"同一段 pass 反复执行"（如 lwip/jikespg），强制去重会让这类解无法表示；变异从 6 种算子（沿协同对图扩展 / 追加 / 删除 / 替换 / 交换 / 截断）中按权重随机选 1~2 个施加，所有结果长度不超过 `--max-seq-length`（默认 60）。

**初始种群与已有序列热身：** 初始种群不再只由随机游走产生——先把所有候选 pass 按“在最大的几个文件上单独执行”的缩减率排名（单 pass 取前 16 名、两两组合在不超过 4 个文件上试算后取前 8 名），排名靠前的单 pass 与组合直接作为种子进入初始种群前排，好 pass 不必靠随机游走碰运气。`--search_scope project` 还会读取同名项目已有的 Step2 pass 序列作为热身候选：按 `Step2_<项目名>_<架构>_PassList.csv` 匹配，先本架构、再其它架构、最后无架构后缀的名字，目录先 `--seq_library` 再输出目录，内容完全相同的序列只保留一条——pass 名与架构无关，其它架构搜到的序列可以直接迁移；每条热身序列都在全部文件上评分并作为种子，GA 结束后再与它们比优，新结果没有明显更好（缩减率差小于 5e-5）时保留 GA 结果，已有序列更优时直接采用它，保证热身序列不会因 GA 的随机性而丢分。筛选与比优过程会打印 `GA 候选 pass: … 初始种子 N 个`、`GA 热身候选: …` 与 `全部文件上已有序列更优 (…)` 等提示。

**大项目的抽样评分与收尾优化：** 项目文件数超过 `RUYITUNER_GA_SAMPLE_FILES`（默认 24，0 表示不抽样）时，分代进化只在代表性文件上评分——按大小取最大的一半加随机抽样的一半，并把抽样规模打印在每代进度行末尾（如 `[抽样 24/293 个文件]`）——否则每个个体都要在上百个文件上跑一遍 opt，GA 开销无法接受；最终结果仍在全部文件上精确重算并打印两套口径（`GA 抽样阶段最优序列在全部 N 个文件上重算: x% (抽样口径 y%)`）；因为爬山是在抽样文件上做的，重算时还会与爬山前的 GA 结果在全文件上比一次，爬山后退步时回退到 GA 结果（避免抽样过拟合）。抽样评分的偏差会把"假最优"的领先幅度压得不可靠，因此新增跳变复核：某候选比抽样历史最优高出 `GA_JUMP_REVIEW_DELTA`（0.05）时立即在全部文件上复核一次，复核得分取 `min(抽样, 全文件)` 并重新排序，第一代强制复核一次、整轮最多 `RUYITUNER_GA_JUMP_REVIEW_MAX`（默认 5）次，`RUYITUNER_GA_JUMP_REVIEW=0` 可关闭。GA 结束后再做贪心局部搜索爬山：每轮并行评估"删除一个 pass / 末尾追加一个尚未使用的 pass（协同对后继与单 pass 排名靠前的优先）/ 交换相邻两个 pass"三类邻域并取最优改进，无改进即停，轮数由 `RUYITUNER_GA_POLISH_ROUNDS`（默认 3，0 关闭）控制；硬约束重搜之后再爬山 `RUYITUNER_GA_FULL_POLISH_ROUNDS`（默认 2）轮，保证最终序列在全文件可用前提下也不再有多余 pass。

**评分标准：** 先计算基线——用 `--opt-level` 指定的优化等级（默认 Oz）直接优化该文件得到的指令数（`--count_mode obj-size` 下为 .o 文件的 .text 段字节大小）。`--input_type c` 且 `--count_mode obj-size` 时，基线改为真实编译口径：直接用 clang 以该优化等级把源文件编译为 .o 并统计 .text 大小（`clang -O<level> -c`），不再经过 C→IR→opt 中间过程，clang 编译失败时回退 IR 口径基线；其余输入/计数组合基线口径不变。每个文件的 Code Size Reduction Rate = (基线 - GA序列优化后) / 基线。Code Size Reduction Rate 为正表示 GA 序列比基线更短（有效改进，例如 10% 表示再少 10%）；为 0 表示与基线持平；最优个体为负时不输出（负值与比基线更差的路径没有意义，按无收益记 0%）；为 100% 属于异常（模块被清空，通常是 internalize 类 pass 导致）。Mean Reduction Rate 是所有文件按大小加权汇总的整体平均缩减率：

$$\text{Mean Reduction Rate} = \frac{\sum\text{所有文件基线} - \sum\text{所有文件优化后}}{\sum\text{所有文件基线}}$$

Code Size Reduction Rate 为 0 的文件同样计入分母、分子贡献为 0，因此会拉低 Mean Reduction Rate；基线越大的文件在 Mean Reduction Rate 中的权重越大。

**使用演示：**

```bash
cd scripts
python3 run.py \
    --dataset ../datasets/ll_files/x86 \
    --baseline_tools_path ../llvm_dir/build/bin \
    --paircsv ../output/Step1_x86_EnumeratedPairs.csv
```

**参数说明：**
- `--dataset`: 待优化的 .ll 文件或包含 .ll 文件的目录
- `--baseline_tools_path`: 基线工具链路径（必选）
- `--opt_tools_path`: (可选) 优化工具链路径，候选序列的 opt/llc 评分使用，缺省与 `--baseline_tools_path` 相同
- `--paircsv`: 训练阶段生成的协同Pass对CSV文件
- `--opt-level`: (可选) GA基线评分的优化等级O0/O1/O2/O3/Os/Oz，默认Oz
- `--count_mode`: (可选) 指令计数方式开关 auto/opt-stats/text/obj-size，默认obj-size
- `--search_scope`: (可选) 最优pass序列的搜索范围 file/project，默认file；project=为整个项目找一条公共序列，输出公共序列与整体缩减率，不再逐文件输出
- `--passfile`: (可选) pass 列表文件，其中的 pass 会作为扩展节点并入 GA 搜索空间；不提供时现场调用 train.py 生成（ruyituner.py 会把训练用的列表透传下来）
- `--no_expand_nodes`: (可选) 布尔开关，关闭搜索空间扩展，GA 节点只保留协同对端点（旧行为）
- `--seq_library`: (可选) 序列库目录，project 模式会在该目录（以及输出目录）中查找同名项目已有的 Step2 pass 序列作为 GA 热身候选，其它架构的序列也会被利用

**输出：** 两种 `--search_scope` 模式的输出不同：

`--search_scope file`（默认，为每个文件各找一条最优 Pass 序列，逐文件输出）：
- 每个文件的评分结果带编号 `[i/N]`（`Current File [i/N]: xxx`）
- 输出该文件的最优 Pass 序列（`Path`）
- 输出该文件的基线大小（`<优化等级> Baseline Size`，按 `--opt-level`，默认 Oz）与 RuyiTuner 优化后大小（`RuyiTuner Optimized Size`），便于与缩减率相互对照
- 打印该序列下的 `Code Size Reduction Rate` 与所有文件加权汇总的 `Mean Reduction Rate`
- 最后打印评分文件总数（`Done: N files scored in total.`）

`--search_scope project`（为全部文件找一条公共的最优 Pass 序列，整体输出一次）：
- 开头打印本次使用的计数方式（`计数方式: xxx`，由 `--count_mode` 决定）
- 输出公共 Pass 序列（`Path`）
- 输出全部文件的总基线大小（`Total Baseline Size`）与总优化后大小（`Total Optimized Size`）
- 打印整体缩减率（`Overall Reduction Rate`）与对应的文件总数（`Done: one common pass sequence for N files.`）
- 把找到的最优 pass 序列逐行写入 `output/Step2_<项目名>_<架构>_PassList.csv`（每行一个 pass、保持顺序，可直接逗号连接后用于实际编译；序列为空时不写文件），并把基线/优化后大小/缩减率写入 `output/Step2_<项目名>_<架构>_Result.json`（供实际编译对比复用，不重新计算）
- 经 `ruyituner.py` 入口且为 C 输入项目模式时，接着由 `scripts/real_compile.py` 用该序列实际编译源码（序列读 PassList CSV、基线读 Result.json、参数取自 ruyituner.py，.o 输出到 `output/<项目名>_<架构>/`，前端 IR 复用 C→IR 阶段生成的 .ll、不重复运行 clang 前端，失败回退 clang 直通编译），最终输出 clang 基线大小、按优化序列实际编译后总大小与实际代码体积缩减率
- 经 `ruyituner.py` 入口运行时，末尾还有 `[ruyituner] 全部完成.` 等收尾信息（`--input_type c` 时含 IR 缓存清理提示）

**输出示例：**
- `--search_scope file` 模式：

```text
Current File [1/12]: datasets/ll_files/x86/1_24.ll
Path:  ['module(declare-runtime-libcalls)', 'module(scc-oz-module-inliner)', 'cgscc(attributor-cgscc)', 'function(memcpyopt)', 'module(iroutliner)', 'function(dce)', 'function(gvn)', 'function(gvn-hoist)']
Oz Baseline Size: 3124
RuyiTuner Optimized Size: 3076
Code Size Reduction Rate:  1.54%
Mean Reduction Rate:  6.03%
Done: 12 files scored in total.
```

- `--search_scope project` 模式：
```text
计数方式: obj-size
Path:  ['loop(loop-rotate)', 'function(mem2reg)', 'function(gvn-hoist)', 'function(structurizecfg)', 'function(tailcallelim)', 'module(attributor)', 'function(sroa)', 'module(ipsccp)', 'function(gvn-hoist)', 'module(scc-oz-module-inliner)', 'function(dse)', 'function(lower-switch)', 'module(globalopt)', 'function(gvn)', 'function(simplifycfg)', 'function(instcombine)', 'function(gvn-hoist)']
Total Baseline Size:  32518
Total Optimized Size:  22157
Overall Reduction Rate:  31.86%
Done: one common pass sequence for 6 files.
[ruyituner] 全部完成.
[ruyituner] 已清理 IR 缓存目录: /tmp/ruyituner_ir_yy9el4vp
```

### 4. 实际编译对比阶段（scripts/real_compile.py）

实际编译对比阶段在 GA 优化之后执行：用搜索到的最优 pass 序列真正编译源码，得到真实编译口径下的代码体积缩减率，验证序列在真实编译中的收益。该阶段由 ruyituner.py 自动调用（已拆分为独立脚本 scripts/real_compile.py，与 train.py/run.py 一致，以子进程方式执行），目前仅 C 输入且项目模式下运行：

- **触发条件**：经 ruyituner.py 入口运行，且 `--input_type c` 与 `--search_scope project` 同时满足；`--input_type ll` 或 file 模式不执行本阶段；本阶段基线比较按 .o 字节数口径，需搭配 `--count_mode obj-size`（其它计数口径下 GA 基线是指令数，与字节数不可直接比较，缩减率无意义，本阶段会打印警告）；
- **输入来源**：最优 pass 序列直接读优化阶段写出的 `output/Step2_<项目名>_<架构>_PassList.csv`；基线大小复用前一步写出的 `output/Step2_<项目名>_<架构>_Result.json`（不重新计算）；工具链、`--c_std`、`--c_flags`、`--opt-level`、`--ir-opt-level`、并行数等参数直接取自 ruyituner.py，源文件列表取 C→IR 阶段的基线清单；
- **编译管线**：与评分口径一致——前端 IR 复用 C→IR 阶段生成到缓存目录的 .ll（不重复跑 clang 前端），管线为 `opt -passes=<序列> → llc pic`；个别文件 opt/llc 失败时回退 `clang -<ir-opt-level 等级> -c` 直通编译（等级与 C→IR 转换的 `--ir-opt-level` 一致，缺省与 `--opt-level` 相同；在数据集根目录下执行）。编译出的 .o 输出到 `output/<项目名>_<架构>/` 目录；
- **输出**：clang -<优化等级> 基线大小（来自前一步 GA 输出）、按优化序列实际编译后总大小（全部文件 .o 的 .text 大小合计，标签注明 .ll 由 clang 以 --ir-opt-level 等级生成）与实际代码体积缩减率（与基线对比），并提示序列编译失败回退直通编译的文件数；以上关键数据同时留存到 `output/Step3_<项目名>_<架构>_data.txt`，便于单项目跑完后回看。

**使用演示：**

```bash
# C 输入 + project 模式：训练 → GA 优化 → 实际编译对比 全流程
python3 ruyituner.py \
    --dataset ./datasets/c_files/CSiBE-v2.1.1/bzip2-1.0.2 \
    --input_type c \
    --search_scope project \
    --count_mode obj-size \
    --baseline_tools_path /llvm_dir/build/bin
```

**输出示例**（截取自 bzip2-1.0.2 的真实运行）：

```text
[ruyituner] 阶段 3/3: 实际编译对比 (项目: bzip2-1.0.2_x86, 序列 14 个 pass)
[ruyituner] .o 输出目录: /home/xxx/ruyi-tuner/output/bzip2-1.0.2_x86
============================================================
[ruyituner] clang -Oz 基线大小 (来自前一步 GA 输出): 64819
[ruyituner] 按优化序列实际编译后总大小（.ll 由 clang -Oz 生成）: 44601
[ruyituner] 实际代码体积缩减率: 31.19%
```

### 5. 指令计数方式（--count_mode）

train.py、run.py 与 ruyituner.py 均支持 `--count_mode` 参数（可选，默认 `obj-size`），控制训练与优化阶段用哪种口径统计代码大小：

- `auto`（默认）：优先使用 `opt -passes=instcount -stats`（需 LLVM_FORCE_ENABLE_STATS=ON 构建），不可用时自动回退为 IR 文本指令行统计；
- `opt-stats`：强制使用 `opt -passes=instcount -stats`，opt 不存在、不支持 -stats 或统计失败时直接报错退出；
- `text`：强制按 IR 文本缩进规律统计指令行数；
- `obj-size`：用优化工具链中的 llc 把 IR 编译为 .o 目标文件，再用 llvm-size 解析并返回其中 .text 段的字节大小作为代码大小指标（不含符号表/重定位等 ELF 结构开销，更贴近实际代码体积；llc 默认使用 pic 重定位模型，与 clang 在 x86_64/riscv64 Linux 上的默认代码生成及 C 输入基线一致，避免 static 口径少算 PLT/GOT 间接寻址开销）；C 输入（`--input_type c`）时基线进一步贴近真实编译：直接用基线工具链的 clang 以 `--opt-level` 优化等级把源文件编译为 .o 统计 .text 大小（`clang -O<level> -c`），不再经过 C→IR→opt 中间过程，其余输入/计数组合的基线口径不变。

四种口径下训练与评分逻辑不变（协同对发现与 GA 评分公式相同），只是"指令数"的度量来源不同；`obj-size` 模式要求优化工具链（`--opt_tools_path`）下存在 opt、llc 与 llvm-size（构建时执行 `ninja llc llvm-size`），C 输入时基线工具链（`--baseline_tools_path`）下还需 clang（直接编译源码统计基线；两工具链缺省相同）。工具链缺失时直接报错；个别 IR 无法被 llc 汇编时（如 RISC-V 上的 pseudo-probe），按 opt 崩溃的同一策略回退统计原始 IR（该序列视为无收益）。

所有 opt/llc 调用统一附加 `-non-global-value-max-name-size=10000000`：LLVM 默认把非全局值（局部变量、基本块等）的名字截断到 1024 字节再唯一化，名字共享长前缀时（如 brfusion/cfmelder 派生的 `x.y.z` 形式名字）截断后会撞成同名，opt 直接报 `multiple definition of local value named '...'` 退出，整条候选被当成 opt 失败而白丢；放宽上限后这类 IR 可正常解析，评分与实际编译对比阶段（`real_compile.py`）口径一致。

### 6. 输入支持：LLVM IR 与 C 源码

RuyiTuner 通过 `--input_type` 参数支持两类输入（参数详见第 1 节）：

- **LLVM IR（`--input_type ll`）**：数据集目录下放置 .ll 文件（如 `datasets/ll_files/x86`、`datasets/ll_files/riscv`）。目标架构完全由每个 .ll 文件内嵌的 target triple 决定，需要和工具链的目标架构匹配；仅需工具链中的 opt，直接进入训练/优化流程。
- **C 源码（`--input_type c`）**：数据集目录下放置 .c 或预处理后的 .i 文件（如 `datasets/c_files/CSiBE-v2.1.1` 下的各个 benchmark），也支持直接指定单个 .c/.i 文件。优化工具链需包含 clang，先用 clang 以 `--ir-opt-level` 指定的优化等级（缺省与 `--opt-level` 一致，默认 Oz，`clang -<level> -S -emit-llvm`）将源文件编译为 .ll（保持相对目录结构、并行编译；任一文件编译失败立即终止并输出详细错误信息，不跳过失败文件继续——仅`.i`预处理文件因编译器已废弃内建（如`__builtin_next_arg`）导致的失败除外，该类文件跳过并提示；`--ir-opt-level O0` 时附加 `-Xclang -disable-O0-optnone` 避免 optnone 属性），再进入训练/优化流程，结束后自动清理临时 IR。评分阶段（`--count_mode obj-size` 时）的基线直接用基线工具链的 clang 以 `--opt-level` 优化等级把源文件编译为 .o 并统计 .text 大小（`clang -O<level> -c`，与真实编译一致），不再经过 IR 中间表示；训练与 GA 优化过程不变，仅基线数据来源采用 `--opt-level` 优化等级（C→IR 生成等级由 `--ir-opt-level` 控制，缺省与之相同）。旧式 C 代码（K&R/C89）需 `--c_std gnu89`，依赖编译宏或自定义头文件路径的 benchmark 可用 `--c_flags` 追加参数。该模式下，没有目标架构约束，目标架构由工具链的目标架构决定。因此，该模式天然支持x86、RISC-V等架构。

CSiBE v2.1.1 各 benchmark 的具体运行命令与实测优化率见 [RunCSiBE.md](./RunCSiBE.md)。也可以直接使用scripts/run_csibe.py来自动运行CSiBE。

### 7. CSiBE 构建配置批量运行脚本（scripts/run_csibe.py）

运行 CSiBE v2.1.1 的批量脚本：不依赖 RunCSiBE.md 里写死的命令，各项目的编译参数（`-D`/`-U`/`-I` 与 C 标准）由 ruyituner.py 自动解析项目源码目录下自带的 Makefile.in 获得（`--input_type c` 且数据集目录含 Makefile.in 时自动生效，未显式提供 `--c_std` 时自动默认 gnu89，详见第 1 节 `--c_std`/`--c_flags` 参数说明），本脚本只为各架构命令追加架构差异参数，再为 x86 / RISC-V / AArch64 三套工具链分别构造 ruyituner 命令（均带 `--search_scope project`）批量运行，为每个项目找出最优 pass 序列。本脚本自成一体，只以子进程方式调用 ruyituner.py，汇总与 TSV 数据表格逻辑自行实现，默认文件名分别为 `output/CSiBE_build_summary.txt` 与 `output/CSiBE_build_data.tsv`。

架构差异：aarch64 命令在 `--c_flags` 中追加 `--target=aarch64-unknown-linux-gnu`；riscv 的 libmspack 追加顶层 `--sysroot`（默认 `/opt/riscv/sysroot`，可经 `--riscv_sysroot` 修改、置空关闭，`--riscv_sysroot_projects` 调整应用的项目列表），其余项目与 x86 相同。

这两个参数不是 CSiBE 项目自身的编译需求，而是本环境中两套交叉工具链的特殊性，因此不放进 ruyituner.py 的自动解析，而是由本批量脚本统一追加，保证 ruyituner.py 保持“架构无关”的通用性。手工单独运行 ruyituner.py 时遇到同类情况，自己带上即可（`--target` 只能用 `--c_flags`，`--sysroot` 也可用顶层 `--sysroot` 参数）：

```bash
# aarch64 交叉工具链 (build-aarch64)：只注册 ARM 系后端，clang 默认 triple 为
# unknown、opt/llc 默认目标为空，必须显式 --target 指定目标；不指定时 clang 无
# sysroot 会静默回退宿主 /usr/include 编译
python3 ruyituner.py \
    --dataset datasets/c_files/CSiBE-v2.1.1/bzip2-1.0.2 \
    --input_type c --search_scope project --count_mode obj-size \
    --baseline_tools_path /llvm_dir/build-aarch64/bin \
    --c_flags '--target=aarch64-unknown-linux-gnu'

# riscv 交叉工具链 (build-riscv)：默认头文件是裸机 newlib
# (/opt/riscv/riscv64-unknown-elf/include，缺 dirent/lstat/utime 等)，依赖 glibc
# 头文件的项目（如 libmspack）需指向 glibc 头文件目录（--sysroot 等价于在
# --c_flags 中追加 --sysroot=<路径>，相对路径会转为绝对路径）
python3 ruyituner.py \
    --dataset datasets/c_files/CSiBE-v2.1.1/libmspack \
    --input_type c --search_scope project --count_mode obj-size \
    --baseline_tools_path /llvm_dir/build-riscv/bin \
    --sysroot /opt/riscv/sysroot
```

数据集准备：默认先下载官方源码包并解压到 `output/csibe_cache/CSiBE-v2.1.1/`（`--no_download` 跳过下载与解压，`--force` 强制重下，`--tar_path` 指定缓存路径）；也可用 `--dataset_dir` 指向其它副本（仓库跟踪的 `datasets/c_files/CSiBE-v2.1.1` 各项目目录同样自带 Makefile.in，可直接使用）。

**使用演示：**

```bash
# 下载源码包并解压后, 用三套工具链批量运行全部项目（编译参数由 ruyituner 自动解析 Makefile.in）
python3 scripts/run_csibe.py \
    --x86_path /llvm_dir/build-x86/bin \
    --riscv_path /llvm_dir/build-riscv/bin \
    --aarch64_path /llvm_dir/build-aarch64/bin

# 跳过下载, 直接用仓库跟踪的数据集跑 x86
python3 scripts/run_csibe.py \
    --x86_path /llvm_dir/build-x86/bin \
    --only_arch x86 \
    --no_download --dataset_dir datasets/c_files/CSiBE-v2.1.1
```

**参数说明：**
- `--x86_path`/`--riscv_path`/`--aarch64_path`: x86/RISC-V/AArch64 基线工具链目录（含 opt/clang/llc 等）；只跑一个架构时未用到的路径可不提供
- `--opt_x86_path`/`--opt_riscv_path`/`--opt_aarch64_path`: (可选) 对应架构的优化工具链目录（对应架构命令末尾追加 `--opt_tools_path`；缺省不追加，由 ruyituner 用基线工具链）
- `--only_arch`: (可选) 只跑一个架构（x86/riscv/aarch64）
- `--projects`: (可选) 只跑指定项目（逗号分隔项目名，共 17 个，见 RunCSiBE.md）
- `--dataset_dir`: (可选) 数据集根目录（含各项目子目录，缺省 `output/csibe_cache/CSiBE-v2.1.1`）
- `--tar_path`/`--force`/`--no_download`: (可选) 源码包缓存路径/已存在仍强制重下/跳过下载与解压
- `--riscv_sysroot`/`--riscv_sysroot_projects`: (可选) riscv 需要 glibc 头文件的项目追加的 `--sysroot` 路径（默认 `/opt/riscv/sysroot`，置空关闭）及应用该参数的项目列表（逗号分隔，默认 `libmspack`）
- `--opt-level`/`--ir-opt-level`: (可选) 追加到每条 ruyituner 命令的基线优化等级/C→IR 转换优化等级（缺省不追加）
- `--reuse_pairs`: (可选) 每条 ruyituner 命令追加 `--reuse_pairs`，复用 `pair_library/`（当前 51 个协同对均由 LLVM 22.1.0-rc2 生成）或 `output/` 中已有的 Step1 协同对跳过训练、直接进行 GA 优化（适合已生成过协同对的后续批量运行）
- `--reuse_seq`: (可选) 每条 ruyituner 命令追加 `--reuse_seq`（配合 `--seq_library` 可指定序列库目录），复用已有的 Step2 pass 序列跳过训练与 GA 优化、直接重做实际编译对比（适合只是想用新基线/新编译参数重跑已有序列的批量对比）；不能与 `--reuse_pairs` 同时使用
- `--output`/`--data_output`: (可选) 汇总输出文件/数据表格输出文件（TSV），默认 `output/CSiBE_build_summary.txt` 与 `output/CSiBE_build_data.tsv`
- `--dry_run`: (可选) 只解析并打印将执行的命令，不实际运行

## 注意事项

- 小数据集上 `-Os` 与 `-Oz` 的基线结果可能完全相同（GA 得分无差异）；要体现优化等级之间的差别并获得更丰富的协同对，建议使用更大的真实程序构建的数据集；
- `ruyituner.py` 的 `--input_type c` 要求数据集的 .c/.i 文件能被 clang 独立编译（CSiBE 中 linux 内核等依赖构建系统的 .c 文件一旦出现会使整个流程报错终止；.i 为预处理后的 C 源码，lwip-0.5.3.preproc 等纯 .i 数据集可直接使用）；生成的 .ll 临时缓存目录在流程结束（含提前退出）后自动清理；
- 数据集中的 .ll 文件需内嵌 `target triple`，且不要带 `optnone` 属性（以 `--opt-level O0` 生成时加 `-Xclang -disable-O0-optnone`，其余优化等级前端不会产生该属性）；否则 opt 会跳过全部 pass，导致单 Pass 不生效、训练找不到协同对；
- 在x86环境下，训练/优化 RISC-V 数据集时，把 `--dataset` 指向 `datasets/ll_files/riscv`，并搭配面向 RISC-V 的交叉编译工具链（即默认目标为 riscv64 的 LLVM 构建），使 pass 列表与基线评分都按 RISC-V 语义执行。
- 复用旧协同对（`--reuse_pairs`）时务必使用生成该协同对时的同一优化工具链：不同LLVM版本/构建的opt注册的pass不同，旧协同对中的pass在新opt中可能不存在或行为变化，导致GA结果劣化；工具会打印警告但不会阻止运行（全部pass都不存在时除外）。`pair_library/` 中现有 51 个协同对均由 LLVM 22.1.0-rc2 生成（x86/riscv/aarch64 各用对应架构的 22.1.0-rc2 构建），复用这些协同对时应搭配同版本的三套优化工具链。
- 复用旧 pass 序列（`--reuse_seq`）同理：应搭配生成该序列时的优化工具链，序列中不再注册的pass会在实际编译时按失败回退直通编译（警告不阻止运行）；序列中的 `default<O1..Oz>` 是整条默认管线别名、不在 `opt --print-passes` 注册表里，复用检查会把它视为已知写法而不会误报；若换了基线工具链或编译参数（`--c_std`/`--c_flags`/`--sysroot`/`--opt-level`）重跑，基线会按新口径现场重算，缩减率与旧运行不具可比性。

## 运行测试

仓库自带一套基于标准库 `unittest` 的回归测试，不依赖任何 LLVM 工具链（测试内部用假 `opt` 脚本替身与 `mock` 替换外部工具），可在任意机器上运行：

```bash
python3 -m unittest discover -s tests -v
```

覆盖范围：pass 列表生成（分类解析、六类剔除规则、运行时/输出可解析性验证、空模块剔除、`--keep_instrumentation`/`--extra_exclude`/`--no_parse_check`、被剔除清单的环境变量开关）、`--reuse_pairs`/`--reuse_seq` 的复用文件匹配与一致性检查、`fix_loop_nesting`/`relax_instcombine_fixpoint`、命令构造（`build_train_cmd`/`build_real_compile_cmd`）与 `run_csibe.py` 的参数透传。

## 参考文献

- Haolin Pan, Yuanyu Wei, Mingjie Xing, Yanjun Wu, and Chen Zhao. 2025. Towards Efficient Compiler Auto-tuning: Leveraging Synergistic Search Spaces. In Proceedings of the 23rd ACM/IEEE International Symposium on Code Generation and Optimization (CGO '25). Association for Computing Machinery, New York, NY, USA, 614–627. https://doi.org/10.1145/3696443.3708961

## 贡献者

RuyiTuner V1.0由潘浩林、董津沅开发完成。

RuyiTuner V1.x 由史宁宁开发。

## 版本

版本变更记录见 [CHANGELOG.md](./CHANGELOG.md)。新增版本条目时，请追加到该文件末尾的最新版本段中。
