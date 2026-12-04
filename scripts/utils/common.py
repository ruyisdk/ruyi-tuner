import os
import io,sys
import re
import ast
import csv
import shlex
import shutil
import subprocess
import tempfile
import threading


# 项目根目录 (scripts/utils/common.py -> scripts -> 项目根), 供外部脚本/历史依赖使用
project_directory = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(project_directory)

# LLVM IR 文本排版规律: 标签在 0 列, 指令行固定缩进 2 列, switch 等续行缩进 4 列
_INST_INDENT = 2

# LLVM 默认把非全局值 (局部变量/基本块等) 的名字截断到 1024 字节, 截断后再做
# 唯一化; 名字共享长前缀时 (如 brfusion/cfmelder 派生的 x.y.z 形式名字) 截断后
# 会撞成同名, opt 直接报 `multiple definition of local value named '...'` 退出,
# 整条候选被当成 opt 失败而白白丢掉 (实测: 两个仅在 1024 字节之后才不同的局部
# 名, 默认 opt 报错退出, 放宽后正常解析). 评估管线统一把上限放宽到 1e7 字节,
# 保证评分与实际编译对同一份 IR 的解析结果一致.
NON_GLOBAL_NAME_SIZE_FLAG = '-non-global-value-max-name-size=10000000'


# 单次工具子进程的地址空间上限 (RLIMIT_AS, 单位 MB): 个别 pass 组合会让 opt
# 内存指数级膨胀 (实测 20+ 个 pass 的候选序列把 opt 吃到几十 GB), 不设限时会
# 把整机内存打满并触发内核 OOM killer, 连带杀掉其它并行进程, 最后只剩一句难以
# 定位的"计数不可用". 设上限后这类进程自己 abort, 按普通执行失败处理即可.
# 0 表示不限制, 环境变量 RUYITUNER_TOOL_MEMORY_MB 可覆盖
_DEFAULT_TOOL_MEMORY_MB = 6144


def _tool_memory_limit():
    '''单次工具子进程的地址空间上限(字节); 0 表示不限制.'''
    try:
        mb = int(os.environ.get('RUYITUNER_TOOL_MEMORY_MB',
                                _DEFAULT_TOOL_MEMORY_MB))
    except ValueError:
        mb = _DEFAULT_TOOL_MEMORY_MB
    return max(0, mb) * 1024 * 1024


# prlimit (util-linux) 用来给子进程设 RLIMIT_AS; 比 preexec_fn 安全 (多线程程序
# fork 后执行 Python 代码有死锁风险), 不可用时退化为不设限
_PRLIMIT = shutil.which('prlimit')


def _with_memory_limit(cmd, shell):
    '''把命令包成带 RLIMIT_AS 上限的形式, 返回 (新命令, 是否用 shell).

    shell=True 的字符串命令改由 /bin/bash -c 执行, 避免再拼一层引号; 拿不到
    prlimit 或未设上限时原样返回.'''
    limit = _tool_memory_limit()
    if not limit or not _PRLIMIT:
        return cmd, shell
    if shell:
        return ([_PRLIMIT, f'--as={limit}', '--', '/bin/bash', '-c', str(cmd)],
                False)
    # 目标可执行文件不存在时不套 prlimit, 让 subprocess 自己抛 FileNotFoundError,
    # 保持"工具缺失"与"资源问题"的区分 (prlimit 会把它变成自己的非零退出)
    target = cmd[0] if cmd else ''
    if not (os.path.isfile(target) or shutil.which(target)):
        return cmd, shell
    return [_PRLIMIT, f'--as={limit}', '--'] + list(cmd), False

# 预编译匹配`opt -passes=instcount -stats` 输出中的总指令数条目（例如:
#   6 instcount - Number of instructions (of all types)）的正则表达式
_STATS_TOTAL_INSTS_RE = re.compile(
    r'^\s*(\d+)\s+instcount\s*-\s*Number of instructions \(of all types\)\s*$',
    re.MULTILINE)

# 已探测过的 opt 路径 -> 是否支持 -stats (None 不在缓存里表示未探测)
_opt_stats_support = {}


def _opt_supports_stats(opt_path):
    '''探测 opt 是否支持 `-passes=instcount -stats` (需要 LLVM_FORCE_ENABLE_STATS=ON 构建).

    结果按 opt 路径缓存, 每个路径只探测一次; 普通 release 构建 (ASSERTIONS=OFF
    且未开 LLVM_FORCE_ENABLE_STATS) 不会打印统计, 探测失败后永久走文本统计.'''
    if opt_path in _opt_stats_support:
        return _opt_stats_support[opt_path]
    probe_ir = 'define i32 @__stats_probe() {\n  ret i32 0\n}\n'
    r = subprocess.run([opt_path, '-passes=instcount', '-stats', '-disable-output', '-'],
                       input=probe_ir, capture_output=True, text=True)
    ok = (r.returncode == 0 and
          _STATS_TOTAL_INSTS_RE.search(r.stdout + r.stderr) is not None)
    _opt_stats_support[opt_path] = ok
    return ok


def _count_via_opt_stats(ir_code, opt_path):
    '''用 `opt -passes=instcount -stats` 统计指令数; 失败(退出码非 0 或输出无统计行)返回 None.'''
    cmd, shell = _with_memory_limit(
        [opt_path, '-passes=instcount', '-stats', '-disable-output',
         NON_GLOBAL_NAME_SIZE_FLAG, '-'], False)
    r = subprocess.run(cmd, input=ir_code, capture_output=True, text=True,
                       shell=shell)
    if r.returncode != 0:
        _report_tool_failure('opt -passes=instcount', r.returncode, r.stderr)
        return None
    m = _STATS_TOTAL_INSTS_RE.search(r.stdout + r.stderr)
    return int(m.group(1)) if m else None


def _count_text(ir_code):
    '''文本统计: 按 IR 缩进规律统计指令行, 空模块返回 0.'''
    count = 0
    for line in ir_code.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith((';', '!')):
            continue
        if len(line) - len(line.lstrip()) == _INST_INDENT:
            count += 1
    return count

def _parse_obj_text_size(obj_path, llvm_size_path):
    '''用 llvm-size 解析 .o 的 .text 段大小(字节); 空文件返回 0, 失败返回 None.'''
    if not os.path.isfile(obj_path) or os.path.getsize(obj_path) == 0:
        return 0
    cmd, shell = _with_memory_limit([llvm_size_path, obj_path], False)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, shell=shell,
                           timeout=_tool_timeout())
    except subprocess.TimeoutExpired:
        _report_opt_failure('llvm-size(timeout)', '')
        return None
    if r.returncode != 0:
        _report_tool_failure('llvm-size', r.returncode, r.stderr)
        return None
    # llvm-size (Berkeley 格式) 数据行: text data bss dec hex filename
    m = re.search(r'^\s*(\d+)\s+\d+\s+\d+', r.stdout, re.MULTILINE)
    return int(m.group(1)) if m else None


def get_object_size(ir_code, tools_path=None):
    '''用 llc 将 LLVM IR 编译为 .o 目标文件, 并返回 .o 中 .text 段的大小(字节).

    目标架构由 IR 内嵌的 target triple 决定 (与 get_instrcount 一致); .text
    段大小由 llvm-size 从 .o 中解析, 不含符号表/重定位等 ELF 结构开销; llc 或
    llvm-size 不存在、编译/解析失败时返回 None, 由调用方决定回退策略.

    重定位模型默认 pic: clang 在 x86_64/riscv64 Linux 上默认生成 PIC 代码,
    C 输入基线 (clang -O<level> -c) 也是 PIC, 两者口径一致; 用 llc 默认
    static 会少算 PLT/GOT 间接寻址开销, 使评分相对实际编译略乐观.
    '''
    if not isinstance(ir_code, str):
        raise RuntimeError('输入不是字符串, 无法编译为 .o')
    bin_dir = tools_path or ''
    llc_path = os.path.join(bin_dir, 'llc') if bin_dir else 'llc'
    llvm_size_path = os.path.join(bin_dir, 'llvm-size') if bin_dir else 'llvm-size'
    tmpdir = tempfile.mkdtemp(prefix='ruyituner_')
    obj_path = os.path.join(tmpdir, 'output.o')
    try:
        cmd, shell = _with_memory_limit(
            [llc_path, '-relocation-model=pic', '-filetype=obj',
             NON_GLOBAL_NAME_SIZE_FLAG, '-o', obj_path, '-'], False)
        r = subprocess.run(cmd, input=ir_code, capture_output=True, text=True,
                           shell=shell, timeout=_tool_timeout())
        if r.returncode != 0:
            _report_tool_failure('llc:filetype=obj', r.returncode, r.stderr)
            return None
        return _parse_obj_text_size(obj_path, llvm_size_path)
    except subprocess.TimeoutExpired:
        _report_opt_failure('llc:filetype=obj(timeout)', '')
        return None
    except FileNotFoundError:
        return None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def get_c_object_size(src_path, tools_path=None, opt_level='Oz',
                      c_std=None, c_flags=None, cwd=None):
    '''直接用 clang 以指定优化等级把 C 源码(.c/.i)编译为 .o, 返回 .text 段大小(字节).

    --input_type c 时的基线口径: 与真实编译一致, clang -O<level> -c 一步生成
    .o, 跳过 "C→IR(前端) → opt → llc" 的中间过程, 更贴近实际情况; clang 优先
    取 tools_path 下的, 否则回退系统 PATH; 编译失败或工具缺失返回 None,
    由调用方回退 IR 口径的基线.
    '''
    bin_dir = tools_path or ''
    clang_path = os.path.join(bin_dir, 'clang') if bin_dir else None
    if clang_path is None or not os.path.isfile(clang_path):
        clang_path = shutil.which('clang')
        if clang_path is None:
            return None
    llvm_size_path = os.path.join(bin_dir, 'llvm-size') if bin_dir else 'llvm-size'
    tmpdir = tempfile.mkdtemp(prefix='ruyituner_cobj_')
    obj_path = os.path.join(tmpdir, 'baseline.o')
    try:
        cmd = [clang_path, f'-{opt_level}', '-c']
        if c_flags:
            cmd += shlex.split(c_flags)
        if c_std is not None:
            cmd.append(f'-std={c_std}')
        cmd += [src_path, '-o', obj_path]
        cmd, shell = _with_memory_limit(cmd, False)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd,
                               shell=shell, timeout=_tool_timeout())
        except subprocess.TimeoutExpired:
            _report_opt_failure(f'clang -{opt_level} -c(timeout)', '')
            return None
        if r.returncode != 0:
            _report_tool_failure(f'clang -{opt_level} -c', r.returncode, r.stderr)
            return None
        return _parse_obj_text_size(obj_path, llvm_size_path)
    except FileNotFoundError:
        return None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def get_object_file_text_size(obj_path, tools_path=None):
    '''用 llvm-size 解析已有 .o 文件的 .text 段大小(字节); 失败返回 None.

    供 ruyituner.py 的实际编译对比阶段复用 obj-size 口径的 .text 解析逻辑.'''
    bin_dir = tools_path or ''
    llvm_size_path = os.path.join(bin_dir, 'llvm-size') if bin_dir else 'llvm-size'
    try:
        return _parse_obj_text_size(obj_path, llvm_size_path)
    except FileNotFoundError:
        return None


# 支持的计数方式开关: auto(自动选择), opt-stats, text, obj-size
_COUNT_MODES = ('auto', 'opt-stats', 'text', 'obj-size')


def get_inst_count(ir_code, tools_path=None, count_mode='auto'):
    '''统计 LLVM IR 的总指令数, 等价于 LLVM InstCount/instcount pass 的 TotalInsts.

    count_mode 参数开关控制使用哪种统计方式:
      - 'auto'      默认; opt-stats 可用时优先使用, 否则回退到文本统计
      - 'opt-stats' 强制使用 `opt -passes=instcount -stats` (需要 LLVM_FORCE_ENABLE_STATS=ON 构建), 不可用时抛 RuntimeError
      - 'text'      强制按 IR 文本缩进规律统计指令行
      - 'obj-size'  调用 llc 把 IR 编译为 .o, 再用 llvm-size 解析并返回 .text 段的字节大小, 失败时抛 RuntimeError

    'auto' 回退链: opt 不存在/不支持 stats/运行失败或输出无统计行时回退到文本统计;
    被 module pass 清空的合法空模块(无 define/declare)统计为 0.
    '''
    if not isinstance(ir_code, str):
        raise RuntimeError('输入不是字符串, 无法统计指令数')
    if count_mode not in _COUNT_MODES:
        raise RuntimeError(f'未知的计数方式 {count_mode!r}, 可选值: {_COUNT_MODES}')

    if count_mode == 'obj-size':
        size = get_object_size(ir_code, tools_path)
        if size is None:
            raise RuntimeError('obj-size 计数方式不可用: llc/llvm-size 不存在或编译/解析失败')
        return size

    if count_mode == 'text':
        return _count_text(ir_code)

    # 'auto' 与 'opt-stats' 都优先尝试 opt 统计 (需要显式指定 tools_path)
    opt_path = None
    if tools_path:
        opt_path = os.path.join(tools_path, 'opt')
        if not os.path.isfile(opt_path):
            opt_path = None
    if opt_path and _opt_supports_stats(opt_path):
        count = _count_via_opt_stats(ir_code, opt_path)
        if count is not None:
            return count
    if count_mode == 'opt-stats':
        raise RuntimeError('opt-stats 计数方式不可用: opt 不存在、不支持 -stats 或统计失败')
    return _count_text(ir_code)


def get_inst_count_method(tools_path=None, count_mode='auto'):
    '''返回当前会使用的指令计数方式: 'opt-stats'、'text' 或 'obj-size'.

    与 get_inst_count 的决策逻辑一致, 供脚本在输出信息中展示计数方式.'''
    if count_mode in ('opt-stats', 'text', 'obj-size'):
        return count_mode
    # 'auto': 与 get_inst_count 相同的可用性判断
    if tools_path:
        opt_path = os.path.join(tools_path, 'opt')
        if os.path.isfile(opt_path) and _opt_supports_stats(opt_path):
            return 'opt-stats'
    return 'text'


def get_opt_default_arch(opt_path):
    '''从 `opt --version` 输出中提取默认目标架构 (target triple 的第一段).

    构建时未设置默认目标 (如通用构建) 时返回 None; 只匹配同一行的空格/制表符,
    避免默认目标为空时跨行误取下一行 "Host CPU" 的 "Host".'''
    r = subprocess.run([opt_path, '--version'], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    m = re.search(r'Default target:[ \t]*(\S+)', r.stdout + r.stderr)
    if not m or not m.group(1):
        return None
    return m.group(1).split('-', 1)[0]


def check_dataset_arch_matches_opt(ll_files, opt_path):
    '''校验数据集 .ll 文件内嵌 target triple 的架构与 opt 默认目标架构一致.

    防止用 x86 目标架构的 opt 处理 riscv 的 .ll 数据 (反之亦然); 任一文件缺失
    target triple 或架构不匹配时直接退出. opt 未设置默认目标时无法校验, 跳过.'''
    opt_arch = get_opt_default_arch(opt_path)
    for path in ll_files:
        with open(path, 'r') as f:
            text = f.read()
        m = re.search(r'target triple\s*=\s*"([^"]+)"', text)
        if not m:
            raise SystemExit(f'{path}: 缺少内嵌的 target triple, 请重新生成数据集文件 (见 Readme 注意事项).')
        ir_arch = m.group(1).split('-', 1)[0]
        if opt_arch is None:
            continue
        if ir_arch.lower() != opt_arch.lower():
            raise SystemExit(
                f'{path}: IR 目标架构 {ir_arch} 与 opt 默认目标 {opt_arch} 不一致, '
                f'请使用与数据集架构匹配的工具链 opt (--opt_tools_path).')

def find_clang(tools_path):
    '''查找 clang: 优先使用 tools_path 下的 clang, 否则回退到系统 PATH.'''
    if tools_path:
        cand = os.path.join(tools_path, 'clang')
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which('clang')


def dataset_output_name(dataset_path):
    '''数据集用于输出文件命名的名称: 目录取目录名, 单个文件取文件名 (去后缀).'''
    d = os.path.abspath(dataset_path)
    if os.path.isfile(d):
        return os.path.splitext(os.path.basename(d))[0]
    return os.path.basename(os.path.normpath(d)) or 'dataset'


def dataset_arch_name(dataset_path):
    '''从数据集 .ll 文件内嵌 target triple 提取架构简称 (x86/riscv/aarch64).

    用于给输出文件命名追加架构后缀, 使不同架构的数据互不覆盖: 数据集为目录时
    读取找到的第一个 .ll 文件, 为单个 .ll 文件时直接读该文件; 找不到 .ll
    文件或 target triple 时返回 None (调用方保持无后缀的原有命名).'''
    if os.path.isfile(dataset_path):
        ll_files = [dataset_path] if dataset_path.endswith('.ll') else []
    else:
        ll_files = []
        for root, _dirs, files in os.walk(dataset_path):
            for f in files:
                if f.endswith('.ll'):
                    ll_files.append(os.path.join(root, f))
                    break
            if ll_files:
                break
    for path in ll_files:
        with open(path, 'r') as f:
            text = f.read()
        m = re.search(r'target triple\s*=\s*"([^"]+)"', text)
        if not m:
            continue
        return _normalize_arch_name(m.group(1).split('-', 1)[0])
    return None


def _normalize_arch_name(arch):
    '''架构串归一为项目使用的简称 (x86/riscv/aarch64), 未知架构原样返回.'''
    a = (arch or '').lower()
    if a in ('x86_64', 'i386', 'i486', 'i586', 'i686'):
        return 'x86'
    if a.startswith('riscv'):
        return 'riscv'
    if a in ('aarch64', 'arm64'):
        return 'aarch64'
    return a


def opt_default_arch_name(opt_path):
    '''opt 默认目标架构的归一简称 (x86/riscv/aarch64), 未设置默认目标返回 None.

    aarch64 等交叉工具链构建时默认目标常为空 (clang 默认 triple 为 unknown),
    此时返回 None, 由调用方用数据集 .ll 内嵌 triple 的架构兑底.'''
    arch = get_opt_default_arch(opt_path)
    if not arch:
        return None
    return _normalize_arch_name(arch)


# 项目输出名后缀支持的架构 (与 dataset_arch_name 的归一简称一致)
ARCH_SUFFIXES = ('x86', 'riscv', 'aarch64')


def collect_warm_candidates(project_name, seq_library, out_dir):
    '''收集 GA 热身候选序列: 同名项目的本架构与其它架构 Step2 PassList.

    pass 名与架构无关, 其它架构搜到的序列可直接迁移; 查找顺序为同架构优先,
    再其它架构, 最后无架构后缀的 Step2_<项目名>_PassList.csv; 目录先序列库
    再输出目录. 返回 [(来源说明, [pass, ...]), ...].'''
    own = next((s for s in ARCH_SUFFIXES if project_name.endswith(f'_{s}')), '')
    base = project_name[:-len(own) - 1] if own else project_name
    arch_order = ([own] if own else []) + [s for s in ARCH_SUFFIXES if s != own]
    candidates = []
    seen = []
    for directory, origin in ((seq_library, '序列库'), (out_dir, '输出目录')):
        if not directory:
            continue
        for arch in arch_order:
            name = (f'Step2_{base}_{arch}_PassList.csv' if arch
                    else f'Step2_{base}_PassList.csv')
            path = os.path.join(directory, name)
            if not os.path.isfile(path):
                continue
            with open(path, encoding='utf-8') as fh:
                seq = [line.strip() for line in fh
                       if line.strip() and line.strip() != 'pass']
            if not seq or seq in seen:
                continue
            seen.append(seq)
            label = f'{arch} 序列({origin})' if arch else f'未标架构序列({origin})'
            print(f'GA 热身候选: 读取 {path} ({len(seq)} 个 pass).')
            candidates.append((label, seq))
    if not candidates:
        pattern = f'Step2_{base}_<架构>_PassList.csv'
        tried = ', '.join(os.path.join(d, pattern)
                          for d in (seq_library, out_dir) if d)
        print(f'GA 热身种子: 未找到已有序列 (尝试过: {tried})')
    return candidates


def read_paircsv_pairs(paircsv):
    '''读取 Step1 协同对 CSV, 返回 [(passA, passB), ...].

    用 ast.literal_eval 安全解析 synerpair 字符串 (只接受字面量, 避免执行任意
    代码), 并校验每行都是二元组; 格式不符时报错退出.'''
    pairs = []
    with open(paircsv, newline='', encoding='utf-8') as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or 'synerpair' not in reader.fieldnames:
            raise SystemExit(f'{paircsv}: 不是有效的协同对 CSV (缺少 synerpair 列).')
        for row in reader:
            text = (row.get('synerpair') or '').strip()
            try:
                item = ast.literal_eval(text)
            except (ValueError, SyntaxError):
                raise SystemExit(f'{paircsv}: 协同对格式无法解析: {text!r}')
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise SystemExit(f'{paircsv}: 协同对应为二元组: {text!r}')
            pairs.append(tuple(item))
    return pairs


def paircsv_pass_names(pairs):
    '''提取协同对中出现过的原始 pass 名 (去掉 module()/function() 等分类包装).'''
    names = set()
    for a, b in pairs:
        for elem in (a, b):
            if isinstance(elem, str) and '(' in elem:
                inner = elem[elem.find('(') + 1:elem.rfind(')')].strip()
                names.add(inner if inner else elem)
            else:
                names.add(str(elem))
    return names


def get_opt_pass_names(opt_path):
    '''从 `opt --print-passes` 收集注册的原始 pass 名集合 (带参数分类只取基名).'''
    r = subprocess.run([opt_path, '--print-passes'], capture_output=True, text=True)
    names = set()
    for raw in (r.stdout or '').splitlines():
        if not raw.strip():
            continue
        if raw[0] not in ' \t':
            continue
        names.add(raw.strip().split('<', 1)[0])
    return names


def get_opt_version(opt_path):
    '''返回 opt 报告的主版本号 (如 22.1.0), 执行失败时返回 None.'''
    r = subprocess.run([opt_path, '--version'], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    m = re.search(r'LLVM version\s+(\S+)', r.stdout + r.stderr)
    return m.group(1) if m else None


def fix_loop_nesting(pipeline: str) -> str:
    '''
        把loop pass嵌套进离他最近的前面的function pass中，因为loop pass不能单独使用
    '''
    # 把pipeline按逗号分割成list
    passes = [p.strip() for p in pipeline.split(',')]
    
    # 记录处理后pass
    fixed_passes = []
    # 最近的 function(...) 索引
    last_function_index = -1
    # 暂存需要嵌套到 function 的 loop pass
    loop_passes_to_nest = []
    
    # 先遍历找有没有function pass
    has_function = any(p.startswith('function(') for p in passes)
    if not has_function:
        # 没有function，直接删掉所有loop
        passes = [p for p in passes if not p.startswith('loop(')]
        return ','.join(passes)
    
    for p in passes:
        if p.startswith('function('):
            # 遇到新的function，先把上次暂存的loop嵌套进上个function
            if last_function_index != -1 and loop_passes_to_nest:
                # 拼接loop pass，中间用逗号隔开
                inside = ','.join(loop_passes_to_nest)
                # 去掉 function( 和 最后 )，把loop pass加入
                original_func_body = fixed_passes[last_function_index][9:-1]
                new_func_body = original_func_body
                if original_func_body:
                    new_func_body += ',' + inside
                else:
                    new_func_body = inside
                fixed_passes[last_function_index] = f'function({new_func_body})'
                loop_passes_to_nest = []
            # 记录当前function位置
            fixed_passes.append(p)
            last_function_index = len(fixed_passes) - 1
        elif p.startswith('loop('):
            # 遇到loop，暂存起来，等遇到下一个function一起合并
            loop_passes_to_nest.append(p)
        else:
            # 普通pass，先把上次暂存的loop嵌套进上个function
            if last_function_index != -1 and loop_passes_to_nest:
                inside = ','.join(loop_passes_to_nest)
                original_func_body = fixed_passes[last_function_index][9:-1]
                new_func_body = original_func_body
                if original_func_body:
                    new_func_body += ',' + inside
                else:
                    new_func_body = inside
                fixed_passes[last_function_index] = f'function({new_func_body})'
                loop_passes_to_nest = []
            fixed_passes.append(p)
    # 最后如果还有没嵌套的loop，合并进最后一个function
    if last_function_index != -1 and loop_passes_to_nest:
        inside = ','.join(loop_passes_to_nest)
        original_func_body = fixed_passes[last_function_index][9:-1]
        new_func_body = original_func_body
        if original_func_body:
            new_func_body += ',' + inside
        else:
            new_func_body = inside
        fixed_passes[last_function_index] = f'function({new_func_body})'

    return ','.join(fixed_passes)


def relax_instcombine_fixpoint(pipeline: str) -> str:
    '''把管线里显式的 instcombine 换成不校验收敛的形式.

    LLVM 的 instcombine 收敛自检会在"最后一轮之后仍有改动"时直接
    report_fatal_error, 整个 opt 退出:
    `Instruction Combining on <函数> did not reach a fixpoint after 1 iterations`;
    触发它的 IR 本身合法 (verify 通过), 官方 opt 跑同一条管线同样会挂, 属于 LLVM
    自身健壮性问题而非误编译. 实测 (本仓库 x86 数据集):
    `-passes='module(iroutliner),function(instcombine)'` 在 1_29.ll 上即命中; 不
    处理时整条候选会被当成 opt 失败——训练阶段记为组合级失败、GA 阶段回退原始 IR
    计数 (视为无收益), 合法候选被白丢.

    LLVM 自己给的抑制方式是 `instcombine<no-verify-fixpoint>` (或给函数加
    `instcombine-no-verify-fixpoint` 属性). 这里在构造管线时统一改写, 只影响收敛
    自检, 输出 IR 依旧合法; `RUYITUNER_RELAX_INSTCOMBINE=0` 可关闭.

    只处理未带参数的 `function(instcombine)` / `instcombine` 两种写法;
    `default<Ox>` 内部的 instcombine 无法在管线字符串层面改写, 保持原样.'''
    if os.environ.get('RUYITUNER_RELAX_INSTCOMBINE') == '0':
        return pipeline
    relaxed = []
    for part in pipeline.split(','):
        if part.strip() in ('function(instcombine)', 'instcombine'):
            relaxed.append('function(instcombine<no-verify-fixpoint>)')
        else:
            relaxed.append(part)
    return ','.join(relaxed)


# 并行任务输出锁: print 会把多个参数分多次写入, 多线程下不同文件的输出会互相
# 穿插 (如 "Processing:Processing: a.ll"); 统一在锁内把整行拼好一次写出
_LOG_LOCK = threading.Lock()


def _log_line(*parts):
    '''线程安全地输出一整行 (并行任务的进度/结果行用).

    并行线程直接 print 多个参数会分多次写入标准输出, 不同线程的写入相互穿插,
    出现 "Processing:Processing: xxx" 这类错乱; 本函数在锁内拼好整行后一次写出,
    并立即刷新, 保证每行完整可读.'''
    line = ' '.join(str(p) for p in parts)
    with _LOG_LOCK:
        print(line, flush=True)


def _report_opt_failure(pipeline, stderr_text):
    '''opt 执行失败时把关键报错信息打印到 stderr, 便于排查(如 unknown pass).

    优化/训练过程中大量 pass 组合会触发 opt 崩溃, 逐条打印会淹没整体输出,
    因此默认静默; 设置环境变量 RUYITUNER_SHOW_OPT_FAILURES=1 可重新开启输出.'''
    if os.environ.get('RUYITUNER_SHOW_OPT_FAILURES') != '1':
        return
    msg = (stderr_text or "").strip()
    key_line = msg.splitlines()[-1] if msg else "no stderr output"
    # 并行任务里同样会调用, 整行写出避免与标准输出的进度行在同一行内交错
    with _LOG_LOCK:
        print(f'[opt failed] passes="{pipeline}": {key_line}', file=sys.stderr, flush=True)


# 非普通报错 (被信号杀死 / 启动失败) 的提示去重: 同一类问题最多打印若干条
_ABORT_WARN_SEEN = set()
_ABORT_WARN_MAX = 20


def _report_tool_abort(label, detail):
    '''工具被信号杀死 / 内存超限 / 无法启动时始终打印一行提示.

    与"某些 pass 组合让 opt 报错"不同, 这类失败多半是内存耗尽或进程被系统杀掉,
    而进程被 SIGKILL 时 stderr 为空, 一旦静默就只剩一句难以定位的"计数不可用",
    因此本提示不受 RUYITUNER_SHOW_OPT_FAILURES 控制, 相同提示最多打印
    _ABORT_WARN_MAX 条.'''
    key = (label, (detail or '')[:120])
    with _LOG_LOCK:
        if key in _ABORT_WARN_SEEN or len(_ABORT_WARN_SEEN) >= _ABORT_WARN_MAX:
            return
        _ABORT_WARN_SEEN.add(key)
        sys.stderr.write(f'[tool error] {label}: {(detail or "无输出")[:200]}\n')
        sys.stderr.flush()


def _report_tool_failure(label, returncode, stderr_text):
    '''按失败类型输出提示: 被信号杀死(负退出码, 如内存超限 abort / OOM killer)
    走 _report_tool_abort 始终打印, 普通非零退出仍交给 _report_opt_failure.'''
    if isinstance(returncode, int) and returncode < 0:
        detail = f'rc={returncode}'
        msg = (stderr_text or '').strip()
        if msg:
            detail += f': {msg.splitlines()[-1][:160]}'
        _report_tool_abort(label, detail)
        return
    _report_opt_failure(label, stderr_text)



# 工具子进程超时(秒): 防止个别 pass/序列挂起时批量任务永久阻塞.
# 单次 opt+llc+llvm-size 实测约 1s, 默认 180s 富余足够, 环境变量可覆盖
_DEFAULT_TOOL_TIMEOUT = 180.0


def _tool_timeout():
    try:
        return float(os.environ.get('RUYITUNER_TOOL_TIMEOUT',
                                    _DEFAULT_TOOL_TIMEOUT))
    except ValueError:
        return _DEFAULT_TOOL_TIMEOUT


# 合法的优化等级写法: "-Oz" 或 "default<Oz>" (opt 管道形式), 用于基线评分
_OPT_LEVEL_FLAGS = ('-O0', '-O1', '-O2', '-O3', '-Os', '-Oz',
                    'default<O0>', 'default<O1>', 'default<O2>',
                    'default<O3>', 'default<Os>', 'default<Oz>')


def _count_after_opt(after_ll_code, original_ir_code, tools_path, count_mode, ok_out=None):
    '''统计优化后 IR 的代码大小; 统计失败时回退统计原始 IR.

    与 opt 崩溃时的处理一致: 特定序列的计数不可得(如 obj-size 口径下 llc 无法
    汇编该 IR)时视为无收益, 返回原始 IR 的计数; 若原始 IR 本身也无法统计(如
    工具链缺失), 异常继续向上抛出, 保证配置错误仍快速失败.

    ok_out: 非 None 时传一个列表, 优化后 IR 统计失败(回退原始 IR)时置
    ok_out[0] = False, 供调用方得知该管线对该 IR 实际未执行成功.'''
    try:
        return get_inst_count(after_ll_code, tools_path, count_mode=count_mode)
    except RuntimeError:
        if ok_out is not None:
            ok_out[0] = False
        return get_inst_count(original_ir_code, tools_path, count_mode=count_mode)


def get_instrcount(ir_code, opt_flags, tools_path, count_mode='auto', timed_out=None, ok_out=None):
    #统计IR指令数，这里是做了统计指令数的集中情况的预处理，真正最终统计指令数是在get_inst_count里最终落地
    #count_mode 计数方式开关 (见 get_inst_count): 'auto' | 'opt-stats' | 'text' | 'obj-size'
    #timed_out 非 None 时把超时管线中的 pass 记入该集合 (供训练阶段黑名单跳过)
    #ok_out 非 None 时传一个列表, opt/统计管线失败(回退原始 IR 计数)时置
    #ok_out[0] = False, 供调用方得知该序列对该 IR 实际未执行成功

    pipeline = ",".join(opt_flags)
    opt_path = os.path.join(tools_path, "opt") if tools_path else "opt"

    # 使用 subprocess 运行 opt 命令
    input_code_io = io.StringIO()
    input_code_io.write(ir_code)
    input_code_io.seek(0)

    if pipeline in _OPT_LEVEL_FLAGS:
        # 统计默认系统优化级别（O1~Oz)的IR指令数
        try:
            # 优化等级作为 opt 顶层参数; 目标架构由 IR 内嵌的 target triple 决定
            flag = f"-{pipeline[len('default<'):-1]}" if pipeline.startswith('default<') else pipeline
            cmd_opt = [opt_path] + [flag] + [NON_GLOBAL_NAME_SIZE_FLAG] + ["-S"]
            cmd_opt, use_shell = _with_memory_limit(cmd_opt, False)
            result = subprocess.run(cmd_opt, input=input_code_io.getvalue(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=use_shell, check=True, timeout=_tool_timeout())
            after_ll_code = result.stdout
            return _count_after_opt(after_ll_code, ir_code, tools_path, count_mode, ok_out)
        except subprocess.TimeoutExpired:
            _report_opt_failure(f'timeout: {pipeline}', '')
            if timed_out is not None:
                timed_out.update(opt_flags)
            if ok_out is not None:
                ok_out[0] = False
            return get_inst_count(ir_code, tools_path, count_mode=count_mode)
        except subprocess.CalledProcessError as e:
            _report_tool_failure(pipeline, e.returncode, e.stderr)
            if ok_out is not None:
                ok_out[0] = False
            return get_inst_count(ir_code, tools_path, count_mode=count_mode)
    elif opt_flags == []:
        # 直接统计ll文件的IR指令数
        return get_inst_count(ir_code, tools_path, count_mode=count_mode)
    else:
        # 统计自定义pass序列（pipeline）优化后的指令数
        # 先把 instcombine 放宽为不校验收敛 (见 relax_instcombine_fixpoint),
        # 再把 loop pass 嵌套进最近的 function pass (loop pass 不能单独运行)
        pipeline = fix_loop_nesting(relax_instcombine_fixpoint(pipeline))
        cmd_opt = f'{opt_path} -S "-passes={pipeline}" {NON_GLOBAL_NAME_SIZE_FLAG}'
        cmd_opt, use_shell = _with_memory_limit(cmd_opt, True)
        try:
            result = subprocess.run(cmd_opt, shell=use_shell, input=input_code_io.getvalue(), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=_tool_timeout())
            after_ll_code = result.stdout
            return _count_after_opt(after_ll_code, ir_code, tools_path, count_mode, ok_out)
        except subprocess.TimeoutExpired:
            _report_opt_failure(f'timeout: {pipeline}', '')
            if timed_out is not None:
                timed_out.update(opt_flags)
            if ok_out is not None:
                ok_out[0] = False
            return get_inst_count(ir_code, tools_path, count_mode=count_mode)
        except subprocess.CalledProcessError as e:
            _report_tool_failure(pipeline, e.returncode, e.stderr)
            if ok_out is not None:
                ok_out[0] = False
            return get_inst_count(ir_code, tools_path, count_mode=count_mode)
