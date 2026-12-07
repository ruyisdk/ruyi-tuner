#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ruyituner: 一键完成训练(train.py)与优化(run.py), 以及 C 输入项目模式下的实际编译对比.

默认流程:
  1. 训练:  运行 scripts/train.py, 输出 Step1_<项目名>_<架构>_EnumeratedPairs.csv;
  2. 优化:  用训练得到的协同 pass 对运行 scripts/run.py 进行 GA 优化;
  3. 实际编译对比 (仅 --input_type c 且 --search_scope project): 运行
     scripts/real_compile.py, 用 GA 找到的最优序列
     (output/Step2_<项目名>_<架构>_PassList.csv) 实际编译源码, .o 输出到
     output/<项目名>_<架构>/, 基线复用优化阶段写出的
     Step2_<项目名>_<架构>_Result.json, 最终输出实际代码体积缩减率 (与评分口径一致).

各输出名中的 <架构> (x86/riscv/aarch64) 取自数据集 .ll 内嵌 target triple;
项目名本身已含架构名或取不到架构时不追加, 保证多架构的数据互不覆盖.

两个工具链: --baseline_tools_path 为基线工具链, 用于基线的直接编译/统计
(obj-size 口径下 clang -O<level> -c 编译源码成 .o, 其余口径用其 opt 计算基线);
--opt_tools_path 为优化工具链, 用于 clang/opt/llc 三段过程 (C→IR 转换、训练、
GA 评分与实际编译对比), 缺省与基线工具链相同.

CSiBE 等自带 Makefile.in 的 C 项目无需手工维护编译参数: ruyituner 自动解析
其中 CFLAGS 的 -D/-U/-I 并透传给 clang, 未显式提供 --c_std 时自动默认 gnu89;
--c_std/--c_flags 仍可显式提供, 追加/覆盖于自动解析结果。交叉工具链缺头文件
时（如 RISC-V 裸机 newlib 缺 dirent/lstat）用 --sysroot 指向完整 sysroot 即可.

用法示例:
  # 完整流程 (训练 + 优化)
  python3 ruyituner.py --dataset datasets/ll_files/x86 --input_type ll --baseline_tools_path ../llvm_dir/build/bin

  # 仅训练 (不优化)
  python3 ruyituner.py --dataset datasets/ll_files/x86 --input_type ll --baseline_tools_path ../llvm_dir/build/bin --only_train

  # 仅优化 (需要已有 Step1_<项目名>_<架构>_EnumeratedPairs.csv, 如 x86 数据集对应 Step1_x86_EnumeratedPairs.csv)
  python3 ruyituner.py --dataset datasets/ll_files/x86 --input_type ll --baseline_tools_path ../llvm_dir/build/bin --only_run \
      --paircsv output/Step1_x86_EnumeratedPairs.csv

  # 复用已有协同对直接进行 GA 优化 (跳过训练): 按优化工具链架构与项目名自动到
  # pair_library/ (或 output/) 匹配 Step1 文件; 应使用生成该协同对时的同一优化工具链
  python3 ruyituner.py --dataset datasets/c_files/CSiBE-v2.1.1/bzip2-1.0.2 --input_type c \
      --baseline_tools_path ../llvm_dir/build/bin --search_scope project --reuse_pairs

  # 输入 C 源码数据集 (.c 或预处理后的 .i, 先用clang以--ir-opt-level优化等级生成.ll到缓存目录,
  # 缺省与基线优化等级--opt-level一致; 流程结束自动清理)
  python3 ruyituner.py --dataset datasets/c_files --input_type c --baseline_tools_path ../llvm_dir/build/bin

  # --input_type c 搭配 --count_mode obj-size 时, 评分基线直接用 clang -O<level> -c
  # 编译源码统计 .o 大小 (真实编译口径), 不再经过 C→IR→opt 中间过程

  # 预处理后的 C 源码 (.i) 数据集, 如 CSiBE 的 lwip-0.5.3.preproc (旧式代码需 --c_std gnu89)
  python3 ruyituner.py --dataset datasets/c_files/CSiBE-v2.1.1/lwip-0.5.3.preproc --input_type c \
      --baseline_tools_path ../llvm_dir/build/bin --c_std gnu89

  # 旧式 C 代码 (K&R/C89, 如 CSiBE 的 compiler 基准) 需通过 --c_std 指定 C 标准, 否则隐式函数声明报错
  python3 ruyituner.py --dataset datasets/c_files/CSiBE-v2.1.1/compiler --input_type c \
      --baseline_tools_path ../llvm_dir/build/bin --c_std gnu89

  # 依赖自定义编译宏的项目 (如 flex 需 -DHAVE_CONFIG_H) 可通过 --c_flags 追加 clang 参数
  python3 ruyituner.py --dataset datasets/c_files/CSiBE-v2.1.1/flex-2.5.31 --input_type c \
      --baseline_tools_path ../llvm_dir/build/bin --c_std gnu89 --c_flags '-DHAVE_CONFIG_H'

  # 基线工具链与优化工具链分开: 基线 .o 用默认构建编译, clang/opt/llc 三段过程用统计构建
  python3 ruyituner.py --dataset datasets/c_files --input_type c \
      --baseline_tools_path ../llvm_dir/build/bin --opt_tools_path ../llvm_dir/build-stat/bin

  # 交叉工具链缺头文件时用 --sysroot 指定 sysroot (等价于追加 --sysroot=<路径>)
  python3 ruyituner.py --dataset datasets/c_files/CSiBE-v2.1.1/libmspack --input_type c \
      --baseline_tools_path ../llvm_dir/build-riscv/bin --sysroot /opt/riscv/sysroot
"""

import argparse
import csv
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
TRAIN_SCRIPT = os.path.join(PROJECT_ROOT, 'scripts', 'train.py')
RUN_SCRIPT = os.path.join(PROJECT_ROOT, 'scripts', 'run.py')
REAL_COMPILE_SCRIPT = os.path.join(PROJECT_ROOT, 'scripts', 'real_compile.py')
DEFAULT_OUTPUT_DIR = os.path.join(PROJECT_ROOT, 'output')
DEFAULT_PAIR_LIBRARY = os.path.join(PROJECT_ROOT, 'pair_library')

# scripts/ 目录加入模块搜索路径, 复用公共函数 (dataset_output_name 等)
sys.path.insert(0, os.path.join(PROJECT_ROOT, 'scripts'))
from utils.common import (find_clang, dataset_output_name, dataset_arch_name,  # type: ignore  # 依赖上面的 sys.path 运行时解析
                          read_paircsv_pairs, paircsv_pass_names,
                          get_opt_pass_names, get_opt_version, opt_default_arch_name)


# ---- CSiBE 等项目的编译参数自动解析 (Makefile.in) ----
# 移植自 scripts/run_csibe.py: 解析项目自带的 Makefile.in 中的 CFLAGS,
# 提取 -D/-U/-I 参数供 clang 使用, 免去 C 输入时手工维护 --c_std/--c_flags

# Makefile 变量定义与 $(VAR) 引用
VAR_ASSIGN_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*(:=|=)\s*(.*)$')
VAR_REF_RE = re.compile(r'\$\(([A-Za-z_][A-Za-z0-9_]*)\)')

# .i 预处理文件中编译器已废弃内建的报错模式 (如远古 GCC 预处理展开的
# __builtin_next_arg): clang 报 "use of unknown builtin '__builtin_xxx'",
# 此类文件无法被现代 clang 编译, C→IR 阶段跳过该文件而非终止
_obsolete_builtin_re = re.compile(r"unknown builtin '__builtin_[A-Za-z_]+'")


def read_makefile_variables(mk_path, vpath_dir):
    """读取一个 Makefile.in 的变量定义, 返回变量字典.

    行尾 \\ 续行先合并成逻辑行, 规则行 (缩进开头) 与注释行跳过;
    CCOPT 强制置空、VPATH 强制置为 vpath_dir (该 Makefile.in 所在目录),
    不取文件里 @CSiBE-CCOPT@ / @CSiBE-SRCDIR@ 占位符的值."""
    logical_lines = []
    buf = None
    with open(mk_path, encoding='utf-8', errors='ignore') as fh:
        for raw in fh:
            line = raw.rstrip('\n')
            if buf is not None:
                line = buf + line.lstrip()
                buf = None
            if line.rstrip().endswith('\\'):
                buf = line.rstrip()[:-1] + ' '
                continue
            logical_lines.append(line)
        if buf is not None:
            logical_lines.append(buf)

    variables = {}
    for line in logical_lines:
        if not line.strip() or line.strip().startswith('#'):
            continue
        m = VAR_ASSIGN_RE.match(line)
        if not m:
            continue
        name, value = m.group(1), m.group(3).strip()
        if name in ('CCOPT', 'VPATH'):
            continue
        variables[name] = value
    variables['CCOPT'] = ''
    variables['VPATH'] = vpath_dir
    return variables


def expand_make_variables(text, variables):
    """递归展开 $(VAR) 引用, 未定义的变量展开为空, 最多迭代 16 次防循环."""
    for _ in range(16):
        expanded = VAR_REF_RE.sub(lambda m: variables.get(m.group(1), ''), text)
        if expanded == text:
            return expanded
        text = expanded
    return text


def extract_project_flags(project_dir):
    """解析 project_dir 目录树下所有 Makefile.in 的 CFLAGS, 提取 -D/-U/-I 参数.

    -I 相对路径按该 Makefile.in 所在目录解析为绝对路径 (clang 在数据集根目录下
    执行也成立); 解析后位于数据集目录之外的头文件目录 (如 -I../../include 指向
    CSiBE 共享 include 目录, 其中的旧式兼容头与 glibc 冲突会导致编译失败) 改为
    -idirafter 追加 (系统头文件优先, 冲突头不再生效, SDL 等系统缺失的头仍可
    用); 不存在的目录丢弃并提示; 返回保序去重的参数列表;
    目录下没有 Makefile.in 时返回空列表."""
    project_dir = os.path.abspath(project_dir)
    flags = []
    seen = set()
    makefiles = []
    for root, _dirs, files in os.walk(project_dir):
        for name in files:
            if name == 'Makefile.in':
                makefiles.append(os.path.join(root, name))
    for mk_path in sorted(makefiles):
        mk_dir = os.path.dirname(os.path.abspath(mk_path))
        variables = read_makefile_variables(mk_path, mk_dir)
        cflags = expand_make_variables(variables.get('CFLAGS', ''), variables)
        if not cflags.strip():
            continue
        for token in cflags.split():
            if token.startswith('-I') and len(token) > 2:
                path = token[2:]
                if not os.path.isabs(path):
                    path = os.path.join(mk_dir, path)
                path = os.path.normpath(os.path.abspath(path))
                if not os.path.isdir(path):
                    print(f'[ruyituner] 丢弃不存在的头文件目录 {token} '
                          f'(来自 {os.path.relpath(mk_path, project_dir)})')
                    continue
                # 数据集目录外的头文件目录改为 -idirafter: 系统头文件优先,
                # 其旧式兼容头 (inttypes.h 等) 不再与 glibc 冲突, 而 SDL/SDL.h
                # 这类系统没有的头仍能找到
                if path != project_dir and not path.startswith(project_dir + os.sep):
                    print(f'[ruyituner] 项目外头文件目录 {token} 改为 -idirafter '
                          f'(来自 {os.path.relpath(mk_path, project_dir)})')
                    item = '-idirafter ' + path
                    if item not in seen:
                        seen.add(item)
                        flags.append(item)
                    continue
                item = '-I' + path
            elif token.startswith(('-D', '-U')):
                item = token
            else:
                # -w/-ansi/-fno-builtin 等不传给 clang (-ansi 由自动默认的 gnu89 代替)
                continue
            if item not in seen:
                seen.add(item)
                flags.append(item)
    return flags


def merge_clang_flags(auto_flags=None, c_flags=None, sysroot=None):
    """合并传给 clang 的编译参数, 返回空格分隔的一串 (全部为空时返回 None).

    顺序为: Makefile.in 自动解析的参数、`--sysroot=<路径>`、用户显式 --c_flags；
    用户参数放最后, 与 clang “后者覆盖前者” 的语义一致, 显式 --c_flags 中的
    --sysroot 仍可覆盖本参数. sysroot 统一转为绝对路径: 编译在数据集根目录下
    执行, 相对路径会以数据集根为基准解析, 与用户当前目录不一致."""
    parts = [str(f) for f in (auto_flags or []) if f]
    if sysroot:
        parts.append(f'--sysroot={os.path.abspath(sysroot)}')
    if c_flags:
        parts.append(c_flags)
    return ' '.join(parts) or None


def cleanup_ir_cache(cache_dir):
    '''清理 C→IR 临时缓存目录; RUYITUNER_KEEP_IR=1 时保留.

    保留模式下不删除任何文件, 并把目录路径打印出来 (通常是在排查某个候选序列
    或某个文件编译失败时使用, 需要事后查看中间 IR); 编译失败提前退出时同样
    遵循该开关, 否则最需要 IR 的场景反而拿不到文件.'''
    if not cache_dir:
        return
    if os.environ.get('RUYITUNER_KEEP_IR') == '1':
        print(f'[ruyituner] RUYITUNER_KEEP_IR=1, 保留 IR 缓存目录: {cache_dir}')
        return
    shutil.rmtree(cache_dir, ignore_errors=True)
    print(f'[ruyituner] 已清理 IR 缓存目录: {cache_dir}')


def build_train_cmd(args, dataset, project_name):
    """根据命令行参数构造 train.py 的命令."""
    cmd = [sys.executable, TRAIN_SCRIPT,
           '--dataset', dataset,
           # 训练 (pass 枚举) 属于优化过程, 用优化工具链
           '--opt_tools_path', args.opt_tools_path,
           '--num_workers', str(args.num_workers),
           '--count_mode', args.count_mode,
           '--search_scope', args.search_scope,
           '--project_name', project_name]
    if args.output_dir is not None:
        cmd += ['--output_dir', args.output_dir]
    if args.passfile is not None:
        cmd += ['--passfile', args.passfile]
    if args.passlist_output is not None:
        cmd += ['--passlist_output', args.passlist_output]
    if args.no_parse_check:
        cmd += ['--no_parse_check']
    if args.keep_instrumentation:
        cmd += ['--keep_instrumentation']
    if args.extra_exclude is not None:
        cmd += ['--extra_exclude', args.extra_exclude]
    return cmd


def compile_c_dataset_to_ir(src_root, cache_dir, clang, num_workers, c_std=None, c_flags=None, manifest_path=None, opt_level='Oz'):
    """用clang把src_root下所有.c/.i文件编译为.ll并放入cache_dir(保持相对目录结构).

    src_root 也可以是单个 .c/.i 文件: 此时以其所在目录为数据集根, 只编译该文件;
    .c 为 C 源码; .i 为预处理后的 C 源码 (cc -E 输出), clang 直接按预处理输入编译;
    同名 .c 与 .i 并存时优先 .c;
    被其他源文件 #include 的 .i 片段 (如 jikespg 的 lpgact.i) 不单独编译, 跳过并提示;
    编译在数据集根目录 (src_root) 下执行, c_flags 中的相对路径 (如 -Iinclude)
    以数据集根目录为基准解析;
    opt_level 为 IR 生成时的优化等级 (由 --ir-opt-level 控制, 默认 Oz,
    缺省与基线优化等级 --opt-level 一致), 以 clang -<opt_level> -S -emit-llvm
    编译; 仅 -O0 附加 -Xclang -disable-O0-optnone;
    c_std 非 None 时以 -std=<c_std> 传给 clang (如 gnu89, 用于旧式 C 代码);
    c_flags 非 None 时按空白拆分后原样传给 clang (如 -DHAVE_CONFIG_H);
    manifest_path 非 None 时把 .ll 相对路径 -> 原始源文件 的映射连同 src_root/
    c_std/c_flags 写入该 JSON 文件, 供优化阶段用 clang 直接编译源码统计基线;
    任一源文件编译失败立即停止整个转换并输出详细错误信息 (文件/命令/退出码/
    完整 stderr), 不跳过失败文件继续; 仅 .i 预处理文件因编译器已废弃内建
    (如远古 GCC 预处理展开的 __builtin_next_arg) 导致的失败例外: 该类文件
    无法被现代 clang 编译, 跳过并提示后继续; 返回 (成功数, 失败文件数).
    """
    src_root = os.path.abspath(src_root)
    single_file = os.path.isfile(src_root)
    if single_file:
        # 单个源文件: 以其所在目录为数据集根, 只编译该文件
        if not src_root.endswith(('.c', '.i')):
            print(f'[ruyituner] 数据集文件类型不支持: {src_root} (仅支持 .c / .i)')
            return 0, 0
        src_files = [src_root]
        src_root = os.path.dirname(src_root)
        num_c, num_i = (1, 0) if src_files[0].endswith('.c') else (0, 1)
    else:
        if not os.path.isdir(src_root):
            print(f'[ruyituner] 数据集目录不存在: {src_root}')
            return 0, 0
        src_files = []
        claimed = set()
        num_c = 0
        num_i = 0
        for ext in ('.c', '.i'):
            for root, _dirs, files in os.walk(src_root):
                for name in sorted(files):
                    if not name.endswith(ext):
                        continue
                    src = os.path.join(root, name)
                    stem = os.path.splitext(os.path.relpath(src, src_root))[0]
                    if stem in claimed:
                        continue
                    claimed.add(stem)
                    src_files.append(src)
                    if ext == '.c':
                        num_c += 1
                    else:
                        num_i += 1
    if not src_files:
        print(f'[ruyituner] {src_root} 下未找到任何 .c 或 .i 文件.')
        return 0, 0

    parts = []
    if num_c:
        parts.append(f'{num_c} 个 .c')
    if num_i:
        parts.append(f'{num_i} 个 .i')
    print(f"[ruyituner] 找到 {' 与 '.join(parts)} 文件, 并行生成 IR ...")

    # 部分 .i 文件并非可独立编译的预处理源码, 而是被其他源文件 #include 的
    # 代码片段 (如 jikespg 的 lpgact.i 被 lpgparse.c 包含, 片段引用的全局变量
    # 定义在包含方); 单独编译必然失败且无必要, 找出这类片段并跳过
    include_re = re.compile(r'^\s*#\s*include\s*[<"]([^>"]+)[>"]')
    if num_i and not single_file:
        i_names = {os.path.basename(s) for s in src_files if s.endswith('.i')}
        i_frag = {}
        scan_done = False
        for root, _dirs, files in os.walk(src_root):
            if scan_done:
                break
            for name in files:
                if scan_done:
                    break
                if not name.endswith(('.c', '.h', '.i')):
                    continue
                path = os.path.join(root, name)
                try:
                    with open(path, 'r', errors='ignore') as fh:
                        for line in fh:
                            m = include_re.match(line)
                            if m:
                                base = os.path.basename(m.group(1))
                                if base in i_names and base not in i_frag:
                                    i_frag[base] = path
                                    if len(i_frag) == len(i_names):
                                        scan_done = True
                                        break
                except OSError:
                    pass
        if i_frag:
            frag_set = set(i_frag)
            print(f'[ruyituner] 跳过 {len(i_frag)} 个被其他文件 #include 的 .i 代码片段, 不单独编译:')
            for s in [s for s in src_files if os.path.basename(s) in frag_set]:
                inc_by = os.path.relpath(i_frag[os.path.basename(s)], src_root)
                print(f'  - {os.path.relpath(s, src_root)} (被 {inc_by} #include)')
            src_files = [s for s in src_files if os.path.basename(s) not in frag_set]

    def _work(src):
        rel = os.path.relpath(src, src_root)
        dst = os.path.join(cache_dir, os.path.splitext(rel)[0] + '.ll')
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        cmd = [clang, f'-{opt_level}', '-S', '-emit-llvm']
        # 仅 -O0 需要附加 -disable-O0-optnone, 其余优化等级前端不会产生 optnone 属性
        if opt_level == 'O0':
            cmd += ['-Xclang', '-disable-O0-optnone']
        if c_flags:
            cmd += shlex.split(c_flags)
        if c_std is not None:
            cmd.append(f'-std={c_std}')
        cmd += [src, '-o', dst]
        # 在数据集根目录下执行, 使 c_flags 中的相对路径 (如 -Iinclude) 以数据集根目录为基准解析
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=src_root)
        if proc.returncode != 0:
            stderr_text = proc.stderr or ''
            # .i 预处理文件因编译器已废弃内建 (如远古 GCC 展开的
            # __builtin_next_arg) 导致失败时标记为可跳过, 其余失败一律硬失败
            skippable = (src.endswith('.i')
                         and _obsolete_builtin_re.search(stderr_text) is not None)
            return False, {'rel': rel, 'cmd': cmd,
                           'exit': proc.returncode,
                           'stderr': stderr_text.strip(),
                           'skippable': skippable}
        return True, None

    ok = 0
    failed_info = None
    skipped = []
    remaining = 0
    ex = ThreadPoolExecutor(max_workers=num_workers)
    try:
        futures = [ex.submit(_work, src) for src in src_files]
        done_count = 0
        for fut in as_completed(futures):
            done_count += 1
            success, info = fut.result()
            if success:
                ok += 1
                continue
            if info.get('skippable'):
                # 无法被现代 clang 编译的旧预处理文件: 跳过并提示, 继续其余文件;
                # 其余任何编译失败仍立即停止整个转换
                skipped.append(info)
                continue
            # 任一个文件编译失败即停止整个转换, 不再编译其余文件 (不跳过继续);
            # 未启动的任务全部取消, 已在编译的线程任务不再等待其结果
            failed_info = info
            remaining = len(futures) - done_count
            break
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    if failed_info is not None:
        print(f'[ruyituner] C→IR 编译失败: {failed_info["rel"]} (已成功 {ok} 个)')
        print(f'[ruyituner] 失败命令: {" ".join(shlex.quote(a) for a in failed_info["cmd"])}')
        print(f'[ruyituner] clang 退出码: {failed_info["exit"]}')
        if failed_info['stderr']:
            print('[ruyituner] clang 错误输出:')
            print(failed_info['stderr'])
        else:
            print('[ruyituner] (clang 无错误输出)')
        if remaining > 0:
            print(f'[ruyituner] 已停止: 其余 {remaining} 个文件不再编译.')
        return ok, 1

    for info in skipped:
        reason = None
        for line in info['stderr'].splitlines():
            if _obsolete_builtin_re.search(line):
                reason = line.strip()
                break
        if reason is None:
            err_lines = [l.strip() for l in info['stderr'].splitlines() if 'error:' in l]
            reason = err_lines[0] if err_lines else '编译器已废弃内建'
        print(f"[ruyituner] 跳过无法编译的旧预处理文件 {info['rel']} ({reason})")
    if skipped:
        print(f'[ruyituner] 共跳过 {len(skipped)} 个因编译器已废弃内建而无法编译的旧预处理文件, 其余文件继续.')

    print(f'[ruyituner] C→IR 编译完成: 成功 {ok} 个.')

    # 基线清单: 优化阶段据此用 clang -O<level> -c 直接编译源文件统计基线,
    # 跳过 "C→IR→opt" 的中间过程, 更贴近真实编译; 只收录实际生成出 .ll 的
    # 源文件, 编译失败(无 .ll)的源文件优化阶段本来也不会处理
    if manifest_path is not None:
        files_map = {}
        for src in src_files:
            rel = os.path.relpath(src, src_root)
            ir_rel = os.path.splitext(rel)[0] + '.ll'
            if os.path.isfile(os.path.join(cache_dir, ir_rel)):
                files_map[ir_rel] = os.path.abspath(src)
        manifest = {
            'src_root': src_root,
            'c_std': c_std,
            'c_flags': c_flags,
            'files': files_map,
        }
        with open(manifest_path, 'w', encoding='utf-8') as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=2)
    return ok, 0


def build_real_compile_cmd(args, out_dir, cache_dir, total_stages, project_name,
                           seq_csv=None):
    """构造实际编译对比脚本 (scripts/real_compile.py) 的命令.

    seq_csv 非 None 时显式指定待实际编译的 Pass 列表 (--reuse_seq 复用的序列),
    否刚 real_compile.py 按 <output_dir>/Step2_<项目名>_PassList.csv 自行拼路径."""
    cmd = [sys.executable, REAL_COMPILE_SCRIPT,
           '--project_name', project_name,
           '--output_dir', out_dir,
           '--cache_dir', cache_dir,
           # 实际编译对比 (clang/opt/llc 三段过程) 用优化工具链
           '--opt_tools_path', args.opt_tools_path,
           # 基线缺失/优化等级不一致时现场重算用基线工具链
           '--baseline_tools_path', args.baseline_tools_path,
           '--opt_level', args.opt_level,
           # 回退直通编译用 C→IR 转换的优化等级 (缺省与 --opt-level 一致)
           '--ir_opt_level', args.ir_opt_level or args.opt_level,
           '--num_workers', str(args.num_workers),
           '--total_stages', str(total_stages)]
    if seq_csv is not None:
        cmd += ['--seq_csv', seq_csv]
    if args.c_std is not None:
        cmd += ['--c_std', args.c_std]
    if args.c_flags is not None:
        # --c_flags 的值常以 - 开头, 用 --c_flags=<值> 形式避免子脚本解析失败
        cmd += [f'--c_flags={args.c_flags}']
    return cmd


def _reuse_name_candidates(project_base, dataset_arch, opt_tools_path, name_pattern):
    '''复用产物自动匹配的候选文件名 (去重保序).

    候选架构依次为: 优化工具链 opt 的默认目标架构 (归一为 x86/riscv/aarch64)、
    数据集 .ll 内嵌 triple 的架构 (aarch64 等默认目标为空的工具链靠后者兑底);
    项目名本身已含候选架构名时不重复追加. name_pattern 中的 {name} 替换为
    "<项目名>" 或 "<项目名>_<架构>".'''
    archs = []
    tool_arch = opt_default_arch_name(os.path.join(opt_tools_path, 'opt'))
    if tool_arch:
        archs.append(tool_arch)
    if dataset_arch:
        archs.append(dataset_arch)
    names = []
    for a in dict.fromkeys(archs):  # 去重保序
        name = project_base if a.lower() in project_base.lower() else f'{project_base}_{a}'
        pattern_name = name_pattern.format(name=name)
        if pattern_name not in names:
            names.append(pattern_name)
    fallback = name_pattern.format(name=project_base)
    if not names:
        names.append(fallback)
    return names


def _find_reuse_file(name_pattern, project_base, dataset_arch, opt_tools_path,
                     library, out_dir, fail_hint):
    '''依次在 library/ 与 out_dir/ 中按项目名与架构匹配复用产物.

    library 为 None 表示未指定 (如未传 --seq_library), 此时只搜 out_dir;
    返回第一个存在的文件; 都找不到时报错退出并列出尝试过的路径.'''
    candidates = [os.path.join(directory, name)
                  for directory in (library, out_dir) if directory
                  for name in _reuse_name_candidates(project_base, dataset_arch,
                                                     opt_tools_path, name_pattern)]
    for path in candidates:
        if os.path.isfile(path):
            return path
    raise SystemExit(f'{fail_hint}, 尝试过的路径均不存在:\n  '
                     + '\n  '.join(candidates))


def find_reuse_paircsv(project_base, dataset_arch, opt_tools_path, pair_library, out_dir):
    '''按优化工具链架构与项目名自动匹配 Step1 协同对文件.

    候选架构依次为: 优化工具链 opt 的默认目标架构 (归一为 x86/riscv/aarch64)、
    数据集 .ll 内嵌 triple 的架构 (aarch64 等默认目标为空的工具链靠后者兑底);
    项目名本身已含候选架构名时不重复追加. 依次在 pair_library/ 与 output/ 两个
    目录中按 Step1_<项目名>_<架构>_EnumeratedPairs.csv 命名查找, 返回第一个存在
    的文件; 都找不到时报错退出并列出尝试过的路径.'''
    return _find_reuse_file('Step1_{name}_EnumeratedPairs.csv', project_base,
                            dataset_arch, opt_tools_path, pair_library, out_dir,
                            '--reuse_pairs 自动匹配协同对失败')


def find_reuse_passlist(project_base, dataset_arch, opt_tools_path, seq_library, out_dir):
    '''按优化工具链架构与项目名自动匹配 Step2 pass 序列 (PassList.csv).

    匹配规则与 find_reuse_paircsv 相同, 命名换为
    Step2_<项目名>_<架构>_PassList.csv, 依次在 seq_library/ 与 output/ 中查找.'''
    return _find_reuse_file('Step2_{name}_PassList.csv', project_base,
                            dataset_arch, opt_tools_path, seq_library, out_dir,
                            '--reuse_seq 自动匹配 pass 序列失败')


def read_passlist(passlist_path):
    '''读取 Pass 列表 CSV (每行一个 pass), 返回保持顺序的序列.'''
    with open(passlist_path, encoding='utf-8', newline='') as fh:
        rows = [row[0].strip() for row in csv.reader(fh) if row and row[0].strip()]
    return [p for p in rows if p != 'pass']


def seq_result_path(passlist_path):
    '''由 Pass 列表路径推导配套的 Result.json 路径.'''
    directory, name = os.path.split(passlist_path)
    return os.path.join(directory, re.sub(r'_PassList\.csv$', '_Result.json', name))


def _pass_base_name(text):
    '''把 pass 写法归一为可与 opt 注册表比对的基名.

    兼容分类包装 (如 function(instcombine)) 与参数后缀 (如 sroa<modify-cfg>).'''
    text = str(text).strip()
    if '(' in text and text.endswith(')'):
        inner = text[text.find('(') + 1:-1].strip()
        if inner:
            text = inner
    return text.split('<', 1)[0].strip()


def check_reused_passlist(passlist_path, result_json_path, opt_tools_path,
                          dataset_arch=None, opt_level=None, file_count=None):
    '''复用 pass 序列前的一致性检查 (只提示, 除完全无法匹配外不阻止运行).

    核对序列中的 pass 是否都存在于当前优化工具链 opt 的注册表 (不存在的 pass
    在实际编译时会按失败回退直通编译); 文件名中的架构后缀与当前数据集架构不
    一致时提示; 配套 Result.json 缺失时提示基线将现场重算 (由
    scripts/real_compile.py 处理), 优化等级/序列内容/文件数与本次不一致时提示.'''
    seq = read_passlist(passlist_path)
    if not seq:
        raise SystemExit(f'{passlist_path}: pass 序列为空, 无法进行实际编译对比.')
    # default<Ox> 是整条默认优化管线的别名, 不注册在 opt --print-passes 中,
    # 单独视为已知写法 (搜索空间扩展会产生这类序列元素)
    base_names = {_pass_base_name(p) for p in seq}
    default_pipelines = {n for n in base_names if n == 'default'}
    names = base_names - default_pipelines
    opt_path = os.path.join(opt_tools_path, 'opt')
    registered = get_opt_pass_names(opt_path)
    unknown = sorted(n for n in names if n not in registered)
    print(f'[ruyituner] pass 序列复用检查: 序列 {len(seq)} 个 pass ({len(base_names)} 个唯一); '
          f'当前优化工具链 opt 版本: {get_opt_version(opt_path) or "未知"}')
    if unknown and len(unknown) == len(names):
        raise SystemExit(
            f'{passlist_path} 中的所有 pass 均不存在于当前优化工具链的 opt (--opt_tools_path), '
            f'pass 序列与工具链不匹配, 终止. 请使用生成该序列时的优化工具链, 或重新搜索序列.')
    if unknown:
        shown = ', '.join(unknown[:8]) + ('...' if len(unknown) > 8 else '')
        print(f'[ruyituner] 警告: {len(unknown)} 个 pass 在当前 opt 中不存在 (序列可能来自其他 LLVM 版本), '
              f'相关序列在实际编译时会按失败回退直通编译: {shown}')
    m = re.search(r'_(x86|riscv|aarch64)_PassList\.csv$', os.path.basename(passlist_path))
    csv_arch = m.group(1) if m else None
    if dataset_arch and csv_arch and dataset_arch.lower() != csv_arch.lower():
        print(f'[ruyituner] 警告: pass 序列文件架构后缀为 {csv_arch}, 当前数据集架构为 {dataset_arch}, 不一致时编译结果可能劣化.')
    if not os.path.isfile(result_json_path):
        print('[ruyituner] 提示: 没有配套的 Result.json, 基线将在实际编译对比阶段现场重算.')
        return
    try:
        with open(result_json_path, encoding='utf-8') as fh:
            meta = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f'[ruyituner] 警告: 无法读取 {result_json_path}: {exc}; 基线将现场重算.')
        return
    meta_level = meta.get('opt_level')
    if opt_level and meta_level and meta_level != opt_level:
        print(f'[ruyituner] 提示: Result.json 的优化等级为 {meta_level}, 与本次 --opt-level {opt_level} 不一致, 基线将现场重算.')
    meta_count = meta.get('file_count')
    if file_count is not None and meta_count is not None:
        try:
            same_count = int(meta_count) == int(file_count)
        except (TypeError, ValueError):
            same_count = True
        if not same_count:
            print(f'[ruyituner] 警告: 序列生成时有 {meta_count} 个文件, 当前数据集有 {file_count} 个 .ll 文件, 基线/缩减率口径可能不一致.')
    meta_path = meta.get('path')
    if isinstance(meta_path, list) and [str(p) for p in meta_path] != seq:
        print('[ruyituner] 警告: Result.json 记录的序列与 Pass 列表 CSV 内容不一致, 以 CSV 为准.')
    meta_ver = meta.get('opt_version')
    cur_ver = get_opt_version(opt_path)
    if meta_ver and cur_ver and meta_ver != cur_ver:
        print(f'[ruyituner] 警告: 序列生成时的 opt 版本为 {meta_ver}, 当前优化工具链为 {cur_ver}, 不一致可能导致结果劣化.')
    elif not meta_ver:
        print('[ruyituner] 提示: Result.json 未记录 opt 版本, 无法校验序列与当前优化工具链版本是否一致.')


def check_reused_paircsv(paircsv, opt_tools_path, dataset_arch=None):
    '''复用协同对前的一致性检查 (只提示, 除完全无法匹配外不阻止运行).

    核对协同对中的 pass 是否都存在于当前优化工具链 opt 的注册表 (不存在的
    pass 在 GA 评分时会按 opt 失败处理); 协同对文件名中的架构后缀与当前数据
    集架构不一致时提示; 新训练生成的 Step1 附带 .meta.json 元数据, 其中记录
    的 opt 版本与当前优化工具链不一致时提示.'''
    pairs = read_paircsv_pairs(paircsv)
    if not pairs:
        raise SystemExit(f'{paircsv}: 协同对列表为空, 无法进行 GA 优化.')
    # 带参数的写法 (如 invalidate<all>) 与注册表比对时都取基名
    names = {n.split('<', 1)[0] for n in paircsv_pass_names(pairs)}
    opt_path = os.path.join(opt_tools_path, 'opt')
    registered = get_opt_pass_names(opt_path)
    unknown = sorted(n for n in names if n not in registered)
    print(f'[ruyituner] 协同对复用检查: {len(pairs)} 个协同对, 涉及 {len(names)} 个 pass; '
          f'当前优化工具链 opt 版本: {get_opt_version(opt_path) or "未知"}')
    if unknown and len(unknown) == len(names):
        raise SystemExit(
            f'{paircsv} 中的所有 pass 均不存在于当前优化工具链的 opt (--opt_tools_path), '
            f'协同对与工具链不匹配, 终止. 请使用生成该协同对时的优化工具链, 或重新训练.')
    if unknown:
        shown = ', '.join(unknown[:8]) + ('...' if len(unknown) > 8 else '')
        print(f'[ruyituner] 警告: {len(unknown)} 个 pass 在当前 opt 中不存在 (协同对可能来自其他 LLVM 版本), '
              f'相关序列在 GA 评分时会按 opt 失败处理: {shown}')
    m = re.search(r'_(x86|riscv|aarch64)_EnumeratedPairs\.csv$', os.path.basename(paircsv))
    csv_arch = m.group(1) if m else None
    if dataset_arch and csv_arch and dataset_arch.lower() != csv_arch.lower():
        print(f'[ruyituner] 警告: 协同对文件架构后缀为 {csv_arch}, 当前数据集架构为 {dataset_arch}, 不一致时搜索结果可能劣化.')
    meta_path = os.path.splitext(paircsv)[0] + '.meta.json'
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, encoding='utf-8') as mf:
                meta = json.load(mf)
        except (OSError, ValueError):
            meta = {}
        meta_ver = meta.get('opt_version')
        cur_ver = get_opt_version(opt_path)
        if meta_ver and cur_ver and meta_ver != cur_ver:
            print(f'[ruyituner] 警告: 协同对生成时的 opt 版本为 {meta_ver}, 当前优化工具链为 {cur_ver}, 不一致可能导致结果劣化.')
    else:
        print('[ruyituner] 提示: 该协同对没有伴随元数据 (.meta.json), 无法校验生成时的工具链版本, 请确认与本次优化工具链一致.')


def main():
    # print 接入管道时默认块缓冲, 会让自身横幅/阶段标题排在子脚本
    # (train.py/run.py/real_compile.py) 输出之后, 重定向日志时顺序错乱;
    # 改为行缓冲保证输出顺序一致
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(
        description='ruyituner: 一键完成训练(train.py)与优化(run.py)',
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dataset', type=str, required=True,
                        help='数据集目录或单个 .c/.i 源文件 (训练与优化共用)')
    parser.add_argument('--input_type', type=str, required=True,
                        choices=['ll', 'c'],
                        help='输入文件类型 (必选): ll=LLVM IR (原处理路径), c=C 源码 (.c 或预处理后的 .i, 先用clang以--ir-opt-level优化等级生成.ll再走原路径)')
    parser.add_argument('--c_std', type=str, default=None,
                        help='传给 clang 的 C 语言标准, 如 gnu89 (可选, 仅 --input_type c 生效; 不提供时数据集含 Makefile.in 自动默认 gnu89, 否则不传 -std)')
    parser.add_argument('--c_flags', type=str, default=None,
                        help='传给 clang 的额外编译参数, 如 -DHAVE_CONFIG_H (可选, 仅 --input_type c 生效; 支持空格分隔多个; 数据集含 Makefile.in 时自动解析其 -D/-U/-I, 显式提供时追加在自动参数之后可覆盖)')
    parser.add_argument('--sysroot', type=str, default=None,
                        help='C 编译使用的 sysroot 目录, 等价于在 --c_flags 中追加 --sysroot=<路径> (可选, 仅 --input_type c 生效; 相对路径按当前目录解析后转为绝对路径; 与 --c_flags 同时给出时 --c_flags 里的 --sysroot 优先)')
    parser.add_argument('--baseline_tools_path', type=str, default=None,
                        help='基线工具链路径: 用于基线的直接编译/统计 (obj-size 口径下 clang -O<level> -c 编译源码成 .o, 其余口径用其 opt 计算基线); 缺省同时作为优化工具链')
    parser.add_argument('--llvm_tools_path', type=str, default=None,
                        help=argparse.SUPPRESS)  # 旧名, 兼容保留 (RunCSiBE.md 等旧命令仍可用)
    parser.add_argument('--opt_tools_path', type=str, default=None,
                        help='优化工具链路径: 用于 clang/opt/llc 三段过程 (C→IR 转换、训练、GA 评分与实际编译对比), 缺省与 --baseline_tools_path (基线工具链) 相同')
    parser.add_argument('--output_dir', type=str, default=None,
                        help='训练输出目录, 默认 <项目根目录>/output')
    parser.add_argument('--passfile', type=str, default=None,
                        help='训练用的 pass 列表文件; 不提供时 train.py 自动生成')
    parser.add_argument('--num_workers', type=int, default=16,
                        help='训练并行工作线程数, 默认16')
    parser.add_argument('--opt-level', type=str, default='Oz',
                        choices=['O0', 'O1', 'O2', 'O3', 'Os', 'Oz'],
                        help='GA 基线评分的优化等级, 默认 Oz (传给 run.py)')
    parser.add_argument('--ir-opt-level', type=str, default=None,
                        choices=['O0', 'O1', 'O2', 'O3', 'Os', 'Oz'],
                        help='C→IR 转换时 clang 的优化等级, 缺省与 --opt-level 一致 (可选, 仅 --input_type c 生效)')
    parser.add_argument('--count_mode', type=str, default='obj-size',
                        choices=['auto', 'opt-stats', 'text', 'obj-size'],
                        help='指令计数方式开关 (传给 train.py 与 run.py): auto | opt-stats | text | obj-size, 默认 obj-size (按 .o 的 .text 字节数统计, 与实际编译对比阶段口径一致)')
    parser.add_argument('--search_scope', type=str, default='file',
                        choices=['file', 'project'],
                        help='最优 pass 序列的搜索范围: file=为每个文件各找一个 (默认), project=为整个项目找一条公共序列 (聚合适应度 GA)')
    parser.add_argument('--max-path-length', type=int, default=2,
                        help='GA 初始种群中 pass 序列的最大长度, 默认 2 (传给 run.py)')
    parser.add_argument('--passlist_output', type=str, default=None,
                        help='把自动生成的 pass 列表写入该文件 (传给 train.py)')
    parser.add_argument('--no_parse_check', action='store_true',
                        help='跳过输出 IR 的 opt 解析检查 (传给 train.py)')
    parser.add_argument('--keep_instrumentation', action='store_true',
                        help='保留插桩类 pass (传给 train.py)')
    parser.add_argument('--extra_exclude', type=str, default=None,
                        help='额外的 pass 排除规则, 正则表达式 (传给 train.py)')
    parser.add_argument('--only_train', action='store_true',
                        help='仅执行训练阶段, 不进行优化')
    parser.add_argument('--only_run', action='store_true',
                        help='仅执行优化阶段, 不进行训练 (需要已有协同对 CSV)')
    parser.add_argument('--paircsv', type=str, default=None,
                        help='优化阶段使用的协同对 CSV, 默认 <output_dir>/Step1_<项目名>_<架构>_EnumeratedPairs.csv')
    parser.add_argument('--reuse_pairs', action='store_true',
                        help='复用已有协同对跳过训练、直接进行 GA 优化: 复用文件由优化工具链架构与项目名自动匹配 (依次在 --pair_library 与 output/ 中查找 Step1_<项目名>_<架构>_EnumeratedPairs.csv); 复用前会检查 pass 注册表/架构/工具链版本一致性')
    parser.add_argument('--pair_library', type=str, default=None,
                        help='协同对库存放目录, 默认 <项目根目录>/pair_library (仅 --reuse_pairs 时使用)')
    parser.add_argument('--reuse_seq', action='store_true',
                        help='复用已有 pass 序列跳过训练与 GA 优化、直接进行实际编译对比: 按项目名与架构依次在 --seq_library 与 output/ 中自动匹配 Step2_<项目名>_<架构>_PassList.csv (仅 --input_type c 且 --search_scope project); 无配套 Result.json 或优化等级不一致时现场重算基线')
    parser.add_argument('--seq_library', type=str, default=None,
                        help='优化序列库存放目录 (无默认值, 不传时只在 output/ 中查找; 仅 --reuse_seq 时使用)')
    # --c_flags 的值常以 - 开头 (如 -DHAVE_CONFIG_H), argparse 会误当成选项报
    # "expected one argument"; 解析前把 "--c_flags <值>" 合并为 "--c_flags=<值>"
    argv = list(sys.argv[1:])
    merged_argv = []
    i = 0
    while i < len(argv):
        if argv[i] == '--c_flags' and i + 1 < len(argv) \
                and argv[i + 1].startswith('-') and argv[i + 1] != '-':
            merged_argv.append(f'--c_flags={argv[i + 1]}')
            i += 2
        else:
            merged_argv.append(argv[i])
            i += 1
    args = parser.parse_args(merged_argv)

    if args.only_train and args.only_run:
        parser.error('--only_train 与 --only_run 不能同时使用')

    # --llvm_tools_path 为旧名, 兼容保留 (RunCSiBE.md 等旧命令仍可用)
    if args.baseline_tools_path is None:
        if args.llvm_tools_path is None:
            parser.error('缺少 --baseline_tools_path (旧名 --llvm_tools_path 已更名)')
        args.baseline_tools_path = args.llvm_tools_path

    # 优化工具链缺省与基线工具链相同
    args.opt_tools_path = args.opt_tools_path or args.baseline_tools_path

    print('=' * 60)
    print(f'[ruyituner] 输入文件类型: {args.input_type}')
    print(f'[ruyituner] 计数方式: {args.count_mode}')
    print(f'[ruyituner] 寻找优化序列的范围: {args.search_scope}')
    if args.opt_tools_path != args.baseline_tools_path:
        print(f'[ruyituner] 工具链: 基线 {args.baseline_tools_path} / 优化 {args.opt_tools_path}')
    print('=' * 60)

    # --reuse_pairs: 复用已有协同对 CSV, 跳过训练直接进行 GA 优化; 复用文件
    # 由优化工具链架构与项目名自动匹配 (见 find_reuse_paircsv), 不支持手工指定
    if args.reuse_pairs:
        if args.only_train:
            parser.error('--reuse_pairs (跳过训练) 与 --only_train 不能同时使用')
        if args.paircsv:
            parser.error('--reuse_pairs 与 --paircsv 不能同时使用 (复用文件由工具链架构与项目名自动匹配)')
        args.only_run = True

    # --reuse_seq: 复用已有 Step2 pass 序列, 跳过训练与 GA 优化, 只做实际编译对比;
    # Step2 序列只有 C 输入的项目模式会写出, 因此限定在这两种条件下使用
    if args.reuse_seq:
        if args.reuse_pairs:
            parser.error('--reuse_pairs 与 --reuse_seq 不能同时使用')
        if args.only_train:
            parser.error('--reuse_seq (跳过训练与 GA 优化) 与 --only_train 不能同时使用')
        if args.only_run:
            parser.error('--reuse_seq 已跳过训练与 GA 优化, 不能与 --only_run 同时使用')
        if args.input_type != 'c':
            parser.error('--reuse_seq 仅支持 --input_type c (可复用的 Step2 pass 序列由 C 输入的实际编译对比阶段产生)')
        if args.search_scope != 'project':
            parser.error('--reuse_seq 需要 --search_scope project (只有项目模式才会写出 Step2 pass 序列)')

    # C 输入 + 项目模式时, GA 优化之后还有实际编译对比阶段
    do_real_compile = (args.input_type == 'c' and args.search_scope == 'project'
                       and not args.only_train)
    total_stages = 3 if do_real_compile else 2

    if args.sysroot and args.input_type != 'c':
        # sysroot 只作用于 clang 编译阶段, IR 输入不经过 clang
        print('[ruyituner] 提示: --sysroot 仅在 C 输入编译阶段生效, --input_type ll 时忽略.')

    cache_dir = None
    if args.input_type == 'c':
        # C→IR 转换是 clang/opt/llc 三段过程的第一段, 用优化工具链的 clang
        clang = find_clang(args.opt_tools_path)
        if clang is None:
            print('[ruyituner] 未找到 clang: 优化工具链 (--opt_tools_path) 与系统 PATH 中均无可用 clang, 终止.')
            sys.exit(1)
        # CSiBE 等自带 Makefile.in 的数据集: 自动解析编译参数 (-D/-U/-I) 并
        # 透传给 clang, 免去手工维护 --c_flags; 用户显式传 --c_flags 时追加在
        # 自动参数之后 (可覆盖自动抽取的同类参数)
        auto_flags = []
        if os.path.isdir(args.dataset) and any(
                name == 'Makefile.in'
                for _root, _dirs, names in os.walk(args.dataset) for name in names):
            auto_flags = extract_project_flags(args.dataset)
            if auto_flags:
                print(f'[ruyituner] 从 Makefile.in 自动解析编译参数: {" ".join(auto_flags)}')
            if args.c_std is None:
                # 老式 C 项目默认按 gnu89 编译 (与 CSiBE 官方构建的 -ansi 口径一致)
                args.c_std = 'gnu89'
                print('[ruyituner] 检测到 Makefile.in, C 标准自动默认为 gnu89 (可用 --c_std 覆盖)')
        # --sysroot 与自动解析参数一起并入 --c_flags, 随基线清单与实际编译对比
        # 阶段一并生效 (两处都用同一串 clang 参数)
        if args.sysroot and not os.path.isdir(args.sysroot):
            print(f'[ruyituner] 警告: --sysroot 目录不存在: {args.sysroot}')
        args.c_flags = merge_clang_flags(auto_flags, args.c_flags, args.sysroot)
        if args.sysroot:
            print(f'[ruyituner] 使用 sysroot: {os.path.abspath(args.sysroot)}')
        # C→IR 转换的优化等级: --ir-opt-level 缺省时与基线优化等级 --opt-level 一致
        ir_opt_level = args.ir_opt_level or args.opt_level
        std_info = f', C 标准: {args.c_std}' if args.c_std else ''
        flags_info = f', 额外参数: {args.c_flags}' if args.c_flags else ''
        print(f'[ruyituner] 输入为 c: 使用 clang 以 -{ir_opt_level} 把 .c/.i 编译为 .ll ({clang}{std_info}{flags_info})')
        cache_dir = tempfile.mkdtemp(prefix='ruyituner_ir_')
        print(f'[ruyituner] IR 缓存目录: {cache_dir}')
        manifest_path = os.path.join(cache_dir, 'baseline_manifest.json')
        ok, failed = compile_c_dataset_to_ir(args.dataset, cache_dir, clang, args.num_workers, args.c_std, args.c_flags, manifest_path=manifest_path, opt_level=ir_opt_level)
        if failed:
            # 任一源文件编译失败即终止整个流程, 失败详情已由 compile_c_dataset_to_ir 打印
            print('[ruyituner] C→IR 转换存在编译失败的文件, 终止.')
            cleanup_ir_cache(cache_dir)
            sys.exit(1)
        if ok == 0:
            print('[ruyituner] 未能从任何 .c/.i 文件生成 .ll, 终止.')
            cleanup_ir_cache(cache_dir)
            sys.exit(1)
        dataset = cache_dir
    else:
        dataset = args.dataset

    # 项目输出名: 数据集名后追加架构名 (取自数据集 .ll 内嵌 target triple), 使
    # x86/riscv/aarch64 的 Step1/Step2/.o 产物互不覆盖; 项目名已含架构名或
    # 数据集缺少 triple 时保持原名
    project_base = dataset_output_name(args.dataset)
    arch = dataset_arch_name(dataset)
    if arch and arch.lower() not in project_base.lower():
        project_name = f'{project_base}_{arch}'
    else:
        project_name = project_base
    print(f'[ruyituner] 项目输出名: {project_name}' +
          (f' (架构: {arch})' if arch else ''))

    out_dir = args.output_dir or DEFAULT_OUTPUT_DIR
    if args.reuse_pairs:
        args.paircsv = find_reuse_paircsv(project_base, arch, args.opt_tools_path,
                                          args.pair_library or DEFAULT_PAIR_LIBRARY, out_dir)
        print(f'[ruyituner] 复用协同对: {args.paircsv} (跳过训练, 直接进行 GA 优化)')
    if args.reuse_seq:
        args.seq_csv = find_reuse_passlist(project_base, arch, args.opt_tools_path,
                                          args.seq_library, out_dir)
        print(f'[ruyituner] 复用 pass 序列: {args.seq_csv} (跳过训练与 GA 优化, 直接进行实际编译对比)')

    try:
        if not args.only_run and not args.reuse_seq:
            os.makedirs(out_dir, exist_ok=True)
            print('=' * 60)
            print(f'[ruyituner] 阶段 1/{total_stages}: 训练 (数据集: {dataset}, 输出目录: {out_dir})')
            print('=' * 60)
            rc = subprocess.run(build_train_cmd(args, dataset, project_name)).returncode
            if rc != 0:
                print(f'[ruyituner] 训练失败 (exit={rc}), 终止.')
                sys.exit(rc)

        if args.reuse_seq:
            # 复用 pass 序列: 先核对序列与当前工具链的一致性, 再直接进入实际
            # 编译对比 (不重算 GA, 基线缺失/优化等级不一致时由 real_compile.py 现场重算)
            ll_files = [os.path.join(root, f)
                        for root, _dirs, files in os.walk(cache_dir) for f in files
                        if f.endswith('.ll')]
            check_reused_passlist(args.seq_csv, seq_result_path(args.seq_csv),
                                  args.opt_tools_path, dataset_arch=arch,
                                  opt_level=args.opt_level, file_count=len(ll_files))
            os.makedirs(out_dir, exist_ok=True)
            rc = subprocess.run(build_real_compile_cmd(args, out_dir, cache_dir,
                                                       total_stages, project_name,
                                                       seq_csv=args.seq_csv)).returncode
            if rc != 0:
                print(f'[ruyituner] 实际编译对比失败 (exit={rc}).')
                sys.exit(rc)
            print('[ruyituner] 全部完成.')
            return

        if not args.only_train:
            paircsv = args.paircsv or os.path.join(out_dir, f'Step1_{project_name}_EnumeratedPairs.csv')
            if not os.path.isfile(paircsv):
                print(f'[ruyituner] 找不到协同对文件: {paircsv}, 请先完成训练.')
                sys.exit(1)
            if args.reuse_pairs:
                check_reused_paircsv(paircsv, args.opt_tools_path, arch)
            run_cmd = [sys.executable, RUN_SCRIPT,
                       '--dataset', dataset,
                       # 基线计算用基线工具链, 序列评分 (opt/llc) 用优化工具链
                       '--baseline_tools_path', args.baseline_tools_path,
                       '--opt_tools_path', args.opt_tools_path,
                       '--paircsv', paircsv,
                       '--opt-level', args.opt_level,
                       '--count_mode', args.count_mode,
                       '--search_scope', args.search_scope,
                       '--max-path-length', str(args.max_path_length),
                       '--output_dir', out_dir,
                       '--project_name', project_name]
            if args.passfile:
                # 训练用的 pass 列表直接复用为 GA 搜索空间的扩展节点, 避免优化
                # 阶段再现场生成一遍
                run_cmd += ['--passfile', args.passfile]
            if args.seq_library:
                # 序列库同时作为 GA 热身候选来源 (跨架构/跨次迁移)
                run_cmd += ['--seq_library', args.seq_library]
            if args.input_type == 'c':
                # C 输入: 把基线清单传给 run.py, obj-size 计数方式下基线改用
                # clang -O<level> -c 直接编译源码生成 .o 统计
                run_cmd += ['--baseline_manifest', manifest_path]
            print('=' * 60)
            print(f'[ruyituner] 阶段 2/{total_stages}: GA 优化 (数据集: {dataset}, 协同对: {paircsv})')
            print('=' * 60)
            rc = subprocess.run(run_cmd).returncode
            if rc != 0:
                print(f'[ruyituner] 优化失败 (exit={rc}).')
                sys.exit(rc)
            if do_real_compile:
                rc = subprocess.run(build_real_compile_cmd(args, out_dir, cache_dir, total_stages, project_name)).returncode
                if rc != 0:
                    print(f'[ruyituner] 实际编译对比失败 (exit={rc}).')
                    sys.exit(rc)

        print('[ruyituner] 全部完成.')
    finally:
        if cache_dir is not None:
            cleanup_ir_cache(cache_dir)


if __name__ == '__main__':
    main()
