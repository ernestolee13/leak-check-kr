#!/usr/bin/env python3
"""Two-stage screening of new leak-incident candidates for the monthly update.

Stage 0 (code, free): drop candidates whose disclosure month is older than the
3-year window, and flag ones whose company already appears in data/cases.json.
Stage 1 (claude-haiku-5-5, adaptive thinking, effort medium, json_schema enum):
sort the rest into pass / needs_source / below from the table fields only.
Stage 2 (claude -p --model sonnet with WebSearch and WebFetch): for pass and
needs_source only, open a primary source (company notice, PIPC, regulator,
court, local press) and confirm it. Confirmed -> pass, otherwise needs_source.

Input: JSON list of {company, disclosed (YYYY-MM), audience, size, sources[]}.
Optional "class" (A_ok, A_pending, B, C) is treated as a reference label and
used only to report agreement.

    ANTHROPIC_API_KEY=... python3 scripts/screen_candidates.py IN.json -o OUT.json
        [--stage1-only] [--limit N] [--workers 2] [--today 2026-12-11]

Expected calls: one Haiku call per candidate left after stage 0, and one
Sonnet session per stage-1 pass or needs_source item.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HAIKU = "claude-haiku-5-5"
# USD per 1M tokens: input, cache read, cache write (5m), output
HAIKU_PRICE = (0.10, 0.01, 0.125, 0.50)
LABELS = ["pass", "needs_source", "below"]
REF = {"A_ok": "pass", "A_pending": "needs_source", "B": "below", "C": "discard"}

NEWS_HINT = re.compile(r"news|press|daily|times|journal|biz\.|boannews|dailysecu|zdnet|inews24|heraldcorp|"
                       r"digitaltoday|nocutnews|yna\.co\.kr|chosun|hankyung|mk\.co\.kr|etnews|byline|etoday|supple\.kr")

DEFINITION = """너는 개인정보 유출 사고 안내 사이트의 등재 선별을 돕는다. 후보 한 건을 셋 중 하나로 고른다.

pass (기준 통과): 아래 두 조건을 모두 만족한다.
- 1차 출처가 이미 있다. 1차 출처는 개인정보보호위원회 공표문이나 처분 발표, 정부 보도자료, 회사나 기관이 직접 낸 공지다. 보도만으로는 1차 출처가 아니다.
- 대상이 일반 이용자(고객, 회원, 참가자, 환자, 학생)이고, 규모가 1만 명 이상이거나, 주민등록번호, 계좌, 카드, 건강 같은 민감정보가 들었거나, 개인정보위 처분(과징금, 과태료)이 있다.

needs_source (출처 하나 더 필요): 대상이 일반 이용자이고 규모가 1만 명 이상이거나 널리 쓰는 서비스(통신, 알뜰폰, 결제 대행, 증권, 쇼핑몰, 포털급 플랫폼, 방송, 대형 병원)여서 올릴 가치는 있지만, 지금 출처가 보도만이다.

below (기준 미달): 다음 중 하나다.
- 규모가 공개되지 않았거나 확인 중이거나 1만 명 미만이고, 민감정보 근거도 널리 쓰는 서비스도 아니다.
- 대상이 임직원, 거래처, 가맹점, 고객사 임직원, 연구 행정 위주라 일반 이용자가 아니다.
- 개인정보위 공표문에 규모도 항목도 없는 공공기관이나 병원의 과태료 건으로, 사고 내용을 알 수 없다.
- 침입이나 무단 조회만 확인됐고 유출은 확인되지 않았다.

판단 순서: below 사유가 분명하면 below. 아니면 1차 출처가 있으면 pass, 보도만이면 needs_source.
입력은 회사나 기관, 알려진 달, 대상, 규모 원문, 출처 종류다."""


def source_kinds(urls: list) -> str:
    kinds = []
    for u in urls or []:
        host = re.sub(r"^https?://(www\.|m\.)?([^/]+).*", r"\2", u)
        if host.endswith("pipc.go.kr"):
            kinds.append("개인정보위 문서")
        elif host.endswith("korea.kr") or host.endswith("go.kr"):
            kinds.append("정부 또는 공공기관 문서")
        elif NEWS_HINT.search(host):
            kinds.append("보도")
        else:
            kinds.append("회사 또는 기관 페이지")
    return ", ".join(dict.fromkeys(kinds)) or "없음"


def months_between(ym: str, today: str) -> int | None:
    m = re.match(r"(\d{4})-(\d{2})", ym or "")
    t = re.match(r"(\d{4})-(\d{2})", today)
    if not m or not t:
        return None
    return (int(t[1]) - int(m[1])) * 12 + int(t[2]) - int(m[2])


def norm_name(s: str) -> str:
    return re.sub(r"[\s()（）㈜(주)·,]|주식회사", "", re.split(r"[ (（]", s or "")[0]).lower()


def stage0(c: dict, today: str, known: set) -> str | None:
    age = months_between(c.get("disclosed", ""), today)
    if age is not None and age > 36:
        return "older than 3 years"
    if norm_name(c.get("company", "")) in known:
        return "company already in cases.json"
    return None


def haiku_call(key: str, c: dict) -> dict:
    user = (f"[회사 또는 기관] {c.get('company','')}\n[알려진 달] {c.get('disclosed','')}\n[대상] {c.get('audience','')}\n"
            f"[규모] {c.get('size','')}\n[출처 종류] {source_kinds(c.get('sources'))}")
    schema = {"type": "object", "properties": {"label": {"type": "string", "enum": LABELS}},
              "required": ["label"], "additionalProperties": False}
    body = {"model": HAIKU, "max_tokens": 4096,
            "system": [{"type": "text", "text": DEFINITION, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": user}],
            "output_config": {"format": {"type": "json_schema", "schema": schema}, "effort": "medium"}}
    req_bytes = json.dumps(body).encode()
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "Content-Type": "application/json"}
    t0 = time.time()
    err = None
    for wait in (0, 5, 15, 40):
        time.sleep(wait)
        try:
            req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=req_bytes, headers=headers)
            with urllib.request.urlopen(req, timeout=120) as r:
                resp = json.loads(r.read())
            break
        except urllib.error.HTTPError as e:
            err = f"HTTP {e.code} {e.read().decode(errors='replace')[:160]}".replace(key, "***")
            if e.code not in (429, 500, 502, 503, 529):
                return {"label": None, "err": err, "ms": int((time.time() - t0) * 1000), "cost": 0.0}
        except Exception as e:  # noqa: BLE001
            err = type(e).__name__
    else:
        return {"label": None, "err": err, "ms": int((time.time() - t0) * 1000), "cost": 0.0}
    text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
    try:
        label = json.loads(text)["label"]
    except Exception:  # noqa: BLE001
        label = None
    u = resp.get("usage") or {}
    i, cr, cw, o = (u.get("input_tokens") or 0, u.get("cache_read_input_tokens") or 0,
                    u.get("cache_creation_input_tokens") or 0, u.get("output_tokens") or 0)
    cost = (i * HAIKU_PRICE[0] + cr * HAIKU_PRICE[1] + cw * HAIKU_PRICE[2] + o * HAIKU_PRICE[3]) / 1e6
    return {"label": label, "err": None if label else f"unparsed: {text[:80]}", "ms": int((time.time() - t0) * 1000),
            "cost": cost, "out_tok": o}


STAGE2_PROMPT = """한국 개인정보 유출 사고 후보 한 건의 1차 출처를 확인한다. 읽기만 하고 아무것도 제출하거나 로그인하지 않는다.

후보: {company} / 알려진 달 {disclosed} / 대상 {audience} / 규모 {size}
이미 있는 출처: {sources}

1차 출처는 회사나 기관이 직접 낸 공지나 사과문, 개인정보보호위원회 공표문이나 보도자료, 정부나 금융당국 보도자료, 법원 판결, 지역 언론 보도다(전국 보도는 이미 있으므로 1차로 치지 않는다).
검색 요약을 믿지 말고 페이지를 직접 열어 이 사고(같은 회사, 같은 시기, 개인정보 유출)를 다루는지 확인한다. 검색은 4회 안쪽으로 한다.
확인한 것만 적는다. 열어 보지 못했으면 confirmed=false다. 사람 이름은 적지 않는다.

또 하나: 대상이 일반 이용자가 아니고 임직원, 가맹점, 거래처 정보뿐이라고 1차 출처가 밝히면 audience_individual=false로 적는다."""

STAGE2_SCHEMA = {"type": "object", "properties": {
    "confirmed": {"type": "boolean"},
    "url": {"type": "string"},
    "kind": {"type": "string", "enum": ["company_notice", "pipc", "regulator", "court", "local_press", "none"]},
    "audience_individual": {"type": "boolean"},
    "what": {"type": "string"}},
    "required": ["confirmed", "url", "kind", "audience_individual", "what"], "additionalProperties": False}


def stage2(c: dict) -> dict:
    prompt = STAGE2_PROMPT.format(company=c.get("company", ""), disclosed=c.get("disclosed", ""),
                                  audience=c.get("audience", ""), size=c.get("size", ""),
                                  sources=", ".join(c.get("sources") or []) or "없음")
    cmd = ["claude", "-p", prompt, "--model", "sonnet", "--output-format", "json",
           "--allowedTools", "WebSearch", "WebFetch", "--json-schema", json.dumps(STAGE2_SCHEMA),
           "--max-budget-usd", "1.0"]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600, cwd="/tmp")
        out = json.loads(p.stdout)
    except Exception as e:  # noqa: BLE001
        return {"confirmed": False, "err": type(e).__name__, "ms": int((time.time() - t0) * 1000), "cost": 0.0}
    res = out.get("structured_output")
    if res is None:
        try:
            res = json.loads(re.search(r"\{.*\}", out.get("result", ""), re.S).group(0))
        except Exception:  # noqa: BLE001
            res = {"confirmed": False, "err": "unparsed"}
    res["ms"] = int((time.time() - t0) * 1000)
    res["cost"] = out.get("total_cost_usd", 0.0)
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("-o", "--output", required=True)
    ap.add_argument("--stage1-only", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--today", default=time.strftime("%Y-%m-%d"))
    a = ap.parse_args()

    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise SystemExit("ANTHROPIC_API_KEY is not set")
    cands = json.load(open(a.input, encoding="utf-8"))
    if a.limit:
        cands = cands[: a.limit]
    cases = json.load(open(ROOT / "data" / "cases.json", encoding="utf-8"))["cases"]
    known = {norm_name(c["company"]) for c in cases}

    rows = [{"i": n, "company": c["company"], "ref": REF.get(c.get("class", ""))} for n, c in enumerate(cands)]
    t_start = time.time()
    todo = []
    for r, c in zip(rows, cands):
        why = stage0(c, a.today, known)
        if why:
            r.update(stage="0", final="discard", why=why)
        else:
            todo.append((r, c))

    t1 = time.time()
    if todo:  # first call alone so the system block cache is written once
        todo[0][0]["s1"] = haiku_call(key, todo[0][1])
    with cf.ThreadPoolExecutor(max_workers=max(1, a.workers * 2)) as ex:
        for r, res in zip([t[0] for t in todo[1:]], ex.map(lambda t: haiku_call(key, t[1]), todo[1:])):
            r["s1"] = res
    for r, _ in todo:
        r["stage"] = "1"
        r["final"] = r["s1"]["label"] or "needs_source"
    s1_secs = time.time() - t1

    t2 = time.time()
    to_check = [(r, c) for r, c in todo if r["final"] in ("pass", "needs_source")]
    if not a.stage1_only:
        with cf.ThreadPoolExecutor(max_workers=a.workers) as ex:
            for r, res in zip([t[0] for t in to_check], ex.map(lambda t: stage2(t[1]), to_check)):
                r["s2"] = res
                r["stage"] = "2"
                if res.get("confirmed") and res.get("audience_individual", True):
                    r["final"] = "pass"
                elif res.get("confirmed") and not res.get("audience_individual", True):
                    r["final"] = "below"
                else:
                    r["final"] = "needs_source"
    s2_secs = time.time() - t2

    def agree(key_):
        pairs = [(r[key_], r["ref"]) for r in rows if r.get("ref") and r.get(key_)]
        return sum(x == y for x, y in pairs), len(pairs)

    for r in rows:
        r["s1_label"] = r.get("s1", {}).get("label") if "s1" in r else r["final"]
    per_class = {}
    for cls in ["pass", "needs_source", "below", "discard"]:
        sub = [r for r in rows if r.get("ref") == cls]
        per_class[cls] = {"n": len(sub), "stage1_agree": sum(r["s1_label"] == cls for r in sub),
                          "final_agree": sum(r["final"] == cls for r in sub)}
    summary = {
        "n": len(rows), "today": a.today,
        "stage0_discard": sum(r["stage"] == "0" for r in rows),
        "stage1_calls": len(todo), "stage2_calls": len([r for r in rows if "s2" in r]),
        "stage1_cost_usd": round(sum(r.get("s1", {}).get("cost", 0) for r in rows), 4),
        "stage2_cost_usd": round(sum(r.get("s2", {}).get("cost", 0) for r in rows), 4),
        "stage1_secs": round(s1_secs, 1), "stage2_secs": round(s2_secs, 1), "total_secs": round(time.time() - t_start, 1),
        "stage1_agree": agree("s1_label"), "final_agree": agree("final"), "per_class": per_class,
        "final_counts": {k: sum(r["final"] == k for r in rows) for k in ["pass", "needs_source", "below", "discard"]},
        "errors": [r["company"] for r in rows if r.get("s1", {}).get("err") or r.get("s2", {}).get("err")],
    }
    json.dump({"summary": summary, "rows": rows}, open(a.output, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
