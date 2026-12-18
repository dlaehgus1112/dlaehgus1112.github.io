"""Steam 게임 데이터 수집.

1단계  Steam Games Dataset(games.csv)에서 2024년 2~12월 출시작을 고른다.
2단계  Steam 상점 API에서 출시일, 무료 여부, 정가 등을 받는다 (50개씩).
3단계  Steam 리뷰 API에서 긍정/부정 리뷰 수를 받는다 (1개씩).
       유료 게임은 Steam 구매자의 리뷰, 무료 게임은 전체 리뷰를 센다. 상점 페이지와 같은 기준이다.

중간 결과를 계속 저장하므로, 끊기면 같은 명령을 다시 실행하면 이어서 받는다.
정제는 하지 않는다. 정제(4단계)는 노트북에서 한다.

사용법:  python collect_steam.py --out /content/drive/MyDrive/steam-ai/data
"""
import argparse
import hashlib
import json
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests

SEED = 42
REPO = "FronkonGames/steam-games-dataset"
REVISION = "6acd6844251afcc943146b3c8d482c9e571062fd"
COLS = ["AppID", "Name", "Release date", "Initial price", "Positive", "Negative", "Recommendations",
        "Developers", "Publishers", "Genres", "Supported languages", "Uses AI", "AI disclosure"]

STORE_URL = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"
REVIEW_URL = "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"
STORE_BATCH = 50        # 상점 API에 한 번에 묻는 게임 수
PAUSE = 0.5             # 요청 사이의 간격(초)
SAVE_EVERY = 100        # 리뷰를 이만큼 받을 때마다 저장
N_PILOT = 200           # 본격적으로 받기 전에 먼저 확인할 게임 수
WAITS = [5, 15, 45, 120]  # 요청이 실패했을 때 다시 시도하기 전에 기다리는 시간(초)

OK, EMPTY, FAILED = "성공", "값 없음", "요청 실패"
BUYERS, EVERYONE = "구매자 리뷰", "전체 리뷰"     # 리뷰를 센 기준: 유료 게임, 무료 게임


def today():
    """한국 시간 기준 오늘 날짜. 리뷰 수는 매일 바뀌므로 조회일을 함께 저장한다."""
    return datetime.now(timezone(timedelta(hours=9))).date().isoformat()


# ---------------------------------------------------------------- 1단계: 데이터셋
# 공동 개발사는 "A,B"처럼 붙여 쓰고, 회사 표기는 "A, LLC"처럼 띄어 쓴다.
# 드물게 "A,inc."처럼 붙여 쓴 회사 표기도 있어 따로 막는다.
_COMPANY = r"(?:inc|llc|ltd|limited|co|corp|gmbh|s\.?a|s\.?l|s\.?r\.?l|a\.?s|s\.?r\.?o|oy|ab|bv|kk)"
_SPLIT_NAMES = re.compile(rf",(?!\s)(?!{_COMPANY}\b\.?(?:,|$))", re.IGNORECASE)


def split_names(text):
    """'Accolade, Inc.' -> ['Accolade, Inc.'],  'Sproing,Neopica' -> ['Sproing', 'Neopica']"""
    if not isinstance(text, str):
        return []
    return [name.strip() for name in _SPLIT_NAMES.split(text) if name.strip()]


def clean_name(name):
    """소문자로 바꾸고 공백과 기호를 없앤다. 기호로만 된 이름은 원래 이름을 쓴다."""
    name = unicodedata.normalize("NFKC", name).lower()
    return re.sub(r"[\W_]+", "", name) or name.strip()


def dev_key(text):
    """첫 번째 개발사의 정리된 이름. 비어 있으면 None."""
    names = split_names(text)
    return clean_name(names[0]) if names else None


def count_languages(text):
    """"['English', 'Korean']" -> 2. 비어 있으면 결측.

    "K'iche'"처럼 따옴표가 든 이름이 있어, 파이썬 목록으로 읽지 않고 구분 기호를 센다.
    """
    if not isinstance(text, str) or text.strip() in ("", "[]"):
        return None
    return text.count("', ") + 1


# AI를 쓴 분야. 한국어, 중국어, 일본어로 쓴 공개 문구도 있어 주요 단어를 함께 넣었다.
AI_FIELDS = {
    "ai_art": r"\barts?\b|\bartworks?\b|\bimages?\b|imagery|illustrat|graphic|visual|textures?\b|sprites?\b"
              r"|\bicons?\b|portrait|\bpictures?\b|capsule|\blogos?\b|banner|poster|thumbnail|\b[23]d\b|\bcgs?\b"
              r"|painting|drawing|\bphotos?\b|photograph|backgrounds?\b(?!\s+(?:music|sound|audio|track|bgm))"
              r"|图|画|绘|美术|イラスト|이미지|그림|일러스트",
    "ai_voice": r"\bvoices?\b|voice.?overs?|\bvoic(?:ed|ing)\b|\btts\b|text.to.speech|narration|\bnarrators?\b"
                r"|\bdubb(?:ed|ing)\b|\bspeech\b|\bvocals?\b|配音|语音|音声|ボイス|음성|더빙",
    "ai_music": r"\bmusic\b|musical|soundtracks?|\bsongs?\b|\bbgm\b|\bsounds?\b|\bsfx\b|\bmelod"
                r"|音乐|音效|音楽|음악|효과음",
    "ai_text": r"\btexts?\b(?!.to)|\btextual\b|\bstor(?:y|ies)\b|storylines?|dialog|\bdescriptions?\b"
               r"|\bwriting\b|\bnarratives?\b|\blore\b|\bsentences?\b"
               r"|文本|文案|剧情|对话|シナリオ|텍스트|스토리|대사",
    "ai_translation": r"translat|locali[sz]|翻译|翻訳|번역",
    "ai_code": r"\bcod(?:e|es|ing)\b|programming|game programs?\b|github copilot|\bscripting\b|\bdebug|\bbug.?fix"
               r"|代码|编程|コード|코드|프로그래밍",
}
AI_FIELDS = {field: re.compile(pattern, re.IGNORECASE) for field, pattern in AI_FIELDS.items()}

# 문장을 나누는 곳. "~는 직접 그렸지만 음악은 AI" 같은 문장도 but에서 나뉜다.
_SENTENCE = re.compile(r"(?<=[.!?;])\s+|[。！？；\n•]+|\b(?:but|however|although|though|whereas|while)\b",
                       re.IGNORECASE)
# "not only", "not all"은 쓰지 않았다는 뜻이 아니므로 부정 표현에서 뺀다.
_NOT_REALLY = re.compile(r"\bnot\s+(?:only|just|all|limited)\b", re.IGNORECASE)
_NEGATION = re.compile(r"\b(?:no|not|never|without|none|neither|cannot)\b|n['’]t\b"
                       r"|没有|不使用|未使用|していません|않았|않습|없습", re.IGNORECASE)
_AI_WORD = re.compile(r"\ba\.?i\b|artificial|generat|neural|machine|midjourney|diffusion|gpt|suno|udio|eleven"
                      r"|deepl|copilot|人工智能|生成|인공지능", re.IGNORECASE)
_HUMAN_MADE = re.compile(r"hand.?(?:drawn|crafted|made|painted)|by hand|human|\bmanually\b"
                         r"|\b(?:composed|drawn|written|performed|made|created)\s+by\b", re.IGNORECASE)


def ai_fields(text):
    """AI 공개 문구에서 AI를 쓴 분야를 찾아 0/1로 돌려준다.

    "음성에는 AI를 쓰지 않았다", "그림은 손으로 그렸다"처럼
    쓰지 않았다고 말하는 문장은 건너뛴다.
    """
    found = dict.fromkeys(AI_FIELDS, 0)
    if not isinstance(text, str):
        return found
    for sentence in _SENTENCE.split(text):
        sentence = _NOT_REALLY.sub(" ", sentence)
        says_not_used = _NEGATION.search(sentence)
        says_human_made = _HUMAN_MADE.search(sentence) and not _AI_WORD.search(sentence)
        if says_not_used or says_human_made:
            continue
        for field, pattern in AI_FIELDS.items():
            if pattern.search(sentence):
                found[field] = 1
    return found


def load_dataset():
    """고정한 버전의 games.csv에서 필요한 열만 읽는다 (약 534MB)."""
    from huggingface_hub import hf_hub_download
    path = hf_hub_download(REPO, "games.csv", repo_type="dataset", revision=REVISION)
    return pd.read_csv(path, usecols=COLS)


def prepare_games(df):
    """1단계. 2024년 2~12월 게임 표와, 연도별 AI 공개 게임 수 표를 만든다."""
    print(f"데이터셋: {len(df):,}행")
    df = df.drop_duplicates("AppID")
    df = df[~df["Name"].fillna("").str.contains("playtest", case=False)]
    uses_ai = df["Uses AI"].astype("string").str.strip().str.lower().map({"true": 1, "false": 0})
    df = df.assign(ai=uses_ai).dropna(subset=["ai"])
    df["ai"] = df["ai"].astype(int)
    print(f"테스트 버전과 AI 표시가 빈 행 제외: {len(df):,}행")

    df["release_date"] = pd.to_datetime(df["Release date"], format="%b %d, %Y", errors="coerce")
    print(f"출시일을 읽지 못한 행: {df['release_date'].isna().sum():,}개")
    year = df["release_date"].dt.year
    by_year = (df.groupby(year)["ai"].agg(n_games="size", n_ai="sum")
                 .rename_axis("year").reset_index().astype(int))

    # 개발사의 이전 게임 수와 이전 성과: 2023년까지 나온 게임만 센다.
    df["dev_key"] = df["Developers"].map(dev_key)
    before = df[year <= 2023].groupby("dev_key")["Recommendations"].agg(prior_games="size", prior_recs="sum")
    df = df.join(before, on="dev_key")
    has_dev = df["dev_key"].notna()
    df.loc[has_dev, ["prior_games", "prior_recs"]] = df.loc[has_dev, ["prior_games", "prior_recs"]].fillna(0)

    games = df[df["release_date"].between("2024-02-01", "2024-12-31")].copy()
    games["n_languages"] = games["Supported languages"].map(count_languages)
    fields = pd.DataFrame([ai_fields(t) for t in games["AI disclosure"]], index=games.index)
    games = games.join(fields).sort_values("AppID").reset_index(drop=True)
    games["release_date"] = games["release_date"].dt.date
    print(f"2024년 2~12월 출시작: {len(games):,}개")
    if not 15_000 <= len(games) <= 18_500:
        print("  주의: 예상한 약 16,800개와 차이가 큽니다.")
    return games, by_year


# ---------------------------------------------------------------- 요청 공통
class TooManyFailures(RuntimeError):
    """요청이 연달아 실패해 잠시 쉬어야 할 때."""


def get_response(session, url, params):
    """요청을 보내고 'response' 부분을 돌려준다. 끝내 실패하면 None."""
    for wait in [0] + WAITS:
        time.sleep(wait)
        try:
            reply = session.get(url, params=params, timeout=30)
            reply.raise_for_status()
            return reply.json().get("response", {})
        except (requests.RequestException, ValueError) as error:
            reason = type(error).__name__
            status = getattr(getattr(error, "response", None), "status_code", "")
            print(f"  요청 오류({reason} {status}). 다시 시도합니다.", flush=True)
    return None


# ---------------------------------------------------------------- 2단계: 상점 API
def store_price(item):
    """할인 전 가격(달러). 묶음 상품이거나 가격이 없으면 None."""
    option = item.get("best_purchase_option") or {}
    if option.get("included_game_count", 1) != 1:
        return None
    cents = option.get("original_price_in_cents") or option.get("final_price_in_cents")
    return int(cents) / 100 if cents else None


def read_jsonl(path):
    """한 줄에 json 하나씩 저장된 파일을 읽는다. 저장 중에 끊겨 깨진 줄은 건너뛴다."""
    rows = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def collect_store(appids, raw_path, session):
    """2단계. 상점 API의 응답 원본을 raw_path에 한 줄씩 저장한다.

    조회에 실패한 게임(success가 1이 아님)은 다시 실행할 때 한 번 더 묻는다.
    """
    done = {row["appid"] for row in read_jsonl(raw_path) if (row["item"] or {}).get("success") == 1}
    todo = [a for a in appids if a not in done]
    print(f"\n[2단계] 상점 정보: {len(done):,}개 저장됨, {len(todo):,}개 남음")
    for start in range(0, len(todo), STORE_BATCH):
        batch = todo[start:start + STORE_BATCH]
        query = {"ids": [{"appid": int(a)} for a in batch],
                 "context": {"language": "english", "country_code": "US"},
                 "data_request": {"include_release": True, "include_basic_info": True}}
        response = get_response(session, STORE_URL, {"input_json": json.dumps(query)})
        if response is None:
            raise TooManyFailures("상점 API 요청이 계속 실패합니다.")
        # 조회에 실패한 게임은 appid가 0으로 오고 id에만 번호가 있다.
        items = {item.get("id") or item.get("appid"): item for item in response.get("store_items", [])}
        with raw_path.open("a", encoding="utf-8") as f:
            for a in batch:
                row = {"appid": int(a), "date": today(), "item": items.get(int(a))}
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        if (start // STORE_BATCH) % 40 == 0:
            print(f"  {start + len(batch):,} / {len(todo):,}", flush=True)
        time.sleep(PAUSE)


def store_table(raw_path):
    """저장한 응답에서 필요한 값만 꺼낸다. 빈 값의 해석은 노트북(4단계)에서 한다."""
    rows = []
    for row in read_jsonl(raw_path):
        item = row["item"] or {}
        release = item.get("release") or {}
        ids = item.get("content_descriptorids")
        rows.append({"AppID": row["appid"],
                     "store_success": item.get("success"),
                     "store_type": item.get("type"),
                     "store_is_free": item.get("is_free"),
                     "store_descriptors": ";".join(map(str, ids)) if ids else None,
                     "store_release_ts": release.get("steam_release_date"),
                     "store_original_release_ts": release.get("original_steam_release_date"),
                     "store_price": store_price(item),
                     "store_date": row["date"]})
    table = pd.DataFrame(rows).drop_duplicates("AppID", keep="last")
    for col in ["store_success", "store_type", "store_release_ts", "store_original_release_ts"]:
        table[col] = table[col].astype("Int64")
    return table


# ---------------------------------------------------------------- 3단계: 리뷰 API
def fetch_reviews(appid, session, free):
    """게임 하나의 긍정/부정 리뷰 수. languages[0]=all이 없으면 영어 리뷰만 센다.

    따로 지정하지 않으면 Steam에서 산 사람의 리뷰만 센다. 무료 게임은 산 사람이 없어
    리뷰가 많아도 0이 되므로, purchase_type=1로 전체 리뷰를 센다.
    """
    params = {"appid": int(appid), "languages[0]": "all", "num_per_page": 1}
    if free:
        params["purchase_type"] = 1
    row = {"AppID": int(appid), "api_positive": None, "api_negative": None, "status": FAILED}
    for _ in range(2):      # 빈 응답이면 한 번 더 확인한다.
        response = get_response(session, REVIEW_URL, params)
        if response is None:
            break
        summary = response.get("query_summary")
        if summary:
            # 리뷰가 없으면 total_positive가 응답에서 빠질 수 있어 0으로 읽는다.
            row.update(api_positive=summary.get("total_positive", 0),
                       api_negative=summary.get("total_negative", 0), status=OK)
            break
        row["status"] = EMPTY
        time.sleep(PAUSE)
    row["review_date"] = today()
    row["review_scope"] = EVERYONE if free else BUYERS
    return row


def read_reviews(path):
    """지금까지 받은 리뷰 수. 같은 게임을 다시 받았으면 마지막 값을 쓴다."""
    if not path.exists():
        return pd.DataFrame(columns=["AppID", "api_positive", "api_negative", "status", "review_date", "review_scope"])
    saved = pd.read_csv(path)
    if "review_scope" not in saved:     # 기준을 적지 않던 예전 파일은 모두 구매자 리뷰로 셌다.
        saved["review_scope"] = BUYERS
    return saved.drop_duplicates("AppID", keep="last")


def upgrade_reviews(path):
    """기준(review_scope) 열이 없는 예전 파일에 열을 더한다. 예전 파일은 _old로 남겨 둔다."""
    if path.exists() and "review_scope" not in pd.read_csv(path, nrows=0):
        new, old = path.with_name(path.stem + "_new.csv"), path.with_name(path.stem + "_old.csv")
        read_reviews(path).to_csv(new, index=False)
        path.replace(old)
        new.replace(path)


def collect_reviews(appids, free_ids, path, session):
    """3단계. 아직 성공하지 못했거나 다른 기준으로 센 게임의 리뷰 수를 받아 path에 이어 쓴다."""
    saved = read_reviews(path)
    right_scope = saved["review_scope"].eq(EVERYONE) == saved["AppID"].isin(free_ids)
    done = set(saved.loc[(saved["status"] != FAILED) & right_scope, "AppID"])
    todo = [a for a in appids if a not in done]
    print(f"  {len(appids) - len(todo):,}개 저장됨, {len(todo):,}개 남음")
    buffer, failures, started = [], 0, time.time()

    def save():
        # 파일을 매번 닫아야 Colab이 끊겨도 Google Drive에 남는다.
        if buffer:
            pd.DataFrame(buffer).to_csv(path, mode="a", header=not path.exists(), index=False)
            buffer.clear()

    try:
        for i, appid in enumerate(todo, 1):
            row = fetch_reviews(appid, session, appid in free_ids)
            buffer.append(row)
            failures = failures + 1 if row["status"] == FAILED else 0
            if failures >= 5:
                raise TooManyFailures("리뷰 API 요청이 연달아 실패합니다.")
            if i % SAVE_EVERY == 0:
                save()
            if i % 500 == 0:
                left = (time.time() - started) / i * (len(todo) - i) / 60
                print(f"  {i:,} / {len(todo):,}  (남은 시간 약 {left:.0f}분)", flush=True)
            time.sleep(PAUSE)
    finally:
        save()


def check_sources(games, reviews, label):
    """데이터셋과 리뷰 API를 비교한다. AI 공개 여부로는 나누지 않는다.

    두 곳 모두 리뷰가 100개 이상인 게임에서
    ① 리뷰 수의 비(API / 데이터셋)의 중앙값이 0.8~1.25를 벗어나거나
    ② 긍정 비율 차이(절댓값)의 중앙값이 3%p를 넘으면 멈춘다.
    """
    both = games.merge(reviews[reviews["status"] == OK], on="AppID")
    n_old = both["Positive"] + both["Negative"]
    n_new = both["api_positive"] + both["api_negative"]
    enough = (n_old >= 100) & (n_new >= 100)
    ratio = (n_new / n_old)[enough].median()
    gap = (both["api_positive"] / n_new - both["Positive"] / n_old)[enough].abs().median() * 100
    passed = 0.8 <= ratio <= 1.25 and gap <= 3
    print(f"\n[두 출처 비교: {label}] 게임 {enough.sum():,}개")
    print(f"  리뷰 수의 비 중앙값 {ratio:.2f} (기준 0.8~1.25)")
    print(f"  긍정 비율 차이의 중앙값 {gap:.2f}%p (기준 3%p 이하)")
    print("  통과" if passed else "  기준을 벗어났습니다. 수집을 멈추고 요청 설정을 확인하세요.")
    return passed


def check_lost_reviews(games, reviews):
    """데이터셋에는 리뷰가 100개 이상인데 API에서는 10개 미만인 게임이 2%를 넘으면 멈춘다.

    조회에 성공해도 세는 기준이 잘못되면 0이 나온다. 위의 비교는 두 곳 모두 리뷰가 많은
    게임만 보므로 이런 경우를 잡지 못한다.
    """
    both = games.merge(reviews[reviews["status"] == OK], on="AppID")
    both = both[both["Positive"] + both["Negative"] >= 100]
    lost = (both["api_positive"] + both["api_negative"] < 10).mean() * 100
    print(f"\n[리뷰가 사라진 게임] 데이터셋에 100개 이상인 {len(both):,}개 중 {lost:.1f}% (기준 2% 이하)")
    print("  통과" if lost <= 2 else "  기준을 벗어났습니다. 리뷰를 세는 기준을 확인하세요.")
    return lost <= 2


def collection_order(games):
    """받을 순서. 먼저 확인용 200개, 나머지는 무작위.

    처음 200개를 전체에서 뽑으면 리뷰 100개 이상인 게임이 적어 비교가 어렵다.
    그래서 확인용은 데이터셋에 리뷰가 100개 이상 있는 게임에서 무작위로 뽑는다.
    """
    many = games[games["Positive"] + games["Negative"] >= 100]
    pilot = many["AppID"].sample(min(N_PILOT, len(many)), random_state=SEED).tolist()
    rest = games.loc[~games["AppID"].isin(pilot), "AppID"].sample(frac=1, random_state=SEED).tolist()
    return pilot, rest


# ---------------------------------------------------------------- 마무리
PUBLIC_COLS = ["AppID", "Name", "release_date", "Positive", "Negative", "Recommendations", "Initial price",
               "Developers", "Publishers", "Genres", "n_languages", "ai", "dev_key", "prior_games",
               "prior_recs", *AI_FIELDS]


EMAIL = re.compile(r"[^\s,]+@[^\s,]+\.\w+")


def hide_emails(games):
    """이름 대신 이메일 주소를 적은 개발사는 주소를 가린다. 같은 주소는 같은 이름으로 바꾼다."""
    def hide(text):
        return EMAIL.sub(lambda m: "hidden" + hashlib.sha256(m[0].lower().encode()).hexdigest()[:8], text)

    games = games.copy()
    has_email = games["Developers"].fillna("").str.contains(EMAIL)
    for col in ["Developers", "Publishers"]:
        games[col] = games[col].map(hide, na_action="ignore")
    games.loc[has_email, "dev_key"] = games.loc[has_email, "Developers"].map(dev_key)
    return games


def report_missing(games, store, reviews):
    """값을 얻지 못한 게임의 비율. 한 집단이라도 5%를 넘으면 멈춰야 한다."""
    table = games[["AppID", "ai"]].merge(store, on="AppID", how="left").merge(reviews, on="AppID", how="left")
    missing = pd.DataFrame({"상점 정보": table["store_success"].ne(1).fillna(True).astype(bool),
                            "리뷰 수": table["status"].ne(OK)})
    rate = missing.groupby(table["ai"].map({0: "미공개", 1: "AI 공개"})).mean() * 100
    print("\n[값을 얻지 못한 게임의 비율, %] (기준 5% 이하)")
    print(rate.round(2).to_string())
    passed = bool((rate <= 5).all().all())
    print("  통과" if passed else "  기준을 벗어났습니다. 한 집단의 값이 더 많이 빠지면 비교가 치우칠 수 있으니 원인을 확인하세요.")
    return passed


def main(out_dir):
    out = Path(out_dir)
    work = out / "work"         # 중간 파일. 공개하지 않는다.
    work.mkdir(parents=True, exist_ok=True)
    session = requests.Session()

    print("[1단계] 데이터셋 읽기")
    step1 = work / "games_step1.csv"
    if step1.exists():
        games = pd.read_csv(step1)
        print(f"  저장된 파일 사용: {len(games):,}개")
    else:
        games, by_year = prepare_games(load_dataset())
        by_year.to_csv(out / "ai_share_by_year.csv", index=False)
        # 직접 확인용 50개. 공개 문구 원문이 들어 있으므로 공개하지 않는다.
        ai_games = games[games["ai"] == 1]
        sample = ai_games.sample(min(50, len(ai_games)), random_state=SEED)
        sample[["AppID", "AI disclosure", *AI_FIELDS]].to_csv(work / "check_ai_fields_50.csv", index=False)
        games[PUBLIC_COLS].to_csv(step1, index=False)

    pilot, rest = collection_order(games)
    store_raw, reviews_raw = work / "store_raw.jsonl", work / "reviews_raw.csv"
    try:
        collect_store(pilot + rest, store_raw, session)
        store = store_table(store_raw)
        free_ids = set(store.loc[store["store_is_free"].eq(True), "AppID"])
        upgrade_reviews(reviews_raw)
        print(f"\n[3단계] 리뷰 수: 확인용 {len(pilot)}개를 먼저 받습니다.")
        collect_reviews(pilot, free_ids, reviews_raw, session)
        if not check_sources(games, read_reviews(reviews_raw), "확인용"):
            return 1
        print("\n[3단계] 나머지 전부를 받습니다.")
        collect_reviews(rest, free_ids, reviews_raw, session)
    except TooManyFailures as error:
        print(f"\n{error} 지금까지 받은 값은 저장했습니다. 30분 뒤에 다시 실행해 주세요.")
        return 1

    reviews = read_reviews(reviews_raw)
    hide_emails(games).merge(store, on="AppID", how="left").to_csv(out / "games_2024.csv", index=False)
    reviews = reviews.sort_values("AppID")
    for col in ["api_positive", "api_negative"]:
        reviews[col] = reviews[col].astype("Int64")
    reviews.to_csv(out / "reviews_2024.csv", index=False)

    same = check_sources(games, reviews, "전체") and check_lost_reviews(games, reviews)
    complete = report_missing(games, store, reviews)
    print(f"\n저장 완료: {out}")
    print("  games_2024.csv, reviews_2024.csv, ai_share_by_year.csv")
    return 0 if same and complete else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Steam 게임 데이터 수집 (1~3단계)")
    parser.add_argument("--out", default="data", help="결과를 저장할 폴더")
    sys.exit(main(parser.parse_args().out))
