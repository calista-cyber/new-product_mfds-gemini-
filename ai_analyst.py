import os, time, json, requests, gspread
from gspread.utils import rowcol_to_a1

from ingredient_utils import MfdsClient, extract_from_name, is_missing

# 1. 환경 변수 설정
gcp_secret = os.environ.get("GCP_SERVICE_ACCOUNT")
sheet_id = os.environ.get("GOOGLE_SHEET_ID")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
MFDS_API_KEY = os.environ.get("MFDS_API_KEY")

# 재분류 범위
#   new     : AI_분류가 비었거나 '확인필요'인 행 + 이번에 주성분을 새로 채운 행 (매주 자동 실행)
#   missing : new + 주성분이 비어 있던 모든 행 (잘못 분류된 과거 행 정리용)
#   all     : 전체 행
RECLASSIFY_MODE = (os.environ.get("RECLASSIFY_MODE") or "new").strip().lower()

# 구글 시트 인증
gc = gspread.service_account_from_dict(json.loads(gcp_secret))
doc = gc.open_by_key(sheet_id)
worksheet = doc.sheet1

# [관리자 설정] 분류 가이드라인
TARGET_CATEGORIES = "정장제, 간질환 치료제, 위장관 치료제, 치매 치료제, 고혈압 치료제, 비타민D 유도체, 호흡기계 치료제, 제산제, 감기 치료제, 비뇨기 치료제, 비타민 및 미네랄 보충제, 고지혈 치료제, ADHD 치료제, 당뇨병 치료제, 탈모 치료제, 항암제, 항혈전제/응고제, 순환기계 복합제"
UNKNOWN_CATEGORY = "확인필요"  # 근거 부족. 다음 실행 때 자동으로 다시 시도됨
SPECIAL_TYPES = ["신약", "자료제출의약품", "희귀", "유전자치료제"]


def get_fixed_mapping():
    try:
        mapping_ws = doc.worksheet("매핑사전")
        data = mapping_ws.get_all_records()
        return {str(row['성분명']).strip(): str(row['분류명']).strip() for row in data if row.get('성분명')}
    except Exception as e:
        print(f"⚠️ 매핑사전을 읽지 못해 사용하지 않습니다: {type(e).__name__}")
        return {}


def ask_chatgpt(name, ingredient, efficacy_text=""):
    url = "https://api.openai.com/v1/chat/completions"
    headers = {"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"}

    prompt = f"""
    당신은 대한민국 제약 전문가입니다. 아래 의약품 정보를 분석하여 정확한 효능군을 JSON으로 답하세요.

    [분류 규칙]
    1. <지정 카테고리> 목록에 정확히 맞는 것이 있으면 그 1개를 선택하세요.
    <지정 카테고리>: {TARGET_CATEGORIES}
    2. 목록에 맞는 것이 없다면 억지로 고르지 말고 표준 의학 용어로 15자 이내의 분류명을 생성하세요.
    3. 복합제인 경우 대표적인 효능군 하나만 선택하세요.
    4. 주성분과 공식 효능효과가 모두 없고 제품명만으로 효능을 확신할 수 없으면 "{UNKNOWN_CATEGORY}"라고 답하세요.

    [의약품 정보]
    - 제품명: {name} / 주성분: {ingredient or "정보 없음"}
    """

    if efficacy_text:
        prompt += f"\n- [공식 효능효과]: {efficacy_text}\n(이 데이터를 최우선 근거로 분류하세요.)"

    prompt += '\n형식: {"category": "분류명"}'

    payload = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_object"}
    }

    try:
        res = requests.post(url, headers=headers, json=payload, timeout=25)
        if res.status_code != 200:
            print(f"      ❌ OpenAI 오류: HTTP {res.status_code}")
            return None
        category = json.loads(res.json()['choices'][0]['message']['content']).get("category")
        return str(category).strip() if category else None
    except Exception as e:
        print(f"      ❌ OpenAI 호출 실패: {type(e).__name__}")
        return None


def main():
    print(f"=== 🤖 품목기준코드 기반 정밀 분석 가동 (모드: {RECLASSIFY_MODE}) ===")
    if RECLASSIFY_MODE not in ("new", "missing", "all"):
        raise SystemExit("RECLASSIFY_MODE는 new / missing / all 중 하나여야 합니다.")

    header = [h.strip() for h in worksheet.row_values(1)]
    try:
        ingr_col = header.index("주성분") + 1
        cat_col = header.index("AI_분류") + 1
    except ValueError:
        raise SystemExit("시트 1행에 '주성분' 또는 'AI_분류' 제목이 없습니다.")

    fixed_mapping = get_fixed_mapping()
    mfds = MfdsClient(MFDS_API_KEY)
    session_cache = {}
    filled = classified = failed = 0

    for r_num, d in enumerate(worksheet.get_all_records(), start=2):
        name = str(d.get('제품명', '')).strip()
        if not name:
            continue
        ingredient = str(d.get('주성분', '')).strip()
        old_cat = str(d.get('AI_분류', '')).strip()
        approval_type = str(d.get('허가심사유형', '')).strip()
        item_seq = str(d.get('품목기준코드', '')).strip()

        # 1. 주성분이 없으면 먼저 채운다: 식약처 API → 제품명 괄호
        was_missing = is_missing(ingredient)
        info = None
        if was_missing:
            info = mfds.fetch(item_seq)
            ingredient = (info or {}).get("ingredient") or extract_from_name(name)
        newly_filled = was_missing and bool(ingredient)

        # 2. 분류할 행인지 결정
        needs_class = (
            old_cat in ("", UNKNOWN_CATEGORY)
            or newly_filled
            or RECLASSIFY_MODE == "all"
            or (RECLASSIFY_MODE == "missing" and was_missing)
        )
        if not needs_class:
            continue

        print(f"   🧠 [{r_num}행] {name} / 주성분: {ingredient or '없음'}")

        # 3. 분류: 매핑 사전 → 같은 성분 캐시 → AI
        final_cat = None
        if ingredient:
            final_cat = next((v for k, v in fixed_mapping.items() if v and k in ingredient), None)
            final_cat = final_cat or session_cache.get(ingredient)
        if not final_cat:
            if info is None and not was_missing and any(t in approval_type for t in SPECIAL_TYPES):
                info = mfds.fetch(item_seq)
            final_cat = ask_chatgpt(name, ingredient, (info or {}).get("efficacy", ""))
            # 주성분이 없는 행은 절대 캐시하지 않는다 (서로 다른 약이 같은 분류로 찍히는 원인)
            if final_cat and final_cat != UNKNOWN_CATEGORY and ingredient:
                session_cache[ingredient] = final_cat

        # 4. 시트 업데이트 (주성분과 분류를 한 번에)
        updates = []
        if newly_filled:
            updates.append({"range": rowcol_to_a1(r_num, ingr_col), "values": [[ingredient]]})
        if final_cat:
            updates.append({"range": rowcol_to_a1(r_num, cat_col), "values": [[final_cat]]})
        elif newly_filled and old_cat:
            # AI 호출 실패: 근거 없던 옛 분류를 비워 다음 실행 때 다시 분류되게 한다
            updates.append({"range": rowcol_to_a1(r_num, cat_col), "values": [[""]]})
        if not final_cat:
            failed += 1
        if updates:
            try:
                worksheet.batch_update(updates)
                filled += newly_filled
                classified += bool(final_cat)
                print(f"      ✅ {old_cat or '(빈칸)'} → {final_cat or '(재시도 예정)'}")
            except Exception as e:
                failed += 1
                print(f"      ❌ 업데이트 실패: {e}")
        time.sleep(1.1)

    print(f">> 완료: 주성분 보완 {filled}건, 분류 {classified}건, 실패 {failed}건")


if __name__ == "__main__":
    main()
