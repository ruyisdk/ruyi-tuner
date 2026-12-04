import random
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from utils.common import get_c_object_size, get_instrcount

# 序列长度上限: 交叉是"头 + 尾"拼接, 结果可能比两个父代都长; 不设上限时
# "更长→略优→被选中→交叉更长"会形成棘轮, 序列一路涨到几百个 pass, 而每代要
# 评 100 个个体, 评分成本随长度近似线性上升. 变异也只在此长度内追加
GA_MAX_SEQ_LEN = 60


def _ga_crossover(parent1, parent2, max_len=None):
    """单点交叉: 以共同的 pass 为切点交换尾部; 无共同节点时原样返回.

    max_len: 子代长度上限 (调用方传当前最优序列的长度). 超过上限时从尾部
    截断, 保证子代不超过当前最优长度."""
    common_nodes = set(parent1) & set(parent2)
    if not common_nodes:
        return parent1, parent2
    crossover_node = random.choice(sorted(common_nodes))
    idx1 = parent1.index(crossover_node)
    idx2 = parent2.index(crossover_node)
    child1 = parent1[:idx1] + parent2[idx2:]
    child2 = parent2[:idx2] + parent1[idx1:]
    if max_len:
        child1 = child1[:max_len]
        child2 = child2[:max_len]
    return child1, child2


def _ga_mutate(path, mutation_rate, nodes, graph, max_seq_len):
    """变异: 混合图扩展/追加/删除/替换/交换/截断, 每次施加 1~2 个操作.

    不把重复 pass 去掉: 部分项目的最优序列本身就是"同一段 pass 反复执行"
    (如 lwip/jikespg), 强制去重会让这类序列在搜索中无法表示. 序列长度由
    max_seq_len 兜住, 防止无上限增长."""
    def random_node():
        return random.choice(sorted(set(nodes)))

    path = list(path)
    if random.random() >= mutation_rate:
        return path
    ops = ['extend', 'append', 'delete', 'replace', 'swap', 'truncate']
    weights = [4, 2, 2, 2, 1, 1]
    for _ in range(1 if random.random() < 0.7 else 2):
        op = random.choices(ops, weights=weights, k=1)[0]
        if op == 'extend':
            # 沿协同对图把某个位置之后的尾巴换成随机游走 (原变异逻辑)
            points = [i for i, node in enumerate(path) if graph.get(node)]
            if points:
                point = random.choice(points)
                mutated = path[:point + 1]
                current = path[point]
                next_node = random.choice(graph[current])
                if next_node not in mutated and len(mutated) < max_seq_len:
                    mutated.append(next_node)
                    current = next_node
                    while graph.get(current) and len(mutated) < max_seq_len:
                        next_node = random.choice(graph[current])
                        if next_node in mutated:
                            break
                        mutated.append(next_node)
                        current = next_node
                path = mutated
        elif op == 'append':
            if len(path) < max_seq_len:
                path.append(random_node())
        elif op == 'delete':
            if len(path) > 1:
                del path[random.randrange(len(path))]
        elif op == 'replace':
            if path:
                path[random.randrange(len(path))] = random_node()
        elif op == 'swap':
            if len(path) > 1:
                i = random.randrange(len(path) - 1)
                path[i], path[i + 1] = path[i + 1], path[i]
        elif op == 'truncate':
            if len(path) > 1:
                path = path[:random.randrange(1, len(path))]
    return path


def _compute_baseline(ll_code, llvm_tools_path, opt_level, count_mode,
                      baseline_src=None, label='', baseline_tools_path=None):
    '''计算单个文件的基线大小.

    baseline_src 非 None 且计数方式为 obj-size 时 (即 C 输入场景), 基线改为
    直接用 clang -O<level> -c 把 C 源码编译为 .o 并统计 .text 大小, 与真实
    编译口径一致; clang 编译失败时回退 IR 口径基线. 其余情况维持原口径:
    用 opt -O<level> 优化 O0 级 IR 后计数/测大小.

    llvm_tools_path 为优化工具链 (候选序列评分用), baseline_tools_path 为
    基线工具链 (基线计算全程使用, 缺省与优化工具链相同).'''
    base_tools = baseline_tools_path or llvm_tools_path
    if baseline_src and count_mode == 'obj-size':
        size = get_c_object_size(
            baseline_src['src'], base_tools, opt_level=opt_level,
            c_std=baseline_src.get('c_std'),
            c_flags=baseline_src.get('c_flags'),
            cwd=baseline_src.get('src_root'))
        if size is not None:
            return size
        name = f' ({label})' if label else ''
        print(f'[baseline] clang -{opt_level} -c 直接编译失败, 回退 IR 口径基线{name}.')
    return get_instrcount(ll_code, [f'-{opt_level}'], tools_path=base_tools, count_mode=count_mode)


def _ga_search(graph, nodes, fitness_function, population_size=100, generations=10,
               mutation_rate=0.5, selection_rate=0.1, max_length=2, seed_paths=None,
               failure_sink=None, prune_callback=None, max_seq_len=GA_MAX_SEQ_LEN,
               init_paths=None):
    """遗传算法搜索最优 pass 序列 (单文件与项目两种模式共用).

    fitness_function(path) 返回 (得分, 路径); 本函数返回 (最优得分, 最优路径).
    seed_paths: 可选, 每代固定保留在种群中的种子序列 (项目模式硬约束重搜时用
    空序列兜底, 保证种群中始终至少有一个已知可用个体); 不传时行为不变.
    failure_sink: 可选, 共享列表, 适应度函数把 opt 失败观测 (路径, 失败文件
    下标) 追加进来; 每代适应度评估后检查新观测并交给 prune_callback 处理.
    prune_callback: 可选, 函数 (新失败观测, 当前图, 当前节点集) -> (新图, 新
    节点集); 返回的图与当前不同 (剔除了崩溃 pass) 时重建种群并在干净图上重新
    开始代数计数; 两个参数成对使用, 实现搜索中途的崩溃 pass 剔除.
    max_seq_len: 交叉与变异产生的序列长度上限 (默认 GA_MAX_SEQ_LEN=60).
    init_paths: 可选, 初始种群中直接放入的种子序列 (如单 pass 排名种子与已有
    序列), 只参与第一代进化; 与每代固定保留的 seed_paths 不同."""
    def rate_text(score):
        # 硬约束适应度下不可行个体得分为 -inf, 进度输出单独标注为"不可行"
        return '不可行' if score == float('-inf') else f'{score * 100:.2f}%'

    # 初始种群生成
    def generate_population(graph, nodes, size, max_length):
        population = []
        for index in range(size):
            path = []
            available_nodes = sorted(set(nodes))
            current = random.choice(list(available_nodes))
            path.append(current)
            available_nodes.remove(current)

            while len(path) < max_length:
                next_nodes = graph[current]
                if len(next_nodes) != 0:
                    next_node = random.choice(next_nodes)
                    if next_node not in path:
                        path.append(next_node)
                        current = next_node
                        if current not in available_nodes:
                            break
                        available_nodes.remove(current)
                    else:
                        break
                else:
                    break

            population.append(path)
        return population

    # 计算适应度
    def calculate_fitness(population):
        fitness_scores = []
        with ThreadPoolExecutor() as executor:
            futures = [executor.submit(fitness_function, path) for path in population]
            for future in futures:
                score, best_sub_path = future.result()
                fitness_scores.append((score, best_sub_path))
        return sorted(fitness_scores, key=lambda x: x[0], reverse=True)

    # 选择
    def selection(fitness_scores, rate):
        selected = fitness_scores[:int(len(fitness_scores) * rate)]
        return [path for _, path in selected]

    # 交叉与变异由模块级 _ga_crossover/_ga_mutate 实现 (便于单测): 交叉子代
    # 长度上限取当前最优序列长度 (不少于初始种群长度), 变异阶段允许序列内
    # 重复同一个 pass, 两者的结果都不超过 max_seq_len
    def find_parents_with_common_nodes(selected):
        attempts = 0
        while attempts < 10:
            parent1, parent2 = random.sample(selected, 2)
            if set(parent1) & set(parent2):
                return parent1, parent2
            attempts += 1
        return selected[0], selected[1]

    # 遗传算法主循环
    random.seed(1234)  # 固定随机种子: 同图同参数下多次搜索结果一致
    population = generate_population(graph, nodes, population_size, max_length)
    # 初始种子 (单 pass 排名种子与已有序列) 直接占种群前几位, 与随机个体一起
    # 参与第一代评估; 只影响起点, 不每代保留 (每代固定保留的是 seed_paths)
    if init_paths:
        seeds = [list(p) for p in init_paths if p][:population_size]
        population = seeds + population[:max(0, population_size - len(seeds))]
    # 种子序列固定占种群末尾若干位, 保证每代都有已知可用个体参与进化
    if seed_paths:
        population = population[:population_size - len(seed_paths)] + list(seed_paths)
    print(f'GA 搜索开始: 种群 {population_size}, 代数 {generations}.')
    fail_cursor = 0
    generation = 0
    while generation < generations:
        fitness_scores = calculate_fitness(population)
        print(f'GA 第 {generation + 1}/{generations} 代: 当前最优缩减率 {rate_text(fitness_scores[0][0])}')
        # 每代评估后检查新的 opt 失败观测: 定位元凶并剔除; 图确有变化时在干净图
        # 上重建种群、代数从头计数, 使剔除后的搜索预算不被含元凶的旧个体浪费
        if failure_sink is not None and prune_callback is not None:
            new_failures = failure_sink[fail_cursor:]
            fail_cursor = len(failure_sink)
            if new_failures:
                new_graph, new_nodes = prune_callback(new_failures, graph, nodes)
                if new_nodes != nodes or new_graph != graph:
                    graph, nodes = new_graph, new_nodes
                    if not nodes:
                        # 崩溃 pass 全部剔除后图已空: 无可用序列, 提前结束搜索
                        # (空路径兜底由调用方处理)
                        print('崩溃 pass 剔除后搜索图为空, 搜索提前结束.')
                        break
                    population = generate_population(graph, nodes, population_size, max_length)
                    if init_paths:
                        seeds = [list(p) for p in init_paths if p][:population_size]
                        population = seeds + population[:max(0, population_size - len(seeds))]
                    if seed_paths:
                        population = (population[:population_size - len(seed_paths)]
                                      + list(seed_paths))
                    generation = 0
                    print('崩溃 pass 已从搜索图剔除, 在干净图上重新开始搜索.')
                    continue
        selected = selection(fitness_scores, selection_rate)
        # 交叉子代长度上限取当前最优序列长度 (不少于初始种群长度): 防止
        # "更长→略优→被选中→交叉更长" 的棘轮效应
        crossover_max_len = max(len(fitness_scores[0][1]), max_length)
        next_population = []
        while len(next_population) < population_size:
            parent1, parent2 = find_parents_with_common_nodes(selected)
            child1, child2 = _ga_crossover(parent1, parent2, max_len=crossover_max_len)
            next_population.append(_ga_mutate(child1, mutation_rate, nodes, graph, max_seq_len))
            next_population.append(_ga_mutate(child2, mutation_rate, nodes, graph, max_seq_len))
        population = (next_population[:population_size - len(seed_paths)] + list(seed_paths)
                      if seed_paths else next_population)
        generation += 1
    final_fitness_scores = calculate_fitness(population)
    print(f'GA 搜索完成: 最优缩减率 {rate_text(final_fitness_scores[0][0])}')
    return final_fitness_scores[0][0], final_fitness_scores[0][1]


def _merge_nodes(nodes, extra_nodes):
    """把搜索空间扩展节点 (完整 pass 列表与 default<Ox> 整条管线) 并入节点集.

    extra_nodes 中不与任何协同对相连的节点以孤立节点形式进入种群 (只能作为
    长度为 1 的个体或序列起点), 这样未形成协同对的 pass 也能被搜索到."""
    if not extra_nodes:
        return set(nodes)
    return set(nodes) | {n for n in extra_nodes if n}


# 比优时视为真实提升的最小差异: 0.005%, 即缩减率展示到两位小数时半个显示单位;
# 更小的差异打印成 "10.06% > 10.06%" 反而自相矛盾, 按持平处理
_COST_EPS = 5e-5


def _is_better_cost(cost, base):
    """cost 是否明显优于 base (差异小于显示精度时按持平处理)."""
    return cost - base > _COST_EPS


def _prefer_warm_sequence(best_path, best_after, warm_path, warm_after,
                          total_baseline):
    """与热身候选序列 (已有序列) 在全部文件上比优, 返回采用的 (路径, 优化后总大小).

    保证新搜索的结果不劣于已经搜到过的序列, 避免单条 GA 轨迹停在坏局部最优;
    差异小于显示精度时保留本次 GA 结果."""
    final_cost = (total_baseline - best_after) / total_baseline
    warm_cost = (total_baseline - warm_after) / total_baseline
    if _is_better_cost(warm_cost, final_cost):
        print(f'全部文件上已有序列更优 ({warm_cost * 100:.2f}% > '
              f'{final_cost * 100:.2f}%), 采用该序列.')
        return list(warm_path), warm_after
    if warm_cost > final_cost:
        print(f'全部文件上已有序列与本次结果持平'
              f' ({warm_cost * 100:.2f}% vs {final_cost * 100:.2f}%), 保留本次结果.')
    return best_path, best_after


def _rank_single_pass_seeds(nodes, bases, file_size, top_single=16, top_pair=8,
                            subset_max=4):
    """用最大的若干文件快速评估单 pass 收益, 为 GA 初始种群挑选种子序列.

    只在最大的至多 subset_max 个文件上并行评分得到单 pass 排名; 取前
    top_single 个单 pass 与前 6 名两两组合 (按子集得分排序取 top_pair) 作为
    初始个体; 同时返回完整排名, 供后续局部搜索优先尝试靠前的 pass."""
    indices = sorted(range(len(bases)), key=lambda i: bases[i], reverse=True)[:subset_max]
    sub_base = sum(bases[i] for i in indices)
    if not indices or sub_base <= 0:
        return [], sorted(set(nodes))

    def subset_score(path):
        total = 0
        for i in indices:
            total += file_size(i, path)[0]
        return (sub_base - total) / sub_base

    node_list = sorted(set(nodes))
    with ThreadPoolExecutor() as ex:
        scores = list(ex.map(lambda n: subset_score([n]), node_list))
    ranked = sorted(zip(scores, node_list), key=lambda x: x[0], reverse=True)
    seeds = [[n] for _s, n in ranked[:top_single]]
    top = [n for _s, n in ranked[:6]]
    if len(top) >= 2:
        combos = [[a, b] for a in top for b in top if a != b]
        with ThreadPoolExecutor() as ex:
            combo_scores = list(ex.map(subset_score, combos))
        combo_ranked = sorted(zip(combo_scores, combos), key=lambda x: x[0],
                              reverse=True)
        seeds += [list(c) for _s, c in combo_ranked[:top_pair]]
    return seeds, [n for _s, n in ranked]


def LeverageSyner_GA_codesize_file(edges, ll_code, llvm_tools_path, opt_level='Oz', count_mode='auto', max_path_length=2, baseline_src=None, baseline_tools_path=None, extra_nodes=None, max_seq_len=GA_MAX_SEQ_LEN):
        # 基线: C 输入(obj-size 计数)时直接用 clang -O<level> -c 编译源码统计 .o,
        # 否则按用户指定的优化等级(opt_level, 默认Oz)优化 O0 级 IR 后计数/测大小;
        # 基线计算用 baseline_tools_path (缺省同优化工具链), 序列评分用 llvm_tools_path
        baseline_count = _compute_baseline(ll_code, llvm_tools_path, opt_level,
                                           count_mode, baseline_src,
                                           baseline_tools_path=baseline_tools_path)
        if(baseline_count == 0):
            # 基线大小为 0 时只提示跳过, 不再打印整个 .ll 文件内容 (文件名已由调用方打印);
            # obj-size 口径下通常为纯数据文件 (如 bzip2 的 randtable.c, .o 的 .text 为 0 字节)
            print(f"{opt_level} 基线为 0, 跳过该文件.")
            return [], 0.0, 0, 0
        # 协同对列表为空时无法构建图, 直接返回空路径/零分, 避免 generate_population 崩溃
        if not edges:
            print("协同对列表为空, 跳过该文件.\n")
            return [], 0.0, baseline_count, baseline_count
        # 创建图
        graph = defaultdict(list)
        nodes = set()
        for start, end in edges:
            graph[start].append(end)
            nodes.add(start)
            nodes.add(end)
        # 搜索空间扩展: 并入完整 pass 列表与 default<Ox> 整条管线 (孤立节点)
        nodes = _merge_nodes(nodes, extra_nodes)

        # 遗传算法参数
        POPULATION_SIZE = 100
        GENERATIONS = 10
        MUTATION_RATE = 0.5
        SELECTION_RATE = 0.1
        # 序列最大长度由 max_path_length 参数控制 (默认 2)

        # 单文件适应度: 相对指定优化等级基线的缩减比例
        def fitness_function(path):
            score = (baseline_count - get_instrcount(ll_code, path, tools_path=llvm_tools_path, count_mode=count_mode)) / baseline_count
            return score, path

        best_cost, best_path = _ga_search(graph, nodes, fitness_function,
                                          population_size=POPULATION_SIZE, generations=GENERATIONS,
                                          mutation_rate=MUTATION_RATE, selection_rate=SELECTION_RATE,
                                          max_length=max_path_length,
                                          max_seq_len=max_seq_len)
        # 仅在输出时加非负约束: 最优得分为负时, 负值与对应路径没有意义,
        # 按无收益输出空路径与0分; 不改变适应度计算与选择过程
        if best_cost < 0:
            return [], 0.0, baseline_count, baseline_count
        # 由得分反推最优路径的优化后大小, 避免重复运行 opt;
        # 得分为 0 (含浮点误差下的微小负值) 时, 优化后大小与基线一致, 不反超基线;
        # 大小本身是整数(字节数/指令数), 对反推值取整避免输出 13127.0 这类带小数尾巴的值
        after_count = baseline_count if best_cost <= 0 else round(baseline_count * (1.0 - best_cost))
        # 返回 (最优路径, 得分, 基线大小, 优化后大小), 供调用方汇总计算平均缩减率
        return best_path, best_cost, baseline_count, after_count


def _find_crashing_passes(observations, codes, llvm_tools_path, count_mode,
                          probe=None, num_workers=16):
    """定位单独运行即触发失败的 pass (崩溃元凶).

    observations: [(路径, 失败文件下标列表), ...] 的 opt 失败观测; 整条管线在
    失败文件上崩溃, 元凶通常只是其中个别 pass: 对所有失败序列中出现过的 pass
    (去重保序) 逐个在失败文件上单独运行, 单独运行即失败的 pass 即为元凶; 一个
    pass 确认会在某个失败文件上崩溃后即不再测试其余失败文件.
    probe: 可选, 函数 (文件下标, [pass]) -> (大小, opt 管线是否成功), 用于
    复用调用方带缓存的评估函数, 避免重复运行 opt."""
    candidates = []
    for path, _bad in observations:
        for p in path:
            if p not in candidates:
                candidates.append(p)

    def _probe_pass(p):
        for _path, bad in observations:
            for index in bad:
                if probe is not None:
                    _size, ok = probe(index, [p])
                else:
                    ok = [True]
                    get_instrcount(codes[index], [p], tools_path=llvm_tools_path,
                                   count_mode=count_mode, ok_out=ok)
                    ok = ok[0]
                if not ok:
                    return p
        return None

    culprits = set()
    with ThreadPoolExecutor(max_workers=num_workers) as executor:
        for culprit in executor.map(_probe_pass, candidates):
            if culprit is not None:
                culprits.add(culprit)
    return culprits


def _graph_without(graph, nodes, excluded):
    """返回剔除 excluded 中 pass 后的搜索图与节点集.

    把定位到的崩溃 pass 从图中剔除, 使 GA 种群不再被含这些 pass 的不可行
    个体稀释; 节点集保留所有未剔除 pass (单 pass 序列仍然合法)."""
    clean_graph = defaultdict(list)
    for start, ends in graph.items():
        if start in excluded:
            continue
        kept = [e for e in ends if e not in excluded]
        if kept:
            clean_graph[start] = kept
    clean_nodes = {n for n in nodes if n not in excluded}
    return clean_graph, clean_nodes


def LeverageSyner_GA_codesize_project(edges, file_codes, llvm_tools_path, opt_level='Oz', count_mode='auto', max_path_length=2, baseline_srcs=None, baseline_tools_path=None, extra_nodes=None, max_seq_len=GA_MAX_SEQ_LEN, warm_start_candidates=None):
    """为项目(全部输入文件)寻找一条公共的最优 pass 序列 (聚合适应度 GA).

    file_codes: [(文件名, .ll 源码), ...];
    llvm_tools_path 为优化工具链 (序列评分用), baseline_tools_path 为基线
    工具链 (基线计算用, 缺省与优化工具链相同);
    baseline_srcs: 与 file_codes 对齐的 C 源文件信息列表 (C 输入时由 run.py
    从基线清单查得), 逐文件传给基线计算, 未匹配到源文件的元素为 None;
    warm_start_candidates: [(来源说明, 序列), ...] 热身候选序列 (既有同名
    序列, 可含其他架构搜到的序列); 全部在全部文件上评分后取最优者作 GA 起点,
    搜索结束后再与它比优, 保证结果不劣于已有序列;
    适应度 = (Σ基线 - Σ优化后) / Σ基线, 即按文件大小加权的整体缩减率,
    与调用方的汇总口径一致; 序列在个别文件上 opt 失败时回退原始 IR 计数
    (视为无收益, 自然被惩罚);
    搜索中途一旦出现 opt 失败观测, 立即定位单独运行即失败的元凶 pass 并从搜索
    图中剔除, 在干净图上重建种群继续搜索 (把原"最优序列失败才剔除"的操作前移);
    若最优序列仍在个别文件上 opt 失败 (组合性崩溃, 真实编译阶段会回退直通编译,
    项目内出现混合编译口径), 则再定位元凶 pass 从搜索图中剔除, 在干净图上按
    "全文件可用"硬约束重搜一条对所有文件都适用的公共序列 (以空序列兜底,
    找不到更好的全可用序列时输出空路径与 0 分);
    基线为 0 的文件跳过; 无可评分文件或协同对列表为空时返回空路径与 0 分;
    返回 (最优路径, 得分, 总基线大小, 总优化后大小)."""
    if baseline_srcs is None:
        baseline_srcs = [None] * len(file_codes)
    # 逐文件计算基线, 基线为 0 的文件跳过
    codes = []
    names = []
    bases = []
    for (name, ll_code), baseline_src in zip(file_codes, baseline_srcs):
        base = _compute_baseline(ll_code, llvm_tools_path, opt_level,
                                 count_mode, baseline_src, label=name,
                                 baseline_tools_path=baseline_tools_path)
        if base == 0:
            print(f"{name}: {opt_level} 基线为 0, 跳过该文件.")
            continue
        codes.append(ll_code)
        names.append(name)
        bases.append(base)
    if not codes:
        print("没有基线非 0 的文件, 无法为项目寻找公共 pass 序列.")
        return [], 0.0, 0, 0
    total_baseline = sum(bases)

    # 协同对列表为空时无法构建图, 直接返回空路径/零分
    if not edges:
        print("协同对列表为空, 无法为项目寻找公共 pass 序列.\n")
        return [], 0.0, total_baseline, total_baseline

    # 创建图
    graph = defaultdict(list)
    nodes = set()
    for start, end in edges:
        graph[start].append(end)
        nodes.add(start)
        nodes.add(end)
    # 搜索空间扩展: 并入完整 pass 列表与 default<Ox> 整条管线 (孤立节点)
    nodes = _merge_nodes(nodes, extra_nodes)

    # 遗传算法参数 (与单文件模式一致)
    POPULATION_SIZE = 100
    GENERATIONS = 10
    MUTATION_RATE = 0.5
    SELECTION_RATE = 0.1
    # 序列最大长度由 max_path_length 参数控制 (默认 2)

    # (文件下标, 序列) -> (优化后大小, opt 管线是否成功) 的缓存: 不同个体/代数
    # 之间的序列大量重复, 缓存可避免重复运行 opt; 多线程下加锁避免同一序列重复计算
    import threading
    size_cache = {}
    cache_lock = threading.Lock()

    def file_size(index, path):
        key = (index, tuple(path))
        with cache_lock:
            cached = size_cache.get(key)
        if cached is not None:
            return cached
        ok = [True]
        size = get_instrcount(codes[index], list(path), tools_path=llvm_tools_path,
                              count_mode=count_mode, ok_out=ok)
        with cache_lock:
            size_cache[key] = (size, ok[0])
        return size, ok[0]

    # 搜索中途的 opt 失败观测共享列表: 适应度评估时把 (路径, 失败文件下标)
    # 追加进来, _ga_search 每代评估后检查新观测并触发元凶剔除; 按观测内容去重,
    # 避免同一序列在同一批文件上的失败被反复记录
    failure_sink = []
    seen_failures = set()

    # 聚合适应度: 全项目整体缩减率, 允许个别文件为负 (拖累其他文件的序列被自然
    # 惩罚); opt 失败文件回退原始 IR 计数, 同时把失败观测记录到 failure_sink
    def aggregate_fitness(path):
        total_after = 0
        bad = []
        for index in range(len(codes)):
            size, ok = file_size(index, path)
            total_after += size
            if not ok:
                bad.append(index)
        if bad:
            key = (tuple(path), tuple(bad))
            if key not in seen_failures:
                seen_failures.add(key)
                failure_sink.append((tuple(path), bad))
        return (total_baseline - total_after) / total_baseline, path

    def prune_crashing_passes(new_failures, current_graph, current_nodes):
        """搜索中途的崩溃 pass 剔除: 从新失败观测定位单独运行即崩溃的元凶.

        命中元凶时把这些 pass 从当前搜索图剔除并返回重建后的图/节点集 (元凶
        单独运行即失败, 不可能出现在任何全文件可用的序列中, 剔除零损失); 未
        命中 (组合性崩溃) 时原样返回, 保持搜索继续."""
        culprits = _find_crashing_passes(new_failures, codes, llvm_tools_path,
                                         count_mode, probe=file_size)
        if not culprits:
            return current_graph, current_nodes
        print(f'搜索中途定位到 {len(culprits)} 个单独运行即崩溃的 pass:'
              f' {sorted(culprits)}, 从搜索图中剔除后重建种群.')
        return _graph_without(current_graph, current_nodes, culprits)

    # 硬约束适应度: 任一文件的 opt 管线失败 (真实编译将回退直通编译) 时整个序列
    # 判为不可行 (-inf), 保证最终序列对所有文件可用、项目内编译口径一致
    def feasible_fitness(path):
        total_after = 0
        for index in range(len(codes)):
            size, ok = file_size(index, path)
            if not ok:
                return float('-inf'), path
            total_after += size
        return (total_baseline - total_after) / total_baseline, path

    # 初始种群种子之一: 按最大的至多 4 个文件快速评估单 pass 收益, 取靠前的
    # 单 pass 与两两组合 (只参与第一代进化, 不每代固定保留)
    initial_seeds, _ranked_nodes = _rank_single_pass_seeds(nodes, bases, file_size)
    # 热身候选: 已有的同名序列 (本架构与其它架构, pass 名与架构无关可互相迁移)
    # 全部在全部文件上评分, 取最优者作起点、其余一并放入初始种群. 单条 GA 轨迹
    # 容易停在坏局部最优, 而好序列往往已经在别的架构/历史运行中搜到过
    warm_seeds = []
    warm_start_path, warm_best_score, warm_best_label = None, None, ''
    for label, cand_path in (warm_start_candidates or []):
        seq = [str(p) for p in (cand_path or []) if p]
        if not seq or seq in warm_seeds:
            continue
        warm_seeds.append(seq)
        score, _ = aggregate_fitness(seq)
        print(f'GA 热身候选: {label} {len(seq)} 个 pass, 全文件缩减率 {score * 100:.2f}%')
        if warm_best_score is None or score > warm_best_score:
            warm_start_path, warm_best_score = seq, score
            warm_best_label = label
    if warm_start_path:
        initial_seeds = warm_seeds + initial_seeds
        print(f'GA 热身种子: 采用 {warm_best_label} ({len(warm_start_path)} 个 pass;'
              f' 候选序列 {len(warm_seeds)} 条).')
    if initial_seeds:
        print(f'GA 候选 pass: {len(nodes)} 个, 初始种子 {len(initial_seeds)} 个'
              f' (单 pass/组合种子按最大的 {min(4, len(codes))} 个文件评分).')

    best_cost, best_path = _ga_search(graph, nodes, aggregate_fitness,
                                      population_size=POPULATION_SIZE, generations=GENERATIONS,
                                      mutation_rate=MUTATION_RATE, selection_rate=SELECTION_RATE,
                                      max_length=max_path_length,
                                      max_seq_len=max_seq_len,
                                      failure_sink=failure_sink,
                                      prune_callback=prune_crashing_passes,
                                      init_paths=initial_seeds)
    # 最优序列若在个别文件上 opt 失败, 真实编译阶段只能对这些文件回退直通编译,
    # 项目内出现混合编译口径; 此时先定位元凶 pass, 再在剔除元凶的干净图上重搜
    failed_indices = [i for i in range(len(codes)) if not file_size(i, best_path)[1]]
    if failed_indices:
        failed_names = [names[i] for i in failed_indices]
        shown = ', '.join(failed_names[:5]) + (' ...' if len(failed_names) > 5 else '')
        print(f'最优序列在 {len(failed_names)} 个文件上 opt 失败 ({shown}),'
              f' 改按"全文件可用"硬约束重搜.')
        # 软约束最优序列 (含失败文件, 重搜前的解) 一并输出, 与最终 Path 行同格式,
        # 便于对照重搜前后的序列变化
        print('Path: ', best_path)
        culprits = _find_crashing_passes([(best_path, failed_indices)], codes,
                                         llvm_tools_path, count_mode, probe=file_size)
        if culprits:
            print(f'定位到 {len(culprits)} 个单独运行即崩溃的 pass: {sorted(culprits)},'
                  f' 重搜前从搜索图中剔除.')
            search_graph, search_nodes = _graph_without(graph, nodes, culprits)
        else:
            print('未定位到单独运行即崩溃的 pass, 保持完整搜索图重搜.')
            search_graph, search_nodes = graph, nodes
        if not search_nodes:
            print('剔除崩溃 pass 后搜索图为空, 无可用公共序列, 按空序列输出.')
            hard_cost, hard_path = 0.0, []
        else:
            hard_cost, hard_path = _ga_search(search_graph, search_nodes, feasible_fitness,
                                              population_size=POPULATION_SIZE, generations=GENERATIONS,
                                              mutation_rate=MUTATION_RATE, selection_rate=SELECTION_RATE,
                                              max_length=max_path_length, seed_paths=[()],
                                              max_seq_len=max_seq_len)
        if hard_cost == float('-inf'):
            print('未找到对所有文件都可用的序列, 保持原最优序列 (失败文件按无收益计分).')
        else:
            best_cost, best_path = hard_cost, hard_path
    # 输出时加非负约束 (与单文件模式一致): 最优得分为负时按无收益输出空路径与 0 分
    if best_cost < 0:
        return [], 0.0, total_baseline, total_baseline
    after_count = total_baseline if best_cost <= 0 else round(total_baseline * (1.0 - best_cost))
    # 与已有序列在全部文件上比优: 保证本次搜索的结果不劣于历史/其它架构搜到的序列
    if warm_start_path:
        def _total_after(path):
            return sum(file_size(i, path)[0] for i in range(len(codes)))

        chosen_path, chosen_after = _prefer_warm_sequence(
            best_path, _total_after(best_path), warm_start_path,
            _total_after(warm_start_path), total_baseline)
        if list(chosen_path) != list(best_path):
            best_path = list(chosen_path)
            after_count = chosen_after
            best_cost = (total_baseline - after_count) / total_baseline
    return best_path, best_cost, total_baseline, after_count

