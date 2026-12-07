#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""RuyiTuner 的回归测试 (仅依赖标准库 unittest).

运行方式:
    python3 -m unittest discover -s tests -v

测试分两类:
  * 纯函数/模块级测试: 直接 import scripts/utils/common.py 与 ruyituner.py
    (两者都没有模块级命令行解析), 用 mock 替换 opt 查询等外部依赖;
  * 命令行流程测试: train.py / run_csibe.py 在模块级解析命令行参数, 无法直接
    import, 因此用 subprocess 调用, 并在临时目录里放一个假的 `opt` 脚本
    (按参数返回预设的 --print-passes / IR / 退出码), 不需要真实 LLVM 工具链.

覆盖范围: pass 列表生成 (分类解析、各类剔除规则、运行时与可解析性验证、空模块
剔除、--keep_instrumentation/--extra_exclude/--no_parse_check)、复用文件匹配与
一致性检查 (--reuse_pairs/--reuse_seq)、管线构造辅助函数 (fix_loop_nesting /
relax_instcombine_fixpoint)、命令构造与批量脚本透传.
"""

import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import defaultdict
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, 'scripts')
TRAIN_PY = os.path.join(SCRIPTS, 'train.py')
RUN_PY = os.path.join(SCRIPTS, 'run.py')
RUN_CSIBE_PY = os.path.join(SCRIPTS, 'run_csibe.py')
RUYITUNER = os.path.join(ROOT, 'ruyituner.py')

# ruyituner.py 与 utils.common 都可以直接 import (没有模块级参数解析)
sys.path.insert(0, ROOT)
sys.path.insert(0, SCRIPTS)
import ruyituner as rt  # noqa: E402  (依赖上面的 sys.path 注入)
from utils import common  # noqa: E402
from utils import GA as ga  # noqa: E402


# ---------------------------------------------------------------- 测试用假 opt

# opt --print-passes 的删减版输出: 覆盖 module/cgscc/function/loop 分类,
# 以及观察/插桩/内部化/CFG 结构化/GPU/已知误编译各类各一个, 外加两个运行时
# 失败样本 (crashy-pass 崩溃, empty-module-pass 输出空模块)
_FAKE_PRINT_PASSES = r"""Instantiation passes:
  always-inline
Module passes:
  internalize
  print<module>
  hipstdpar-select-accelerator-code
  globalopt
Module passes with params:
  some-future-pass<param>
CGSCC passes:
  inliner-wrapper
Function passes:
  instcombine
  asan
  structurizecfg
  unify-loop-exits
  fix-irreducible
  kernel-info
  amdgpu-always-inline
  add-discriminators
  crashy-pass
  empty-module-pass
Function passes with params:
  sroa<modify-cfg>
LoopNest passes:
  loop-deletion
Analyses:
  aa-eval
  domtree
"""

# 含 2 列缩进的指令行, 文本计数为非零 (非空模块)
_GOOD_IR = """\
define i32 @main() {
entry:
  %a = add i32 1, 2
  ret i32 %a
}
"""

# 没有任何 2 列缩进指令行: 模拟"输出为空模块"的 pass
_EMPTY_MODULE_IR = """; ModuleID = '<stdin>'
source_filename = "test"
"""

_FAKE_OPT = '''#!/usr/bin/env python3
"""假 opt: 按参数返回预设输出, 供 pass 列表生成流程测试使用."""
import sys

PRINT_PASSES = r"""{print_passes}"""

GOOD_IR = """{good_ir}"""

EMPTY_MODULE_IR = """{empty_ir}"""


def main():
    argv = sys.argv[1:]
    if '--version' in argv:
        print('Ubuntu LLVM version 22.1.0-rc2')
        return 0
    if '--print-passes' in argv:
        sys.stdout.write(PRINT_PASSES)
        return 0
    if '-disable-output' in argv:
        # 输出 IR 的可解析性检查: 一律通过
        return 0
    for arg in argv:
        if arg.startswith('-passes='):
            pipeline = arg[len('-passes='):]
            if 'crashy-pass' in pipeline:
                sys.stderr.write('LLVM ERROR: crashy-pass exploded\\n')
                return 1
            if 'empty-module-pass' in pipeline:
                sys.stdout.write(EMPTY_MODULE_IR)
                return 0
            sys.stdout.write(GOOD_IR)
            return 0
    return 0


if __name__ == '__main__':
    sys.exit(main())
'''


def write_fake_opt(tools_dir):
    '''在 tools_dir 下写一个可执行的假 opt, 返回其路径.'''
    os.makedirs(tools_dir, exist_ok=True)
    opt_path = os.path.join(tools_dir, 'opt')
    with open(opt_path, 'w', encoding='utf-8') as fh:
        fh.write(_FAKE_OPT.format(print_passes=_FAKE_PRINT_PASSES,
                                  good_ir=_GOOD_IR,
                                  empty_ir=_EMPTY_MODULE_IR))
    os.chmod(opt_path, 0o755)
    return opt_path


def run_train_gen_passlist(tools_dir, out_path, extra_args=None, env=None,
                           cwd=None):
    '''以 --gen_passlist_only 运行 train.py, 返回 CompletedProcess.'''
    cmd = [sys.executable, TRAIN_PY, '--gen_passlist_only',
           '--opt_tools_path', tools_dir,
           '--passlist_output', out_path,
           '--num_workers', '1']
    cmd += list(extra_args or [])
    full_env = dict(os.environ)
    full_env.pop('RUYITUNER_SHOW_EXCLUDED_PASSES', None)
    full_env.pop('RUYITUNER_SHOW_OPT_FAILURES', None)
    if env:
        full_env.update(env)
    return subprocess.run(cmd, capture_output=True, text=True, env=full_env,
                          cwd=cwd or tools_dir, timeout=300)


def read_lines(path):
    with open(path, encoding='utf-8') as fh:
        return [line.strip() for line in fh if line.strip()]


# ------------------------------------------------------- pass 列表生成 (CLI)

class GeneratePasslistTest(unittest.TestCase):
    """train.py --gen_passlist_only: 分类解析 + 规则剔除 + 双重验证."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='ruyituner_opt_')
        self.tools = os.path.join(self.tmpdir, 'bin')
        write_fake_opt(self.tools)
        self.out = os.path.join(self.tmpdir, 'passes.txt')

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run(self, extra_args=None, env=None):
        proc = run_train_gen_passlist(self.tools, self.out, extra_args, env)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        return proc

    def test_generates_passlist_with_section_order(self):
        self._run()
        lines = read_lines(self.out)
        self.assertEqual(lines, [
            'module(globalopt)',
            'module(some-future-pass)',      # 带参数分类只取基名
            'cgscc(inliner-wrapper)',
            'function(instcombine)',
            'function(add-discriminators)',
            'function(sroa)',
            'loop(loop-deletion)',
        ])

    def test_excludes_observer_instrumentation_and_known_bad_passes(self):
        self._run()
        joined = '\n'.join(read_lines(self.out))
        # 观察/调试类
        self.assertNotIn('print<module>', joined)
        # 插桩类
        self.assertNotIn('asan', joined)
        # 内部化类
        self.assertNotIn('internalize', joined)
        # CFG 结构化/规范化类 (unify-loop-exits 与 fix-irreducible 同类)
        self.assertNotIn('unify-loop-exits', joined)
        self.assertNotIn('fix-irreducible', joined)
        # GPU/加速器专用类
        self.assertNotIn('hipstdpar-select-accelerator-code', joined)
        self.assertNotIn('kernel-info', joined)
        self.assertNotIn('amdgpu-always-inline', joined)
        # 已知误编译类
        self.assertNotIn('structurizecfg', joined)

    def test_reports_excluded_counts_by_class(self):
        proc = self._run()
        self.assertIn('按规则剔除 (观察/调试类): 1 个', proc.stdout)
        self.assertIn('按规则剔除 (插桩类): 1 个', proc.stdout)
        self.assertIn('按规则剔除 (内部化类): 1 个', proc.stdout)
        self.assertIn('按规则剔除 (CFG 结构化/规范化类): 2 个', proc.stdout)
        self.assertIn('按规则剔除 (GPU/加速器专用类): 3 个', proc.stdout)
        self.assertIn('按规则剔除 (已知误编译类): 1 个', proc.stdout)

    def test_drops_crashing_pass_and_empty_module_pass(self):
        proc = self._run()
        joined = '\n'.join(read_lines(self.out))
        self.assertNotIn('crashy-pass', joined)
        self.assertNotIn('empty-module-pass', joined)
        self.assertIn('因 opt 运行失败 剔除 1 个', proc.stdout)
        self.assertIn('因 输出 IR 检查失败 剔除 1 个', proc.stdout)

    def test_excluded_pass_names_printed_only_with_env(self):
        proc = self._run()
        self.assertNotIn('crashy-pass', proc.stdout)  # 默认只输出数量
        proc = self._run(env={'RUYITUNER_SHOW_EXCLUDED_PASSES': '1'})
        self.assertIn('crashy-pass', proc.stdout)
        self.assertIn('empty-module-pass: 输出 IR 为空模块', proc.stdout)

    def test_keep_instrumentation(self):
        self._run(extra_args=['--keep_instrumentation'])
        joined = '\n'.join(read_lines(self.out))
        self.assertIn('function(asan)', joined)

    def test_extra_exclude(self):
        self._run(extra_args=['--extra_exclude', '^add-discriminators$'])
        joined = '\n'.join(read_lines(self.out))
        self.assertNotIn('add-discriminators', joined)
        self.assertIn('function(instcombine)', joined)

    def test_no_parse_check_keeps_empty_module_pass(self):
        self._run(extra_args=['--no_parse_check'])
        joined = '\n'.join(read_lines(self.out))
        # 跳过输出 IR 检查后, 空模块 pass 不再被剔除 (crashy-pass 仍因运行失败被剔除)
        self.assertIn('function(empty-module-pass)', joined)
        self.assertNotIn('crashy-pass', joined)

    def test_missing_opt_fails(self):
        empty_dir = os.path.join(self.tmpdir, 'no_bin')
        os.makedirs(empty_dir, exist_ok=True)
        proc = run_train_gen_passlist(empty_dir, self.out)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('找不到 opt 二进制', proc.stdout + proc.stderr)


# ------------------------------------------------------- 纯函数 (utils.common)

class FixLoopNestingTest(unittest.TestCase):
    """fix_loop_nesting: loop pass 嵌套进最近的 function pass."""

    def test_nests_loop_into_previous_function(self):
        self.assertEqual(
            common.fix_loop_nesting('function(a),loop(b),module(c)'),
            'function(a,loop(b)),module(c)')

    def test_nests_trailing_loop_into_last_function(self):
        self.assertEqual(common.fix_loop_nesting('function(a),loop(b)'),
                         'function(a,loop(b))')

    def test_drops_loop_when_no_function(self):
        self.assertEqual(common.fix_loop_nesting('module(a),loop(b)'), 'module(a)')

    def test_keeps_plain_pipeline(self):
        self.assertEqual(common.fix_loop_nesting('module(a),function(b)'),
                         'module(a),function(b)')


class RelaxInstcombineFixpointTest(unittest.TestCase):
    """relax_instcombine_fixpoint: 把 instcombine 放宽为不校验收敛."""

    def test_rewrites_function_instcombine(self):
        self.assertEqual(
            common.relax_instcombine_fixpoint('function(instcombine)'),
            'function(instcombine<no-verify-fixpoint>)')

    def test_rewrites_bare_instcombine(self):
        self.assertEqual(common.relax_instcombine_fixpoint('instcombine'),
                         'function(instcombine<no-verify-fixpoint>)')

    def test_rewrites_only_instcombine_in_pipeline(self):
        self.assertEqual(
            common.relax_instcombine_fixpoint(
                'module(globalopt),function(instcombine),loop(licm)'),
            'module(globalopt),function(instcombine<no-verify-fixpoint>),loop(licm)')

    def test_leaves_parameterized_form_untouched(self):
        pipeline = 'function(instcombine<modify-cfg>)'
        self.assertEqual(common.relax_instcombine_fixpoint(pipeline), pipeline)

    def test_leaves_other_passes_untouched(self):
        pipeline = 'function(aggressive-instcombine),module(globalopt)'
        self.assertEqual(common.relax_instcombine_fixpoint(pipeline), pipeline)

    def test_env_can_disable(self):
        with mock.patch.dict(os.environ, {'RUYITUNER_RELAX_INSTCOMBINE': '0'}):
            self.assertEqual(common.relax_instcombine_fixpoint('function(instcombine)'),
                             'function(instcombine)')


class MergeNodesTest(unittest.TestCase):
    """GA._merge_nodes: 搜索空间扩展节点并入节点集."""

    def test_none_keeps_original_nodes(self):
        self.assertEqual(ga._merge_nodes({'a', 'b'}, None), {'a', 'b'})

    def test_extra_nodes_are_merged(self):
        self.assertEqual(ga._merge_nodes({'a'}, ['b', 'default<Oz>']),
                         {'a', 'b', 'default<Oz>'})

    def test_blank_entries_dropped(self):
        self.assertEqual(ga._merge_nodes(set(), ['', None, 'x']), {'x'})

    def test_empty_extra_list_is_noop(self):
        self.assertEqual(ga._merge_nodes({'a'}, []), {'a'})


class GaOperatorTest(unittest.TestCase):
    """GA._ga_crossover / _ga_mutate: 交叉截断与允许重复 pass 的变异算子."""

    def test_default_max_seq_len(self):
        self.assertEqual(ga.GA_MAX_SEQ_LEN, 60)

    def test_crossover_truncates_to_max_len(self):
        with mock.patch.object(ga.random, 'choice', return_value='b'):
            child1, child2 = ga._ga_crossover(['a', 'b', 'c'], ['b', 'c', 'd'],
                                              max_len=3)
        self.assertEqual(child1, ['a', 'b', 'c'])
        # child2 = parent2[:0] + parent1[1:] = ['b', 'c'] (未超上限, 原样返回)
        self.assertEqual(child2, ['b', 'c'])

    def test_crossover_without_common_nodes_keeps_parents(self):
        parent1, parent2 = ['a'], ['b']
        self.assertEqual(ga._ga_crossover(parent1, parent2, max_len=5),
                         (parent1, parent2))

    def test_mutate_skips_when_rate_not_hit(self):
        with mock.patch.object(ga.random, 'random', return_value=0.9):
            self.assertEqual(
                ga._ga_mutate(['a'], 0.5, {'a', 'b'}, defaultdict(list), 60),
                ['a'])

    def test_mutate_append_allows_duplicate_pass(self):
        with mock.patch.object(ga.random, 'random', return_value=0.0), \
                mock.patch.object(ga.random, 'choices', return_value=['append']), \
                mock.patch.object(ga.random, 'choice', return_value='a'):
            self.assertEqual(
                ga._ga_mutate(['a'], 0.5, {'a'}, defaultdict(list), 60),
                ['a', 'a'])

    def test_mutate_append_respects_max_seq_len(self):
        with mock.patch.object(ga.random, 'random', return_value=0.0), \
                mock.patch.object(ga.random, 'choices', return_value=['append']), \
                mock.patch.object(ga.random, 'choice', return_value='c'):
            self.assertEqual(
                ga._ga_mutate(['a', 'b'], 0.5, {'a', 'b', 'c'}, defaultdict(list), 2),
                ['a', 'b'])

    def test_mutate_delete(self):
        with mock.patch.object(ga.random, 'random', return_value=0.0), \
                mock.patch.object(ga.random, 'choices', return_value=['delete']), \
                mock.patch.object(ga.random, 'randrange', return_value=0):
            self.assertEqual(
                ga._ga_mutate(['a', 'b'], 0.5, {'a', 'b'}, defaultdict(list), 60),
                ['b'])

    def test_mutate_replace_can_repeat_pass(self):
        with mock.patch.object(ga.random, 'random', return_value=0.0), \
                mock.patch.object(ga.random, 'choices', return_value=['replace']), \
                mock.patch.object(ga.random, 'randrange', return_value=0), \
                mock.patch.object(ga.random, 'choice', return_value='b'):
            self.assertEqual(
                ga._ga_mutate(['a', 'b'], 0.5, {'a', 'b'}, defaultdict(list), 60),
                ['b', 'b'])

    def test_mutate_swap(self):
        with mock.patch.object(ga.random, 'random', return_value=0.0), \
                mock.patch.object(ga.random, 'choices', return_value=['swap']), \
                mock.patch.object(ga.random, 'randrange', return_value=0):
            self.assertEqual(
                ga._ga_mutate(['a', 'b'], 0.5, {'a', 'b'}, defaultdict(list), 60),
                ['b', 'a'])

    def test_mutate_truncate(self):
        with mock.patch.object(ga.random, 'random', return_value=0.0), \
                mock.patch.object(ga.random, 'choices', return_value=['truncate']), \
                mock.patch.object(ga.random, 'randrange', return_value=1):
            self.assertEqual(
                ga._ga_mutate(['a', 'b', 'c'], 0.5, {'a', 'b', 'c'},
                              defaultdict(list), 60),
                ['a'])

    def test_mutate_extend_follows_graph(self):
        graph = defaultdict(list)
        graph['a'].append('b')
        with mock.patch.object(ga.random, 'random', return_value=0.0), \
                mock.patch.object(ga.random, 'choices', return_value=['extend']), \
                mock.patch.object(ga.random, 'choice', side_effect=[0, 'b']):
            self.assertEqual(ga._ga_mutate(['a'], 0.5, {'a', 'b'}, graph, 60),
                             ['a', 'b'])

    def test_mutate_extend_stops_at_max_seq_len(self):
        graph = defaultdict(list)
        graph['a'].append('b')
        with mock.patch.object(ga.random, 'random', return_value=0.0), \
                mock.patch.object(ga.random, 'choices', return_value=['extend']), \
                mock.patch.object(ga.random, 'choice', side_effect=[0, 'b']):
            self.assertEqual(ga._ga_mutate(['a'], 0.5, {'a', 'b'}, graph, 1),
                             ['a'])


class GaTuningEnvTest(unittest.TestCase):
    """_env_int 与模块级 GA 超参: 环境变量可覆盖、非法值回落默认."""

    def test_env_int_parsing(self):
        with mock.patch.dict(os.environ, {'X_TEST_INT': '7'}):
            self.assertEqual(ga._env_int('X_TEST_INT', 3), 7)
        with mock.patch.dict(os.environ, {'X_TEST_INT': 'bogus'}):
            self.assertEqual(ga._env_int('X_TEST_INT', 3), 3)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('X_TEST_INT', None)
            self.assertEqual(ga._env_int('X_TEST_INT', 3), 3)

    def test_tunable_defaults(self):
        self.assertEqual(ga.POPULATION_SIZE, 100)
        self.assertEqual(ga.GENERATIONS, 10)
        self.assertEqual(ga.GA_SEARCH_FILES, 24)
        self.assertEqual(ga.GA_POLISH_ROUNDS, 3)
        self.assertEqual(ga.GA_FULL_POLISH_ROUNDS, 2)
        self.assertEqual(ga.GA_JUMP_REVIEW_MAX, 5)
        self.assertAlmostEqual(ga.GA_JUMP_REVIEW_DELTA, 0.05)

    def test_rate_text(self):
        self.assertEqual(ga._ga_rate_text(float('-inf')), '不可行')
        self.assertEqual(ga._ga_rate_text(0.1234), '12.34%')


class GaJumpReviewTest(unittest.TestCase):
    """_ga_jump_review: 抽样口径的跳变候选在全文件上复核."""

    def setUp(self):
        self.state = {'ref': 0.10, 'reviews': 0, 'cache': {}}

    def test_below_delta_skips_review(self):
        scores = [(0.11, ['a'])]
        with contextlib.redirect_stdout(io.StringIO()):
            reviewed, state = ga._ga_jump_review(scores, 0.10, 0.05,
                                                 lambda p: 0.0, self.state)
        self.assertEqual(reviewed, scores)
        self.assertEqual(state['reviews'], 0)

    def test_jump_lowers_inflated_sample_score(self):
        def review(path):
            self.assertEqual(path, ['best'])
            return 0.06

        scores = [(0.40, ['best']), (0.30, ['b'])]
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            reviewed, state = ga._ga_jump_review(scores, 0.10, 0.05,
                                                 review, self.state)
        self.assertEqual(state['reviews'], 1)
        # 抽样得分被复核结果压低后重新排序, 虚高的候选不再占第一名
        self.assertEqual(reviewed[0], (0.30, ['b']))
        self.assertIn((0.06, ['best']), reviewed)
        self.assertIn('跳变复核', buf.getvalue())

    def test_keep_sample_score_when_review_is_higher(self):
        scores = [(0.40, ['best'])]
        with contextlib.redirect_stdout(io.StringIO()):
            reviewed, _state = ga._ga_jump_review(scores, 0.10, 0.05,
                                                  lambda p: 0.50, self.state)
        self.assertEqual(reviewed, scores)

    def test_force_reviews_without_history(self):
        state = {'ref': None, 'reviews': 0, 'cache': {}}
        scores = [(0.01, ['a'])]
        with contextlib.redirect_stdout(io.StringIO()):
            _reviewed, state = ga._ga_jump_review(scores, None, 0.05,
                                                  lambda p: 0.01, state, force=True)
        self.assertEqual(state['reviews'], 1)

    def test_same_path_reviewed_once_and_cap_respected(self):
        calls = []

        def review(path):
            calls.append(tuple(path))
            return 0.0

        scores = [(0.40, ['best'])]
        with contextlib.redirect_stdout(io.StringIO()):
            ga._ga_jump_review(scores, 0.0, 0.05, review, self.state)
            # 同一序列再出现时直接用缓存的分支 (不再打印/复核)
            ga._ga_jump_review([(0.40, ['best'])], 0.0, 0.05, review, self.state)
        self.assertEqual(calls, [('best',)])

        capped = {'ref': 0.0, 'reviews': ga.GA_JUMP_REVIEW_MAX, 'cache': {}}
        with contextlib.redirect_stdout(io.StringIO()):
            reviewed, state = ga._ga_jump_review([(0.40, ['new'])], 0.0, 0.05,
                                                 review, capped)
        self.assertEqual(state['reviews'], ga.GA_JUMP_REVIEW_MAX)
        self.assertEqual(reviewed[0][0], 0.40)


class GaLocalSearchTest(unittest.TestCase):
    """_ga_local_search: 删除/追加/交换三类邻域的贪心爬山."""

    @staticmethod
    def _fitness(table):
        def fitness(path):
            key = tuple(path)
            return table.get(key, 0.0), list(path)
        return fitness

    def test_deletes_redundant_pass(self):
        table = {('a', 'b'): 0.10, ('a',): 0.20}
        with contextlib.redirect_stdout(io.StringIO()):
            score, path = ga._ga_local_search(0.10, ['a', 'b'],
                                              self._fitness(table), {'a', 'b'},
                                              max_rounds=2)
        self.assertAlmostEqual(score, 0.20)
        self.assertEqual(path, ['a'])

    def test_appends_better_priority_node(self):
        table = {('a',): 0.10, ('a', 'x'): 0.30}
        with contextlib.redirect_stdout(io.StringIO()):
            score, path = ga._ga_local_search(0.10, ['a'],
                                              self._fitness(table), {'a', 'x'},
                                              max_rounds=1,
                                              priority_nodes=['x'],
                                              sample_size=1)
        self.assertAlmostEqual(score, 0.30)
        self.assertEqual(path, ['a', 'x'])

    def test_swaps_adjacent_passes(self):
        table = {('a', 'b'): 0.10, ('b', 'a'): 0.40}
        with contextlib.redirect_stdout(io.StringIO()):
            score, path = ga._ga_local_search(0.10, ['a', 'b'],
                                              self._fitness(table), {'a', 'b'},
                                              max_rounds=1)
        self.assertAlmostEqual(score, 0.40)
        self.assertEqual(path, ['b', 'a'])

    def test_stops_when_no_improvement(self):
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            score, path = ga._ga_local_search(0.5, ['a'], self._fitness({}),
                                              {'a'}, max_rounds=5)
        self.assertEqual((score, path), (0.5, ['a']))
        # 第一轮没有改进即提前结束, 不会跑满 5 轮
        self.assertEqual(buf.getvalue().count('局部搜索第'), 1)

    def test_append_respects_max_seq_len(self):
        table = {('a',): 0.1, ('a', 'x'): 0.3}
        with contextlib.redirect_stdout(io.StringIO()):
            score, path = ga._ga_local_search(0.1, ['a'], self._fitness(table),
                                              {'a', 'x'}, max_rounds=1,
                                              max_seq_len=1)
        self.assertEqual((score, path), (0.1, ['a']))


class GaSearchSmallPopulationTest(unittest.TestCase):
    """_ga_search: 极小种群/代数下不崩溃 (环境变量调参时的边界)."""

    def test_tiny_population_returns_best(self):
        graph = defaultdict(list)
        graph['a'].append('b')

        def fitness(path):
            return (1.0 if path == ['a'] else 0.5), list(path)

        with contextlib.redirect_stdout(io.StringIO()):
            score, path = ga._ga_search(graph, {'a', 'b'}, fitness,
                                        population_size=1, generations=1,
                                        max_length=1, max_seq_len=2)
        self.assertGreaterEqual(score, 0.5)
        self.assertIn(path, (['a'], ['b']))


class WarmSequenceTest(unittest.TestCase):
    """GA._is_better_cost / _prefer_warm_sequence: 与已有序列比优."""

    def test_eps_treats_tiny_gain_as_tie(self):
        self.assertFalse(ga._is_better_cost(0.1 + 1e-6, 0.1))
        self.assertTrue(ga._is_better_cost(0.11, 0.1))

    def test_warm_sequence_wins_when_better(self):
        with contextlib.redirect_stdout(io.StringIO()):
            path, after = ga._prefer_warm_sequence(['a'], 90, ['b'], 80, 100)
        self.assertEqual(path, ['b'])
        self.assertEqual(after, 80)

    def test_tie_keeps_new_result(self):
        with contextlib.redirect_stdout(io.StringIO()):
            path, after = ga._prefer_warm_sequence(['a'], 80, ['b'], 80, 100)
        self.assertEqual(path, ['a'])
        self.assertEqual(after, 80)


class RankSinglePassSeedsTest(unittest.TestCase):
    """GA._rank_single_pass_seeds: 按最大文件子集评分排序单 pass."""

    def test_ranks_nodes_by_subset_score(self):
        bases = [100, 50]
        sizes = {('a',): (100, True), ('b',): (100, True), ('c',): (90, True)}

        def file_size(_index, path):
            return sizes.get(tuple(path), (0, True))

        seeds, ranked = ga._rank_single_pass_seeds(
            {'a', 'b', 'c'}, bases, file_size, top_single=2, top_pair=1)
        self.assertEqual(ranked[0], 'c')
        self.assertEqual(seeds[0], ['c'])
        self.assertEqual(len(seeds), 3)  # 2 个单 pass + 1 个组合

    def test_empty_baseline_returns_no_seeds(self):
        seeds, ranked = ga._rank_single_pass_seeds(
            {'a'}, [0], lambda _i, _p: (0, True))
        self.assertEqual(seeds, [])
        self.assertEqual(ranked, ['a'])


class CollectWarmCandidatesTest(unittest.TestCase):
    """common.collect_warm_candidates: 跨架构热身候选查找与去重."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='ruyituner_warm_')
        self.lib = os.path.join(self.tmpdir, 'lib')
        self.out = os.path.join(self.tmpdir, 'out')
        os.makedirs(self.lib)
        os.makedirs(self.out)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write(self, directory, name, passes):
        path = os.path.join(directory, name)
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write('pass\n' + '\n'.join(passes) + '\n')

    def test_finds_other_arch_and_dedupes(self):
        self._write(self.lib, 'Step2_proj_x86_PassList.csv', ['module(globalopt)'])
        self._write(self.lib, 'Step2_proj_riscv_PassList.csv', ['default<Os>'])
        # 输出目录里与序列库内容相同的序列应被去重
        self._write(self.out, 'Step2_proj_x86_PassList.csv', ['module(globalopt)'])
        with contextlib.redirect_stdout(io.StringIO()):
            cands = common.collect_warm_candidates('proj_x86', self.lib, self.out)
        labels = [label for label, _ in cands]
        self.assertEqual(len(cands), 2)
        self.assertIn('x86 序列(序列库)', labels)
        self.assertIn('riscv 序列(序列库)', labels)

    def test_none_found_returns_empty(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                common.collect_warm_candidates('proj_x86', self.lib, self.out), [])


class PassSynerCountingToleranceTest(unittest.TestCase):
    """PassSyner: 计数完全不可得时按失败处理, 不让整个训练中断."""

    def setUp(self):
        from utils import PassSyner as ps_mod
        self.ps_mod = ps_mod
        self.tmpdir = tempfile.mkdtemp(prefix='ruyituner_psyner_')
        self.ll_path = os.path.join(self.tmpdir, 'a.ll')
        with open(self.ll_path, 'w', encoding='utf-8') as fh:
            fh.write(_GOOD_IR)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make(self, passes):
        return self.ps_mod.PassSyner(self.tmpdir, '/tools', passes, 1,
                                     count_mode='text', search_scope='file')

    def test_single_pass_count_failure_blacklists_pass(self):
        calls = []

        def fake_count(ir, flags, **kwargs):
            calls.append(list(flags))
            if flags == ['bad-pass']:
                raise RuntimeError('计数不可用')
            return 10

        with mock.patch.object(self.ps_mod, 'get_instrcount', side_effect=fake_count), \
                contextlib.redirect_stdout(io.StringIO()):
            _, pairs, failed = self._make(['bad-pass'])._process_file(self.ll_path)
        self.assertEqual(failed, {'bad-pass'})
        self.assertEqual(pairs, [])

    def test_pair_count_failure_is_counted_and_skipped(self):
        def fake_count(ir, flags, **kwargs):
            if len(flags) == 2:
                raise RuntimeError('计数不可用')
            return 10 if flags else 20

        with mock.patch.object(self.ps_mod, 'get_instrcount', side_effect=fake_count), \
                contextlib.redirect_stdout(io.StringIO()) as buf:
            _, pairs, failed = self._make(['p1', 'p2'])._process_file(self.ll_path)
        self.assertEqual(pairs, [])
        self.assertEqual(failed, set())
        self.assertIn('组合级 opt 失败', buf.getvalue())

    def test_baseline_failure_retries_then_raises(self):
        calls = []

        def fake_count(ir, flags, **kwargs):
            calls.append(list(flags))
            raise RuntimeError('计数不可用')

        with mock.patch.object(self.ps_mod, 'get_instrcount', side_effect=fake_count), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError) as ctx:
                self._make(['p1'])._process_file(self.ll_path)
        # 基线计数重试一次后快速失败, 不进入 pass 与组合的枚举
        self.assertEqual(len(calls), 2)
        self.assertIn('训练阶段计数不可用', str(ctx.exception))
        self.assertIn('a.ll', str(ctx.exception))


class TrainOutputDirTest(unittest.TestCase):
    """train.py: 显式指定但尚不存在的 --output_dir 会自动创建."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='ruyituner_trainout_')
        self.tools = os.path.join(self.tmpdir, 'tools')
        write_fake_opt(self.tools)
        self.dataset = os.path.join(self.tmpdir, 'ds')
        os.makedirs(self.dataset)
        with open(os.path.join(self.dataset, 'a.ll'), 'w', encoding='utf-8') as fh:
            # 训练阶段要求 .ll 内嵌 target triple, 架构名会进 Step1 文件名
            fh.write('target triple = "x86_64-unknown-linux-gnu"\n' + _GOOD_IR)
        self.passfile = os.path.join(self.tmpdir, 'passes.txt')
        with open(self.passfile, 'w', encoding='utf-8') as fh:
            fh.write('function(dce)\nfunction(gvn)\n')

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_missing_output_dir_is_created(self):
        out_dir = os.path.join(self.tmpdir, 'nested', 'out')
        cmd = [sys.executable, TRAIN_PY, '--dataset', self.dataset,
               '--opt_tools_path', self.tools, '--output_dir', out_dir,
               '--passfile', self.passfile, '--num_workers', '1',
               '--count_mode', 'text']
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertTrue(os.path.isdir(out_dir))
        self.assertEqual(len([n for n in os.listdir(out_dir)
                              if n.endswith('_EnumeratedPairs.csv')]), 1)


class IrCacheCleanupTest(unittest.TestCase):
    """cleanup_ir_cache: RUYITUNER_KEEP_IR=1 时保留 C→IR 缓存目录."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='ruyituner_ircache_')
        self.cache = os.path.join(self.tmpdir, 'ir_cache')
        os.makedirs(self.cache)
        with open(os.path.join(self.cache, 'a.ll'), 'w', encoding='utf-8') as fh:
            fh.write(_GOOD_IR)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_removes_cache_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('RUYITUNER_KEEP_IR', None)
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                rt.cleanup_ir_cache(self.cache)
        self.assertFalse(os.path.isdir(self.cache))
        self.assertIn('已清理 IR 缓存目录', buf.getvalue())

    def test_keep_ir_keeps_cache(self):
        with mock.patch.dict(os.environ, {'RUYITUNER_KEEP_IR': '1'}):
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                rt.cleanup_ir_cache(self.cache)
        self.assertTrue(os.path.isfile(os.path.join(self.cache, 'a.ll')))
        self.assertIn('保留 IR 缓存目录', buf.getvalue())

    def test_none_cache_is_noop(self):
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            rt.cleanup_ir_cache(None)
        self.assertEqual(buf.getvalue(), '')


class TextCountTest(unittest.TestCase):
    """get_inst_count(text): 按缩进统计指令行, 空模块为 0."""

    def test_counts_indented_instruction_lines(self):
        self.assertEqual(common.get_inst_count(_GOOD_IR, count_mode='text'), 2)

    def test_empty_module_is_zero(self):
        self.assertEqual(common.get_inst_count(_EMPTY_MODULE_IR, count_mode='text'), 0)

    def test_unknown_count_mode_raises(self):
        with self.assertRaises(RuntimeError):
            common.get_inst_count(_GOOD_IR, count_mode='bogus')


class NonGlobalNameSizeFlagTest(unittest.TestCase):
    """opt/llc 调用都带上放宽非全局值名字长度的参数."""

    def _capture(self, func):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout=_GOOD_IR, stderr='')

        with mock.patch.object(common.subprocess, 'run', side_effect=fake_run):
            func()
        return calls

    def test_object_size_llc_uses_flag(self):
        calls = self._capture(lambda: common.get_object_size(_GOOD_IR, '/tools'))
        llc_cmd = calls[0]
        self.assertIn(common.NON_GLOBAL_NAME_SIZE_FLAG, llc_cmd)
        self.assertIn('-relocation-model=pic', llc_cmd)

    def test_default_opt_level_uses_flag(self):
        calls = self._capture(
            lambda: common.get_instrcount(_GOOD_IR, ['-Oz'], '/tools',
                                          count_mode='text'))
        self.assertIn(common.NON_GLOBAL_NAME_SIZE_FLAG, calls[0])
        self.assertIn('-Oz', calls[0])

    def test_custom_pipeline_uses_flag(self):
        calls = self._capture(
            lambda: common.get_instrcount(_GOOD_IR, ['function(instcombine)'],
                                          '/tools', count_mode='text'))
        # 自定义序列管线是 shell 字符串命令, 可能被 prlimit 包成参数列表
        cmd = calls[0] if isinstance(calls[0], str) else ' '.join(calls[0])
        self.assertIn(common.NON_GLOBAL_NAME_SIZE_FLAG, cmd)

    def test_opt_stats_uses_flag(self):
        calls = self._capture(
            lambda: common._count_via_opt_stats(_GOOD_IR, '/tools/opt'))
        self.assertIn(common.NON_GLOBAL_NAME_SIZE_FLAG, calls[0])


class ToolMemoryLimitTest(unittest.TestCase):
    """_tool_memory_limit / _with_memory_limit: 给工具子进程加 RLIMIT_AS 上限."""

    def test_default_and_env_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('RUYITUNER_TOOL_MEMORY_MB', None)
            self.assertEqual(common._tool_memory_limit(), 6144 * 1024 * 1024)
        with mock.patch.dict(os.environ, {'RUYITUNER_TOOL_MEMORY_MB': '512'}):
            self.assertEqual(common._tool_memory_limit(), 512 * 1024 * 1024)
        with mock.patch.dict(os.environ, {'RUYITUNER_TOOL_MEMORY_MB': '0'}):
            self.assertEqual(common._tool_memory_limit(), 0)
        with mock.patch.dict(os.environ, {'RUYITUNER_TOOL_MEMORY_MB': 'bogus'}):
            self.assertEqual(common._tool_memory_limit(), 6144 * 1024 * 1024)

    def test_wraps_list_command(self):
        with mock.patch.object(common, '_PRLIMIT', '/usr/bin/prlimit'), \
                mock.patch.dict(os.environ, {'RUYITUNER_TOOL_MEMORY_MB': '256'}):
            cmd, shell = common._with_memory_limit([sys.executable, '-c', 'pass'], False)
        self.assertFalse(shell)
        self.assertEqual(cmd[0], '/usr/bin/prlimit')
        self.assertIn('--as=268435456', cmd)
        self.assertIn(sys.executable, cmd)

    def test_wraps_shell_string_as_bash(self):
        with mock.patch.object(common, '_PRLIMIT', '/usr/bin/prlimit'), \
                mock.patch.dict(os.environ, {'RUYITUNER_TOOL_MEMORY_MB': '256'}):
            cmd, shell = common._with_memory_limit('opt -S x', True)
        self.assertFalse(shell)
        self.assertEqual(cmd[:5], ['/usr/bin/prlimit', '--as=268435456', '--',
                                   '/bin/bash', '-c'])
        self.assertEqual(cmd[5], 'opt -S x')

    def test_missing_tool_keeps_filenotfound_semantics(self):
        with mock.patch.object(common, '_PRLIMIT', '/usr/bin/prlimit'), \
                mock.patch.dict(os.environ, {'RUYITUNER_TOOL_MEMORY_MB': '256'}):
            cmd, shell = common._with_memory_limit(['/no/such/tool', 'x'], False)
        self.assertEqual(cmd, ['/no/such/tool', 'x'])
        self.assertFalse(shell)

    def test_no_limit_or_no_prlimit_returns_unchanged(self):
        with mock.patch.object(common, '_PRLIMIT', '/usr/bin/prlimit'), \
                mock.patch.dict(os.environ, {'RUYITUNER_TOOL_MEMORY_MB': '0'}):
            self.assertEqual(common._with_memory_limit(['a', 'b'], False),
                             (['a', 'b'], False))
        with mock.patch.object(common, '_PRLIMIT', None), \
                mock.patch.dict(os.environ, {'RUYITUNER_TOOL_MEMORY_MB': '256'}):
            self.assertEqual(common._with_memory_limit(['a', 'b'], False),
                             (['a', 'b'], False))


class ToolAbortReportTest(unittest.TestCase):
    """_report_tool_failure: 被信号杀死时始终打印且去重, 普通失败默认静默."""

    def setUp(self):
        common._ABORT_WARN_SEEN.clear()

    def tearDown(self):
        common._ABORT_WARN_SEEN.clear()

    def test_killed_process_is_reported(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            common._report_tool_failure('llc:filetype=obj', -9, '')
            common._report_tool_failure('llc:filetype=obj', -9, '')  # 去重
        lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        self.assertIn('llc:filetype=obj', lines[0])
        self.assertIn('rc=-9', lines[0])

    def test_negative_rc_with_stderr_shows_tail(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            common._report_tool_failure('opt', -6, 'libc++abi: terminating\n')
        self.assertIn('libc++abi', err.getvalue())

    def test_plain_failure_is_silent_by_default(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            common._report_tool_failure('opt', 1, 'some error')
        self.assertEqual(err.getvalue(), '')

    def test_dedup_cap(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            for i in range(common._ABORT_WARN_MAX + 5):
                common._report_tool_failure(f'opt{i}', -9, '')
        self.assertEqual(len(err.getvalue().strip().splitlines()),
                         common._ABORT_WARN_MAX)


class DatasetNameTest(unittest.TestCase):
    """dataset_output_name / dataset_arch_name: 输出命名与架构识别."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='ruyituner_ds_')

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_ll(self, name, triple):
        path = os.path.join(self.tmpdir, name)
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write(f'target triple = "{triple}"\n')
        return path

    def test_output_name_from_directory_and_file(self):
        self.assertEqual(common.dataset_output_name(self.tmpdir),
                         os.path.basename(self.tmpdir))
        self.assertEqual(common.dataset_output_name(self._write_ll('a.ll', 'x86_64-unknown-linux-gnu')),
                         'a')

    def test_arch_name_from_triple(self):
        self._write_ll('a.ll', 'riscv64-unknown-linux-gnu')
        self.assertEqual(common.dataset_arch_name(self.tmpdir), 'riscv')

    def test_arch_name_none_without_triple(self):
        os.makedirs(os.path.join(self.tmpdir, 'empty'), exist_ok=True)
        self.assertIsNone(common.dataset_arch_name(os.path.join(self.tmpdir, 'empty')))


# --------------------------------------------------------- 复用匹配与一致性检查

class ReuseNameCandidatesTest(unittest.TestCase):
    """_reuse_name_candidates: 按工具链架构与数据集架构生成候选文件名."""

    def setUp(self):
        self.patcher = mock.patch.object(rt, 'opt_default_arch_name', return_value='x86')
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_tool_arch_then_dataset_arch(self):
        names = rt._reuse_name_candidates('proj', 'riscv', '/tools',
                                          'Step2_{name}_PassList.csv')
        self.assertEqual(names, ['Step2_proj_x86_PassList.csv',
                                 'Step2_proj_riscv_PassList.csv'])

    def test_no_double_arch_suffix(self):
        names = rt._reuse_name_candidates('proj_x86', 'x86', '/tools',
                                          'Step2_{name}_PassList.csv')
        self.assertEqual(names, ['Step2_proj_x86_PassList.csv'])

    def test_no_arch_at_all(self):
        with mock.patch.object(rt, 'opt_default_arch_name', return_value=None):
            names = rt._reuse_name_candidates('proj', None, '/tools',
                                              'Step1_{name}_EnumeratedPairs.csv')
        self.assertEqual(names, ['Step1_proj_EnumeratedPairs.csv'])


class FindReuseFileTest(unittest.TestCase):
    """find_reuse_paircsv / find_reuse_passlist: 库目录优先, 其次 output 目录."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='ruyituner_reuse_')
        self.library = os.path.join(self.tmpdir, 'library')
        self.out_dir = os.path.join(self.tmpdir, 'output')
        os.makedirs(self.library, exist_ok=True)
        os.makedirs(self.out_dir, exist_ok=True)
        self.patcher = mock.patch.object(rt, 'opt_default_arch_name', return_value='x86')
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _touch(self, directory, name):
        path = os.path.join(directory, name)
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write('pass\n')
        return path

    def test_paircsv_found_in_output_dir(self):
        path = self._touch(self.out_dir, 'Step1_proj_x86_EnumeratedPairs.csv')
        self.assertEqual(rt.find_reuse_paircsv('proj', 'x86', '/tools',
                                               self.library, self.out_dir), path)

    def test_library_takes_priority(self):
        self._touch(self.out_dir, 'Step1_proj_x86_EnumeratedPairs.csv')
        path = self._touch(self.library, 'Step1_proj_x86_EnumeratedPairs.csv')
        self.assertEqual(rt.find_reuse_paircsv('proj', 'x86', '/tools',
                                               self.library, self.out_dir), path)

    def test_passlist_falls_back_to_dataset_arch(self):
        path = self._touch(self.out_dir, 'Step2_proj_riscv_PassList.csv')
        self.assertEqual(rt.find_reuse_passlist('proj', 'riscv', '/tools',
                                                self.library, self.out_dir), path)

    def test_missing_artifact_lists_tried_paths(self):
        with self.assertRaises(SystemExit) as ctx:
            rt.find_reuse_passlist('proj', 'x86', '/tools',
                                   self.library, self.out_dir)
        self.assertIn('--reuse_seq 自动匹配 pass 序列失败', str(ctx.exception))

    def test_missing_paircsv_error_message(self):
        with self.assertRaises(SystemExit) as ctx:
            rt.find_reuse_paircsv('proj', 'x86', '/tools',
                                  self.library, self.out_dir)
        self.assertIn('--reuse_pairs 自动匹配协同对失败', str(ctx.exception))


class PasslistHelpersTest(unittest.TestCase):
    """read_passlist / seq_result_path / _pass_base_name."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='ruyituner_pl_')

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_read_passlist_skips_header_and_blanks(self):
        path = os.path.join(self.tmpdir, 'Step2_a_x86_PassList.csv')
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write('pass\nmodule(globalopt)\n\nfunction(instcombine)\n')
        self.assertEqual(rt.read_passlist(path),
                         ['module(globalopt)', 'function(instcombine)'])

    def test_seq_result_path(self):
        self.assertEqual(
            rt.seq_result_path('/x/Step2_a_x86_PassList.csv'),
            '/x/Step2_a_x86_Result.json')

    def test_base_pass_name_normalization(self):
        self.assertEqual(rt._pass_base_name('function(instcombine)'), 'instcombine')
        self.assertEqual(rt._pass_base_name('sroa<modify-cfg>'), 'sroa')
        self.assertEqual(rt._pass_base_name(' module(globalopt) '), 'globalopt')


class CheckReusedArtifactTest(unittest.TestCase):
    """check_reused_passlist / check_reused_paircsv: 只提示不阻断 (全不匹配除外)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='ruyituner_chk_')
        self.registered = {'globalopt', 'instcombine', 'sroa'}
        self.patchers = [
            mock.patch.object(rt, 'get_opt_pass_names',
                              side_effect=lambda _p: set(self.registered)),
            mock.patch.object(rt, 'get_opt_version', return_value='22.1.0'),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_seq(self, passes, name='Step2_proj_x86_PassList.csv'):
        path = os.path.join(self.tmpdir, name)
        with open(path, 'w', encoding='utf-8') as fh:
            fh.write('pass\n' + '\n'.join(passes) + '\n')
        return path

    def _check(self, path, **kwargs):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rt.check_reused_passlist(path, rt.seq_result_path(path),
                                     '/tools', **kwargs)
        return out.getvalue()

    def test_ok_sequence(self):
        path = self._write_seq(['module(globalopt)', 'function(instcombine)'])
        text = self._check(path, dataset_arch='x86', opt_level='Oz', file_count=2)
        self.assertIn('pass 序列复用检查', text)
        self.assertNotIn('警告', text)

    def test_all_unknown_passes_exit(self):
        path = self._write_seq(['function(no-such-pass)'])
        with self.assertRaises(SystemExit) as ctx:
            self._check(path)
        self.assertIn('均不存在于当前优化工具链', str(ctx.exception))

    def test_partial_unknown_passes_only_warn(self):
        path = self._write_seq(['module(globalopt)', 'function(no-such-pass)'])
        text = self._check(path)
        self.assertIn('1 个 pass 在当前 opt 中不存在', text)

    def test_default_pipeline_is_known(self):
        # default<Ox> 不在 opt --print-passes 注册表里, 但不应被当成未知 pass
        path = self._write_seq(['default<Os>'])
        text = self._check(path)
        self.assertNotIn('不存在', text)
        self.assertIn('pass 序列复用检查', text)

    def test_missing_result_json_notice(self):
        path = self._write_seq(['module(globalopt)'])
        self.assertIn('没有配套的 Result.json', self._check(path))

    def test_result_json_level_mismatch_notice(self):
        path = self._write_seq(['module(globalopt)'])
        with open(rt.seq_result_path(path), 'w', encoding='utf-8') as fh:
            json.dump({'opt_level': 'Os', 'file_count': 1,
                       'path': ['module(globalopt)']}, fh)
        text = self._check(path, opt_level='Oz')
        self.assertIn('基线将现场重算', text)

    def test_result_json_file_count_mismatch_warns(self):
        path = self._write_seq(['module(globalopt)'])
        with open(rt.seq_result_path(path), 'w', encoding='utf-8') as fh:
            json.dump({'opt_level': 'Oz', 'file_count': 3,
                       'path': ['module(globalopt)']}, fh)
        text = self._check(path, opt_level='Oz', file_count=5)
        self.assertIn('基线/缩减率口径可能不一致', text)

    def test_arch_suffix_mismatch_warns(self):
        path = self._write_seq(['module(globalopt)'],
                               name='Step2_proj_riscv_PassList.csv')
        text = self._check(path, dataset_arch='x86')
        self.assertIn('架构后缀为 riscv', text)

    def test_sequence_content_mismatch_warns(self):
        path = self._write_seq(['module(globalopt)'])
        with open(rt.seq_result_path(path), 'w', encoding='utf-8') as fh:
            json.dump({'path': ['module(sroa)']}, fh)
        self.assertIn('与 Pass 列表 CSV 内容不一致', self._check(path))

    def _write_pairs(self, rows):
        path = os.path.join(self.tmpdir, 'Step1_proj_x86_EnumeratedPairs.csv')
        with open(path, 'w', encoding='utf-8', newline='') as fh:
            fh.write('index,synerpair\n')
            for i, row in enumerate(rows):
                fh.write(f'{i},"{row}"\n')
        return path

    def test_paircsv_ok(self):
        path = self._write_pairs(["('module(globalopt)', 'function(instcombine)')"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rt.check_reused_paircsv(path, '/tools', 'x86')
        self.assertIn('协同对复用检查', out.getvalue())
        self.assertNotIn('警告', out.getvalue())

    def test_paircsv_all_unknown_exit(self):
        path = self._write_pairs(["('module(no-such-pass)', 'function(another-missing)')"])
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stdout(io.StringIO()):
                rt.check_reused_paircsv(path, '/tools', 'x86')

    def test_paircsv_meta_version_mismatch_warns(self):
        path = self._write_pairs(["('module(globalopt)', 'function(instcombine)')"])
        with open(os.path.splitext(path)[0] + '.meta.json', 'w', encoding='utf-8') as fh:
            json.dump({'opt_version': '21.1.8'}, fh)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rt.check_reused_paircsv(path, '/tools', 'x86')
        self.assertIn('不一致可能导致结果劣化', out.getvalue())


# ------------------------------------------------------------- 命令构造/透传

def _train_args(**overrides):
    base = dict(opt_tools_path='/tools', num_workers=8, count_mode='obj-size',
                search_scope='project', output_dir=None, passfile=None,
                passlist_output=None, no_parse_check=False,
                keep_instrumentation=False, extra_exclude=None)
    base.update(overrides)
    return SimpleNamespace(**base)


class BuildCommandTest(unittest.TestCase):
    """build_train_cmd / build_real_compile_cmd: 参数透传."""

    def test_train_cmd_basic(self):
        cmd = rt.build_train_cmd(_train_args(), '/data', 'proj_x86')
        self.assertIn('--dataset', cmd)
        self.assertIn('/data', cmd)
        self.assertIn('--count_mode', cmd)
        self.assertIn('--search_scope', cmd)
        self.assertIn('--project_name', cmd)
        self.assertNotIn('--no_parse_check', cmd)

    def test_train_cmd_optional_flags(self):
        cmd = rt.build_train_cmd(_train_args(no_parse_check=True,
                                             keep_instrumentation=True,
                                             extra_exclude='^foo$',
                                             passlist_output='/tmp/p.txt'),
                                 '/data', 'proj')
        self.assertIn('--no_parse_check', cmd)
        self.assertIn('--keep_instrumentation', cmd)
        self.assertIn('--extra_exclude', cmd)
        self.assertIn('/tmp/p.txt', cmd)

    def _real_args(self, c_flags=None, c_std=None):
        return SimpleNamespace(opt_tools_path='/tools', baseline_tools_path='/base',
                               opt_level='Oz', ir_opt_level=None, num_workers=4,
                               c_std=c_std, c_flags=c_flags)

    def test_real_compile_cmd_default_sequence(self):
        cmd = rt.build_real_compile_cmd(self._real_args(), '/out', '/cache', 3, 'proj_x86')
        self.assertIn('--baseline_tools_path', cmd)
        self.assertNotIn('--seq_csv', cmd)
        self.assertEqual(cmd[cmd.index('--ir_opt_level') + 1], 'Oz')

    def test_real_compile_cmd_reuse_seq(self):
        cmd = rt.build_real_compile_cmd(self._real_args(), '/out', '/cache', 3,
                                        'proj_x86', seq_csv='/lib/Step2_proj_x86_PassList.csv')
        self.assertIn('--seq_csv', cmd)
        self.assertIn('/lib/Step2_proj_x86_PassList.csv', cmd)

    def test_real_compile_cmd_c_flags_merged(self):
        cmd = rt.build_real_compile_cmd(self._real_args(c_flags='-DHAVE_CONFIG_H'),
                                        '/out', '/cache', 3, 'proj')
        self.assertIn('--c_flags=-DHAVE_CONFIG_H', cmd)


class MergeClangFlagsTest(unittest.TestCase):
    """merge_clang_flags: 自动参数 + --sysroot + 显式 --c_flags 的合并顺序."""

    def test_all_empty_returns_none(self):
        self.assertIsNone(rt.merge_clang_flags())
        self.assertIsNone(rt.merge_clang_flags([], None, None))

    def test_auto_flags_only(self):
        self.assertEqual(rt.merge_clang_flags(['-I/inc', '-DFOO']),
                         '-I/inc -DFOO')

    def test_sysroot_abspath_and_before_user_flags(self):
        merged = rt.merge_clang_flags(['-I/inc'], '-DHAVE_CONFIG_H', 'rel/sysroot')
        parts = merged.split()
        self.assertEqual(parts[0], '-I/inc')
        self.assertEqual(parts[1], f'--sysroot={os.path.abspath("rel/sysroot")}')
        self.assertEqual(parts[2], '-DHAVE_CONFIG_H')

    def test_user_c_flags_keep_last_word(self):
        merged = rt.merge_clang_flags(None, '--sysroot=/custom', '/opt/x')
        self.assertEqual(merged.split(),
                         [f'--sysroot={os.path.abspath("/opt/x")}', '--sysroot=/custom'])


class RunCsibeDryRunTest(unittest.TestCase):
    """run_csibe.py --dry_run: --reuse_seq/--seq_library 透传到 ruyituner 命令."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='ruyituner_csibe_')
        self.dataset = os.path.join(self.tmpdir, 'csibe')
        os.makedirs(os.path.join(self.dataset, 'mpgcut-1.1'), exist_ok=True)
        self.tools = os.path.join(self.tmpdir, 'tools')
        os.makedirs(self.tools, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _dry_run(self, extra):
        cmd = [sys.executable, RUN_CSIBE_PY, '--no_download', '--dry_run',
               '--only_arch', 'x86', '--projects', 'mpgcut-1.1',
               '--dataset_dir', self.dataset,
               '--x86_path', self.tools,
               '--output', os.path.join(self.tmpdir, 'summary.txt'),
               '--data_output', os.path.join(self.tmpdir, 'data.tsv')] + extra
        return subprocess.run(cmd, capture_output=True, text=True, timeout=300)

    def test_reuse_seq_forwarded(self):
        proc = self._dry_run(['--reuse_seq', '--seq_library', '/lib'])
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn('--reuse_seq', proc.stdout)
        self.assertIn('--seq_library /lib', proc.stdout)
        self.assertIn('--search_scope project', proc.stdout)

    def test_reuse_pairs_forwarded(self):
        proc = self._dry_run(['--reuse_pairs'])
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn('--reuse_pairs', proc.stdout)

    def test_riscv_sysroot_uses_top_level_flag(self):
        os.makedirs(os.path.join(self.dataset, 'libmspack'), exist_ok=True)
        cmd = [sys.executable, RUN_CSIBE_PY, '--no_download', '--dry_run',
               '--only_arch', 'riscv', '--projects', 'libmspack',
               '--dataset_dir', self.dataset, '--riscv_path', self.tools,
               '--output', os.path.join(self.tmpdir, 'summary.txt'),
               '--data_output', os.path.join(self.tmpdir, 'data.tsv')]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn('--sysroot /opt/riscv/sysroot', proc.stdout)
        self.assertNotIn('--c_flags=--sysroot', proc.stdout)


class RunCliHelpTest(unittest.TestCase):
    """run.py --help: 搜索空间扩展相关参数存在."""

    def test_help_lists_expansion_flags(self):
        proc = subprocess.run([sys.executable, RUN_PY, '--help'],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn('--passfile', proc.stdout)
        self.assertIn('--no_expand_nodes', proc.stdout)
        self.assertIn('--seq_library', proc.stdout)
        self.assertIn('--max-seq-length', proc.stdout)

    def test_ruyituner_help_lists_sysroot(self):
        proc = subprocess.run([sys.executable, RUYITUNER, '--help'],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn('--sysroot', proc.stdout)


if __name__ == '__main__':
    unittest.main()
