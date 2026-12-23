# -*- coding: utf-8 -*-
"""
x_source.py — X(Twitter) 数据源封装层（v18.1）

所有对推特数据的访问都只经过这个文件。将来换供应商（如 Sorsa），只改这里，
主流程不动。对外只暴露：
    search(query, max_pages)    -> list[dict]   搜索（支持 from: / since_time: 等原生语法）
    comments(tweet_id, limit)   -> list[dict]   一条推文下的回复
    usage()                     -> dict         本次运行已消耗的条数与预估费用
返回的 dict 与主脚本 unify_schema() 兼容（id / full_text / author / created_at / *_count）。

当前供应商：SocialData（https://docs.socialdata.tools）
- 鉴权：Authorization: Bearer <SOCIALDATA_API_KEY>
- 计费：按返回条数，约 $0.0002 / 条；余额不足返回 HTTP 402
"""

import os
import time
import requests

API_BASE = "https://api.socialdata.tools"
API_KEY = os.getenv("SOCIALDATA_API_KEY", "").strip()
PRICE_PER_ITEM = 0.0002                                       # USD
DAILY_ITEM_BUDGET = int(os.getenv("X_DAILY_ITEM_BUDGET", "1500"))  # 每次运行最多付费拉取的条数

ERRORS = []          # 供主流程汇总进告警
_items_fetched = 0   # 本次运行累计返回条数（= 计费条数）
_budget_hit = False
_out_of_credit = False


class SourceFatal(Exception):
    """余额不足 / Key 无效等继续请求也没有意义的错误"""


def _headers():
    return {"Authorization": f"Bearer {API_KEY}", "Accept": "application/json"}


def _get(path: str, params: dict | None = None, retries: int = 2) -> dict | None:
    """带重试的 GET。402/401/403 抛 SourceFatal；其他失败返回 None。"""
    global _out_of_credit
    if not API_KEY:
        raise SourceFatal("SOCIALDATA_API_KEY 未配置")
    for attempt in range(retries + 1):
        try:
            resp = requests.get(f"{API_BASE}{path}", headers=_headers(), params=params, timeout=30)
        except Exception as e:
            ERRORS.append(f"SocialData 网络异常 {path}: {e}")
            time.sleep(2 * (attempt + 1))
            continue
        if resp.status_code == 200:
            return resp.json()
        body = resp.text[:300]
        if resp.status_code == 402:
            _out_of_credit = True
            raise SourceFatal(f"SocialData 余额不足 (HTTP 402): {body}")
        if resp.status_code in (401, 403):
            raise SourceFatal(f"SocialData Key 无效或无权限 (HTTP {resp.status_code}): {body}")
        if resp.status_code in (429, 500, 502, 503, 504) and attempt < retries:
            time.sleep(3 * (attempt + 1))
            continue
        ERRORS.append(f"SocialData HTTP {resp.status_code} {path}: {body}")
        return None
    return None


def _normalize(t: dict) -> dict:
    user = t.get("user") or {}
    return {
        "id": t.get("id_str") or str(t.get("id", "")),
        "full_text": t.get("full_text") or t.get("text") or "",
        "author": user.get("screen_name", "unknown"),
        "created_at": t.get("tweet_created_at", ""),
        "favorite_count": t.get("favorite_count", 0) or 0,
        "reply_count": t.get("reply_count", 0) or 0,
        "quote_count": t.get("quote_count", 0) or 0,
        "retweet_count": t.get("retweet_count", 0) or 0,
        "views_count": t.get("views_count", 0) or 0,
    }


def _count(n: int) -> bool:
    """记账；返回 False 表示已触达预算上限"""
    global _items_fetched, _budget_hit
    _items_fetched += n
    if _items_fetched >= DAILY_ITEM_BUDGET and not _budget_hit:
        _budget_hit = True
        ERRORS.append(f"触达每日采集上限 {DAILY_ITEM_BUDGET} 条，后续请求已跳过")
    return not _budget_hit


def search(query: str, max_pages: int = 3, search_type: str = "Latest") -> list:
    """搜索并翻页，直到无 next_cursor / 达到 max_pages / 触达预算。
    时间窗口请直接写在 query 里（since_time:<unix>），SocialData 会在服务端过滤，
    不会为窗口外的推文计费。"""
    out, cursor = [], None
    for _ in range(max_pages):
        if _budget_hit:
            break
        params = {"query": query, "type": search_type}
        if cursor:
            params["cursor"] = cursor
        data = _get("/twitter/search", params)
        if not data:
            break
        tweets = data.get("tweets") or []
        out.extend(_normalize(t) for t in tweets)
        if not _count(len(tweets)) or not tweets:
            break
        nxt = data.get("next_cursor")
        if not nxt or nxt == cursor:
            break
        cursor = nxt
        time.sleep(0.6)   # 120 req/min 限流，留余量
    return out


def comments(tweet_id: str, limit: int = 20) -> list:
    """一条顶层推文的回复（只取第一页，约 20 条）"""
    if _budget_hit:
        return []
    data = _get(f"/twitter/tweets/{tweet_id}/comments")
    if not data:
        return []
    tweets = (data.get("tweets") or [])[:limit]
    _count(len(tweets))
    return [_normalize(t) for t in tweets]


def usage() -> dict:
    return {"items": _items_fetched, "usd": round(_items_fetched * PRICE_PER_ITEM, 4),
            "budget": DAILY_ITEM_BUDGET, "budget_hit": _budget_hit, "out_of_credit": _out_of_credit}
