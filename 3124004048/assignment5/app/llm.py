"""模型调用层。

单智能体：同一个模型，四段各自的 system prompt + JSON 输出。
provider=mock 时不联网，用于流程联调、离线演示和前端并行开发。
演示模式（mock）必须在 UI 上明确标注，不得冒充实时推理。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass


class LLMError(Exception):
    """模型调用或 JSON 解析失败。调用方负责重试/降级。"""


@dataclass
class LLMResponse:
    raw: str
    data: dict
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""


def _extract_json(text: str) -> dict:
    """容错地从模型输出里取出 JSON 对象。"""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        try:
            return json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(f"JSON 解析失败: {exc}") from exc
    raise LLMError("输出中未找到 JSON 对象")


class BaseLLM:
    name = "base"

    def complete_json(self, stage: str, system: str, user: str) -> LLMResponse:  # pragma: no cover
        raise NotImplementedError


class MockLLM(BaseLLM):
    """离线模式：根据 stage 返回结构化响应。

    注意：这里的判定规则是写死的，只用于验证流程与校验层。
    它不是产品能力，也不能用来评估判定质量（评估必须用真实模型 + 人工标注样本）。
    """

    name = "mock"

    def complete_json(self, stage: str, system: str, user: str) -> LLMResponse:
        if stage == "extract":
            data = self._mock_extract(user)
        elif stage == "evaluate":
            data = self._mock_evaluate(user)
        elif stage == "probe":
            data = self._mock_probe(user)
        elif stage == "judge":
            data = self._mock_judge(user)
        elif stage.startswith("hint_"):
            data = self._mock_hint(stage)
        elif stage == "summary":
            data = {
                "learned": ["二叉树的高度与查找代价的关系"],
                "unclear": ["平衡与高度的关系"],
                "next_kp_id": None,
            }
        elif stage == "variant_generate":
            data = {
                "question": "如果一棵二叉树有 1000 个节点且左右完全平衡，树高大约是多少？查一个元素最多比较几次？",
                "answer": "完全平衡时高度约 log2(1000)≈10 层；查找最多比较约 10 次，每比较一次下降一层。",
                "vtype": "numeric",
            }
        elif stage == "variant_judge":
            data = {
                "verdict": "correct",
                "feedback": "高度估算和比较次数的推导都对上了，说明你抓住了「层数决定比较次数」这个关键。",
            }
        elif stage == "appeal":
            data = {
                "covered": True,
                "reason": "复核后确认：这段复述确实表达了这个要点。",
            }
        elif stage == "asr_correct":
            # mock 不做纠错，原样返回（离线演示不依赖真实模型）
            data = {"text": user}
        elif stage == "coverage_check":
            data = {
                "missing": [],
                "over_merged": [],
                "over_split": [],
                "objective_overreach": [],
                "points_gap": [],
                "vague": [],
            }
        else:
            raise LLMError(f"未知 stage: {stage}")
        raw = json.dumps(data, ensure_ascii=False)
        return LLMResponse(raw=raw, data=data, input_tokens=len(user) // 3, output_tokens=len(raw) // 3, model="mock")

    @staticmethod
    def _mock_extract(user: str) -> dict:
        chunk_refs = re.findall(r'"chunk_ref"\s*:\s*"(c\d+)"', user) or ["c1"]
        c1 = chunk_refs[0]
        c2 = chunk_refs[1] if len(chunk_refs) > 1 else c1
        return {
            "knowledge_points": [
                {
                    "name": "二叉树的高度",
                    "kind": "core",
                    "facts": [
                        "树的高度是根到最深叶子节点的路径长度",
                        "高度决定查找时最坏要经过多少节点",
                        "树是否平衡决定高度的量级",
                    ],
                    "learning_objective": "能说明二叉树的高度怎么算，以及它为什么决定查找代价",
                    "brief": "高度描述树的纵向规模，是分析查找和插入代价的关键量。",
                    "order_no": 1,
                    "check_question": "为什么一棵树的高度会影响某些操作的时间复杂度？",
                    "key_points": [
                        {"ref": "p1", "text": "高度等于根到最深叶子路径上的边数", "must": True, "order_no": 1},
                        {"ref": "p2", "text": "高度决定查找时最坏要经过的节点数", "must": True, "order_no": 2},
                        {"ref": "p3", "text": "树是否平衡决定高度的量级", "must": True, "order_no": 3},
                    ],
                    # quote 必须能在对应片段里找到，否则会被原文校验丢掉
                    "source": [
                        {"chunk_ref": c1, "quote": "树的高度是指从根节点到最深叶子节点的路径长度"}
                    ],
                },
                {
                    "name": "平衡二叉树",
                    "kind": "core",
                    "facts": [
                        "任意节点左右子树高度差不超过 1",
                        "平衡使树高维持在 O(log n)",
                        "失衡会退化成链表，查找变成 O(n)",
                    ],
                    "learning_objective": "能解释平衡为什么把树高维持在 O(log n)",
                    "brief": "任何节点的左右子树高度差不超过 1，保证高度维持在 O(log n) 量级。",
                    "order_no": 2,
                    "check_question": "为什么平衡能保证查找操作的对数复杂度？",
                    "key_points": [
                        {"ref": "p1", "text": "任意节点左右子树高度差不超过 1", "must": True, "order_no": 1},
                        {"ref": "p2", "text": "平衡使树高维持在 O(log n)", "must": True, "order_no": 2},
                        {"ref": "p3", "text": "失衡会退化成链表，复杂度变为 O(n)", "must": True, "order_no": 3},
                    ],
                    "source": [
                        {"chunk_ref": c2, "quote": "二叉树是树的一种特殊形式"}
                    ],
                },
            ]
        }

    @staticmethod
    def _mock_extract_answer(user: str) -> str:
        """从 prompt 里切出"用户复述/回答"部分，其余部分含参考要点原文，不能拿来判关键词。"""
        tail = user.split("【用户复述】")[-1]
        return tail.split("请逐条判定")[0].strip()

    def _mock_evaluate(self, user: str) -> dict:
        answer = self._mock_extract_answer(user)
        refs = re.findall(r'"ref":\s*"(p\d+)"', user) or ["p1", "p2", "p3"]

        # 与知识点完全无关 → off_topic（对应真实模型新增的第三个出口）
        if not any(k in answer for k in ("树", "高度", "平衡", "节点", "查找", "复杂度", "叶子", "路径")):
            return {
                "relevance": "off_topic",
                "covered_refs": [],
                "missed_refs": list(refs),
                "evidence": [],
                "needs_clarification": True,
                "conflict": {"has_conflict": False, "note": "复述与知识点无关"},
            }

        covered, missed = list(refs[:2]), list(refs[2:])
        if any(k in answer for k in ("平衡", "对数", "log", "log n")):
            covered, missed = list(refs), []
        excerpt = answer[:40]
        if len(excerpt) < 4:
            excerpt = answer
        evidence = [{"ref": r, "user_excerpt": excerpt} for r in covered] if excerpt else []
        return {
            "relevance": "relevant",
            "covered_refs": covered,
            "missed_refs": missed,
            "evidence": evidence,
            "needs_clarification": False,
            "conflict": {"has_conflict": False, "note": ""},
        }

    @staticmethod
    def _mock_judge(user: str) -> dict:
        answer = user.split("【用户回答】")[-1].split("请判断")[0].strip()
        answer = answer.split("\n")[0].strip()
        expressed = any(k in answer for k in ("链表", "链", "线性", "O(n)", "退化", "n 个"))
        return {"expressed": expressed, "excerpt": answer[:20]}

    @staticmethod
    def _mock_hint(stage: str) -> dict:
        if stage.endswith("prerequisite"):
            return {
                "concept": "路径长度",
                "explain": "从一个节点走到另一个节点，中间经过几条边，就是几步。",
                "relation": "不先说清「怎么数步数」，就没法理解高度为什么会决定查找要比较多少次。",
            }
        return {
            "analogy": "像用字典查一个字：你不会从第一页翻起，而是先翻到大致位置，再在那一小块里找。"
                       "树的高度就是你最坏要翻多少次。",
            "relation": "查字典翻页的次数 对应 二叉搜索树里走过并比较的节点数。",
        }

    @staticmethod
    def _mock_probe(user: str) -> dict:
        # 契约要求模型原样回填 target_ref / hint_level，mock 也照做，否则校验层会一直走兜底
        m_target = re.search(r'target_ref 必须原样填 "([^"]*)"', user)
        m_level = re.search(r"hint_level 必须填 (\d+)", user)
        target = m_target.group(1) if m_target else ""
        level = int(m_level.group(1)) if m_level else 1
        questions = {
            1: "刚才漏掉的那一点，你能用自己的话补上吗？",
            2: "提示一下：它和你刚才说的内容有因果关系，你能想到是什么吗？",
            3: "我们把问题拆小一点：先说清它到底指什么，再说它为什么重要。",
        }
        return {
            "target_ref": target,
            "hint_level": level,
            "question": questions.get(level, questions[1]),
            "source_evidence": "树的高度是指从根节点到最深叶子节点的路径长度。",
            "probe_type": "basics",
        }


class DeepSeekLLM(BaseLLM):
    """OpenAI 兼容接口。"""

    name = "deepseek"

    def __init__(self) -> None:
        from openai import OpenAI  # 延迟导入，mock 模式下无需安装

        api_key = os.getenv("DEEPSEEK_API_KEY")
        if not api_key:
            raise LLMError("缺少 DEEPSEEK_API_KEY")
        self.model = os.getenv("LLM_MODEL", "deepseek-chat")
        self.client = OpenAI(api_key=api_key, base_url=os.getenv("LLM_BASE_URL", "https://api.deepseek.com"))

    def complete_json(self, stage: str, system: str, user: str) -> LLMResponse:
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                response_format={"type": "json_object"},
                temperature=0.2,
                timeout=60,
            )
        except Exception as exc:  # noqa: BLE001
            raise LLMError(f"调用失败: {exc}") from exc
        raw = resp.choices[0].message.content or ""
        usage = getattr(resp, "usage", None)
        return LLMResponse(
            raw=raw,
            data=_extract_json(raw),
            input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage, "completion_tokens", 0) or 0,
            model=self.model,
        )


def get_llm() -> BaseLLM:
    provider = os.getenv("LLM_PROVIDER", "mock").lower()
    return DeepSeekLLM() if provider == "deepseek" else MockLLM()
