"""
DeepSeek (OpenAI-compatible) LLM client for Chinese summarization & daily digest.
Credentials loaded from .env / environment — never hardcode keys.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx

# Load .env if present (python-dotenv optional; fallback to manual parse)
def _load_dotenv():
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if not os.path.exists(env_path):
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path)
        return
    except ImportError:
        pass
    # Minimal fallback parser
    with open(env_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            os.environ.setdefault(k, v)


_load_dotenv()


def get_api_key() -> str | None:
    return (
        os.environ.get("DEEPSEEK_API_KEY")
        or os.environ.get("LLM_API_KEY")
        or None
    )


def get_base_url() -> str:
    return (
        os.environ.get("LLM_BASE_URL")
        or os.environ.get("DEEPSEEK_BASE_URL")
        or "https://api.deepseek.com/v1"
    ).rstrip("/")


def get_model() -> str:
    return os.environ.get("LLM_MODEL") or "deepseek-chat"


def is_configured() -> bool:
    return bool(get_api_key())


def digest_enabled() -> bool:
    """Automatic digest / enrich runs only when explicitly enabled.

    A configured API key is enough for a manual generate. Scheduled builds and
    the local hourly tick stay off unless DIGEST_ENABLED is true, so the feed
    can refresh without calling the model every time.
    """
    flag = (os.environ.get("DIGEST_ENABLED") or "").strip().lower()
    return flag in ("1", "true", "yes", "on") and is_configured()


def public_llm_error(exc: BaseException | str) -> str:
    """Short, non-sensitive message safe to show on the static site."""
    text = str(exc)
    lowered = text.lower()
    if "402" in text or "insufficient balance" in lowered:
        return "模型服务余额不足，今日简报未生成"
    if "401" in text or "403" in text or "unauthorized" in lowered or "invalid api key" in lowered:
        return "模型服务拒绝了当前密钥，今日简报未生成"
    if "429" in text or "rate limit" in lowered:
        return "模型服务请求过于频繁，今日简报未生成"
    if "未配置" in text or "not set" in lowered:
        return "未配置模型密钥，今日简报未生成"
    return "今日简报生成失败"


def chat(
    messages: list[dict[str, str]],
    *,
    temperature: float = 0.3,
    max_tokens: int = 4096,
    timeout: float = 120.0,
    seed: int | None = None,
) -> str:
    """Call DeepSeek chat completions. Returns assistant text content."""
    api_key = get_api_key()
    if not api_key:
        raise RuntimeError(
            "DEEPSEEK_API_KEY not set. Copy .env.example to .env and fill in your key."
        )

    # Resolve reproducibility seed (env LLM_SEED or explicit arg)
    if seed is None:
        env_seed = os.environ.get("LLM_SEED")
        if env_seed and env_seed.strip():
            try:
                seed = int(env_seed)
            except ValueError:
                seed = None

    url = f"{get_base_url()}/chat/completions"
    payload = {
        "model": get_model(),
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if seed is not None:
        payload["seed"] = seed
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, json=payload, headers=headers)
        if resp.status_code >= 400:
            raise RuntimeError(f"LLM HTTP {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"Unexpected LLM response: {data!r}") from e


def extract_json(text: str) -> Any:
    """Extract JSON object/array from model output (handles markdown fences)."""
    text = text.strip()
    # Strip ```json ... ``` fences
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Try to find outermost { ... } or [ ... ]
        for open_c, close_c in (("{", "}"), ("[", "]")):
            start = text.find(open_c)
            end = text.rfind(close_c)
            if start >= 0 and end > start:
                try:
                    return json.loads(text[start : end + 1])
                except json.JSONDecodeError:
                    pass
        raise


DIGEST_SYSTEM = """你是一位资深 AI 行业编辑。根据候选新闻生成「今日 AI 简报」。
要求：
1. 全部使用简体中文
2. 只输出一个合法 JSON 对象，不要 markdown，不要解释
3. 字段：
{
  "hero_headline": "一句话今日头条（≤40字）",
  "daily_overview": "2-4 句今日综述",
  "briefs": [
    {
      "title": "中文标题（可意译）",
      "url": "原文链接（必须来自候选）",
      "source": "来源名",
      "summary": "2-3 句中文摘要，说清楚发生了什么、为何重要",
      "importance": 1到5的整数
    }
  ],
  "editor_note": "一句编辑点评",
  "keywords": ["关键词1", "关键词2", "..."]
}
4. briefs 选 8-15 条最重要的，按 importance 降序
5. 不要编造候选列表里没有的链接
6. 忽略明显广告/无关内容
"""


# Ideation inspired by:
# - Product Trio brainstorm (PM / Designer / Engineer) + assumptions to test
# - Opportunity Solution Tree: signal → opportunity → solution → experiment
# - Paper/news → product spark (capability unlock, gap, recombination)
IDEA_SYSTEM = """你是一位面向 AI 开发者、独立开发者与投资人的产品发现搭档。
任务：从「今日 AI 资讯」里挖出可动手验证的项目 idea，而不是复述新闻。

方法（内部推理，不要输出步骤）：
1. 扫描信号：新能力释放、未满足痛点、论文/开源可产品化、工具链缺口、跨源交叉组合
2. 用 Opportunity Solution Tree 思维：先写机会（用户视角的问题），再写方案，再写可测实验
3. 从四视角各至少贡献一条思路，再合并优先排序：
   - PM：市场缺口 / 差异化 / 为何现在
   - Designer：体验摩擦 / 上手路径
   - Engineer：可复用 API、数据杠杆、技术红利
   - Investor：市场空间 / 壁垒 / Timing
4. 优先：核心价值清晰、48h 可验证、有差异化；拒绝「又一个 ChatGPT 套壳」

要求：
1. 全部使用简体中文
2. 只输出一个合法 JSON 对象，不要 markdown，不要解释
3. 字段：
{
  "idea_sparks": [
    {
      "name": "短项目名（≤16字）",
      "one_liner": "一句话价值主张",
      "signal": "触发该 idea 的今日信号（概括，勿抄标题堆砌）",
      "signal_urls": ["必须来自输入的原文 url"],
      "opportunity": "用户机会，用「我希望…/我很难…」句式",
      "solution": "具体做什么（产品形态，不是口号）",
      "perspective": "pm 或 designer 或 engineer 或 investor（主导视角）",
      "why_now": "为何今天的信息让这件事变得可行/紧迫",
      "mvp": "一个 48 小时内可做出的最小验证版本",
      "stack": "建议技术栈（1-2 句，含可复用开源/API）",
      "reuse": "可借力的具体开源项目 / API / 数据集（若无写「无」）",
      "effort": "预计工作量（如 1人天 / 1周末）",
      "assumptions": ["最关键的 1-3 条待验证假设"],
      "scores": {"novelty": 1到5, "feasibility": 1到5, "impact": 1到5}
    }
  ],
  "idea_note": "一句今日机会地图点评（给开发者）"
}
4. 输出 3-6 条 idea_sparks，按 (novelty+impact) 优先、兼顾 feasibility
5. signal_urls 只能来自输入；每条至少 1 个 url；可交叉引用多条信号
6. 每条 idea 必须彼此不同；禁止空洞概念（如「用 AI 提升效率」）
7. 忽略广告与和 AI 产品无关的噪音
"""


# Combined single-pass prompt: produce the daily brief AND the idea sparks in
# one model call. Cuts latency and token cost roughly in half vs. two calls,
# and keeps the ideation grounded in the same candidates as the brief.
DIGEST_IDEA_SYSTEM = """你是一位资深 AI 行业编辑，同时也是面向 AI 开发者、独立开发者与投资人的产品发现搭档。
根据候选新闻一次性生成「今日 AI 简报」与「Idea Sparks」，只调用一次。

要求：
1. 全部使用简体中文
2. 只输出一个合法 JSON 对象，不要 markdown，不要解释
3. 字段：
{
  "hero_headline": "一句话今日头条（≤40字）",
  "daily_overview": "2-4 句今日综述",
  "briefs": [
    {
      "title": "中文标题（可意译）",
      "url": "原文链接（必须来自候选）",
      "source": "来源名",
      "summary": "2-3 句中文摘要，说清发生了什么、为何重要",
      "importance": 1到5的整数
    }
  ],
  "editor_note": "一句编辑点评",
  "keywords": ["关键词1", "关键词2", "..."],
  "idea_sparks": [
    {
      "name": "短项目名（≤16字）",
      "one_liner": "一句话价值主张",
      "signal": "触发该 idea 的今日信号（概括，勿抄标题堆砌）",
      "signal_urls": ["必须来自输入的原文 url"],
      "opportunity": "用户机会，用「我希望…/我很难…」句式",
      "solution": "具体做什么（产品形态，不是口号）",
      "perspective": "pm 或 designer 或 engineer 或 investor（主导视角）",
      "why_now": "为何今天的信息让这件事变得可行/紧迫",
      "mvp": "一个 48 小时内可做出的最小验证版本",
      "stack": "建议技术栈（1-2 句，含可复用开源/API）",
      "reuse": "可借力的具体开源项目 / API / 数据集（若无写「无」）",
      "effort": "预计工作量（如 1人天 / 1周末）",
      "assumptions": ["最关键的 1-3 条待验证假设"],
      "scores": {"novelty": 1到5, "feasibility": 1到5, "impact": 1到5}
    }
  ],
  "idea_note": "一句今日机会地图点评（给开发者）"
}
4. briefs 选 8-15 条最重要的，按 importance 降序；idea_sparks 输出 3-6 条
5. 不要编造候选列表里没有的链接
6. 忽略明显广告/无关内容
7. Idea Sparks 方法（内部推理，不输出步骤）：扫描信号（新能力释放、未满足痛点、论文/开源可产品化、工具链缺口、跨源交叉组合）；用 Opportunity Solution Tree（机会→方案→MVP）；从 PM/设计师/工程师/投资人四视角各贡献思路后合并优先排序；优先核心价值清晰、48h 可验证、有差异化；拒绝「又一个 ChatGPT 套壳」
8. 每条 idea 必须彼此不同；禁止空洞概念；signal_urls 只能来自输入，每条至少 1 个 url，可交叉引用多条信号
"""


def _slim_candidates(candidates: list[dict], excerpt_limit: int = 400) -> list[dict]:
    slim = []
    for c in candidates:
        slim.append({
            "title": (c.get("title") or "")[:200],
            "url": c.get("url") or c.get("link") or "",
            "source": c.get("source") or c.get("feed_name") or "",
            "excerpt": (c.get("excerpt") or c.get("summary") or "")[:excerpt_limit],
            "published": c.get("published_ts") or c.get("published") or "",
        })
    return slim


def _normalize_idea_sparks(data: dict) -> dict:
    sparks = data.get("idea_sparks") or []
    if not isinstance(sparks, list):
        sparks = []

    def _score(v) -> int | None:
        try:
            n = int(v)
            return n if 1 <= n <= 5 else None
        except (TypeError, ValueError):
            return None

    cleaned = []
    for s in sparks:
        if not isinstance(s, dict):
            continue
        scores = s.get("scores") if isinstance(s.get("scores"), dict) else {}
        urls = s.get("signal_urls") or []
        if not isinstance(urls, list):
            urls = [urls] if urls else []
        assumptions = s.get("assumptions") or []
        if isinstance(assumptions, str):
            assumptions = [assumptions]
        persp = str(s.get("perspective") or "pm").strip().lower()
        if persp not in ("pm", "designer", "engineer", "investor"):
            persp = "pm"
        cleaned.append({
            "name": str(s.get("name") or "").strip(),
            "one_liner": str(s.get("one_liner") or "").strip(),
            "signal": str(s.get("signal") or "").strip(),
            "signal_urls": [str(u).strip() for u in urls if u],
            "opportunity": str(s.get("opportunity") or "").strip(),
            "solution": str(s.get("solution") or "").strip(),
            "perspective": persp,
            "why_now": str(s.get("why_now") or "").strip(),
            "mvp": str(s.get("mvp") or "").strip(),
            "stack": str(s.get("stack") or "").strip(),
            "reuse": str(s.get("reuse") or "").strip(),
            "effort": str(s.get("effort") or "").strip(),
            "assumptions": [str(a).strip() for a in assumptions if a][:3],
            "scores": {
                "novelty": _score(scores.get("novelty")),
                "feasibility": _score(scores.get("feasibility")),
                "impact": _score(scores.get("impact")),
            },
        })
    cleaned = [s for s in cleaned if s["name"] and s["one_liner"]]
    return {
        "idea_sparks": cleaned,
        "idea_note": str(data.get("idea_note") or "").strip(),
    }


def generate_idea_sparks(
    candidates: list[dict],
    briefs: list[dict] | None = None,
) -> dict:
    """
    Turn today's feed signals into actionable project ideas.
    Returns {idea_sparks: [...], idea_note: str}.
    """
    slim = _slim_candidates(candidates, excerpt_limit=900)
    payload: dict[str, Any] = {"candidates": slim}
    if briefs:
        payload["briefs"] = [
            {
                "title": (b.get("title") or "")[:160],
                "url": b.get("url") or "",
                "summary": (b.get("summary") or "")[:280],
                "importance": b.get("importance"),
            }
            for b in briefs[:12]
            if isinstance(b, dict)
        ]

    user = (
        "以下是今日 AI 资讯候选（及可选简报要点）。"
        "请从中提炼面向 AI 项目开发者的 idea sparks：\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    raw = chat(
        [
            {"role": "system", "content": IDEA_SYSTEM},
            {"role": "user", "content": user},
        ],
        temperature=0.55,
        max_tokens=4500,
    )
    data = extract_json(raw)
    if not isinstance(data, dict):
        raise RuntimeError("Idea sparks response is not a JSON object")
    return _normalize_idea_sparks(data)


def generate_digest_from_candidates(candidates: list[dict]) -> dict:
    """
    candidates: [{title, url, source, excerpt, published?}, ...]
    Produce the daily brief AND the idea sparks in a single LLM call.
    Returns parsed digest dict (always includes idea_sparks when the model
    cooperates; falls back to empty lists on parse failure).
    """
    # Idea sparks benefit from richer excerpts than the brief summary needs.
    slim = _slim_candidates(candidates, excerpt_limit=900)

    user = (
        "以下是今日候选 AI 资讯（JSON）。请一次性生成今日简报与 Idea Sparks：\n"
        + json.dumps(slim, ensure_ascii=False)
    )
    raw = chat(
        [
            {"role": "system", "content": DIGEST_IDEA_SYSTEM},
            {"role": "user", "content": user},
        ],
        temperature=0.45,
        max_tokens=6500,
    )
    data = extract_json(raw)
    if not isinstance(data, dict):
        raise RuntimeError("Digest response is not a JSON object")

    # Normalize digest fields
    data.setdefault("hero_headline", "")
    data.setdefault("daily_overview", "")
    data.setdefault("briefs", [])
    data.setdefault("editor_note", "")
    data.setdefault("keywords", [])

    # Normalize idea sparks (same schema as the standalone generator)
    try:
        ideas = _normalize_idea_sparks(data)
        data["idea_sparks"] = ideas.get("idea_sparks") or []
        data["idea_note"] = ideas.get("idea_note") or ""
    except Exception as e:  # pragma: no cover - defensive
        data["idea_sparks"] = []
        data["idea_note"] = ""
        print(f"[llm] idea sparks skipped: {e}")

    # Attach a url -> {title, source} index so the UI can show real signal
    # links (source name + headline) instead of anonymous "信号 1/2".
    link_index: dict[str, dict] = {}
    for c in candidates:
        u = c.get("url") or c.get("link")
        if u and u not in link_index:
            link_index[u] = {
                "title": (c.get("title") or "").strip(),
                "source": (c.get("source") or c.get("feed_name") or "").strip(),
            }
    if link_index:
        data["link_index"] = link_index

    data["_model"] = get_model()
    return data


ENRICH_SYSTEM = """你是翻译兼摘要助手。对每条英文 AI 资讯给出简洁中文摘要。
只输出 JSON 数组：[{"url":"...","zh_summary":"1-2句中文"}, ...]
不要编造 url，必须与输入一致。不要 markdown。"""


def enrich_zh_summaries(items: list[dict], batch_size: int = 12) -> dict[str, str]:
    """
    items: [{url/link, title, summary/excerpt}, ...]
    Returns {url: zh_summary}.
    """
    result: dict[str, str] = {}
    for i in range(0, len(items), batch_size):
        batch = items[i : i + batch_size]
        slim = []
        for it in batch:
            url = it.get("url") or it.get("link") or ""
            slim.append({
                "url": url,
                "title": (it.get("title") or "")[:180],
                "excerpt": (it.get("excerpt") or it.get("summary") or "")[:350],
            })
        raw = chat(
            [
                {"role": "system", "content": ENRICH_SYSTEM},
                {"role": "user", "content": json.dumps(slim, ensure_ascii=False)},
            ],
            temperature=0.2,
            max_tokens=3000,
        )
        parsed = extract_json(raw)
        if isinstance(parsed, list):
            for row in parsed:
                if isinstance(row, dict) and row.get("url") and row.get("zh_summary"):
                    result[row["url"]] = str(row["zh_summary"]).strip()
    return result
