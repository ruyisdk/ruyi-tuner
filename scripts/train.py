
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
训练脚本 (含 pass 列表自动生成).

用法:
  # 训练流程 (--dataset 必选; --output_dir 可选, 缺省为项目根目录下的 output/)
  python3 scripts/train.py --dataset <dir> --opt_tools_path <dir> [--output_dir <dir>] --passfile <file>

  # 未提供 --passfile 时自动生成 pass 列表后开始训练 (默认不写txt文件, 除非指定 --passlist_output)
  python3 scripts/train.py --dataset <dir> --opt_tools_path <dir> --output_dir <dir>

  # 仅生成 pass 列表, 不训练 (此时 --dataset/--output_dir 可不提供)
  python3 scripts/train.py --gen_passlist_only --opt_tools_path <dir> [--passlist_output <文件>]
"""

import sys
import os
import re
import json
import time
import subprocess
import argparse as ap
import csv
from concurrent.futures import ThreadPoolExecutor

# Get the absolute path of the current file
current_file_path = os.path.abspath(__file__)
# Get the parent directory of the current file
project_root = os.path.dirname(os.path.dirname(current_file_path))
sys.path.append(project_root)
# scripts/ 目录, 保证从任意工作目录运行时都能 import utils
sys.path.insert(0, os.path.dirname(current_file_path))

from utils.PassSyner import PassSyner
from utils.common import get_inst_count, get_inst_count_method, check_dataset_arch_matches_opt, dataset_output_name, _tool_timeout

# ============================================================================
# pass 列表生成
# ============================================================================

# 用于运行时验证的测试 IR: 包含函数、调用、循环、内存读写, 能覆盖绝大多数 pass 的使用场景
TEST_IR = """\
declare void @f(i32)

define i32 @main(i32 %argc) {
entry:
  %arr = alloca [16 x i32], align 4
  call void @f(i32 %argc)
  br label %loop

loop:
  %i = phi i32 [ 0, %entry ], [ %i.next, %loop ]
  %idx = getelementptr inbounds [16 x i32], ptr %arr, i32 0, i32 %i
  %v = load i32, ptr %idx, align 4
  %v2 = add i32 %v, 1
  store i32 %v2, ptr %idx, align 4
  %c = icmp slt i32 %v2, 100
  %i.next = add i32 %i, 1
  br i1 %c, label %loop, label %exit

exit:
  ret i32 %v2
}
"""

# 需要解析的分类标题 -> (passfile 前缀, 是否为带参数分类)
# 带参数分类只取基名(去掉 <...>), 由后面的运行时验证决定无参数形式是否可用
# LoopNest 分类的 pass 在项目中以 loop(...) 形式使用 (经验证可用)
SECTION_HEADERS = {
    'Module passes:': ('module', False),
    'Module passes with params:': ('module', True),
    'CGSCC passes:': ('cgscc', False),
    'CGSCC passes with params:': ('cgscc', True),
    'Function passes:': ('function', False),
    'Function passes with params:': ('function', True),
    'LoopNest passes:': ('loop', False),
    'LoopNest passes with params:': ('loop', True),
    'Loop passes:': ('loop', False),
    'Loop passes with params:': ('loop', True),
}

# 纯观察/调试类 pass, 对代码大小优化无意义, 直接排除
OBSERVER_PATTERN = re.compile(r'^(print($|-|<)|dot-|view-|debugify|check-debugify)')

# 插桩类 pass (sanitizer/profiling/coverage), 只会增大代码体积, 默认排除;
# pseudo-probe 的输出在 RISC-V 上 llc -filetype=obj 无法汇编, 也一并剔除
INSTRUMENTATION_PATTERN = re.compile(
    r'^(asan|hwasan|msan|tsan|dfsan|nsan|rtsan|tysan|sanmd|sancov'
    r'|pgo-|instrprof|insert-gcov-profiling|sample-profile|memprof|ctx-prof|ctx-instr'
    r'|pseudo-probe)')

# 独立运行的 internalize 会连同 main 一起 internalize, 之后清理类 pass 会把整个
# 模块清空, 导致 GA 评分虚高为 1.0 (假胜利), 因此在生成 pass 列表时默认剔除
INTERNALIZE_PATTERN = re.compile(r'^internalize$')

# 已知会误编译的 pass: structurizecfg 在多个 CSiBE 项目上实测产生功能错误的代码
# (bzip2/zlib/libpng/jpeg-6b/flex/jikespg/compiler 等), 单独归为“已知误编译类”,
# 在初始 pass 列表生成阶段直接剔除, 不参与后续协同对查找与 GA 搜索
KNOWN_MISCOMPILE_PATTERN = re.compile(r'^structurizecfg$')

# CFG 结构化/规范化类 pass: unify-loop-exits 与 fix-irreducible 都要求 CFG 中
# 所有终结指令都是直接分支 br, 遇到 switch/indirectbr 会 assert (Release 构建下
# 实测 SIGSEGV); 它们只做 CFG 规范化, 不是代码体积优化 pass (bzip2/bzlib 上
# unify-loop-exits 单独使用 .text 反而约 +1.6%~1.9%), 因此归为一类在初始 pass
# 列表生成时剔除. fix-irreducible 的实测: CSiBE bzip2-1.0.2 的 decompress.ll
# (含 switch) 上单独运行即 SIGSEGV (x86 与 riscv 工具链均为 rc=139), 其余文件
# 正常; 它在定长合成 TEST_IR 上能通过运行时验证, 因此必须在生成阶段显式剔除,
# 否则会进协同对与 GA 搜索图, 只能靠搜索中途的元凶剔除兑底
CFG_STRUCTURING_PATTERN = re.compile(r'^(?:unify-loop-exits|fix-irreducible)$')

# GPU/加速器专用 pass: 本工具链只做 CPU 代码体积优化, 这些 pass 对 CPU IR 要么
# 无意义, 要么有害. 实测 (opt 22.1.0-rc2, 函数/模块级 TEST_IR):
#   module(hipstdpar-select-accelerator-code) 只留下 1 行 (非加速器代码整段移除),
#   等于直接制造“代码没了所以体积小了”的退化解;
#   module(hipstdpar-interpose-alloc) 与 module(hipstdpar-math-fixup) 会改写分配
#   与数学库调用 (HIP stdpar 的 offload 语义, CPU 上不需要);
#   function(kernel-info) 只给函数打 GPU kernel 元数据.
# 名字前缀一并兜住 AMDGPU/AMDGPU-utils/NVPTX 的 pass (amdgpu-*/amdgcn-*/si-*/
# nvptx-*/nvvm-*/gpu-*): 当前 x86/riscv/aarch64 工具链只构建各自的后端、不会注册
# 这些 pass, 但换用带 GPU 后端的工具链时会从注册表里冒出来
GPU_PATTERN = re.compile(
    r'^(?:hipstdpar|kernel-info|amdgpu|amdgcn|si-|nvptx|nvvm-|gpu-)')


def get_opt_version(opt_path):
    r = subprocess.run([opt_path, '--version'], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f'{opt_path} --version 执行失败')
    m = re.search(r'LLVM version\s+(\S+)', r.stdout + r.stderr)
    return m.group(1) if m else 'unknown'


def get_registered_passes(opt_path, exclude_patterns):
    """从 `opt --print-passes` 解析出 {category: [pass names]}

    exclude_patterns: [(标签, 正则)] 列表, 命中的 pass 名会被剔除;
    返回 (found, excluded), excluded 为 {标签: [被剔除的 pass 名]}"""
    r = subprocess.run([opt_path, '--print-passes'], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f'{opt_path} --print-passes 执行失败:\n{r.stderr[:500]}')
    found = {}
    seen = {}
    excluded = {}
    current = None
    for raw in r.stdout.splitlines():
        if not raw.strip():
            continue
        if raw[0] in ' \t':
            # 缩进的行是 pass 名, 只收集当前分类属于 module/cgscc/function/loop 的
            if current is None:
                continue
            category, has_params = current
            name = raw.strip()
            if has_params:
                name = name.split('<', 1)[0]  # 带参数分类只取基名
            for label, pat in exclude_patterns:
                if pat.match(name):
                    excluded.setdefault(label, []).append(name)
                    break
            else:
                if name not in seen.setdefault(category, set()):
                    seen[category].add(name)
                    found.setdefault(category, []).append(name)
        else:
            # 未缩进的行是分类标题; 不在映射表里的标题(如 analyses/Machine)视为跳过
            current = SECTION_HEADERS.get(raw.strip(), None)
    return found, excluded


def check_runtime(opt_path, task):
    """用测试 IR 实际运行一次 pass, 返回 (category, name, ok, reason, output_ir)"""
    category, name = task
    pass_str = f'{category}({name})'
    try:
        r = subprocess.run([opt_path, '-S', f'-passes={pass_str}'],
                           input=TEST_IR, capture_output=True, text=True,
                           timeout=_tool_timeout())
    except subprocess.TimeoutExpired:
        return category, name, False, '运行超时', None
    if r.returncode != 0:
        reason = extract_error_reason(r.stderr) or f'exit code {r.returncode}'
        return category, name, False, reason, None
    return category, name, True, None, r.stdout


def extract_error_reason(stderr_text):
    """从 opt 的 stderr 中提取最关键的一行报错(跳过崩溃回溯等噪声)"""
    noise = re.compile(r'^\s*(#\d+\s+0x|Stack dump:|PLEASE submit|Aborted|\d+\.\s+Program arguments:)')
    for line in (stderr_text or '').splitlines():
        s = line.strip()
        if not s or noise.match(s):
            continue
        return s[:120]
    if 'Stack dump:' in (stderr_text or ''):
        return '运行时崩溃 (crash)'
    return None


def parse_check(opt_path, ir):
    """用 opt 重新解析 IR, 返回 (ok, reason).

    替代原来的 libAutophase 解析检查: 训练/优化时输出 IR 会被同版本的 opt
    再次处理, 因此只需保证输出 IR 能被 opt 解析即可. """
    try:
        r = subprocess.run([opt_path, '-disable-output', '-'],
                           input=ir, capture_output=True, text=True,
                           timeout=_tool_timeout())
    except subprocess.TimeoutExpired:
        return False, '运行超时'
    if r.returncode == 0:
        return True, None
    reason = extract_error_reason(r.stderr) or f'exit code {r.returncode}'
    return False, reason


def generate_passlist(args, write_default=True):
    """生成 pass 列表, 返回 pass 行列表.

    - --passlist_output 指定时写入该文件;
    - 未指定时: write_default=True(仅生成模式)写入默认文件 passes_<版本>.txt,
      write_default=False(训练模式)不写文件, 直接返回列表供训练使用."""
    opt_path = os.path.join(args.opt_tools_path, 'opt')
    if not os.path.isfile(opt_path):
        raise SystemExit(f'找不到 opt 二进制: {opt_path}')

    version = get_opt_version(opt_path)
    print(f'opt 版本: {version} ({opt_path})')

    exclude_patterns = [('观察/调试类', OBSERVER_PATTERN), ('内部化类', INTERNALIZE_PATTERN),
                        ('CFG 结构化/规范化类', CFG_STRUCTURING_PATTERN),
                        ('GPU/加速器专用类', GPU_PATTERN),
                        ('已知误编译类', KNOWN_MISCOMPILE_PATTERN)]
    if not args.keep_instrumentation:
        exclude_patterns.append(('插桩类', INSTRUMENTATION_PATTERN))
    if args.extra_exclude:
        try:
            exclude_patterns.append(('额外排除', re.compile(args.extra_exclude)))
        except re.error as e:
            raise SystemExit(f'--extra_exclude 正则无效: {e}')

    registered, excluded = get_registered_passes(opt_path, exclude_patterns)
    for label, names in excluded.items():
        print(f'按规则剔除 ({label}): {len(names)} 个')
    total = sum(len(v) for v in registered.values())
    if total == 0:
        raise SystemExit('未从 --print-passes 解析到任何 pass, 请检查 opt 版本')
    print(f'注册表中候选 pass: {total} 个')

    # Step 1: 运行时验证
    print('正在进行 opt 运行验证...')
    tasks = [(cat, name) for cat, names in registered.items() for name in names]
    kept, dropped = [], []  # kept: (category, name, output_ir); dropped: (name, reason)
    with ThreadPoolExecutor(max_workers=args.num_workers) as ex:
        results = ex.map(lambda t: check_runtime(opt_path, t), tasks)
        for cat, name, ok, reason, ir in results:
            if ok:
                kept.append((cat, name, ir))
            else:
                dropped.append((name, reason))

    # Step 2: 输出 IR 可解析性验证 (原 libAutophase 解析检查的替代)
    parse_dropped = []
    if not args.no_parse_check:
        print('正在进行输出 IR 可解析性验证...')

        def check_parse(item):
            cat, name, ir = item
            ok, reason = parse_check(opt_path, ir)
            if not ok:
                return name, False, reason
            # 剔除把整个模块清空的 pass: 它们会让 GA 得到 0 指令的"满分"而被滥用
            if get_inst_count(ir) == 0:
                return name, False, '输出 IR 为空模块 (0 条指令)'
            return name, True, None

        with ThreadPoolExecutor(max_workers=args.num_workers) as ex:
            results = ex.map(check_parse, kept)
            kept_names = []
            for name, ok, reason in results:
                if ok:
                    kept_names.append(name)
                else:
                    parse_dropped.append((name, reason))
            kept = [item for item in kept if item[1] in kept_names]

    kept_names = {name for _, name, _ in kept}
    if args.passlist_output is not None:
        out_path = args.passlist_output
    elif write_default:
        out_path = f'passes_{re.sub(r"[^A-Za-z0-9._-]", "_", version)}.txt'
    else:
        out_path = None

    lines = []
    for cat in ('module', 'cgscc', 'function', 'loop'):
        for name in registered.get(cat, []):
            if name in kept_names:
                lines.append(f'{cat}({name})')

    if out_path is not None:
        with open(out_path, 'w') as f:
            f.write('\n'.join(lines) + ('\n' if lines else ''))

    if out_path is not None:
        print(f'生成完成: {out_path} (共 {len(lines)} 个 pass)。')
    else:
        print(f'生成完成: 共 {len(lines)} 个 pass (未写文件, 仅用于本次训练)。')
    # 被剔除 pass 的具体清单与原因默认不打印, 避免输出过长;
    # 设置环境变量 RUYITUNER_SHOW_EXCLUDED_PASSES=1 可恢复逐条输出
    show_excluded = os.environ.get('RUYITUNER_SHOW_EXCLUDED_PASSES') == '1'
    for label, dropped_items in (('opt 运行失败', dropped), ('输出 IR 检查失败', parse_dropped)):
        if not dropped_items:
            continue
        if show_excluded:
            print(f'因 {label} 剔除 {len(dropped_items)} 个:')
            for name, reason in dropped_items:
                print(f'  - {name}: {reason}')
        else:
            print(f'因 {label} 剔除 {len(dropped_items)} 个 (设置 RUYITUNER_SHOW_EXCLUDED_PASSES=1 查看具体清单与原因)。')
    print('成功生成 pass 列表！')
    return lines


# 仅生成 pass 列表时不做训练, 此时 --dataset 不要求必选
# (训练模式下 --dataset 仍为必选项)
gen_only = '--gen_passlist_only' in sys.argv

args = ap.ArgumentParser()
args.add_argument("--dataset", type=str, required=not gen_only, help="Dataset path for training: directory containing .ll files or a single .ll file (required for training)")
args.add_argument("--opt_tools_path", type=str, required=True, help="optimization toolchain path (LLVM binary files): used for pass enumeration and training")
args.add_argument("--output_dir", type=str, default=None, help="output file path; if not provided, defaults to <project_root>/output and is created automatically")
args.add_argument("--num_workers", type=int, default=16, help="number of workers for parallel processing")
args.add_argument("--passfile", type=str, default=None, help="the pass list to be used for synergistic pair finding, e.g., llvm21_1_8 or llvm18_1_6; if not provided, it will be automatically generated")
args.add_argument("--gen_passlist_only", action='store_true', help="only generate a pass list and exit, without training")
args.add_argument("--passlist_output", type=str, default=None, help="output path for the generated pass list, defaults to passes_<llvm_version>.txt")
args.add_argument("--no_parse_check", action='store_true', help="skip opt re-parse verification of pass output IR")
args.add_argument("--keep_instrumentation", action='store_true', help="keep instrumentation passes (asan/tsan/pgo-* etc., excluded by default)")
args.add_argument("--extra_exclude", type=str, default=None, help="extra exclude rules for the generated pass list (regex)")
args.add_argument("--count_mode", type=str, default='obj-size', choices=['auto', 'opt-stats', 'text', 'obj-size'],
                  help="instruction counting mode: auto | opt-stats | text | obj-size (default: obj-size, .text bytes of the compiled .o)")
args.add_argument("--search_scope", type=str, default='file', choices=['file', 'project'],
                  help="pair finding scope: file (default, crashing passes excluded per file) or project (passes crashing on any file are globally excluded from the final pair list)")
args.add_argument("--project_name", type=str, default=None, help="project name used to name the output CSV (default: derived from the dataset directory or file name)")
args = args.parse_args()

if args.gen_passlist_only:
    # 仅生成 pass 列表, 不训练
    generate_passlist(args)
    sys.exit(0)

if args.output_dir is None:
    # 未指定 --output_dir 时, 使用并自动创建项目根目录下的 output 目录
    args.output_dir = os.path.join(project_root, 'output')
    os.makedirs(args.output_dir, exist_ok=True)
    print(f'未指定 --output_dir, 使用默认输出目录: {args.output_dir}')
else:
    # 显式指定的输出目录不存在时同样自动创建: 否则枚举完成后写 Step1 时才报
    # FileNotFoundError (经 ruyituner.py 调用时外层已创建, 单独运行才会暴露)
    os.makedirs(args.output_dir, exist_ok=True)

print("计数方式:", get_inst_count_method(args.opt_tools_path, count_mode=args.count_mode))

# 查找协同 pass 对: 结果不再落盘, 在内存中直接用于后续的枚举去重

if args.passfile:
    if not os.path.exists(args.passfile):
        raise FileNotFoundError(f"Pass file {args.passfile} does not exist.")
    with open(args.passfile, 'r') as f:
        passlist = [line.strip() for line in f if line.strip()]
else:
    # 未提供 --passfile 时自动生成 pass 列表(默认不写文件), 然后继续训练
    passlist = generate_passlist(args, write_default=False)

# 校验数据集架构与 opt 默认目标一致, 避免用 x86 的 opt 处理 riscv 的 .ll 文件
if os.path.isfile(args.dataset):
    dataset_files = [args.dataset] if args.dataset.endswith('.ll') else []
else:
    dataset_files = []
    for root, _, files in os.walk(args.dataset):
        for f in files:
            if f.endswith('.ll'):
                dataset_files.append(os.path.join(root, f))
check_dataset_arch_matches_opt(dataset_files, os.path.join(args.opt_tools_path, 'opt'))

syner = PassSyner(args.dataset, args.opt_tools_path, passlist=passlist, num_works=args.num_workers, count_mode=args.count_mode, search_scope=args.search_scope)
results = syner.FindSynerPasses()

# 枚举所有文件找到的协同对并去重, 写入 Step1 CSV (命名含数据集名)
name = args.project_name or dataset_output_name(args.dataset)
output_path = os.path.join(args.output_dir, f'Step1_{name}_EnumeratedPairs.csv')

syner_list = []
seen_elements = set()
with open(output_path, mode='w', encoding='utf-8', newline='') as outfile:
    writer = csv.writer(outfile)
    # Write the header
    writer.writerow(['index', 'synerpair'])

    # Enumerate all pairs across files and skip duplicates
    index_counter = 0
    for _filename, pairs in results:
        for element in pairs:
            if element not in seen_elements:
                writer.writerow([index_counter, element])
                syner_list.append(element)
                seen_elements.add(element)
                index_counter += 1

print(f'协同对枚举完成: 去重后共 {index_counter} 个唯一协同对, 已写入 {output_path}')

# 协同对复用配套元数据: 记录本次生成时的工具链版本等, 供 --reuse_pairs 复用
# 时校验协同对与当前优化工具链是否一致 (旧文件没有该元数据, 只能人工确认)
meta_path = os.path.join(args.output_dir, f'Step1_{name}_EnumeratedPairs.meta.json')
with open(meta_path, 'w', encoding='utf-8') as mf:
    json.dump({
        'project_name': name,
        'pair_count': index_counter,
        'opt_version': get_opt_version(os.path.join(args.opt_tools_path, 'opt')),
        'opt_tools_path': args.opt_tools_path,
        'passfile': args.passfile or 'auto-generated',
        'count_mode': args.count_mode,
        'search_scope': args.search_scope,
        'dataset': args.dataset,
        'created': time.strftime('%Y-%m-%d %H:%M:%S'),
    }, mf, ensure_ascii=False, indent=2)
print(f'协同对元数据已写入: {meta_path} (供 --reuse_pairs 复用校验)')

print(f"Step1 Completed: Enumeration completed and saved to Step1_{name}_EnumeratedPairs.csv")