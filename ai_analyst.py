import os, time, json, requests, gspread, re

gcp_secret = os.environ.get("GCP_SERVICE_ACCOUNT")
sheet_id = os.environ.get("GOOGLE_SHEET_ID")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
MFDS_API_KEY = os.environ.get("MFDS_API_KEY")
FORCE_RECLASSIFY = os.environ.get("FORCE_RECLASSIFY", "false").lower() == "true"

gc = gspread.service_account_from_dict(json.loads(gcp_secret))
doc = gc.open_by_key(sheet_id)
worksheet = doc.sheet1

TARGET_CATEGORIES = [
    "정장제", "간질환 치료제", "위장관 치료제", "치매 치료제", "고혈압 치료제",
    "비타민D 유도체", "호흡기계 치료제", "제산제", "감기 치료제", "비뇨기 치료제",
    "비타민 및 미네랄 보충제", "고지혈 치료제", "ADHD 치료제", "당뇨병 치료제",
    "탈모 치료제", "항암제", "항혈전제/응고제", "순환기계 복합제"
]

def normalize_ing_text(text: str) -> str:
    text = re.sub(r"\(미분화\)", "", str(text or "")).strip()
    parts = [p.strip() for p in text.split(",") if p.strip()]
    return ", ".join(sorted(set(parts)))

def extract_ing_from_name(prod_name: str, ing: str) -> str:
    ing_clean = normalize_ing_text(ing)
    if ing_clean and ing_clean not in ["-", "None", "nan"]:
        return ing_clean
    matches = re.findall(r"\(([^()]+(?:\([^()]*\)[^()]*)*)\)", str(prod_name or ""))
    exclude_kw = ["수출용", "수출명", "1회용", "프리필드", "바이알", "앰플", "카트리지", "펜", "내수용", "희귀"]
    for m in matches:
        m_clean = m.strip()
        if m_clean and not any(k in m_clean for k in exclude_kw):
            return normalize_ing_text(m_clean)
    return ing_clean

def get_fixed_mapping():
    try:
        mapping_ws = doc.worksheet("매핑사전")
        rows = mapping_ws.get_all_records()
        mapping = {}
        for r in rows:
            k = str(r.get("성분명", "")).strip()
            v = str(r.get("분류명", "")).strip()
            if k and v:
                mapping[k] = v
        # 긴 성분명부터 먼저 매칭해 오탐 완화
        return dict(sorted(mapping.items(), key=lambda x: len(x[0]), reverse=True))
    except Exception:
        return {}

def get_efficacy_from_mfds_api(item_seq, item_name):
    if not MFDS_API_KEY:
        return ""
    url = "http://apis.data.go.kr/1471000/DrugPrdtPrmsnInfoService05/getDrugPrdtPrmsnInq05"
    params = {"serviceKey": MFDS_API_KEY, "type": "json", "numOfRows": 1, "pageNo": 1}
    if item_seq:
        params["item_seq"] = item_seq
    else:
        params["item_name"] = item_name
    try:
        res = requests.get(url, params=params, timeout=15).json()
        items = res.get("body", {}).get("items", [])
        if items:
            raw = items[0].get("EE_DOC_DATA", "")
            clean = re.sub(r"<[^>]*>", " ", raw)
            return " ".join(clean.split())[:1500]
    except Exception as e:
        print(f"      ⚠️ 효능효과 API 실패: {e}")
    return ""

def ask_chatgpt(name, ingredient, approval_type, efficacy_text=""):
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}
    prompt = f"""
대한민국 의약품 규제·허가 분류 담당자입니다.
아래 품목의 효능군을 반드시 [허용 카테고리] 중 1개만 선택하세요. 목록 밖의 새 이름은 만들지 마세요.

[허용 카테고리]
{", ".join(TARGET_CATEGORIES)}

[품목 정보]
- 제품명: {name}
- 주성분: {ingredient}
- 허가심사유형: {approval_type}
"""
    if efficacy_text:
        prompt += f"\n[공식 효능효과]\n{efficacy_text}\n"
    prompt += '\n반드시 {"category": "카테고리명"} 형식으로만 답하세요.'

    payload = {
        "model": "gpt-4o-mini",
        "temperature": 0,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"},
    }
    try:
        res = requests.post(url, headers=headers, json=payload, timeout=25).json()
        cat = json.loads(res["choices"][0]["message"]["content"]).get("category", "").strip()
        return cat if cat in TARGET_CATEGORIES else None
    except Exception:
        return None

def main():
    fixed_mapping = get_fixed_mapping()
    records = worksheet.get_all_records()
    cache = {}

    for i, r in enumerate(records):
        r_num = i + 2
        current_cat = str(r.get("AI_분류", "")).strip()
        if current_cat and not FORCE_RECLASSIFY:
            continue

        name = str(r.get("제품명", "")).strip()
        if not name:
            continue

        ing = extract_ing_from_name(name, r.get("주성분", ""))
        approval_type = str(r.get("허가심사유형", "")).strip()
        item_seq = str(r.get("품목기준코드", "")).strip()

        final_cat = None
        # 1. 매핑사전 우선
        for k, v in fixed_mapping.items():
            if k in ing or k in name:
                final_cat = v
                break

        # 2. 캐시 (품목코드+정규화 성분 기준)
        cache_key = f"{item_seq}|{ing}"
        if not final_cat and cache_key in cache:
            final_cat = cache[cache_key]

        # 3. LLM 분류 (허용 목록 강제)
        if not final_cat:
            efficacy = ""
            if any(t in approval_type for t in ["신약", "자료제출의약품", "희귀", "유전자치료제"]):
                efficacy = get_efficacy_from_mfds_api(item_seq, name)
            final_cat = ask_chatgpt(name, ing, approval_type, efficacy)
            if final_cat:
                cache[cache_key] = final_cat

        if final_cat:
            updates = [{"range": f"J{r_num}", "values": [[final_cat]]}]
            if ing and ing != str(r.get("주성분", "")).strip():
                updates.append({"range": f"C{r_num}", "values": [[ing]]})
            worksheet.batch_update(updates)
            print(f"✅ 행 {r_num} ({name}) -> {final_cat}")
        time.sleep(0.5)

if __name__ == "__main__":
    main()
