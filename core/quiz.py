# -*- coding: utf-8 -*-
"""答题模块：本地题库匹配 + 可选 OpenAI 兼容大模型作答。"""
import difflib
import json
import re
import urllib.error
import urllib.request

LETTERS = "ABCDEFGH"

_PUNCT_RE = re.compile(r"[\s\u3000，。、；：？！“”‘’\"'（）()【】\[\]《》<>.,;:?!\-—_/\\|]+")
_NUM_PREFIX_RE = re.compile(r"^\s*(?:第\s*\d+\s*题|\d+\s*[\.、\)．]|[（(]\s*\d+\s*[）)])\s*")


def normalize_text(s: str) -> str:
    s = (s or "").strip()
    s = _NUM_PREFIX_RE.sub("", s)
    s = _PUNCT_RE.sub("", s)
    return s.lower()


def split_question_option(text: str):
    """把一段文本拆成 题干 + 选项（从 A. / A、 / A． 开始的行）。"""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    stem_lines, opt_lines = [], []
    started = False
    for ln in lines:
        if re.match(r"^[A-H]\s*[\.、．:：\)）]\s*\S", ln):
            started = True
        if started:
            opt_lines.append(ln)
        else:
            stem_lines.append(ln)
    opts = []
    for ln in opt_lines:
        m = re.match(r"^([A-H])\s*[\.、．:：\)）]\s*(.*)$", ln)
        if m:
            opts.append((m.group(1), m.group(2).strip()))
        elif opts:
            # 选项换行续写
            opts[-1] = (opts[-1][0], opts[-1][1] + " " + ln)
    return "\n".join(stem_lines).strip(), opts


def load_bank(path) -> list:
    """读取题库，统一为 [(题干, 答案原始值), ...]。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return []

    items = []
    if isinstance(raw, dict):
        if isinstance(raw.get("questions"), list):
            raw_list = raw["questions"]
        else:
            raw_list = []
            for k, v in raw.items():
                if k.startswith("_") or not isinstance(k, str):
                    continue
                if isinstance(v, (str, list, int)):
                    raw_list.append({"question": k, "answer": v})
        for it in raw_list:
            if not isinstance(it, dict):
                continue
            q = it.get("question") or it.get("q") or it.get("title") or it.get("stem") or ""
            a = it.get("answer", it.get("a", it.get("answers")))
            if a is None:
                a = it.get("correct")
            if q and a is not None:
                items.append((str(q), a))
    elif isinstance(raw, list):
        for it in raw:
            if not isinstance(it, dict):
                continue
            q = it.get("question") or it.get("q") or it.get("title") or it.get("stem") or ""
            a = it.get("answer", it.get("a", it.get("answers")))
            if a is None:
                a = it.get("correct")
            if q and a is not None:
                items.append((str(q), a))
    return items


def answer_to_indices(answer, options: list) -> list:
    """把答案（字母/字母串/列表/选项文本/序号）映射为选项下标列表。"""
    n = len(options or [])
    if n == 0:
        return []
    opt_texts = [normalize_text(o[1] if isinstance(o, (list, tuple)) else str(o)) for o in options]

    def one(val):
        res = []
        if isinstance(val, bool):
            return res
        if isinstance(val, int):
            # 0 视为下标 0；其余按「第 1~n 个选项」自然序号映射（与用户写 1、2、3 的习惯一致）
            if val == 0:
                res.append(0)
            elif 1 <= val <= n:
                res.append(val - 1)
            return res
        s = str(val).strip()
        if not s:
            return res
        up = s.upper().strip()
        # 纯字母：A / A,C / ACD
        compact = re.sub(r"[\s,，、;/|和及]+", "", up)
        if compact and all(ch in LETTERS[:n] for ch in compact) and re.fullmatch(r"[A-H]+", compact):
            # 若恰好等于某个选项文字（如 "A" 类型），优先当字母
            return sorted({LETTERS.index(ch) for ch in compact})
        # 匹配选项文本
        ns = normalize_text(s)
        for i, t in enumerate(opt_texts):
            if t and (t == ns or (len(ns) >= 2 and (ns in t or t in ns))):
                res.append(i)
        return res

    out = set()
    if isinstance(answer, (list, tuple, set)):
        for v in answer:
            out.update(one(v))
    else:
        out.update(one(answer))
    return sorted(i for i in out if 0 <= i < n)


def match_bank(question: str, options: list, bank: list, threshold: float = 0.86):
    """在题库中匹配题目，返回 (indices, matched_question, score) 或 None。"""
    if not bank:
        return None
    nq = normalize_text(question)
    if not nq:
        return None
    best = None
    for bq, ans in bank:
        nbq = normalize_text(bq)
        if not nbq:
            continue
        score = 0.0
        if nq == nbq:
            score = 1.0
        elif len(nq) >= 6 and len(nbq) >= 6 and (nq in nbq or nbq in nq):
            score = 0.95
        else:
            score = difflib.SequenceMatcher(None, nq, nbq).ratio()
        if score >= threshold and (best is None or score > best[2]):
            idx = answer_to_indices(ans, options)
            if idx:
                best = (idx, bq, score)
    return best


def _endpoint(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1") or re.search(r"/v\d+$", base):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


def ask_ai(settings: dict, question: str, qtype: str, options: list, timeout: float = 45.0):
    """调用 OpenAI 兼容接口作答，返回选项下标列表；失败抛 RuntimeError。"""
    base_url = (settings.get("ai_base_url") or "").strip()
    api_key = (settings.get("ai_api_key") or "").strip()
    model = (settings.get("ai_model") or "").strip()
    if not base_url or not api_key or not model:
        raise RuntimeError("未配置完整的 AI 接口（Base URL / API Key / 模型名）")
    url = _endpoint(base_url)
    opt_text = "\n".join(f"{LETTERS[i]}. {o[1]}" for i, o in enumerate(options))
    qtype_cn = "多选题" if qtype == "checkbox" else "单选题"
    payload = {
        "model": model,
        "temperature": 0,
        "messages": [
            {
                "role": "system",
                "content": "你是严谨的考试答题助手。请根据题目和选项作答，只输出 JSON，"
                           "格式为 {\"answer\": [\"A\"]}。多选题请给出全部正确选项字母。不要输出解释。",
            },
            {
                "role": "user",
                "content": f"题型：{qtype_cn}\n题目：{question}\n选项：\n{opt_text}\n请输出答案 JSON：",
            },
        ],
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        raise RuntimeError(f"AI 接口返回 HTTP {e.code}：{detail or e.reason}")
    except Exception as e:
        raise RuntimeError(f"AI 接口请求失败：{e}")

    try:
        content = body["choices"][0]["message"]["content"]
    except Exception:
        raise RuntimeError("AI 接口返回格式异常")
    if isinstance(content, list):
        content = "".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
    content = re.sub(r"<think>.*?</think>", "", str(content), flags=re.S).strip()

    indices = []
    # 优先解析 JSON
    m = re.search(r"\{.*\}", content, flags=re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            ans = obj.get("answer", obj.get("answers", obj.get("答案")))
            if isinstance(ans, str):
                ans = [ans]
            if isinstance(ans, list):
                indices = answer_to_indices(ans, options)
        except Exception:
            pass
    if not indices:
        letters = re.findall(r"(?<![A-Za-z])[A-H](?![A-Za-z])", content.upper())
        idx = sorted({LETTERS.index(c) for c in letters if LETTERS.index(c) < len(options)})
        if idx:
            indices = idx
    if not indices:
        raise RuntimeError(f"无法解析 AI 答案：{content[:120]}")
    return indices
