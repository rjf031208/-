"""
Step 3: 저널 논문의 인용수를 Crossref 기준으로 갱신 + 누락 논문 보충
------------------------------------------------------------------------
OpenAlex는 유료 크레딧제로 전환되어 일일 예산 제약이 크다. Crossref는 무료·무제한이고
ISSN 필터로 1요청에 1000건까지 가져올 수 있어, 전체 갱신이 250요청 수준으로 끝난다.

주의: 여기서는 hard filter(issn)만 쓰므로 cursor 페이징이 안전하다.
      (관련도 검색 query.* 와 cursor를 함께 쓰면 정렬이 깨진다 — step1c 참고)

OpenAlex는 일부 저널의 최신 논문을 늦게 반영하거나 빠뜨린다(예: T-IV 2025년분 대부분,
IEEE early access). 그래서 Crossref 목록에 있는데 우리 데이터에 없는 논문(DOI·제목 모두
불일치)은 여기서 새 레코드로 추가한다. 초록은 step2c가 OpenAlex DOI 조회로 채운다.

초록은 갱신하지 않는다. 초록은 변하지 않는 값이고 OpenAlex 쪽 품질이 더 좋기 때문.

Usage:
    python step3_crossref_cites.py                 # 전체 저널
    python step3_crossref_cites.py --only tac ral  # 특정 저널만
    python step3_crossref_cites.py --no-merge      # 캐시만 갱신
    python step3_crossref_cites.py --no-add        # 인용수만 갱신, 누락 논문 추가 안 함

Output:
    crossref_cites/<key>.json   ({doi: [citation_count, title, authors, year, type]})
    all_dblp.json               (citation_count 갱신, 누락 논문 추가)
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
from venues_config import OPENALEX_VENUES

CROSSREF_API = "https://api.crossref.org/works"
CITE_DIR = Path(__file__).parent / "crossref_cites"
ALL_FILE = Path(__file__).parent / "all_dblp.json"
CITE_DIR.mkdir(exist_ok=True)

MAILTO = os.environ.get("CONTACT_EMAIL", "").strip()   # 설정 시 polite pool 사용 (없어도 동작)
ROWS = 1000
_NORM = re.compile(r"[^a-z0-9]+")


def norm_title(t: str) -> str:
    return _NORM.sub("", (t or "").lower())


def _year(it: dict):
    # issued = 인쇄·온라인 중 이른 날짜 (OpenAlex publication_year와 같은 기준)
    for field in ("issued", "published-online", "published-print"):
        parts = (it.get(field) or {}).get("date-parts") or []
        if parts and parts[0] and parts[0][0]:
            return int(parts[0][0])
    return None


def _authors(it: dict) -> list[str]:
    out = []
    for a in it.get("author", []) or []:
        name = " ".join(x for x in [a.get("given"), a.get("family")] if x).strip() or a.get("name", "")
        if name:
            out.append(name)
    return out


def fetch_journal_cites(venue: dict) -> dict[str, list]:
    """한 저널의 모든 논문을 {doi: [count, title, authors, year, type]} 로 수집"""
    key, label, issn = venue["key"], venue["label"], venue["issn_l"]
    years = list(venue["years"])
    cache = CITE_DIR / f"{key}.json"
    if cache.exists():
        data = json.loads(cache.read_text(encoding="utf-8"))
        if all(isinstance(v, list) for v in data.values()):
            return data                      # 옛 형식({doi: count})이면 다시 받는다

    cites: dict[str, list] = {}
    cursor = "*"
    pages = total = 0
    while True:
        params = {
            "filter": f"issn:{issn},from-pub-date:{years[0]}-01-01",
            "rows": ROWS,
            "cursor": cursor,
            "select": "DOI,is-referenced-by-count,title,author,issued,published-online,published-print,type",
        }
        if MAILTO:
            params["mailto"] = MAILTO
        for attempt in range(4):
            try:
                r = requests.get(CROSSREF_API, params=params, timeout=120)
                if r.status_code in (429, 503):
                    wait = 20 * (attempt + 1)
                    print(f"    혼잡, {wait}s 대기…")
                    time.sleep(wait)
                    continue
                r.raise_for_status()
                break
            except requests.RequestException as e:
                print(f"    요청 오류({e}) 재시도 {attempt+1}/4")
                time.sleep(10)
        else:
            raise RuntimeError(f"{label} 수집 실패 — 캐시를 기록하지 않음")

        msg = r.json().get("message", {})
        total = msg.get("total-results", total)
        items = msg.get("items", []) or []
        if not items:
            break
        for it in items:
            doi = (it.get("DOI") or "").strip().lower()
            if doi:
                cites[doi] = [it.get("is-referenced-by-count", 0) or 0,
                              ((it.get("title") or [""])[0] or "").strip(),
                              _authors(it), _year(it), it.get("type", "")]
        pages += 1
        # Crossref는 중간 페이지도 ROWS보다 짧게 줄 수 있다 — 빈 페이지가 올 때까지 계속
        cursor = msg.get("next-cursor")
        if not cursor:
            break
        time.sleep(0.4)

    if len(cites) < total * 0.98:
        raise RuntimeError(f"{label} 목록이 잘림 ({len(cites):,}/{total:,}) — 캐시를 기록하지 않음")
    cache.write_text(json.dumps(cites, ensure_ascii=False), encoding="utf-8")
    print(f"  {label:<14} {len(cites):>7,}건 ({pages} 요청)")
    return cites


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="+", metavar="KEY")
    ap.add_argument("--no-merge", action="store_true")
    ap.add_argument("--no-add", action="store_true", help="누락 논문을 추가하지 않음")
    args = ap.parse_args()

    venues = OPENALEX_VENUES
    if args.only:
        venues = [v for v in venues if v["key"] in args.only]

    print(f"=== Crossref 인용수 수집 ({len(venues)}개 저널) ===")
    all_cites: dict[str, list] = {}
    per_venue: dict[str, dict] = {}
    for v in venues:
        per_venue[v["label"]] = fetch_journal_cites(v)
        all_cites.update(per_venue[v["label"]])
        time.sleep(0.3)
    print(f"\n총 {len(all_cites):,}개 DOI의 인용수 확보")

    if args.no_merge:
        print("--no-merge 지정: 병합 생략")
        return

    papers = json.loads(ALL_FILE.read_text(encoding="utf-8"))
    updated = miss = 0
    delta_sum = 0
    for p in papers:
        doi = (p.get("doi") or "").strip().lower()
        if not doi or doi not in all_cites:
            miss += 1
            continue
        new = all_cites[doi][0]
        old = p.get("citation_count")
        if isinstance(old, int):
            delta_sum += new - old
        p["citation_count"] = new
        updated += 1

    # ── OpenAlex에 없는 논문 보충 ──
    added_by: dict[str, int] = {}
    if not args.no_add:
        have_doi = {(p.get("doi") or "").strip().lower() for p in papers}
        have_title = {(p.get("venue"), norm_title(p.get("title"))) for p in papers}
        for v in venues:
            label, years = v["label"], set(v["years"])
            for doi, (cnt, title, authors, year, typ) in per_venue[label].items():
                if doi in have_doi or typ != "journal-article" or not title or year not in years:
                    continue
                nt = norm_title(title)
                if len(nt) < 10 or (label, nt) in have_title:
                    continue
                papers.append({
                    "venue": label, "year": year, "title": title, "authors": authors,
                    "doi": doi, "url": f"https://doi.org/{doi}", "pages": "",
                    "key": f"crossref:{doi}", "citation_count": cnt, "abstract": "",
                })
                have_doi.add(doi)
                have_title.add((label, nt))
                added_by[label] = added_by.get(label, 0) + 1
        if added_by:
            print("누락 논문 보충 (Crossref): "
                  + ", ".join(f"{k} +{n:,}" for k, n in sorted(added_by.items(), key=lambda x: -x[1])))
        print(f"✓ 누락 보충 {sum(added_by.values()):,}편")

    ALL_FILE.write_text(json.dumps(papers, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"✓ 인용수 갱신 {updated:,}편 / 미매칭 {miss:,}편 → {ALL_FILE}")
    if updated:
        print(f"  평균 변화량: {delta_sum/updated:+.1f} (OpenAlex 대비 Crossref는 대체로 낮음)")


if __name__ == "__main__":
    main()
