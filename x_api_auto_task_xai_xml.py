# -*- coding: utf-8 -*-
"""
x_api_auto_task_xai_xml.py  v17.0 (语义反重复 + type 枚举 + 硬数据校验)
Architecture: SocialData (x_source.py) -> PPLX/Tavily -> xAI SDK (Reasoning) + Memory Bank

v17.0 变更（基于 v16 两个月 60 天回测的 7 项新改进）:
[继承] v16 反重复护栏 / 新鲜度衰减 / 冷门兜底 / 硬数据兜底 / 中国专项 / TOP_PICKS 去重 / 记忆库扩容 / 日 diff
[新增 v17]
1. 🆕 语义级反重复护栏：注入 "TITLE + NARRATIVE 前 40 字" 指纹（解决 Agent 通用词护栏失效）
2. 🆕 THEME type 强制枚举 {new, shift, advance, milestone}，parser 白名单校验，非法值降级 shift
3. 🆕 硬数据"含具体金额"二次校验：正则抓 $X.YB / XX 亿元，_is_data_thin 阈值 200→400
4. 🆕 Musk 类账号"按推文内容"衰减：只有 AI 无关的推文才对 WHALE 权重打折
5. 🆕 记忆库 60 天轮转清理：整个账号最后一条 <60 天前就整体移除
6. 🆕 视觉升级：叙事转向/新叙事观察 标红加粗；推文正文加粗+默认色
7. 🆕 hr_manager v4 独立部署：淘汰-晋升解耦 + 45 天僵尸自动淡出
"""

import os
import re
import json
import time
import math
import base64
import random
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from requests.exceptions import ConnectionError, Timeout

import x_source   # v18.1: 推特数据源封装层（SocialData）

# 🚨 引入官方 xAI SDK
from xai_sdk import Client
from xai_sdk.chat import user, system

TEST_MODE = os.getenv("TEST_MODE_ENV", "false").lower() == "true"
XAI_MODEL = os.getenv("XAI_MODEL") or "grok-4.7"   # v18.5：默认升级到 4.7（12-26 测试：引用全部可核实，但单次约 5 分钟）
XAI_FALLBACK_MODEL = os.getenv("XAI_FALLBACK_MODEL") or "grok-4.20-0309-reasoning"   # 主模型超时/报错时最后一次重试用它
XAI_TIMEOUT_SEC = int(os.getenv("XAI_TIMEOUT_SEC", "660"))   # 单次请求最长等待 11 分钟（12-26 测试单次 348 秒，正式数据量更大）   # v18: 模型名可由 Secret/Env 覆盖，换模型不用改代码
RUN_ERRORS = []   # v18: 收集上游报错，失败时一并推送告警

def _alert(text: str):
    """v18.2：告警只发管理员专用飞书机器人（FEISHU_ADMIN_WEBHOOK），不再进读者群。
    未配置时只打印到日志；运行失败时 GitHub 仍会按账号通知设置发邮件。"""
    url = os.getenv("FEISHU_ADMIN_WEBHOOK", "")
    if not url:
        print("ℹ️ 未配置 FEISHU_ADMIN_WEBHOOK，告警仅写入日志", flush=True)
        return
    try: requests.post(url, json={"msg_type": "text", "content": {"text": text[:3000]}}, timeout=15)
    except Exception: pass

def warn_only(msg: str):
    detail = "\n".join(RUN_ERRORS[-8:])
    text = f"⚠️ 昨晚硅谷在聊啥 运行告警\n{msg}\n\n最近报错:\n{detail or '(无)'}"
    print(text, flush=True)
    _alert(text)

def fail_loudly(msg: str):
    """v18: 失败必须"响"——推飞书告警 + 非 0 退出，让 GitHub Actions 标红并发邮件。
    旧版所有失败都是 print + return，Actions 永远显示绿色，这正是断供一个多月没人发现的原因。"""
    detail = "\n".join(RUN_ERRORS[-8:])
    text = f"🚨 昨晚硅谷在聊啥 运行失败\n{msg}\n\n最近报错:\n{detail or '(无)'}"
    print(text, flush=True)
    _alert(text)
    sys.exit(1)

# ── 环境变量配置 ──────────────────────────────
SF_API_KEY          = os.getenv("SF_API_KEY", "")
XAI_API_KEY         = os.getenv("XAI_API_KEY", "")
IMGBB_API_KEY       = os.getenv("IMGBB_API_KEY", "")

PPLX_API_KEY        = os.getenv("PPLX_API_KEY", "")

TAVILY_KEYS = []
for suffix in ["", "_2", "_3", "_4", "_5"]:
    tk = os.getenv(f"TAVILY_API_KEY{suffix}")
    if tk and tk.strip(): TAVILY_KEYS.append(tk.strip())

def get_random_tavily_key():
    if not TAVILY_KEYS: return ""
    return random.choice(TAVILY_KEYS)

def D(b64_str):
    return base64.b64decode(b64_str).decode("utf-8")

URL_SF_IMAGE   = D("aHR0cHM6Ly9hcGkuc2lsaWNvbmZsb3cuY24vdjEvaW1hZ2VzL2dlbmVyYXRpb25z")
URL_IMGBB      = D("aHR0cHM6Ly9hcGkuaW1nYmIuY29tLzEvdXBsb2Fk")

# ── 基础配置与时间窗 ──────────────────────────────
NOW_UTC = datetime.now(timezone.utc)
SINCE_24H = NOW_UTC - timedelta(days=1)
SINCE_TS = int(SINCE_24H.timestamp())
SINCE_DATE_STR = SINCE_24H.strftime("%Y-%m-%d")

# 🚨 动态读取外部名单系统
def load_account_list(filename):
    if not os.path.exists(filename): return []
    with open(filename, "r", encoding="utf-8") as f:
        return [line.strip().replace("@", "").lower() for line in f if line.strip() and not line.strip().startswith("#")]

WHALE_ACCOUNTS = load_account_list("whales.txt")
EXPERT_ACCOUNTS = load_account_list("experts.txt")

if TEST_MODE:
    WHALE_ACCOUNTS = WHALE_ACCOUNTS[:2]
    EXPERT_ACCOUNTS = EXPERT_ACCOUNTS[:4]

TARGET_SET = set(WHALE_ACCOUNTS + EXPERT_ACCOUNTS)

# ── v16/v17 近期上下文加载（供反重复护栏 + 新鲜度衰减使用）───────────
def load_recent_tweet_ids(days: int = 3) -> set:
    """v18.6：近 N 天正式日报里已引用过的推文 id（主题原话 + 彩蛋）。用于代码层跨天去重：
    Grok 4.7 在 12-26 两次测试中都无视 prompt 去重规则，把前一天已写过的马斯克 2027 推文又写成主题。"""
    ids = set()
    tz = timezone(timedelta(hours=8))
    today = datetime.now(tz).date()
    for i in range(1, days + 1):
        fp = Path(f"data/{(today - timedelta(days=i)).isoformat()}/daily_report.txt")
        if fp.exists():
            ids.update(re.findall(r'tweet_id\s*=\s*["\']?(\d{6,})', fp.read_text(encoding="utf-8", errors="ignore")))
    # 当天正式存档（测试模式会读到当天已出刊的那份）
    fp = Path(f"data/{today.isoformat()}/daily_report.txt")
    if TEST_MODE and fp.exists():
        ids.update(re.findall(r'tweet_id\s*=\s*["\']?(\d{6,})', fp.read_text(encoding="utf-8", errors="ignore")))
    return ids

def load_recent_themes(days: int = 7) -> list:
    """v17 升级：读过去 N 天 <THEME> 完整结构，返回语义指纹（TITLE + NARRATIVE 前 40 字）。
    用于 Prompt 语义级反重复护栏——单靠关键词已无法拦截 Agent 这种通用词。"""
    out = []
    tz = timezone(timedelta(hours=8))
    base = datetime.now(tz).date()
    for i in range(1, days + 1):
        d = (base - timedelta(days=i)).strftime("%Y-%m-%d")
        fp = Path(f"data/{d}/daily_report.txt")
        if not fp.exists(): continue
        try:
            txt = fp.read_text(encoding="utf-8")
            # 抓每个 <THEME> 块内的 TITLE 与 NARRATIVE
            for tm in re.finditer(r'<THEME[^>]*>(.*?)</THEME>', txt, re.DOTALL):
                body = tm.group(1)
                t_m = re.search(r'<TITLE>(.*?)</TITLE>', body, re.DOTALL)
                n_m = re.search(r'<(?:HOOK|NARRATIVE)>(.*?)</(?:HOOK|NARRATIVE)>', body, re.DOTALL)
                if not t_m: continue
                title = t_m.group(1).strip()
                narr = (n_m.group(1).strip()[:40] + "...") if n_m else ""
                out.append(f"[{d}] {title} — {narr}" if narr else f"[{d}] {title}")
        except Exception as e:
            print(f"⚠️ [load_recent_themes] {d} 读取失败: {e}", flush=True)
    return out

def load_recent_used_authors(days: int = 7) -> dict:
    """读过去 N 天 daily_report.txt 中 account= 引用，统计每位作者被引用次数"""
    from collections import Counter
    counter = Counter()
    tz = timezone(timedelta(hours=8))
    base = datetime.now(tz).date()
    for i in range(1, days + 1):
        d = (base - timedelta(days=i)).strftime("%Y-%m-%d")
        fp = Path(f"data/{d}/daily_report.txt")
        if not fp.exists(): continue
        try:
            txt = fp.read_text(encoding="utf-8")
            for m in re.finditer(r'account=[\'"]([^\'"]+)[\'"]', txt, re.IGNORECASE):
                counter[m.group(1).replace("@", "").strip().lower()] += 1
        except Exception:
            pass
    return dict(counter)

def load_account_stats_safe() -> dict:
    """安全读取 account_stats.json（不存在或损坏时返回空字典）"""
    fp = Path("data/account_stats.json")
    if not fp.exists(): return {}
    try:
        return json.loads(fp.read_text(encoding="utf-8"))
    except Exception:
        return {}

# ── 渠道分发逻辑 ──────────────────────────────
def get_feishu_webhooks() -> list:
    urls = []
    if TEST_MODE:
        # v18.2：测试模式只发管理员机器人，绝不进读者群（原逻辑在测试群未配置时会落到正式群）
        url = os.getenv("FEISHU_ADMIN_WEBHOOK", "")
        return [url] if url else []
    else:
        for suffix in ["", "_1", "_2", "_3"]:
            url = os.getenv(f"FEISHU_WEBHOOK_URL{suffix}", "")
            if url: urls.append(url)
    return urls

def get_wechat_webhooks() -> list:
    if TEST_MODE: return []   # v18.2：测试模式不推公众号
    urls = []
    for key in ["OriCN_WEBHOOK_URL"]:   # v18.2：JIJYUN(403) 与 OriSG(服务器下线) 已于 2026-12-23 停用
        url = os.getenv(key, "")
        if url: urls.append(url)
    return urls

def get_dates() -> tuple:
    tz = timezone(timedelta(hours=8))
    today = datetime.now(tz)
    yesterday = today - timedelta(days=1)
    return today.strftime("%Y-%m-%d"), yesterday.strftime("%Y-%m-%d")


# ==============================================================================
# 🎯 V15.0 对数打分引擎
# ==============================================================================
AI_KEYWORDS = [
    "ai", "llm", "agent", "gpt",   # v18.2：去掉裸词 "model"（会命中 Tesla "Model Y"），改用下面的组合词
    "language model", "foundation model", "frontier model", "open model", "open-weight", "ai model", "release", "inference",
    "open-source", "agi", "claude", "openai", "anthropic", "gemini",
    "reasoning", "transformer", "fine-tune", "rlhf", "mcp", "context window",
    "scaling", "benchmark", "frontier", "safety", "alignment",
    # v18.2 补充：公司 / 产品 / 算力 / 中文词
    "deepseek", "qwen", "kimi", "grok", "mistral", "llama", "codex", "cursor", "copilot",
    "nvidia", "gpu", "chip", "compute", "datacenter", "data center", "token", "prompt",
    "chatbot", "robot", "robotics", "neural network", "deep learning", "machine learning",
    "大模型", "模型", "智能体", "人工智能", "提示词", "算力", "芯片", "开源", "机器人"
]

# v18.1 修复：原来用 `kw in text` 做子串匹配，"ai" 会命中 said / again / maintain，
# 导致几乎所有推文都拿到 +80 的 AI 加分。改为按单词边界匹配。
_AI_KW_RE = re.compile(r'(?<![a-z0-9])(' + '|'.join(re.escape(k) for k in AI_KEYWORDS) + r')(?:s|es)?(?![a-z0-9])')

def is_ai_related(text_lower: str) -> bool:
    return bool(_AI_KW_RE.search(text_lower))

def unify_schema(t):
    author_obj = t.get("author", {})
    if isinstance(author_obj, str):
        author_handle = author_obj
    else:
        author_handle = author_obj.get("userName", "unknown")
    author_handle = author_handle.replace("@", "").strip().lower()

    created_at = t.get("createdAt", t.get("created_at", ""))
    created_ts = 0
    if created_at:
        try:
            created_ts = datetime.fromisoformat(created_at.replace('Z', '+00:00')).timestamp()
        except Exception:
            try:
                created_ts = datetime.strptime(created_at, "%a %b %d %H:%M:%S %z %Y").timestamp()
            except Exception:
                print(f"⚠️ [日期解析失败] 未知时间格式: {created_at}", flush=True)

    return {
        "id": str(t.get("id", t.get("tweet_id", "None"))),
        "text": t.get("text", t.get("full_text", "")),
        "author": author_handle,
        "created_ts": created_ts,
        "likes": int(t.get("likeCount", t.get("favorite_count", 0))),
        "replies": int(t.get("replyCount", t.get("reply_count", 0))),
        "quotes": int(t.get("quoteCount", t.get("quote_count", 0))),
        "deep_replies": []
    }

def score_and_filter(tweets):
    """对数打分 + v16 新鲜度衰减 + 冷门高产账号兜底
    打分公式：
    - 基础：log1p(likes)*10 + log1p(replies)*15 + log1p(quotes)*20
    - 身份：WHALE +200 / EXPERT +50（若近 2 日已被引用 ≥2 次 → 减半）
    - 主题：AI 关键词 +80
    - 兜底：累计 used_in_reports=0 且 total_tweets ≥ 5 的"沉默账号"+60
    - 惩罚：长度<15 字符 -200；@ 超过 5 次 -500
    """
    # v16 新增：加载近期上下文，用于动态调权
    recent_used = load_recent_used_authors(days=7)   # {author: 被引用次数}
    stats_all = load_account_stats_safe()

    unique_tweets = {}
    for t in tweets:
        t_id = t["id"]
        if not t_id or t_id == "None": continue
        if t_id in unique_tweets: continue

        # 对数打分：log(1+likes)*10 + log(1+replies)*15 + log(1+quotes)*20
        score = (math.log1p(t["likes"]) * 10
               + math.log1p(t["replies"]) * 15
               + math.log1p(t["quotes"]) * 20)

        text_lower = t["text"].lower()
        author = t["author"]

        # v17 ① 身份加权 + 按推文 AI 相关性的智能衰减
        # 回测发现：v16 的一刀切衰减把 Musk 6 月直接压到 0% —— 他仍在活跃发推，
        # 只是主题偏 SpaceX/政治。改为：只有该推文本身"不含 AI 关键词"时才对已高频账号衰减
        text_ai_relevant = is_ai_related(text_lower)

        # v18.2：身份加分只给 AI 相关推文。12-23 首跑发现，马斯克 40 条推文里大量是星舰/特斯拉/表情回复，
        # 靠 +200 身份分挤占了 4 个主题里的 2 个，真正的 AI 热点（Anthropic 风波、芯片法案）反而落选。
        if author in WHALE_ACCOUNTS:
            base_w = 200 if text_ai_relevant else 0
            if text_ai_relevant and recent_used.get(author, 0) >= 2:
                base_w = 150
            score += base_w
        elif author in EXPERT_ACCOUNTS:
            score += 50 if text_ai_relevant else 0
        if not text_ai_relevant:
            score *= 0.4   # 与 AI 无关的推文只作背景，基本进不了前 15

        # AI 关键词加权
        if text_ai_relevant:
            score += 80

        # v16 ② 冷门高产账号兜底加分
        acc_stats = stats_all.get(author, {})
        if (acc_stats.get("used_in_reports", 0) == 0
            and acc_stats.get("total_tweets", 0) >= 5):
            score += 60
            print(f"  🔦 [沉默账号兜底] @{author} 累计 {acc_stats.get('total_tweets')} 条 / 0 引用，+60 强制曝光", flush=True)

        # 质量惩罚
        clean_text = re.sub(r'https?://\S+|@\w+', '', text_lower).strip()
        if len(clean_text) < 15: score -= 200
        if t["text"].count('@') > 5: score -= 500

        t["score"] = max(0, round(score, 1))
        if t["score"] > 0 or t["likes"] > 15: unique_tweets[t_id] = t

    scored_list = sorted(unique_tweets.values(), key=lambda x: x["score"], reverse=True)

    # 每作者上限：whale 5条，expert 3条，其他 1条
    author_counts = {}
    final_capped = []
    for t in scored_list:
        author = t["author"]
        cap = 5 if author in WHALE_ACCOUNTS else (3 if author in EXPERT_ACCOUNTS else 1)
        if author_counts.get(author, 0) < cap:
            final_capped.append(t)
            author_counts[author] = author_counts.get(author, 0) + 1

    return final_capped

# ==============================================================================
# 🧩 宏观数据辅助
# ==============================================================================
def _pplx_query(prompt_text: str) -> str:
    """单次 Perplexity 调用，返回内容字符串（失败返回空串）"""
    if not PPLX_API_KEY: return ""
    try:
        headers = {"Authorization": f"Bearer {PPLX_API_KEY}", "Content-Type": "application/json"}
        payload = {"model": "sonar-pro", "messages": [{"role": "user", "content": prompt_text}], "temperature": 0.1}
        resp = requests.post("https://api.perplexity.ai/chat/completions", headers=headers, json=payload, timeout=60)
        if resp.status_code == 200:
            return resp.json()["choices"][0]["message"]["content"]
        print(f"  ⚠️ [Perplexity 报错] 状态码: {resp.status_code}, 详情: {resp.text}", flush=True)
    except Exception as e:
        print(f"  ⚠️ [Perplexity 异常]: {e}", flush=True)
    return ""

# v17 新增：正则抓"具体金额"，识别 $X.YB / XX 亿(美)元 等
_MONEY_RE = re.compile(
    r'\$\s?\d+(?:\.\d+)?\s?[BMK]?'                                        # $500M / $1.2B
    r'|\d+(?:\.\d+)?\s*(?:亿|万亿|千万|百万)\s*(?:美)?元'                 # 12 亿元 / 3.5 亿美元
    r'|(?:USD|EUR|CNY|RMB)\s?\d+(?:\.\d+)?\s?[BMK]',                     # USD500M
    re.IGNORECASE
)

def has_specific_money(text: str) -> bool:
    """v17: 判定文本里是否含≥1 个可识别的具体货币金额（融资/估值/并购必备）"""
    return bool(_MONEY_RE.search(text or ""))

def _is_data_thin(text: str) -> bool:
    """v17 升级：三重判定
    1) 文本 < 400 字（原 200 太宽松易被"看似有内容但没金额"的返回蒙混过关）
    2) 显式空窗措辞（无具体披露 / no major 等）
    3) 全文找不到任何具体金额（融资/并购题材必须要有金额，否则视为空窗）
    """
    if not text or len(text) < 400: return True
    fingerprints = ["无具体", "无具体披露", "未披露", "无权威", "暂无", "no specific", "no major", "not disclosed"]
    if any(fp in text.lower() if fp.startswith("no") else fp in text for fp in fingerprints):
        return True
    if not has_specific_money(text):
        print("  🔎 [_is_data_thin] 文本无具体金额，判定为空窗", flush=True)
        return True
    return False

def fetch_macro_with_perplexity() -> str:
    """v16: 24h 命中空 → 自动降级到 72h 硬数据兜底"""
    if not PPLX_API_KEY: return ""
    print("\n🕵️ [Perplexity] 24h 硬数据查询...", flush=True)
    primary_prompt = """你是顶级 AI 行业分析师。请仅检索过去 24 小时内 AI 行业的【硬核客观数据】。只抓取：1. 具体的 AI 融资与并购案，每条必须给出：公司名、一句话主营业务、轮次、金额（美元）、领投方、投后估值（如披露）。2. GitHub上刚发布的AI开源项目或硬件（带 stars / 模型尺寸）。绝对禁止将Perplexity作为来源。如确实无数据请明确回答"24 小时内无具体融资披露"。"""
    primary = _pplx_query(primary_prompt)
    print(f"  ✅ Perplexity 24h 收集完毕 ({len(primary)} 字)", flush=True)

    if _is_data_thin(primary):
        print("  ⚠️ [硬数据空窗] 24h 数据不足，降级到 72h 兜底查询...", flush=True)
        fallback_prompt = """你是顶级 AI 行业分析师。过去 24 小时没有重大事件。请改为列出【过去 72 小时】影响最大的 3-5 起 AI 融资/并购，必须每条都给出：公司名、一句话主营业务、轮次、美元金额、领投方、投后估值（如披露）。如仍无，则列举过去一周 GitHub 趋势 AI 项目（含 stars 数）。绝对禁止把 Perplexity 作为来源。"""
        fb = _pplx_query(fallback_prompt)
        if fb:
            primary = (primary + "\n\n### [72h 兜底]\n" + fb) if primary else fb
            print(f"  ✅ 72h 兜底收集完毕 ({len(fb)} 字)", flush=True)
    return primary

def fetch_china_ai_with_perplexity() -> str:
    """v16 新增：中国 AI 公司专项查询，解决"中国视角"空话问题"""
    if not PPLX_API_KEY: return ""
    print("\n🐉 [Perplexity] 中国 AI 专项查询...", flush=True)
    prompt = """你是顶级 AI 行业分析师。请仅检索过去 48 小时内【中国 AI 公司】的【具体硬数据】，必须覆盖以下任意公司：DeepSeek、Kimi (月之暗面)、智谱 GLM、Qwen (通义)、字节豆包、腾讯混元、百度文心、商汤、Minimax、阶跃星辰、无问芯穹、面壁智能。
对每条数据，给出：1) 公司名 2) 事件类型（融资 / 开源发布 / 产品更新 / 监管 / Benchmark） 3) 具体数字（金额 / 参数 / 速度 / 价格）。如有海外大佬对中国 AI 的具体评价，也列出。
严禁泛泛而谈，无具体数据宁可不写。绝对禁止把 Perplexity 作为来源。"""
    text = _pplx_query(prompt)
    if text:
        print(f"  ✅ 中国 AI 专项收集完毕 ({len(text)} 字)", flush=True)
    return f"\n### [Perplexity 中国 AI 专项]\n{text}" if text else ""

def fetch_global_news_with_tavily() -> str:
    if not TAVILY_KEYS: return ""
    print(f"\n🌍 [Tavily] 扫描全网 AI 热点...", flush=True)
    try:
        url = "https://api.tavily.com/search"
        headers = {"Content-Type": "application/json"}
        payload = {"api_key": get_random_tavily_key(), "query": "AI startup funding, mergers and acquisitions, new AI hardware releases, and trending open-source AI GitHub projects globally in the last 24 hours", "search_depth": "advanced", "topic": "news", "days": 1, "include_answer": True}
        resp = requests.post(url, json=payload, headers=headers, timeout=45)

        if resp.status_code == 200:
            data = resp.json()
            print("  ✅ Tavily 扫描完毕。", flush=True)
            return f"### [Tavily 全网客观数据]\n" + data.get("answer", "")
        else:
            print(f"  ⚠️ [Tavily 报错] 状态码: {resp.status_code}, 详情: {resp.text}", flush=True)
    except Exception as e:
        print(f"  ⚠️ [Tavily 异常] 网络断开或超时: {e}", flush=True)
    return ""

# ==============================================================================
# 🧠 动态记忆库模块 (Memory Bank)
# ==============================================================================
MEMORY_FILE = Path("data/character_memory.json")

def load_memory():
    if MEMORY_FILE.exists():
        try:
            with open(MEMORY_FILE, 'r', encoding='utf-8') as f: return json.load(f)
        except: pass
    return {}

def save_memory(memory_data):
    MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(MEMORY_FILE, 'w', encoding='utf-8') as f:
        json.dump(memory_data, f, ensure_ascii=False, indent=2)

def update_character_memory(parsed_data, today_str):
    if TEST_MODE:
        print("🧪 [测试模式] 跳过记忆库更新", flush=True); return
    memory = load_memory()
    count = 0
    for theme in parsed_data.get('themes', []):
        for tweet in theme.get('tweets', []):
            acc = tweet.get('account', '').lower().replace('@', '')
            content = tweet.get('content', '')
            if not acc or not content: continue

            if acc not in memory: memory[acc] = []
            # 去重：只比较内容部分（去掉日期前缀），防止同一条推文因日期不同被反复存入
            existing_contents = set()
            for e in memory[acc]:
                if isinstance(e, str) and "]: " in e:
                    existing_contents.add(e.split("]: ", 1)[1].strip()[:80])
                elif isinstance(e, dict):
                    existing_contents.add(e.get("content", "")[:80])
            if content.strip()[:80] not in existing_contents:
                new_entry = f"[{today_str}]: {content}"
                memory[acc].append(new_entry)
                # v16: 5 → 12 条，覆盖约 1 个月窗口，支持更深度的"叙事演变"判断
                memory[acc] = memory[acc][-12:]
                count += 1
    # v17 新增：60 天轮转清理——某个账号最新一条记忆距今 > 60 天 → 整个条目移除
    # 回测发现 5 月 v16 部署 34 天后仍有 21% 账号是"死记忆"，文件在膨胀
    try:
        tz = timezone(timedelta(hours=8))
        cutoff = (datetime.now(tz) - timedelta(days=60)).strftime("%Y-%m-%d")
        purged = []
        for acc in list(memory.keys()):
            dates = []
            for e in memory[acc]:
                if isinstance(e, str):
                    m = re.match(r'\[(\d{4}-\d{2}-\d{2})\]', e)
                    if m: dates.append(m.group(1))
                elif isinstance(e, dict) and e.get("date"):
                    dates.append(e["date"])
            if dates and max(dates) < cutoff:
                purged.append(acc)
                del memory[acc]
        if purged:
            print(f"[Memory 清理] 🗑️  已移除 {len(purged)} 个 60 天沉默账号: {', '.join('@'+p for p in purged[:5])}{'...' if len(purged)>5 else ''}", flush=True)
            count += 1  # 触发保存
    except Exception as e:
        print(f"⚠️ [Memory 清理异常] {e}", flush=True)

    if count > 0:
        save_memory(memory)
        print(f"\n[Memory] 🧠 已更新 {count} 条历史记忆存入账本。", flush=True)

# ==============================================================================
# 🚀 xAI 大模型调用与 XML 提示词
# ==============================================================================
def _build_xml_prompt(combined_jsonl: str, today_str: str, macro_info: str,
                     tavily_info: str, memory_context: str,
                     recent_themes_str: str = "") -> str:
    return f"""
你是一位懂 AI 一级市场、也很会讲故事的科技专栏作者。
你的任务是基于提供的【一手推特数据】、外部宏观新闻及大佬历史记忆，挑出昨晚硅谷最值得聊的 3-5 件事，用通俗、有趣、不重复的方式讲清楚。

【封面图生成指令】：
你必须为 <COVER> 标签生成一个高度定制化的 prompt 属性：
1. 严禁千篇一律地使用"赛博朋克、霓虹、紫色"！
2. 构图原则：必须紧扣你为本次日报拟定的"爆款标题"。
   - 若标题涉及【硬件/机器人】：风格应为"超写实工业设计感 (Industrial Design, 8K, cinematic lighting)"。
   - 若标题涉及【模型开源/软件突破】：风格应为"科技极简或数据流艺术 (Minimalism, data visualization, neural nodes)"。
   - 若标题涉及【行业并购/商业策略】：风格应为"宏大的未来感建筑或战棋推演感 (Grand architectural metaphors, strategic map)"。
3. 提示词要求：100字左右的纯英文，包含具体的构图、材质、光影细节。

【读者是谁】
聪明、忙、但不刷推特的投资人/产品人。早上通勤 3 分钟读完，读完能在饭桌上跟人聊两句。
你的角色：一个懂行、会讲故事的朋友，在给他转述"昨晚硅谷在吵什么"。不是写研报，不是写公文。

【写作风格】(决定读者愿不愿意读完)
1. 说人话：专业术语第一次出现时，顺手用半句大白话解释（格式如"<术语>——简单说就是<一句大白话>"）。
2. 禁用套话：TITLE / HOOK / TAKE 里禁止出现"范式""叙事""赋能""杠杆""底层逻辑""闭环""生态位""深度推进""行业新共识是""大佬们仍在激烈争论"。
3. 允许有态度、有梗：每个主题最多一个类比或一句轻吐槽，但事实必须准确，不夸大、不编造。
4. 标题像朋友圈标题，不像论文标题：用一句大白话点出"变了什么"，不要堆英文术语。（注意：本 prompt 里的任何示例都只是格式示意，严禁把示例里的词句写进正文。）
5. 短句优先，一句话只讲一件事。
6. 语气：像懂行的朋友聊天，先讲清这件事"有意思在哪、跟普通人有什么关系"，再提一句疑点；质疑最多一句，不要写成审计报告或逐条挑刺，不要一句话只有三五个字的电报体。
6b. 口语但不油腻：禁止"哥们儿""家人们""绝绝子"这类称呼和网络梗；像懂行的同事，不像主播。
7. 只写 AI：THEME 必须与 AI 直接相关（模型、算力、AI 产品、AI 政策、AI 公司）。火箭、汽车、脑机接口等非 AI 新闻即使很热也不写成 THEME，最多放进 TOP_PICKS。
8. 读者看不到"历史记忆"这个东西：正文严禁出现"历史记忆""记忆里""记忆中"等字样。
9. 与过去对比是可选项，不是必选项：只有当下方记忆里有带日期的原话、且与今天的事直接相关时才写，必须写出具体日期（如"12 月 3 日他还说…"）；严禁"上个月/之前/前几天/上周"这类模糊时间，严禁凭印象概括某人"一直在说"什么。没有可靠依据就不比，TAKE 直接讲影响。

🚨【信息分工铁律】(本期最重要的规则，违反等于任务失败)
每个 THEME 由 HOOK / VOICE / TAKE 三块组成，三块之间严禁出现同一条信息：
- HOOK  = 发生了什么。用你自己的话，1-2 句，≤60 字。只讲事实，不引原话。
- VOICE = 原话里最有味道的那一句（观点、金句、数字、吐槽），**必须翻译成中文**（严禁直接贴英文原文），≤70 字。不要整条翻译，不要重复 HOOK 已经说过的事实。
- TAKE  = 推文里没有的东西：前因后果、和谁有关、跟上周/历史记忆的对比、对普通从业者或投资人意味着什么。≤120 字。严禁复述 HOOK 或 VOICE。
- 自检：遮住 VOICE，HOOK+TAKE 不重复；遮住 HOOK，TAKE 不是在把 VOICE 再说一遍。做不到就删减，宁短勿重。
- DEBATE（可选）：只有当今天的原始推文里【至少两个不同账号】对同一件事观点相反时才写，格式"A 认为…；B 反驳…"，必须点名。只有一方声音就不要写，严禁凭空编造"共识/分歧"。
- WATCH（可选）：一句话、≤40 字，给投资人的具体看点（公司/赛道/指标），没有就不写。

🚨【防重复铁律 A：素材来源】(违反此规则等于任务失败)
- VOICE / TOP_PICKS 引用的推文必须且只能来自下方"X平台一手原始推文"，并原样带上该推文的 tweet_id；严禁引用历史记忆里的旧推文。
- 历史记忆只用于判断"新/转向/推进"，以及在 TAKE 里做对比，绝不能作为引用素材。

🚨【防重复铁律 B：7 日语义去重】
下面是过去 7 天已用主题的【语义指纹】。若今天想写的主题与某指纹在【核心论点 + 结论方向】上高度相似，必须换角度或删掉。关键词碰巧相同不算重复；结论雷同即使措辞不同也算重复。第 1 主题严禁与过去 3 天的第 1 主题重复。
# 近 7 日主题指纹（按日期倒序）:
{recent_themes_str if recent_themes_str else "（无历史数据，首次运行）"}

🚨【跨天去重】
- 同一家公司的同类新闻（如同一产品又做了一个新 demo），3 天内最多当一次 THEME；再出现只能是实质性新进展，且 HOOK 第一句必须说清"这次新在哪"。
- 近 3 天当过 THEME 的事件，不得再进 TOP_PICKS。

🚨【跨板块去重】
- TOP_PICKS 里的推文，tweet_id 不得与任何 THEME 的 VOICE 相同；内容也不能是某个 THEME 已讲过的同一件事。TOP_PICKS 的定位是"没成主题、但单条很有意思"的边角料。
- INVESTMENT_RADAR / RISK_CHINA_VIEW 不得复述 THEME 已讲的事件；如必须提及，一句话带过并写"见上文"。

【输出规模】
- THEME 3-5 个。信号不足宁可 3 个，严禁凑数。
- 每个 THEME 的 VOICE 1-2 条（来自不同账号更好）。
- TOP_PICKS 最多 5 条：必须与 AI 相关；不要选只有链接、表情或"@某人 一句话"的回复；同一作者最多 1 条。宁可少选。
- INVESTMENT_RADAR 0-4 条，宁缺毋滥：只收录素材中有明确金额的 AI 融资或并购；没有金额、没有具体公司名、或只是"某公司面临压力/估值被质疑"这类新闻一律不收。business 写被投/被收购公司的主营业务；素材里没有的信息（如估值）写"未披露"，严禁编造。
- RISK_CHINA_VIEW 1-3 条，"中国 AI 评价"必须出现具体中国公司名和具体数字。

【THEME type 枚举】只能取 new / shift / advance / milestone 之一（严格小写）：
new=今日首次出现的新东西；shift=大佬改口/风向掉头；advance=老话题有了实质进展；milestone=行业分水岭事件。单期至少 1 个 advance 或 milestone。

【输出结构】(必须输出纯净 XML，不要 markdown 代码块)
<REPORT>
  <COVER title="10-20字标题，口语化、有悬念" prompt="[英文生图提示词]" insight="30字以内的一句大白话洞察"/>
  <PULSE>一句话、≤50 字：如果读者今天只看一句，该看什么。像朋友发微信，不像新闻联播。</PULSE>
  <THEMES>
    <THEME type="new" emoji="🌱">
      <TITLE>口语化标题</TITLE>
      <HOOK>发生了什么（自己的话，≤60字）</HOOK>
      <VOICE account="原推作者handle" role="身份" tweet_id="原始数据中的tweet_id">最有味道的那一句原话精译 ❤️ 点赞数</VOICE>
      <TAKE>为什么值得关心：推文里没有的背景/对比/影响（≤120字）</TAKE>
      <DEBATE>（可选）A 认为…；B 反驳…</DEBATE>
      <WATCH>（可选）给投资人的一个具体看点</WATCH>
    </THEME>
  </THEMES>
  <INVESTMENT_RADAR>
    <ITEM company="公司名" business="一句话说清它做什么（≤25字）" deal="轮次 + 金额 + 领投方" valuation="投后估值或未披露">投资逻辑：它押注的是哪个趋势，和今天哪个话题或哪条行业主线有关（≤40字）</ITEM>
  </INVESTMENT_RADAR>
  <RISK_CHINA_VIEW>
    <ITEM category="中国 AI 评价">一句话，带公司名和数字</ITEM>
  </RISK_CHINA_VIEW>
  <TOP_PICKS>
    <TWEET account="..." role="..." tweet_id="...">流畅中文精译（可完整翻译，≤100字）❤️ 点赞数</TWEET>
  </TOP_PICKS>
</REPORT>

# 🧠 本期上榜大佬的近期历史记忆:
{memory_context if memory_context else "无历史记录"}

# 外部宏观背景:
{macro_info}
{tavily_info}

# X平台一手原始推文 (这是你的主要分析素材，请深入挖掘):
{combined_jsonl}

# 日期: {today_str}
"""

def llm_call_xai(combined_jsonl: str, today_str: str, macro_info: str, tavily_info: str,
                memory_context: str, recent_themes_str: str = "") -> str:
    api_key = XAI_API_KEY.strip()
    if not api_key:
        print("❌ [xAI 报错] XAI_API_KEY 为空！", flush=True)
        return ""

    data = combined_jsonl[:100000] if len(combined_jsonl) > 100000 else combined_jsonl
    prompt = _build_xml_prompt(data, today_str, macro_info, tavily_info, memory_context, recent_themes_str)

    model_name = XAI_MODEL
    print(f"\n[xAI] Requesting {model_name} via Official SDK...", flush=True)
    client = Client(api_key=api_key)

    import threading
    for attempt in range(1, 4):
        # v18.5：前两次用主模型，第三次换备用模型，避免主模型整体卡死导致当天断供
        use_model = model_name if attempt < 3 or model_name == XAI_FALLBACK_MODEL else XAI_FALLBACK_MODEL
        if use_model != model_name:
            print(f"[xAI] 第 {attempt} 次改用备用模型 {use_model}", flush=True)
        try:
            chat = client.chat.create(model=use_model)
            chat.append(system("You are a professional analytical bot. You strictly output in XML format as instructed."))
            chat.append(user(prompt))

            t0 = time.time()
            box = {}
            def _run(c=chat):
                try: box["r"] = c.sample().content.strip()
                except Exception as ex: box["e"] = ex
            th = threading.Thread(target=_run, daemon=True)   # daemon：卡死的请求不会拖住进程退出
            th.start(); th.join(XAI_TIMEOUT_SEC)
            if th.is_alive():
                raise TimeoutError(f"{use_model} 超过 {XAI_TIMEOUT_SEC} 秒未返回")
            if "e" in box: raise box["e"]
            result = box["r"]
            print(f"[xAI] 用时 {int(time.time() - t0)} 秒 (model={use_model})", flush=True)

            result = re.sub(r'<think>.*?</think>', '', result, flags=re.DOTALL | re.IGNORECASE).strip()
            result = re.sub(r'^`{3}(?:xml|jsonl|json)?\n', '', result, flags=re.MULTILINE)
            result = re.sub(r'^`{3}\n?', '', result, flags=re.MULTILINE)

            print(f"[xAI] OK Response received ({len(result)} chars)", flush=True)
            return result
        except Exception as e:
            print(f"⚠️ [xAI 异常] Attempt {attempt} failed: {e}", flush=True)
            RUN_ERRORS.append(f"xAI attempt {attempt}: {type(e).__name__}: {str(e)[:300]}")
            time.sleep(2 ** attempt)

    print("❌ [xAI 彻底失败] 所有重试均告失败。", flush=True)
    return ""

# v17 新增：THEME type 白名单
ALLOWED_THEME_TYPES = {"new", "shift", "advance", "milestone"}
# 常见 LLM 自创变体的兼容映射（尽量还原语义，而不是一律 shift）
THEME_TYPE_ALIAS = {
    "deepening": "advance", "advancement": "advance", "depth": "advance",
    "deep": "advance", "deepen": "advance", "progress": "advance",
    "landmark": "milestone", "breakthrough": "milestone",
    "novel": "new", "emerging": "new",
    "pivot": "shift", "turn": "shift", "reversal": "shift",
}

def _attrs(attr_str: str) -> dict:
    """顺序无关地解析 XML 属性（兼容中文引号），避免 account/role/tweet_id 顺序变化导致整条丢失"""
    return {k.lower(): v.strip() for k, v in
            re.findall(r'(\w+)\s*=\s*[\'"\u201c\u201d](.*?)[\'"\u201c\u201d](?=\s+\w+\s*=|\s*$)', attr_str.strip(), re.DOTALL)}

def _tag(body: str, name: str) -> str:
    m = re.search(rf'<{name}>(.*?)</{name}>', body, re.IGNORECASE | re.DOTALL)
    return m.group(1).strip() if m else ""

def _quotes(body: str, tag: str) -> list:
    out = []
    for m in re.finditer(rf'<{tag}(\s[^>]*)>(.*?)</{tag}>', body, re.IGNORECASE | re.DOTALL):
        a = _attrs(m.group(1) or "")
        out.append({"account": a.get("account", "").replace("@", ""), "role": a.get("role", ""),
                    "tweet_id": a.get("tweet_id", ""), "content": m.group(2).strip()})
    return out

def _bigrams(s: str) -> set:
    s = re.sub(r'❤️.*|💬.*|https?://\S+|[\s\W_]+', '', s or "")
    return {s[i:i+2] for i in range(len(s) - 1)}

def _overlap(a: str, b: str) -> float:
    """a 的内容有多少比例已在 b 中出现（字符二元组覆盖率）"""
    A = _bigrams(a)
    return len(A & _bigrams(b)) / len(A) if A else 0.0

# 禁用套话：出现在 DEBATE 里基本等于模型在编"共识/分歧"
_BOILERPLATE = ("行业新共识", "行业已形成共识", "大佬们仍在", "市场一致解读", "最新共识")

_RECENT_IDS: set = set()

def parse_llm_xml(xml_text: str) -> dict:
    data = {"cover": {"title": "", "prompt": "", "insight": ""}, "pulse": "", "themes": [],
            "investment_radar": [], "risk_china_view": [], "top_picks": []}
    if not xml_text: return data

    cm = re.search(r'<COVER(\s[^>]*?)/?>', xml_text, re.IGNORECASE | re.DOTALL)
    if cm:
        a = _attrs(cm.group(1))
        data["cover"] = {"title": a.get("title", ""), "prompt": a.get("prompt", ""), "insight": a.get("insight", "")}
    data["pulse"] = _tag(xml_text, "PULSE")

    for tm in re.finditer(r'<THEME(\s[^>]*)?>(.*?)</THEME>', xml_text, re.IGNORECASE | re.DOTALL):
        a = _attrs(tm.group(1) or "")
        body = tm.group(2)
        raw_type = a.get("type", "shift").lower()
        theme_type = raw_type if raw_type in ALLOWED_THEME_TYPES else THEME_TYPE_ALIAS.get(raw_type, "shift")

        voices = _quotes(body, "VOICE") or _quotes(body, "TWEET")      # 兼容旧格式
        hook = _tag(body, "HOOK") or _tag(body, "NARRATIVE")
        take = _tag(body, "TAKE") or _tag(body, "OUTLOOK")
        debate = _tag(body, "DEBATE")
        watch = _tag(body, "WATCH") or _tag(body, "OPPORTUNITY")

        # ── 代码兜底去重（不完全依赖 prompt）──
        # ① VOICE 内容已被 HOOK 讲过 >60% → 只保留 VOICE、HOOK 退化为空（标题 + 原话 + 解读已够）
        if hook and voices and max(_overlap(v["content"], hook) for v in voices) > 0.6:
            print(f"  ✂️ [去重] '{_tag(body,'TITLE')[:20]}' HOOK 与原话高度重复，已省略 HOOK", flush=True)
            hook = ""
        # ② TAKE 在复述原话/HOOK → 丢弃
        if take and _overlap(take, hook + "".join(v["content"] for v in voices)) > 0.5:
            print(f"  ✂️ [去重] '{_tag(body,'TITLE')[:20]}' TAKE 在复述原文，已省略", flush=True)
            take = ""
        # ③ DEBATE 只有一方声音或是套话 → 丢弃（防编造）
        if debate and (len({v["account"].lower() for v in voices}) < 2 and debate.count("@") < 2
                       or any(b in debate for b in _BOILERPLATE)):
            debate = ""

        # v18.6：代码层跨天去重——主题的原话推文近 3 天已经用过，整条主题丢弃
        if voices and all(v["tweet_id"] and v["tweet_id"] in _RECENT_IDS for v in voices):
            print(f"  ✂️ [跨天去重] 丢弃已写过的主题：{_tag(body, 'TITLE')[:24]}", flush=True)
            continue
        data["themes"].append({"type": theme_type, "emoji": a.get("emoji", "🔥"), "title": _tag(body, "TITLE"),
                               "hook": hook, "tweets": voices, "take": take, "debate": debate, "watch": watch,
                               "narrative": hook})   # narrative 字段保留给 load_recent_themes 等旧逻辑

    def extract_items(tag_name, target_list):
        block = _tag(xml_text, tag_name)
        for item in re.finditer(r'<ITEM(\s[^>]*)>(.*?)</ITEM>', block, re.IGNORECASE | re.DOTALL):
            a = _attrs(item.group(1))
            a.setdefault("category", "")
            a["content"] = item.group(2).strip()
            target_list.append(a)
    extract_items("INVESTMENT_RADAR", data["investment_radar"])
    # v18.6：业务说不清的交易不收（12-26 测试出现"具体业务未披露"的条目）
    data["investment_radar"] = [it for it in data["investment_radar"]
                                if not it.get("company") or "未披露" not in it.get("business", "")]
    extract_items("RISK_CHINA_VIEW", data["risk_china_view"])

    # ④ TOP_PICKS 与 THEME 去重：同 tweet_id 或内容重叠 >50% 的直接剔除；近 3 天用过的推文也剔除
    used_ids = {v["tweet_id"] for th in data["themes"] for v in th["tweets"] if v["tweet_id"]} | _RECENT_IDS
    theme_text = " ".join(th["title"] + th["hook"] + th["take"] + "".join(v["content"] for v in th["tweets"])
                          for th in data["themes"])
    for t in _quotes(_tag(xml_text, "TOP_PICKS"), "TWEET"):
        if t["tweet_id"] and t["tweet_id"] in used_ids or _overlap(t["content"], theme_text) > 0.5:
            print(f"  ✂️ [去重] TOP_PICKS 剔除与主题重复的 @{t['account']}", flush=True)
            continue
        # v18.2：代码兜底——同一作者只留 1 条；去掉链接 / 表情占主体、或以 @ 开头的短回复
        body = re.sub(r'https?://\S+|❤️.*|@\w+', '', t["content"]).strip()
        if any(p["account"].lower() == t["account"].lower() for p in data["top_picks"]) or len(body) < 20 or t["content"].lstrip().startswith("@"):
            print(f"  ✂️ [去重] TOP_PICKS 剔除低信息量或同作者重复 @{t['account']}", flush=True)
            continue
        data["top_picks"].append(t)
    data["top_picks"] = data["top_picks"][:5]
    return data

# ==============================================================================
# 🚀 渲染与生图模块
# ==============================================================================
def _deal_lines(it: dict) -> tuple:
    """融资条目 → (标题行, 说明行)。新格式带 company/business/deal/valuation 属性；旧格式退化为纯文本。"""
    if it.get("company"):
        head = f"{it['company']}（{it.get('business', '')}）" if it.get("business") else it["company"]
        facts = " ｜ ".join(x for x in [it.get("deal", ""), f"估值：{it['valuation']}" if it.get("valuation") else ""] if x)
        return head, facts, it.get("content", "")
    return "", "", it.get("content", "")

_TYPE_LABEL = {"new": "🆕 新鲜事", "shift": "🔄 风向变了", "advance": "📈 有进展", "milestone": "🏆 大事件"}

def _feishu_post(url: str, payload: dict) -> bool:
    """飞书 webhook 出错时 HTTP 仍返回 200，必须看 body 的 code（如 19021 签名/19024 关键词/9499 体积）"""
    try:
        resp = requests.post(url, json=payload, timeout=20)
        body = {}
        try: body = resp.json()
        except Exception: pass
        code = body.get("code", body.get("StatusCode", 0))
        if resp.status_code == 200 and code in (0, None):
            return True
        print(f"❌ [飞书推送失败] HTTP {resp.status_code}, body={resp.text[:300]}", flush=True)
    except Exception as e:
        print(f"❌ [飞书网络异常] {e}", flush=True)
    return False

def render_feishu_card(parsed_data: dict, today_str: str) -> bool:
    webhooks = get_feishu_webhooks()
    if not webhooks: return True
    if not parsed_data.get("pulse") and not parsed_data.get("themes"):
        print("❌ [飞书] 报告解析为空，未推送", flush=True)
        return False
    el = [{"tag": "markdown", "content": f"**☕ 一句话版本**\n{parsed_data['pulse']}"}, {"tag": "hr"}]

    for idx, th in enumerate(parsed_data["themes"]):
        # v18.2 版式：类型标签单独一行；引用 = 🗣️ 人名一行 + 原话另起一行（飞书卡片不支持 > 引用块）
        md = f"**{th['emoji']} {th['title']}**\n<font color='grey'>{_TYPE_LABEL.get(th['type'], '')}</font>\n"
        if th.get("hook"): md += f"{th['hook']}\n"
        for t in th["tweets"]:
            md += f"\n🗣️ **@{t['account']}** | {t['role']}\n**“{t['content']}”**\n"
        if th.get("take"): md += f"\n<font color='blue'>**💡 怎么看：**</font>{th['take']}\n"
        if th.get("debate"): md += f"<font color='orange'>**🥊 有人不同意：**</font>{th['debate']}\n"
        if th.get("watch"): md += f"<font color='green'>**👀 投资看点：**</font>{th['watch']}\n"
        el.append({"tag": "markdown", "content": md.strip()})
        el.append({"tag": "hr"})

    def add_list(title, items):
        if not items: return
        el.append({"tag": "markdown", "content": f"**{title}**\n" + "\n".join(
            f"· **{i['category']}**：{i['content']}" if i.get("category") else f"· {i['content']}" for i in items)})
        el.append({"tag": "hr"})
    if parsed_data["investment_radar"]:
        lines = []
        for it in parsed_data["investment_radar"]:
            head, facts, logic = _deal_lines(it)
            if head:
                lines.append(f"· **{head}**" + (f"\n  {facts}" if facts else "") + (f"\n  <font color='grey'>{logic}</font>" if logic else ""))
            else:
                lines.append(f"· {logic}")
        el.append({"tag": "markdown", "content": "**💰 钱往哪儿流**\n" + "\n".join(lines)})
        el.append({"tag": "hr"})
    add_list("🌏 中国视角", parsed_data["risk_china_view"])

    if parsed_data["top_picks"]:
        el.append({"tag": "markdown", "content": "**📣 彩蛋：还有这些有意思的**\n" + "\n".join(
            f"\n🗣️ **@{t['account']}** | {t['role']}\n“{t['content']}”" for t in parsed_data["top_picks"])})

    payload = {"msg_type": "interactive", "card": {
        "config": {"wide_screen_mode": True, "enable_forward": True},
        "header": {"title": {"content": f"昨晚硅谷在聊啥 | {today_str}", "tag": "plain_text"}, "template": "blue"},
        "elements": el + [{"tag": "note", "elements": [{"tag": "plain_text", "content": "Powered by SocialData + xAI | v18.6"}]}]}}
    ok = True
    for url in webhooks:
        ok = _feishu_post(url, payload) and ok
    return ok

def render_wechat_html(parsed_data: dict, cover_url: str = "") -> str:
    h = []
    if cover_url: h.append(f'<p style="text-align:center;margin:0 0 16px 0;"><img src="{cover_url}" style="max-width:100%;border-radius:8px;" /></p>')
    def h3(t): return f'<h3 style="margin:28px 0 12px 0;font-size:18px;border-left:4px solid #4A90E2;padding-left:10px;color:#2c3e50;">{t}</h3>'
    def quote(acc, role, c): return (f'<p style="margin:12px 0 4px 0;font-size:14px;font-weight:bold;color:#2c3e50;">🗣️ @{acc} '
                                     f'<span style="color:#94a3b8;font-weight:normal;">| {role}</span></p>'
                                     f'<div style="background:#f8f9fa;border-left:3px solid #8c98a4;padding:8px 12px;margin:0 0 10px 0;'
                                     f'font-size:15px;line-height:1.7;color:#444;">“{c}”</div>')
    def para(label, color, c): return (f'<p style="margin:8px 0;font-size:15px;line-height:1.75;color:#333;">'
                                       f'<strong style="color:{color};">{label}</strong>{c}</p>')

    h.append(f'<p style="background:#fffbea;padding:12px 14px;border-radius:6px;font-size:16px;line-height:1.7;margin:0 0 8px 0;">☕ <b>一句话版本：</b>{parsed_data.get("pulse","")}</p>')
    for i, th in enumerate(parsed_data["themes"]):
        h.append(h3(f'{th["emoji"]} {th["title"]}'))
        h.append(f'<p style="margin:0 0 6px 0;font-size:12px;color:#94a3b8;">{_TYPE_LABEL.get(th["type"], "")}</p>')
        if th.get("hook"): h.append(f'<p style="margin:6px 0;font-size:16px;line-height:1.75;color:#1e293b;">{th["hook"]}</p>')
        for t in th["tweets"]: h.append(quote(t["account"], t["role"], t["content"]))
        if th.get("take"): h.append(para("💡 怎么看：", "#2563eb", th["take"]))
        if th.get("debate"): h.append(para("🥊 有人不同意：", "#ea580c", th["debate"]))
        if th.get("watch"): h.append(para("👀 投资看点：", "#16a34a", th["watch"]))

    if parsed_data["investment_radar"]:
        h.append(h3("💰 钱往哪儿流"))
        for it in parsed_data["investment_radar"]:
            head, facts, logic = _deal_lines(it)
            if head:
                h.append(f'<p style="margin:10px 0 2px 0;font-size:15px;line-height:1.7;"><strong style="color:#2c3e50;">{head}</strong></p>')
                if facts: h.append(f'<p style="margin:0;font-size:14px;color:#475569;">{facts}</p>')
                if logic: h.append(f'<p style="margin:2px 0 8px 0;font-size:14px;color:#94a3b8;">{logic}</p>')
            else:
                h.append(para("· ", "#2c3e50", logic))
    if parsed_data["risk_china_view"]:
        h.append(h3("🌏 中国视角"))
        for it in parsed_data["risk_china_view"]:
            h.append(para(f'· {it["category"]}：' if it.get("category") else "· ", "#2c3e50", it["content"]))
    if parsed_data["top_picks"]:
        h.append(h3("📣 彩蛋：还有这些有意思的"))
        for t in parsed_data["top_picks"]: h.append(quote(t["account"], t["role"], t["content"]))
    return "".join(h)

def generate_cover_image(prompt):
    if not SF_API_KEY or not prompt:
        return ""
    try:
        resp = requests.post(URL_SF_IMAGE, headers={"Authorization": f"Bearer {SF_API_KEY}", "Content-Type": "application/json"}, json={"model": "Kwai-Kolors/Kolors", "prompt": prompt, "image_size": "1024x1024"}, timeout=60)
        if resp.status_code == 200:
            print("  🎨 硅基流动生图成功！", flush=True)
            return resp.json().get("images", [{}])[0].get("url") or resp.json().get("data", [{}])[0].get("url")
        else:
            print(f"  ⚠️ [SiliconFlow 生图报错] 状态码: {resp.status_code}, 详情: {resp.text}", flush=True)
            RUN_ERRORS.append(f"封面生图失败 HTTP {resp.status_code}: {resp.text[:150]}")
    except Exception as e:
        print(f"  ⚠️ [SiliconFlow 网络异常] 生图请求断开: {e}", flush=True)
    return ""

def upload_to_imgbb_via_url(sf_url):
    if not IMGBB_API_KEY or not sf_url: return sf_url
    try:
        img_b64 = base64.b64encode(requests.get(sf_url, timeout=30).content).decode("utf-8")
        resp = requests.post(URL_IMGBB, data={"key": IMGBB_API_KEY, "image": img_b64}, timeout=45)
        if resp.status_code == 200:
            return resp.json()["data"]["url"]
        else:
            print(f"  ⚠️ [ImgBB 报错] 图床上传失败: {resp.text}", flush=True)
    except Exception as e:
        print(f"  ⚠️ [ImgBB 异常] 上传断开: {e}", flush=True)
    return sf_url

def push_to_wechat(html_content, title, cover_url="") -> bool:
    webhooks = get_wechat_webhooks()
    if not webhooks: return True
    ok = True
    payload = {"title": title, "author": "Prinski", "html_content": html_content, "cover_jpg": cover_url}
    for url in webhooks:
        try:
            resp = requests.post(url, json=payload, timeout=30)
            if resp.status_code == 200:
                print(f"  ✅ [微信推送成功] Sent to {url.split('//')[-1][:15]}...", flush=True)
            else:
                print(f"  ⚠️ [微信 Webhook 报错] 状态码 {resp.status_code}, 详情: {resp.text}", flush=True)
                RUN_ERRORS.append(f"WeChat HTTP {resp.status_code}: {resp.text[:200]}"); ok = False
        except Exception as e:
            print(f"  ⚠️ [微信推送异常] 网络断开: {e}", flush=True)
            RUN_ERRORS.append(f"WeChat 异常: {e}"); ok = False
    return ok

def archive_dir(today_str: str) -> Path:
    """v18.2：测试模式写到 data/_test/<日期>，绝不覆盖正式存档（12-23 测试跑覆盖了当天正式存档）"""
    return Path(f"data/_test/{today_str}") if TEST_MODE else Path(f"data/{today_str}")

def save_daily_data(today_str: str, post_objects: list, report_text: str):
    data_dir = archive_dir(today_str)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "combined.txt").write_text("\n".join(json.dumps(obj, ensure_ascii=False) for obj in post_objects), encoding="utf-8")
    if report_text: (data_dir / "daily_report.txt").write_text(report_text, encoding="utf-8")

def generate_daily_diff(today_str: str, parsed_data: dict) -> str:
    """v16 新增：今日 vs 昨日 TITLE diff，方便运营快速判断叙事是否真在演化"""
    today_titles = [t.get("title", "").strip() for t in parsed_data.get("themes", []) if t.get("title")]
    if not today_titles: return ""

    tz = timezone(timedelta(hours=8))
    yesterday = (datetime.strptime(today_str, "%Y-%m-%d").replace(tzinfo=tz) - timedelta(days=1)).strftime("%Y-%m-%d")
    yfp = Path(f"data/{yesterday}/daily_report.txt")
    if not yfp.exists():
        return f"\n📊 [Daily Diff] 昨日({yesterday})无报告，跳过 diff。\n"

    y_titles = [m.group(1).strip() for m in re.finditer(r'<TITLE>(.*?)</TITLE>', yfp.read_text(encoding="utf-8"))]

    # 简单关键词重叠判定：共享 ≥2 个 2+字中文 token 视为"延续"
    def tokens(s):
        s = re.sub(r'[、，。：；！？\s\-:,；]+', ' ', s)
        return set(re.findall(r'[A-Za-z]{2,}|[一-鿿]{2,4}', s))

    new_t, continued_t = [], []
    for tt in today_titles:
        is_continued = False
        for yt in y_titles:
            shared = tokens(tt) & tokens(yt)
            if len(shared) >= 2:
                continued_t.append((tt, yt, shared))
                is_continued = True
                break
        if not is_continued:
            new_t.append(tt)

    dropped_t = []
    today_tokens_union = set().union(*[tokens(t) for t in today_titles]) if today_titles else set()
    for yt in y_titles:
        if len(tokens(yt) & today_tokens_union) < 2:
            dropped_t.append(yt)

    lines = ["\n📊 [Daily Diff] 今日 vs 昨日叙事演化"]
    lines.append(f"  ✨ 新出现({len(new_t)}): " + " | ".join(new_t) if new_t else "  ✨ 新出现: 无")
    lines.append(f"  🔁 延续({len(continued_t)}): " + " | ".join(f"{ct[0]} ← {ct[1]}" for ct in continued_t) if continued_t else "  🔁 延续: 无")
    lines.append(f"  💨 消失({len(dropped_t)}): " + " | ".join(dropped_t) if dropped_t else "  💨 消失: 无")
    msg = "\n".join(lines)
    print(msg, flush=True)
    return msg

def update_account_stats(final_feed: list, parsed_data: dict):
    """只统计名单内的账号，杜绝噪音污染"""
    if TEST_MODE:
        print("🧪 [测试模式] 跳过账号统计更新（避免干扰名单维护）", flush=True); return
    stats_file = Path("data/account_stats.json")
    stats = {}
    if stats_file.exists():
        try: stats = json.loads(stats_file.read_text(encoding="utf-8"))
        except: pass

    today_str = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    used_accounts = set()
    for theme in parsed_data.get("themes", []):
        for t in theme.get("tweets", []): used_accounts.add(t.get("account", "").lower())
    for t in parsed_data.get("top_picks", []): used_accounts.add(t.get("account", "").lower())

    for t in final_feed:
        acc = t.get("a", "unknown").lower()
        # 只统计名单内的账号
        if acc not in TARGET_SET: continue
        if acc not in stats: stats[acc] = {"fetched_days": 0, "total_tweets": 0, "used_in_reports": 0, "last_active": ""}
        stats[acc]["total_tweets"] += 1
        stats[acc]["last_active"] = today_str

    for acc in used_accounts:
        acc_clean = acc.replace("@", "")
        if acc_clean in stats: stats[acc_clean]["used_in_reports"] += 1

    stats_file.parent.mkdir(parents=True, exist_ok=True)
    stats_file.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")

# ==============================================================================
# 🔄 推特搜索（v18.1：数据源走 x_source 封装层，当前供应商 SocialData）
# ==============================================================================
def search_with_pagination(query: str, max_pages: int = 3) -> list:
    """搜索 + 翻页；时间窗口已写在 query 的 since_time 里，这里再做一次本地兜底过滤。
    余额不足 / Key 无效会抛 x_source.SourceFatal，由 main() 统一告警。"""
    out = []
    for raw in x_source.search(query, max_pages=max_pages):
        ct = unify_schema(raw)
        if ct["created_ts"] >= SINCE_TS:
            out.append(ct)
    return out

# ==============================================================================
# 🚀 MAIN 入口
# ==============================================================================
def main():
    print("=" * 60, flush=True)
    print(f"昨晚硅谷在聊啥 v18.6 (Grok 4.7 + 跨天去重) | model={XAI_MODEL}", flush=True)
    print(f"Whales: {len(WHALE_ACCOUNTS)} | Experts: {len(EXPERT_ACCOUNTS)} | Total: {len(TARGET_SET)}", flush=True)
    print("=" * 60, flush=True)

    if not x_source.API_KEY or not TARGET_SET:
        fail_loudly("未配置 SOCIALDATA_API_KEY 或 whales/experts 名单为空")

    today_str, _ = get_dates()

    # v18.3：防重复出刊。外部定时器（主）和 GitHub 自带定时（备）都可能触发，
    # 只要今天的正式日报已存档，后到的那次直接退出，不抓取、不付费、不推送。
    if not TEST_MODE and (archive_dir(today_str) / "daily_report.txt").exists():
        print(f"✅ 今日 {today_str} 日报已出刊，本次触发跳过。", flush=True)
        return

    # ---------------------------------------------------------
    # 🎯 步骤 1: 只抓原创推文，带翻页（砍掉回响查询）
    # ---------------------------------------------------------
    print(f"\n🚀 开始抓取 {len(TARGET_SET)} 位核心节点的最新动态...", flush=True)
    all_raw = []
    acc_list = list(TARGET_SET)

    print(f"  🔍 [诊断] SINCE_DATE_STR={SINCE_DATE_STR}, SINCE_TS={SINCE_TS}", flush=True)
    try:
        # Whale 单独抓：最多 3 页（约 60 条），覆盖马斯克这类高产账号
        for whale in WHALE_ACCOUNTS:
            q = f"from:{whale} since_time:{SINCE_TS} -filter:retweets -filter:replies"
            tweets = search_with_pagination(q, max_pages=3)
            all_raw.extend(tweets)
            print(f"  🐳 @{whale}: {len(tweets)} 条", flush=True)

        # Expert 按批次抓（每批 10 人）。v18.1 修复：原来只取 1 页（20 条），
        # 发帖多的人会把同批其他人挤掉；现在翻到底，最多 6 页。
        for i in range(0, len(EXPERT_ACCOUNTS), 10):
            chunk = EXPERT_ACCOUNTS[i:i+10]
            q = "(" + " OR ".join([f"from:{a}" for a in chunk]) + f") since_time:{SINCE_TS} -filter:retweets"
            tweets = search_with_pagination(q, max_pages=6)
            all_raw.extend(tweets)
            authors = len({t["author"] for t in tweets})
            print(f"  📡 批次 {i//10+1}: {len(tweets)} 条 / {authors} 人 ({', '.join(chunk[:3])}...)", flush=True)
    except x_source.SourceFatal as e:
        RUN_ERRORS.append(str(e))
        fail_loudly(f"推特数据源不可用：{e}")
    RUN_ERRORS.extend(x_source.ERRORS)

    if not all_raw:
        fail_loudly("SocialData 未抓到任何推文（常见原因：余额不足 402 / Key 失效 / 查询语法变化）")

    # v18.1: 原始数据落盘，后续步骤失败也能重跑，不必重新付费抓取
    raw_dir = archive_dir(today_str)
    raw_dir.mkdir(parents=True, exist_ok=True)
    (raw_dir / "raw_tweets.jsonl").write_text(
        "\n".join(json.dumps(t, ensure_ascii=False) for t in all_raw), encoding="utf-8")

    print(f"\n📊 原始抓取总计: {len(all_raw)} 条推文", flush=True)
    top_feed = score_and_filter(all_raw)
    tier_1 = top_feed[:15]
    tier_2 = top_feed[15:75]

    # ---------------------------------------------------------
    # 🔍 步骤 2: 只对 Top 5 抓神回复（从15缩减到5）
    # ---------------------------------------------------------
    print(f"\n[深挖] 正在为 Top 5 高分话题抓取神回复...", flush=True)
    for t in tier_1[:5]:
        try:
            replies = sorted([unify_schema(r) for r in x_source.comments(t["id"], limit=20)],
                             key=lambda x: x["likes"], reverse=True)
            t["deep_replies"] = replies[:3]
        except x_source.SourceFatal as e:
            RUN_ERRORS.append(f"抓回复时数据源报错（不影响出刊）：{e}")
            break
    u = x_source.usage()
    print(f"\n💳 [SocialData] 本次计费 {u['items']} 条，约 ${u['usd']}（上限 {u['budget']} 条）", flush=True)

    formatted_feed = []
    for t in tier_1:
        reply_strs = [f"[神回复 @{r['author']}]: {r['text'][:150]} (❤️ {r['likes']})" for r in t["deep_replies"]]
        s_text = t["text"] + ("\n\n" + "\n".join(reply_strs) if reply_strs else "")
        formatted_feed.append({"a": t["author"], "tweet_id": t["id"], "l": t["likes"], "r": t["replies"], "score": t["score"], "t": t["created_ts"], "s": s_text})

    for t in tier_2:
        formatted_feed.append({"a": t["author"], "tweet_id": t["id"], "l": t["likes"], "r": t["replies"], "score": t["score"], "t": t["created_ts"], "s": t["text"]})

    combined_jsonl = "\n".join(json.dumps(obj, ensure_ascii=False) for obj in formatted_feed)

    # ---------------------------------------------------------
    # 🧠 步骤 3: 提取历史记忆并呼叫 Grok
    # ---------------------------------------------------------
    today_accounts = set(t.get("a", "").lower() for t in formatted_feed)
    memory = load_memory()
    memory_context_lines = []
    for acc in today_accounts:
        if acc in memory and memory[acc]:
            entries = [e if isinstance(e, str) else e.get("summary", str(e)) for e in memory[acc]]
            memory_context_lines.append(f"@{acc} 近期观点:\n- " + "\n- ".join(entries))
    memory_context = "\n\n".join(memory_context_lines)

    macro_info = fetch_macro_with_perplexity()
    china_info = fetch_china_ai_with_perplexity()         # v16 新增
    if china_info:
        macro_info = (macro_info + "\n\n" + china_info) if macro_info else china_info
    tavily_info = fetch_global_news_with_tavily()

    # v16 新增：读取近 7 日已用主题，注入 prompt 反重复护栏
    recent_themes_list = load_recent_themes(days=7)
    recent_themes_str = "\n".join(recent_themes_list) if recent_themes_list else ""
    if recent_themes_list:
        print(f"\n🛡️ [反重复护栏] 加载近 7 日 {len(recent_themes_list)} 个历史主题注入 prompt", flush=True)

    if combined_jsonl.strip() or macro_info or tavily_info:
        xml_result = llm_call_xai(combined_jsonl, today_str, macro_info, tavily_info,
                                  memory_context, recent_themes_str)
        if xml_result:
            global _RECENT_IDS
            _RECENT_IDS = load_recent_tweet_ids(3)
            parsed_data = parse_llm_xml(xml_result)

            # v16 新增：今日 vs 昨日 diff
            generate_daily_diff(today_str, parsed_data)

            update_character_memory(parsed_data, today_str)

            cover_url = ""
            if parsed_data["cover"]["prompt"]:
                print(f"\n[生图] 提取到生图提示词: {parsed_data['cover']['prompt'][:50]}...", flush=True)
                sf_url = generate_cover_image(parsed_data["cover"]["prompt"])
                cover_url = upload_to_imgbb_via_url(sf_url) if sf_url else ""
            else:
                print("\n⚠️ [渲染警报] 未能从 Grok 报告中解析出生图 prompt 属性！", flush=True)

            if not parsed_data["themes"]:
                save_daily_data(today_str, formatted_feed, xml_result)
                fail_loudly("Grok 有返回，但解析不出任何 THEME（输出格式漂移），原文已存档到 data/")
            feishu_ok = render_feishu_card(parsed_data, today_str)

            wechat_hooks = get_wechat_webhooks()
            if wechat_hooks:
                html_content = render_wechat_html(parsed_data, cover_url)
                wechat_ok = push_to_wechat(html_content, title=f"{parsed_data['cover']['title'] or '今日核心动态'} | 昨晚硅谷在聊啥", cover_url=cover_url)
            else:
                wechat_ok = True

            save_daily_data(today_str, formatted_feed, xml_result)
            update_account_stats(formatted_feed, parsed_data)

            if not feishu_ok and not wechat_ok:
                fail_loudly("报告已生成并存档，但所有渠道都推送失败")
            elif not (feishu_ok and wechat_ok):
                # v18.2：部分渠道失败只发告警、不标红（12-23 首跑：飞书和 1 个微信号已送达，另 2 个微信 webhook 失效）
                warn_only(f"日报已送达，但部分渠道失败（飞书={'OK' if feishu_ok else '失败'}，微信={'全部 OK' if wechat_ok else '有失败'}）")
            print("\n🎉 V18.6 全链路执行完毕！", flush=True)
        else:
            save_daily_data(today_str, formatted_feed, "")
            update_account_stats(formatted_feed, {})   # 账号活跃度照常记录，避免 HR 误判僵尸
            fail_loudly(f"Grok({XAI_MODEL}) 3 次重试均失败（常见原因：余额不足 / 模型下线 / xai-sdk 升级不兼容）")

if __name__ == "__main__":
    main()
