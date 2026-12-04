#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
实际编译对比脚本: 用 GA 找到的最优 pass 序列实际编译 C 源码, 输出实际代码体积缩减率.

由 ruyituner.py 在 --input_type c 且 --search_scope project 时作为阶段 3 调用
(序列读前一步 GA 优化写出的 Pass 列表 CSV, 基线复用其 Result.json).

用法:
  python3 scripts/real_compile.py --project_name <项目名> --output_dir <目录> \
      --cache_dir <IR缓存目录> --opt_tools_path <目录> --opt_level Os --ir_opt_level Oz \
      [--c_std gnu89] [--c_flags '-DHAVE_CONFIG_H'] [--num_workers 16] [--total_stages 3]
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
from concurrent.futures import ThreadPoolExecutor

# 保证从任意工作目录运行时都能 import utils
current_file_path = os.path.abspath(__file__)
project_root = os.path.dirname(os.path.dirname(current_file_path))
sys.path.insert(0, os.path.dirname(current_file_path))
sys.path.append(project_root)

from utils.common import (find_clang, fix_loop_nesting, relax_instcombine_fixpoint,
                          get_object_file_text_size, get_c_object_size,
                          get_instrcount, _tool_timeout, NON_GLOBAL_NAME_SIZE_FLAG,
                          _with_memory_limit, _report_tool_failure,
                          _report_opt_failure)


def real_compile_with_seq(src_root, ll_items, obj_dir, clang, opt_tools_path,
                          seq, ir_opt_level, c_std=None, c_flags=None, num_workers=16):
    """把 GA 找到的最优 pass 序列实际应用到源码编译, 生成 .o 到 obj_dir 下.

    ll_items: [(相对路径, .ll 缓存文件, 源文件), ...]; 前端 IR 直接复用 C→IR
    阶段生成的 .ll, 不再重复运行 clang 前端; 后续管线与评分口径一致:
    opt -S -passes=<序列> -> llc -relocation-model=pic -filetype=obj;
    任一环节失败时回退 clang -<ir_opt_level> -c 直通编译 (ir_opt_level 为
    C→IR 转换的优化等级, 与缓存 IR 的前端等级一致, 而非基线优化等级);
    返回 (总 .text 字节数, 回退直通编译的文件数, 编译失败列表)."""
    bin_dir = opt_tools_path or ''
    opt_path = os.path.join(bin_dir, 'opt') if bin_dir else 'opt'
    llc_path = os.path.join(bin_dir, 'llc') if bin_dir else 'llc'
    # 与评分口径保持一致: instcombine 放宽为不校验收敛 (见
    # common.relax_instcombine_fixpoint), loop(...) 元素嵌套进最近的
    # function(...) 后才能交给 opt
    seq_fixed = fix_loop_nesting(relax_instcombine_fixpoint(','.join(seq)))
    tmpdir = tempfile.mkdtemp(prefix='ruyituner_realcc_')

    def _work(item):
        rel, ll_path, src = item
        dst = os.path.join(obj_dir, os.path.splitext(rel)[0] + '.o')
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        work = tempfile.mkdtemp(dir=tmpdir)
        try:
            opt_ll = os.path.join(work, 'opt.ll')
            opt_cmd, opt_shell = _with_memory_limit(
                [opt_path, '-S', f'-passes={seq_fixed}',
                 NON_GLOBAL_NAME_SIZE_FLAG, ll_path, '-o', opt_ll], False)
            proc = subprocess.run(opt_cmd, capture_output=True, text=True,
                                  shell=opt_shell, timeout=_tool_timeout())
            if proc.returncode != 0:
                _report_tool_failure('real-compile opt', proc.returncode, proc.stderr)
            if proc.returncode == 0:
                llc_cmd, llc_shell = _with_memory_limit(
                    [llc_path, '-relocation-model=pic',
                     NON_GLOBAL_NAME_SIZE_FLAG,
                     '-filetype=obj', opt_ll, '-o', dst], False)
                proc = subprocess.run(llc_cmd, capture_output=True, text=True,
                                      shell=llc_shell, timeout=_tool_timeout())
                if proc.returncode != 0:
                    _report_tool_failure('real-compile llc', proc.returncode,
                                         proc.stderr)
                if proc.returncode == 0:
                    size = get_object_file_text_size(dst, opt_tools_path)
                    if size is not None:
                        return rel, size, ''
        except subprocess.TimeoutExpired:
            pass
        # 序列管线失败(含超时/被内存上限终止): 回退 clang 直通编译 (用 C→IR 转换的优化等级, 保证构建产物完整)
        fb = [clang, f'-{ir_opt_level}', '-c']
        if c_flags:
            fb += shlex.split(c_flags)
        if c_std is not None:
            fb.append(f'-std={c_std}')
        fb += [src, '-o', dst]
        fb, fb_shell = _with_memory_limit(fb, False)
        # 在数据集根目录下执行, 使 c_flags 中的相对路径以数据集根目录为基准解析
        try:
            try:
                proc = subprocess.run(fb, capture_output=True, text=True, cwd=src_root,
                                      shell=fb_shell, timeout=_tool_timeout())
            except subprocess.TimeoutExpired:
                _report_opt_failure('real-compile clang(timeout)', '')
                return rel, None, '回退直通编译超时'
            if proc.returncode != 0:
                _report_tool_failure('real-compile clang', proc.returncode,
                                     proc.stderr)
                lines = [line for line in proc.stderr.splitlines() if line.strip()]
                return rel, None, lines[-1] if lines else f'exit={proc.returncode}'
            size = get_object_file_text_size(dst, opt_tools_path)
            if size is None:
                return rel, None, 'llvm-size 解析失败'
            return rel, size, '回退直通编译'
        finally:
            shutil.rmtree(work, ignore_errors=True)

    total_text = 0
    fallback = 0
    failures = []
    with ThreadPoolExecutor(max_workers=num_workers) as ex:
        for rel, size, note in ex.map(_work, ll_items):
            if size is None:
                failures.append(f'{rel}: {note}')
            else:
                total_text += size
                if note:
                    fallback += 1
    shutil.rmtree(tmpdir, ignore_errors=True)
    return total_text, fallback, failures


def seq_result_path(passlist_path):
    '''由 Pass 列表路径推导配套的 Result.json 路径 (Step2_*_PassList.csv ->
    Step2_*_Result.json).'''
    directory, name = os.path.split(passlist_path)
    return os.path.join(directory, re.sub(r'_PassList\.csv$', '_Result.json', name))


def compute_baseline_total(manifest, cache_dir, tools_path, opt_level, num_workers=16):
    """按基线清单现场重算项目基线总大小 (无可用 GA 阶段结果时使用).

    与 GA 评分口径一致: 逐文件用 clang -<level> -c 编译源码统计 .o 的 .text;
    编译失败时回退 IR 口径 (opt -<level> 优化后计数), 缓存目录中缺少对应
    .ll 的文件按 0 计; 返回总基线字节数, 无法计算时返回 None."""
    src_root = manifest.get('src_root')
    files_map = manifest.get('files') or {}
    if not src_root or not files_map:
        return None
    c_std = manifest.get('c_std')
    c_flags = manifest.get('c_flags')

    def _one(item):
        rel, src = item
        try:
            with open(os.path.join(cache_dir, rel), 'r') as fh:
                ll_code = fh.read()
        except OSError:
            return 0
        size = get_c_object_size(src, tools_path, opt_level=opt_level,
                                  c_std=c_std, c_flags=c_flags, cwd=src_root)
        if size is not None:
            return size
        try:
            return get_instrcount(ll_code, [f'-{opt_level}'], tools_path=tools_path)
        except RuntimeError:
            return 0

    total = 0
    with ThreadPoolExecutor(max_workers=num_workers) as ex:
        for size in ex.map(_one, files_map.items()):
            total += size or 0
    return total


def save_stage_data(output_dir, project, total_stages, opt_level, ir_opt_level,
                    seq_len, obj_dir, baseline, total_text, rate, fallback,
                    failures, baseline_note='前一步 GA 输出'):
    """把实际编译对比阶段的关键数据留存到单独文件.

    项目名由 ruyituner.py 统一传入, 已含架构后缀 (如 bzip2-1.0.2_x86),
    多个架构运行时各自的留存文件互不覆盖; 内容与本阶段屏幕输出一致."""
    data_path = os.path.join(output_dir, f'Step3_{project}_data.txt')
    lines = [
        '=' * 60,
        f'[ruyituner] 阶段 3/{total_stages}: 实际编译对比 (项目: {project}, 序列 {seq_len} 个 pass)',
        f'[ruyituner] .o 输出目录: {obj_dir}',
        '=' * 60,
        f'[ruyituner] clang -{opt_level} 基线大小 ({baseline_note}): {int(baseline)}',
        f'[ruyituner] 按优化序列实际编译后总大小（.ll 由 clang -{ir_opt_level} 生成）: {total_text}',
        f'[ruyituner] 实际代码体积缩减率: {rate * 100:.2f}%',
    ]
    if fallback:
        lines.append(f'[ruyituner] {fallback} 个文件序列编译失败, 回退直通编译.')
    if failures:
        lines.append('[ruyituner] 编译失败的文件 (最多显示20个):')
        lines += [f'  - {msg}' for msg in failures[:20]]
        if len(failures) > 20:
            lines.append(f'  ... 其余 {len(failures) - 20} 个省略')
    with open(data_path, 'w', encoding='utf-8') as fh:
        fh.write('\n'.join(lines) + '\n')
    print(f'[ruyituner] 本阶段数据已留存: {data_path}')


def main():
    parser = argparse.ArgumentParser(
        description='实际编译对比: 用 GA 找到的最优 pass 序列实际编译源码, 输出实际代码体积缩减率')
    parser.add_argument('--project_name', type=str, required=True,
                        help='项目名 (用于 PassList/Result 文件与 .o 输出目录命名)')
    parser.add_argument('--output_dir', type=str, required=True,
                        help='输出目录 (含前一步写出的 PassList 与 Result 文件)')
    parser.add_argument('--cache_dir', type=str, required=True,
                        help='C→IR 阶段的 IR 缓存目录 (含 baseline_manifest.json)')
    parser.add_argument('--opt_tools_path', type=str, required=True,
                        help='优化工具链路径 (clang/opt/llc 三段过程使用, 由 ruyituner.py 传入)')
    parser.add_argument('--baseline_tools_path', type=str, default=None,
                        help='基线工具链路径 (仅用于基线现场重算, 缺省与 --opt_tools_path 相同)')
    parser.add_argument('--seq_csv', type=str, default=None,
                        help='待实际编译的 Pass 列表 CSV, 缺省为 <output_dir>/Step2_<项目名>_PassList.csv')
    parser.add_argument('--opt_level', type=str, default='Oz',
                        help='基线编译的优化等级 (基线缺失时用该等级现场重算), 默认 Oz')
    parser.add_argument('--ir_opt_level', type=str, default='Oz',
                        help='序列编译失败时直通编译回退用的优化等级 (与 C→IR 转换一致), 默认 Oz')
    parser.add_argument('--c_std', type=str, default=None,
                        help='传给 clang 的 C 语言标准, 如 gnu89 (可选)')
    parser.add_argument('--c_flags', type=str, default=None,
                        help='传给 clang 的额外编译参数, 如 -DHAVE_CONFIG_H (可选)')
    parser.add_argument('--num_workers', type=int, default=16,
                        help='并行工作线程数, 默认 16')
    parser.add_argument('--total_stages', type=int, default=3,
                        help='阶段总数 (用于打印阶段标题), 默认 3')
    # --c_flags 的值常以 - 开头, 解析前把 "--c_flags <值>" 合并为 "--c_flags=<值>"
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

    project = args.project_name
    # --reuse_seq 复用序列时可指定任意路径的 PassList, 配套 Result.json 按同名推导
    csv_path = args.seq_csv or os.path.join(args.output_dir, f'Step2_{project}_PassList.csv')
    json_path = seq_result_path(csv_path)
    if not os.path.isfile(csv_path):
        print(f'[ruyituner] 未找到 {csv_path}, 跳过实际编译对比.')
        return
    with open(csv_path, encoding='utf-8') as fh:
        seq = [row[0].strip() for row in csv.reader(fh)
               if row and row[0].strip() and row[0].strip() != 'pass']
    if not seq:
        print('[ruyituner] Pass 列表为空, 跳过实际编译对比.')
        return
    baseline = None
    result_count_mode = None
    baseline_note = '来自前一步 GA 输出'
    if os.path.isfile(json_path):
        try:
            with open(json_path, encoding='utf-8') as fh:
                result = json.load(fh)
        except (OSError, ValueError) as exc:
            print(f'[ruyituner] 无法读取 {json_path}: {exc}')
            result = {}
        baseline = result.get('total_baseline')
        result_count_mode = result.get('count_mode')
        result_level = result.get('opt_level')
        if baseline is not None and result_level and result_level != args.opt_level:
            print(f'[ruyituner] Result.json 的优化等级为 {result_level}, '
                  f'与本次 --opt-level {args.opt_level} 不一致, 基线将现场重算.')
            baseline = None
    # 基线只有按 obj-size 口径 (clang -O<level> -c 直接编译的 .o .text 字节数)
    # 统计时才能与本阶段按字节计的实际编译后总大小直接比较; 其它口径 (text/
    # opt-stats/auto) 的基线是指令数, 与字节数相减会产生无意义甚至为负的缩减率
    if result_count_mode and result_count_mode != 'obj-size':
        print(f'[ruyituner] 警告: GA 基线按 {result_count_mode} 口径统计, 与实际编译的 .o 字节数不可直接比较, 缩减率可能无意义; 建议使用 --count_mode obj-size.')
    manifest_path = os.path.join(args.cache_dir, 'baseline_manifest.json')
    try:
        with open(manifest_path, encoding='utf-8') as fh:
            manifest = json.load(fh)
        src_root = manifest.get('src_root')
        files_map = manifest.get('files') or {}
    except (OSError, ValueError):
        print('[ruyituner] 无法读取基线清单, 跳过实际编译对比.')
        return
    if src_root is None:
        print('[ruyituner] 基线清单缺少 src_root, 跳过实际编译对比.')
        return
    # 基线缺失/无法解析/优化等级不一致时, 按基线清单现场重算 (与 GA 评分口径一致)
    if baseline is None:
        print(f'[ruyituner] 未找到可用的 GA 基线结果, 现场用 clang -{args.opt_level} -c '
              f'重算基线 (共 {len(files_map)} 个源文件).')
        baseline = compute_baseline_total(
            manifest, args.cache_dir,
            args.baseline_tools_path or args.opt_tools_path,
            args.opt_level, args.num_workers)
        baseline_note = '本次现场重算'
    if not baseline:
        print('[ruyituner] 基线为空或无法计算, 跳过实际编译对比.')
        return
    # 前端 IR 复用 C→IR 阶段生成的 .ll, 不再重复运行 clang 前端
    ll_items = []
    for rel, src in files_map.items():
        ll_path = os.path.join(args.cache_dir, rel)
        if os.path.isfile(ll_path):
            ll_items.append((rel, ll_path, src))
    if not ll_items:
        print('[ruyituner] 缓存目录中没有可用的 .ll 文件, 跳过实际编译对比.')
        return
    clang = find_clang(args.opt_tools_path)
    if clang is None:
        print('[ruyituner] 未找到 clang, 跳过实际编译对比.')
        return
    obj_dir = os.path.join(args.output_dir, project)
    print('=' * 60)
    print(f'[ruyituner] 阶段 3/{args.total_stages}: 实际编译对比 (项目: {project}, 序列 {len(seq)} 个 pass)')
    print(f'[ruyituner] .o 输出目录: {obj_dir}')
    print('=' * 60)
    total_text, fallback, failures = real_compile_with_seq(
        src_root, ll_items, obj_dir, clang, args.opt_tools_path, seq,
        args.ir_opt_level, args.c_std, args.c_flags, args.num_workers)
    print(f'[ruyituner] clang -{args.opt_level} 基线大小 ({baseline_note}): {int(baseline)}')
    print(f'[ruyituner] 按优化序列实际编译后总大小（.ll 由 clang -{args.ir_opt_level} 生成）: {total_text}')
    rate = (baseline - total_text) / baseline if baseline else 0.0
    print(f'[ruyituner] 实际代码体积缩减率: {rate * 100:.2f}%')
    if fallback:
        print(f'[ruyituner] {fallback} 个文件序列编译失败, 回退直通编译.')
    if failures:
        print('[ruyituner] 编译失败的文件 (最多显示20个):')
        for msg in failures[:20]:
            print(f'  - {msg}')
        if len(failures) > 20:
            print(f'  ... 其余 {len(failures) - 20} 个省略')

    # 项目跑完后, 把本阶段的关键数据留存到 output 下的单独文件, 便于回看
    save_stage_data(args.output_dir, project, args.total_stages, args.opt_level,
                    args.ir_opt_level, len(seq), obj_dir, baseline, total_text,
                    rate, fallback, failures, baseline_note=baseline_note)


if __name__ == '__main__':
    main()
