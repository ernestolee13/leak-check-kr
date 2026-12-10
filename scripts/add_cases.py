#!/usr/bin/env python3
"""Add researched cases to data/cases.json from a JSON array.

Each element needs at least: id, company, disclosed (YYYY-MM), audience, size,
sources. Optional: items, scope_note, self_check {status, url, how}, notices,
search {mail, sms, basis}, contact, fraud_warning, confidence, note, progress.

New cases are marked review "pending" and get a firms.json
no_recruitment_found entry, like scripts/import_warmpod.py --add.
Dry run by default; --write saves. Existing ids are skipped, never overwritten.

    python3 scripts/add_cases.py new.json            # show what would change
    python3 scripts/add_cases.py new.json --write
"""
import argparse
import json
import re
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "data" / "cases.json"
FIRMS = ROOT / "data" / "firms.json"
ID_RE = re.compile(r"^[a-z0-9_]+$")
DEFAULT_HOW = "회사 조회 페이지를 찾지 못했다. 받은 통지 문자나 메일, 회사 고객센터로 확인한다."


def build(x: dict, today: str) -> dict:
    y, m = x["disclosed"].split("-")
    company = re.sub(r"\(주\)|㈜|주식회사", "", x["company"]).strip()
    sc = x.get("self_check") or {}
    status = sc.get("status") if sc.get("status") in {"open", "login", "closed", "none", "unknown"} else "unknown"
    url = sc.get("url") or None
    if status in ("open", "login") and not url:
        status = "unknown"
    search = x.get("search") or {}
    mail = [s for s in search.get("mail") or [] if s] or [f"{company.split(' (')[0]} 개인정보 유출"]
    sms = [s for s in search.get("sms") or [] if s] or [company.split(" (")[0]]
    basis = search.get("basis") if search.get("basis") in ("notice_text", "suggested") else "suggested"
    notices = [n for n in x.get("notices") or [] if n.get("opening") and n.get("basis") in ("company_notice", "user_post", "press", "notice")]
    case = {
        "id": x["id"],
        "company": company,
        "disclosed": x["disclosed"],
        "audience": x["audience"],
        "size": x.get("size") or "확인 중",
        "items": [i for i in x.get("items") or [] if i],
        "self_check": {"status": status, "url": url, "how": sc.get("how") or DEFAULT_HOW, "checked": today},
        "notices": notices,
        "search": {"mail": mail, "sms": sms, "basis": basis if notices or basis == "notice_text" else "suggested"},
        "contact": x.get("contact") or "",
        "limitation_earliest": f"{int(y) + 3}-{m}",
        "sources": [u for u in x.get("sources") or [] if u.startswith("https://")],
        "review": "pending",
    }
    for k in ("scope_note", "fraud_warning", "note"):
        if x.get(k):
            case[k] = x[k]
    if x.get("confidence") == "press_only":
        case["confidence"] = "press_only"
    if x.get("progress"):
        case["progress"] = x["progress"]
        case["progress_checked"] = today
    return case


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    today = date.today().isoformat()
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    firms = json.loads(FIRMS.read_text(encoding="utf-8"))
    have = {c["id"] for c in cases["cases"]}
    added = []
    for x in json.loads(Path(a.src).read_text(encoding="utf-8")):
        if not re.match(r"^\d{4}-\d{2}$", x.get("disclosed") or ""):
            print(f"skip (disclosed must be YYYY-MM): {x.get('id')!r}")
            continue
        if not ID_RE.match(x.get("id") or ""):
            print(f"skip (bad id): {x.get('id')!r} {x.get('company')}")
            continue
        if x["id"] in have:
            print(f"skip (exists): {x['id']}")
            continue
        c = build(x, today)
        cases["cases"].append(c)
        if not any(b["case"] == c["id"] for b in firms["cases"]):
            firms["no_recruitment_found"].append({"case": c["id"], "checked": today, "note": f"{today} 기준 공식 모집 페이지를 찾지 못했다."})
        have.add(c["id"])
        added.append(c)
        print(f"add {c['id']}: {c['company']} {c['disclosed']} {c['self_check']['status']}")
    if a.write and added:
        cases["updated"] = today
        CASES.write_text(json.dumps(cases, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        FIRMS.write_text(json.dumps(firms, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(added)} added" + ("" if a.write else " (dry run)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
