"""scraper.py / ai_analyst.py / app.py 가 함께 쓰는 주성분 처리 모듈."""
import html
import re
import time
import urllib.parse

import requests

# 식약처 의약품 제품 허가 상세정보 (Service07 폐쇄 → Service08)
# 버전이 또 바뀌면 이 한 줄만 고치면 됩니다.
MFDS_DETAIL_URL = "https://apis.data.go.kr/1471000/DrugPrdtPrmsnInfoService08/getDrugPrdtPrmsnDtlInq08"

MISSING_VALUES = {"", "-", "none", "nan", "null"}

# 괄호 안에 있어도 성분명이 아닌 표현들
_NOT_INGREDIENT = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"수출용|수출명|내수용|군납용|\d+회용|일회용|프리필드|카트리지|오토인젝터|희귀의약품",  # 포함되면 제외
        r"(바이알|앰플|시린지|맛)$",                                                      # 이렇게 끝나면 제외
        # 정확히 이 단어일 때만 제외 ('펜'을 포함 검사하면 펜토산, 아세트아미노펜까지 빠짐)
        r"^(펜|희귀|소아용|성인용|어린이용|무보존제|유전자재조합|미분화|무색소|무가당)$",
        r"^[\d\s.,/%:×x+~-]*(mg|g|kg|ml|l|mcg|μg|㎎|㎖|iu|단위|밀리그램|밀리그람|그램|밀리리터|마이크로그램)?"
        r"(/[\d.]*\s*(mg|g|ml|l|㎖|밀리리터))?$",                                          # 숫자·용량뿐
    )
]


def is_missing(value):
    return str(value if value is not None else "").strip().lower() in MISSING_VALUES


def clean_ingredient(raw):
    """'[M040702]포도당|[M...]염화나트륨' → '포도당, 염화나트륨'"""
    if is_missing(raw):
        return ""
    text = re.sub(r"\[M\d+\]", "", str(raw)).replace("|", ", ")
    text = re.sub(r"\s*,(?!\d)\s*", ", ", text)
    text = re.sub(r"(,\s*){2,}", ", ", text)
    text = text.strip(" ,")
    return "" if is_missing(text) else text


def _outer_groups(name):
    """가장 바깥 괄호의 내용을 순서대로 반환. 안쪽 괄호는 그대로 유지."""
    groups, depth, start = [], 0, 0
    for i, ch in enumerate(name):
        if ch == "(":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == ")" and depth:
            depth -= 1
            if depth == 0:
                groups.append(name[start:i].strip())
    if depth:  # 닫는 괄호가 빠진 제품명
        groups.append(name[start:].strip())
    return groups


def extract_from_name(product_name):
    """제품명 괄호에서 주성분 추출. 없으면 ''."""
    name = str(product_name or "").replace("（", "(").replace("）", ")")
    for group in _outer_groups(name):
        if group and not any(p.search(group) for p in _NOT_INGREDIENT):
            return clean_ingredient(group)
    return ""


def clean_efficacy(raw):
    """효능효과 XML → 일반 텍스트. CDATA 본문과 title 속성(소제목)을 살린다."""
    text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", str(raw or ""), flags=re.DOTALL)
    text = re.sub(r"<(?:SECTION|ARTICLE)\b[^>]*?\btitle=\"([^\"]*)\"[^>]*>", r" \1 ", text, flags=re.IGNORECASE)
    text = re.sub(r"</?[A-Za-z?!][^>]*>", " ", text)
    return " ".join(html.unescape(text).split())[:2000]


class MfdsClient:
    """품목기준코드로 주성분과 효능효과를 조회. 실패하면 이유를 로그에 남긴다."""

    MAX_FAILURES = 3  # 연속 실패 시 이번 실행에서는 API를 그만 호출

    def __init__(self, api_key):
        self.key = urllib.parse.unquote(api_key or "")
        self.failures = 0
        self.enabled = bool(self.key)
        if not self.enabled:
            print("⚠️ MFDS_API_KEY 미설정: 식약처 API 없이 진행합니다.")

    def fetch(self, item_seq):
        """성공: {'ingredient', 'efficacy'} / 실패·없음: None"""
        if not self.enabled or not item_seq:
            return None
        params = {"serviceKey": self.key, "type": "json", "numOfRows": 1, "pageNo": 1, "item_seq": item_seq}
        reason = ""
        for attempt in range(2):
            try:
                res = requests.get(MFDS_DETAIL_URL, params=params, timeout=15)
            except requests.RequestException as e:
                # 예외 메시지에는 인증키가 든 URL이 있을 수 있어 종류만 출력
                reason = type(e).__name__
                time.sleep(2)
                continue
            try:
                data = res.json()
                header = data.get("header", {})
                if str(header.get("resultCode", "00")) != "00":
                    raise ValueError
                items = (data.get("body") or {}).get("items") or []
            except (ValueError, AttributeError):
                body = res.text.replace(self.key, "***").replace(urllib.parse.quote(self.key, safe=""), "***")
                reason = f"HTTP {res.status_code} {' '.join(body.split())[:200]}"
                if res.status_code >= 500:
                    time.sleep(2)
                    continue
                break
            self.failures = 0
            if isinstance(items, dict):
                items = items.get("item", items)
            row = items[0] if isinstance(items, list) and items else items
            row = row.get("item", row) if isinstance(row, dict) else None
            if not row:
                return None
            return {
                "ingredient": clean_ingredient(row.get("MAIN_ITEM_INGR") or row.get("ITEM_INGR_NAME")),
                "efficacy": clean_efficacy(row.get("EE_DOC_DATA")),
            }
        print(f"      ⚠️ 식약처 API 실패 (코드: {item_seq}): {reason}")
        self.failures += 1
        if self.failures >= self.MAX_FAILURES:
            self.enabled = False
            print("      ⛔ 식약처 API가 연속 실패해 이번 실행에서는 더 호출하지 않습니다. (주소/활용신청 상태를 확인하세요)")
        return None
