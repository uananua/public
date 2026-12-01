#!/usr/bin/env python3
"""Generate a weekly LFP testing-process research digest and push it to WeChat."""

import datetime as dt
import json
import os
import pathlib
import re
import textwrap
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "research-weekly"
UA = {"User-Agent": "Mozilla/5.0 (compatible; LFP-weekly-bot/1.0)"}


def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def http_post(url, data, headers, timeout=30):
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def clean_text(value):
    if not value:
        return ""
    value = re.sub(r"<[^>]+>", " ", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def iso_date(value):
    if not value:
        return ""
    if isinstance(value, list) and value:
        value = value[0]
    if isinstance(value, dict):
        parts = value.get("date-parts") or []
        if parts and parts[0]:
            nums = parts[0]
            return "-".join(f"{int(n):02d}" if i else str(int(n)) for i, n in enumerate(nums[:3]))
    return str(value)[:10]


def fetch_crossref(since, until):
    params = {
        "query": "lithium iron phosphate battery testing characterization",
        "filter": f"from-pub-date:{since},until-pub-date:{until}",
        "rows": "20",
        "select": "DOI,title,published,author,container-title,URL,abstract",
    }
    url = "https://api.crossref.org/works?" + urllib.parse.urlencode(params)
    try:
        payload = json.loads(http_get(url))
        items = payload.get("message", {}).get("items", [])
    except Exception as exc:
        print(f"[warn] Crossref failed: {exc}")
        return []

    results = []
    for item in items:
        title = clean_text(item.get("title", [""])[0] if item.get("title") else "")
        if not title:
            continue
        results.append(
            {
                "title": title,
                "source": clean_text(item.get("container-title", [""])[0] if item.get("container-title") else "Crossref"),
                "date": iso_date(item.get("published") or item.get("published-online")),
                "url": item.get("URL") or f"https://doi.org/{item.get('DOI', '')}",
                "abstract": clean_text(item.get("abstract"))[:800],
            }
        )
    return results


def fetch_arxiv(since, until):
    query = urllib.parse.quote('all:"lithium iron phosphate" AND all:battery')
    url = (
        "http://export.arxiv.org/api/query?"
        f"search_query={query}&start=0&max_results=30"
        "&sortBy=submittedDate&sortOrder=descending"
    )
    try:
        xml = http_get(url)
        root = ET.fromstring(xml)
    except Exception as exc:
        print(f"[warn] arXiv failed: {exc}")
        return []

    ns = {"a": "http://www.w3.org/2005/Atom"}
    results = []
    for entry in root.findall("a:entry", ns):
        published = (entry.findtext("a:published", default="", namespaces=ns) or "")[:10]
        if not since <= published <= until:
            continue
        title = clean_text(entry.findtext("a:title", default="", namespaces=ns))
        if not title:
            continue
        link = ""
        for candidate in entry.findall("a:link", ns):
            if candidate.get("rel") == "alternate":
                link = candidate.get("href", "")
                break
        results.append(
            {
                "title": title,
                "source": "arXiv preprint",
                "date": published,
                "url": link,
                "abstract": clean_text(entry.findtext("a:summary", default="", namespaces=ns))[:800],
            }
        )
    return results


def build_context(items):
    lines = []
    for idx, item in enumerate(items, 1):
        lines.append(
            textwrap.dedent(
                f"""
                [{idx}]
                标题: {item['title']}
                来源: {item['source']}
                日期: {item['date']}
                链接: {item['url']}
                摘要: {item['abstract']}
                """
            ).strip()
        )
    return "\n\n".join(lines) or "近 7 天未检索到条目。"


def call_llm(context, until):
    api_key = os.getenv("LLM_API_KEY", "").strip()
    if not api_key:
        print("[info] LLM_API_KEY not set; using fallback report.")
        return None

    base_url = os.getenv("LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4").rstrip("/")
    model = os.getenv("LLM_MODEL", "glm-4.7-flash").strip() or "glm-4.7-flash"
    system = (
        "你是一名磷酸铁锂(LFP)电池检测工艺工程师的研究助理。"
        "只使用用户提供的条目，不编造论文、结论或链接。"
        "输出简体中文 Markdown，重点写对检测工艺可落地的建议。"
    )
    user = f"""今天是 {until}。请把下面近 7 天的检索结果整理成周报，严格使用以下结构：

# 磷酸铁锂检测工艺研究周报（{until}）

## 一、本周要点摘要
（3-5 条短句；没有重要进展就写“本周无重要更新”。）

## 二、按主题分类的研究条目
（按“检测与表征方法 / 化成与分容工艺 / 循环寿命与衰减机制 / 快充与低温性能 / 安全与热失控预警 / 产线在线检测与 AI 质量预测 / 标准更新 / 其他”分组。
每条包含：标题、来源/机构、发布日期、核心结论、可落地到检测工艺的建议、原文链接。
如果某主题没有条目，写“无重要更新”。）

## 三、本周可尝试的工作应用清单
（给出 2-5 条具体、可在产线或实验室验证的动作；如果没有可落地内容，写“本周暂无建议”。）

检索条目如下：
{context}
"""
    payload = json.dumps(
        {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.3,
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    try:
        raw = http_post(f"{base_url}/chat/completions", payload, headers, timeout=180)
        data = json.loads(raw)
        return data["choices"][0]["message"]["content"].strip()
    except Exception as exc:
        print(f"[warn] LLM call failed: {exc}")
        return None


def fallback_report(items, until):
    lines = [
        f"# 磷酸铁锂检测工艺研究周报（{until}）",
        "",
        "## 一、本周要点摘要",
        "",
        "未配置大模型 API，以下为近 7 天检索到的原始条目，请人工筛选。",
        "",
        "## 二、按主题分类的研究条目",
        "",
        "### 其他（未自动分类）",
        "",
    ]
    if not items:
        lines.append("无重要更新。")
    for item in items:
        lines.extend(
            [
                f"#### {item['title']}",
                "",
                f"- 来源：{item['source']}",
                f"- 日期：{item['date']}",
                f"- 链接：{item['url']}",
                f"- 摘要：{item['abstract']}",
                "",
            ]
        )
    lines.extend(
        [
            "## 三、本周可尝试的工作应用清单",
            "",
            "本周暂无建议（配置 LLM_API_KEY 后可自动生成落地建议）。",
            "",
        ]
    )
    return "\n".join(lines)


def extract_summary(report, limit=1500):
    match = re.search(r"##\s*一、本周要点摘要\s*(.*?)(?=\n##\s|\Z)", report, re.S)
    text = match.group(1).strip() if match else report[:limit]
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:limit]


def send_to_wechat(title, desp):
    sendkey = os.getenv("SENDKEY", "").strip()
    if not sendkey:
        print("[info] SENDKEY not set; skipped WeChat push.")
        return
    payload = urllib.parse.urlencode({"title": title, "desp": desp[:4000]}).encode("utf-8")
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    try:
        raw = http_post(f"https://sctapi.ftqq.com/{sendkey}.send", payload, headers)
        print(f"[info] ServerChan response: {raw[:300]}")
    except Exception as exc:
        print(f"[warn] WeChat push failed: {exc}")


def main():
    now = dt.datetime.now(dt.timezone.utc).date()
    since = (now - dt.timedelta(days=7)).isoformat()
    until = now.isoformat()

    items = fetch_crossref(since, until) + fetch_arxiv(since, until)
    items.sort(key=lambda x: x.get("date", ""), reverse=True)
    print(f"[info] fetched {len(items)} items from {since} to {until}")

    context = build_context(items)
    report = call_llm(context, until) or fallback_report(items, until)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"LFP检测工艺研究周报_{until}.md"
    out_path = OUT_DIR / filename
    out_path.write_text(report, encoding="utf-8")
    print(f"[info] report saved to {out_path}")

    repo_url = os.getenv("REPO_URL", "").rstrip("/")
    link = ""
    if repo_url:
        link = f"{repo_url}/blob/main/{urllib.parse.quote(f'research-weekly/{filename}')}"

    desp = extract_summary(report)
    if link:
        desp += f"\n\n完整周报：{link}"
    send_to_wechat(f"LFP检测工艺研究周报 {until}", desp)


if __name__ == "__main__":
    main()
