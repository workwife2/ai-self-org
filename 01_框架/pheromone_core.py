# -*- coding: utf-8 -*-
"""
pheromone_core.py —— 最小可跑骨架
验证一个闭环：节点 + 信息素 + 随机游走路由 + 隐式反馈更新

机制来源（成熟、非本次检索所得）：
  - stigmergy(共识主动性)：反馈是"行为痕迹"，不是"额外评估"，
    节点被采纳/丢弃这个事件本身自动产生信息素，零额外 token。
  - 信息素更新公式 tau = (1-rho)*tau + delta_tau，正反馈强化 + 蒸发淘汰。
  - 冷启动全随机（信息素均匀），稳态随信息素分化转向"利用"，
    temperature 保留探索，防早熟收敛。

这是骨架，只验证闭环转起来；相似度用占位实现，真实现换向量库。
"""
import random
import math


class Node:
    """一个节点 = 内容描述 + 工具句柄 + 信息素值"""

    def __init__(self, nid, content, tool=None):
        self.id = nid
        self.content = content      # 内容描述，用于召回
        self.tool = tool            # 工具句柄：真实现填可调用的函数/工具名，骨架用字符串占位
        self.pheromone = 1.0        # 初始信息素，uniform prior（bandit 标准做法）


class PheromoneCore:
    def __init__(self, evaporation=0.1):
        self.nodes = {}             # id -> Node
        self.evaporation = evaporation  # rho：蒸发率，决定遗忘速度

    def add_node(self, nid, content, tool=None):
        self.nodes[nid] = Node(nid, content, tool)

    # ---------------- 反馈接口（你负责的那一环，只吐事件） ----------------
    def record_feedback(self, node_id, success, delta=1.0):
        """隐式反馈：节点被采纳(success=True) / 被丢弃(False)。
        这就是 stigmergy 的痕迹沉积——行为本身产生 delta_tau，零额外 token。"""
        n = self.nodes.get(node_id)
        if not n:
            return
        d = delta if success else -delta
        n.pheromone = max(0.05, n.pheromone + d)

    def evaporate_all(self):
        """全局蒸发，淘汰长期不被采纳的路径。"""
        for n in self.nodes.values():
            n.pheromone *= (1.0 - self.evaporation)

    # ---------------- 路由（蚂蚁层）：随机游走 ----------------
    def route(self, query, steps=5, temperature=1.0):
        """从 query 出发，按 内容相似度 x 信息素 的概率游走。
        冷启动：信息素全 1.0，无任何预设的场景->节点映射（全随机无约束）；
        内容相似度只是 query 自带的召回信号，不是预设场景标签。
        稳态：信息素分化后，高频节点概率上升（利用）；temperature 保留探索。"""
        if not self.nodes:
            return []
        ids = list(self.nodes.keys())
        logits = []
        for nid in ids:
            sim = self._sim(query, self.nodes[nid].content) + 1e-9
            ph = max(self.nodes[nid].pheromone, 1e-9)
            logits.append((math.log(sim) + math.log(ph)) / temperature)
        mx = max(logits)
        exps = [math.exp(p - mx) for p in logits]
        total = sum(exps)
        probs = [e / total for e in exps]
        path = []
        for _ in range(steps):
            path.append(random.choices(ids, weights=probs)[0])
        return path

    def _sim(self, query, content):
        """占位相似度：query 命中 content 几个词。真实现换向量/嵌入。"""
        hit = len(set(query.split()) & set(content.split()))
        return hit + 1


if __name__ == "__main__":
    core = PheromoneCore(evaporation=0.1)

    core.add_node("n1", "购买 比价 决策", tool="price_compare")
    core.add_node("n22", "购买 支付 下单", tool="checkout")
    core.add_node("n3", "康德 先验 后验 认识论", tool="kant_prior_posterior")
    core.add_node("n4", "复杂度 涌现 自组织", tool="complexity_analysis")

    print("== 冷启动路由（信息素全 1.0，无预设场景映射）==")
    for _ in range(5):
        print("  path:", core.route("购买 东西"))

    print("\n== 注入隐式反馈：购买场景下 n1/n22 被采纳 3 次，n3/n4 被丢弃 ==")
    for _ in range(3):
        core.record_feedback("n1", True)
        core.record_feedback("n22", True)
        core.record_feedback("n3", False)
        core.record_feedback("n4", False)

    print("\n== 稳态路由（信息素分化后，n1/n22 概率上升）==")
    for _ in range(5):
        print("  path:", core.route("购买 东西"))
