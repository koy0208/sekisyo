"""
Google Health API (旧 Fitbit Web API の後継) → S3 Parquet ETL

旧 Fitbit Web API は 2026-10-30 に廃止されたため Google Health API v4 に移行した。
出力する Parquet のスキーマは旧実装と同一に保ち、mart_builder 側の変更を不要にしている。

  data/sleep/sleep.parquet                 total_sleep_hour, start_time, end_time, date
  data/steps/steps.parquet                 steps (文字列), date
  data/activity/activity.parquet           active_zone_minutes, date
  data/low_intensity/low_intensity.parquet low_intensity_minutes, date

イベント:
  {}                                                  → 直近 LOOKBACK_DAYS 日分 (昨日まで) を取得
  {"start_date": "2026-11-02", "end_date": "2026-12-11"} → 指定期間 (両端含む) をバックフィル

認証情報は Secrets Manager (FITBIT_SECRET_NAME) の以下のキーから読む:
  GOOGLE_HEALTH_CLIENT_ID / GOOGLE_HEALTH_CLIENT_SECRET / GOOGLE_HEALTH_REFRESH_TOKEN
取得・更新は google_health_auth.py を参照。
"""

import os
import json
import time
from datetime import date, datetime, timedelta, timezone
from io import BytesIO

import boto3
import botocore.exceptions
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import requests

# ---------------------------------------------------------------------------
# 定数
# ---------------------------------------------------------------------------
SECRET_NAME = os.environ.get("FITBIT_SECRET_NAME", "prod/dashboard/fitbit")
BUCKET = "fitbit-dashboard"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_BASE = "https://health.googleapis.com/v4/users/me"

JST = timezone(timedelta(hours=9))  # 日本は DST なし。tzdata 依存を避けるため固定オフセット
LOOKBACK_DAYS = 3  # 同期遅れを吸収するため、毎日直近 3 日分を取り直して上書きする
HEART_RATE_THRESHOLD = 90  # 5 分平均がこの bpm 以上の区間を「低強度運動」とみなす
HEART_RATE_WINDOW = "300s"  # 旧実装 (Fitbit 5min intraday) と同じ粒度
HEART_RATE_CHUNK_DAYS = 7  # heart-rate の rollUp は最大 14 日/リクエスト
DAILY_ROLLUP_CHUNK_DAYS = 90  # steps / AZM の dailyRollUp は最大 90 日/リクエスト
HTTP_TIMEOUT = 30

s3_client = boto3.client("s3")
secrets_client = boto3.client(
    "secretsmanager", region_name=os.environ.get("AWS_REGION", "ap-northeast-1")
)


# ---------------------------------------------------------------------------
# 認証
# ---------------------------------------------------------------------------
def get_secrets():
    resp = secrets_client.get_secret_value(SecretId=SECRET_NAME)
    return json.loads(resp["SecretString"])


def get_access_token():
    """
    リフレッシュトークンから Google OAuth のアクセストークンを取得する。
    Google のリフレッシュトークンは通常ローテーションされないが、
    万一新しいものが返された場合は Secrets Manager に保存する。
    """
    secrets = get_secrets()
    try:
        client_id = secrets["GOOGLE_HEALTH_CLIENT_ID"]
        client_secret = secrets["GOOGLE_HEALTH_CLIENT_SECRET"]
        refresh_token = secrets["GOOGLE_HEALTH_REFRESH_TOKEN"]
    except KeyError as e:
        raise RuntimeError(
            f"Secrets Manager ({SECRET_NAME}) に {e} がありません。"
            " google_health_auth.py で取得した値を登録してください。"
        ) from e

    resp = requests.post(
        TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=HTTP_TIMEOUT,
    )
    if resp.status_code != 200:
        hint = ""
        if "invalid_grant" in resp.text:
            hint = (
                " リフレッシュトークンが失効しています。OAuth 同意画面が「テスト」状態だと"
                " 7 日で失効するため「本番環境」に公開した上で google_health_auth.py で再取得してください。"
            )
        raise RuntimeError(f"アクセストークン取得失敗 ({resp.status_code}): {resp.text}{hint}")

    tokens = resp.json()
    new_refresh = tokens.get("refresh_token")
    if new_refresh and new_refresh != refresh_token:
        secrets["GOOGLE_HEALTH_REFRESH_TOKEN"] = new_refresh
        secrets_client.update_secret(SecretId=SECRET_NAME, SecretString=json.dumps(secrets))
        print("新しいリフレッシュトークンを Secrets Manager に保存しました。")
    return tokens["access_token"]


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def api_request(method, path, access_token, *, params=None, body=None, max_attempts=4):
    """Google Health API を呼ぶ。429 / 5xx は指数バックオフでリトライする。"""
    url = f"{API_BASE}/{path}"
    headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
    for attempt in range(1, max_attempts + 1):
        resp = requests.request(
            method, url, headers=headers, params=params, json=body, timeout=HTTP_TIMEOUT
        )
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code in (429, 500, 502, 503, 504) and attempt < max_attempts:
            wait = 2**attempt
            print(f"{path}: HTTP {resp.status_code}、{wait} 秒後にリトライ ({attempt}/{max_attempts})")
            time.sleep(wait)
            continue
        if "ACCOUNT_NOT_LINKED" in resp.text:
            raise RuntimeError(
                "Google アカウントが Google Health にリンクされていません。"
                " Google Health アプリで Fitbit アカウントを Google アカウントへ移行してください: "
                + resp.text
            )
        raise RuntimeError(f"API リクエスト失敗 {method} {path} ({resp.status_code}): {resp.text}")
    raise AssertionError("unreachable")


# ---------------------------------------------------------------------------
# 日付ユーティリティ
# ---------------------------------------------------------------------------
def civil_datetime(d):
    return {
        "date": {"year": d.year, "month": d.month, "day": d.day},
        "time": {"hours": 0, "minutes": 0, "seconds": 0, "nanos": 0},
    }


def civil_to_date_str(civil):
    dt = civil["date"]
    return f"{dt['year']:04d}-{dt['month']:02d}-{dt['day']:02d}"


def local_datetime(utc_str, offset_str):
    """'2026-11-01T12:54:00Z' + '32400s' → ローカル時刻の naive datetime"""
    utc = datetime.fromisoformat(utc_str.replace("Z", "+00:00"))
    offset = timedelta(seconds=float(str(offset_str).rstrip("s") or 0))
    return (utc + offset).replace(tzinfo=None)


def session_local_times(interval):
    """
    セッションの開始・終了をローカル時刻で返す。
    ドキュメント上は civilStartTime/civilEndTime があるが、実際の sleep レスポンスには
    含まれないことがあるため startTime + startUtcOffset から計算する。
    """
    start = local_datetime(interval["startTime"], interval.get("startUtcOffset", "0s"))
    end = local_datetime(interval["endTime"], interval.get("endUtcOffset", "0s"))
    return start, end


def jst_midnight_utc(d):
    return datetime(d.year, d.month, d.day, tzinfo=JST).astimezone(timezone.utc)


def rfc3339(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def chunks(start, end_inclusive, size_days):
    """[start, end_inclusive] を size_days 日ごとの (chunk_start, chunk_end_exclusive) に分割"""
    cur = start
    while cur <= end_inclusive:
        nxt = min(cur + timedelta(days=size_days), end_inclusive + timedelta(days=1))
        yield cur, nxt
        cur = nxt


def paginate_post(path, access_token, body):
    points = []
    req = dict(body)
    while True:
        res = api_request("POST", path, access_token, body=req)
        points.extend(res.get("rollupDataPoints", []))
        token = res.get("nextPageToken")
        if not token:
            return points
        req = {**body, "pageToken": token}


def daily_rollup(data_type, start, end_inclusive, access_token):
    points = []
    for c_start, c_end in chunks(start, end_inclusive, DAILY_ROLLUP_CHUNK_DAYS):
        points.extend(
            paginate_post(
                f"dataTypes/{data_type}/dataPoints:dailyRollUp",
                access_token,
                {
                    "range": {"start": civil_datetime(c_start), "end": civil_datetime(c_end)},
                    "windowSizeDays": 1,
                },
            )
        )
    return points


# ---------------------------------------------------------------------------
# データ取得
# ---------------------------------------------------------------------------
def fetch_steps(start, end_inclusive, access_token):
    rows = []
    for p in daily_rollup("steps", start, end_inclusive, access_token):
        # 未装着日は値フィールド自体が省略される → 行を作らない
        if "steps" not in p:
            continue
        rows.append(
            {
                # 旧データとの互換のため文字列で保存 (mart_builder は TRY_CAST している)
                "steps": str(p["steps"].get("countSum", "0")),
                "date": civil_to_date_str(p["civilStartTime"]),
            }
        )
    return pd.DataFrame(rows, columns=["steps", "date"])


def fetch_active_zone_minutes(start, end_inclusive, access_token):
    rows = []
    for p in daily_rollup("active-zone-minutes", start, end_inclusive, access_token):
        v = p.get("activeZoneMinutes")
        if v is None:
            continue
        # 各値は加算済み AZM (fat burn = 1/分, cardio・peak = 2/分) なので単純合計で旧 API と一致する
        total = sum(
            float(v.get(k, 0))
            for k in ("sumInFatBurnHeartZone", "sumInCardioHeartZone", "sumInPeakHeartZone")
        )
        rows.append({"active_zone_minutes": total, "date": civil_to_date_str(p["civilStartTime"])})
    df = pd.DataFrame(rows, columns=["active_zone_minutes", "date"])
    return df.astype({"active_zone_minutes": "float64"})


def fetch_low_intensity(start, end_inclusive, access_token):
    """5 分平均心拍が閾値以上の区間数を日別に数える (旧実装と同じ定義)"""
    counts = {}
    for c_start, c_end in chunks(start, end_inclusive, HEART_RATE_CHUNK_DAYS):
        points = paginate_post(
            "dataTypes/heart-rate/dataPoints:rollUp",
            access_token,
            {
                "range": {
                    "startTime": rfc3339(jst_midnight_utc(c_start)),
                    "endTime": rfc3339(jst_midnight_utc(c_end)),
                },
                "windowSize": HEART_RATE_WINDOW,
                "pageSize": 10000,
            },
        )
        for p in points:
            hr = p.get("heartRate")
            if not hr or hr.get("beatsPerMinuteAvg") is None:
                continue
            ts = datetime.fromisoformat(p["startTime"].replace("Z", "+00:00"))
            d = ts.astimezone(JST).date()
            if not (start <= d <= end_inclusive):
                continue
            d = d.isoformat()
            counts.setdefault(d, 0)
            if hr["beatsPerMinuteAvg"] >= HEART_RATE_THRESHOLD:
                counts[d] += 1
    rows = [{"low_intensity_minutes": n, "date": d} for d, n in sorted(counts.items())]
    df = pd.DataFrame(rows, columns=["low_intensity_minutes", "date"])
    return df.astype({"low_intensity_minutes": "int64"})


def fetch_sleep(start, end_inclusive, access_token):
    """
    起床日 (civil end date) が期間内の睡眠セッションを取得する。
    旧 API の dateOfSleep も起床日基準なので date の意味は変わらない。
    sleep は start_time でのフィルタ不可・pageSize 上限 25。
    """
    end_exclusive = end_inclusive + timedelta(days=1)
    params = {
        "filter": (
            f'sleep.interval.civil_end_time >= "{start.isoformat()}" AND '
            f'sleep.interval.civil_end_time < "{end_exclusive.isoformat()}"'
        ),
        "pageSize": 25,
    }
    rows = []
    while True:
        res = api_request("GET", "dataTypes/sleep/dataPoints", access_token, params=params)
        for dp in res.get("dataPoints", []):
            s = dp.get("sleep")
            if not s:
                continue
            local_start, local_end = session_local_times(s["interval"])
            # minutesAsleep = LIGHT + DEEP + REM (stages) / ASLEEP (classic)。
            # 旧 Fitbit API の minutesAsleep とは短い覚醒の扱いが異なり、10〜20 分ほど長めに出る
            minutes_asleep = float((s.get("summary") or {}).get("minutesAsleep", 0))
            rows.append(
                {
                    "total_sleep_hour": minutes_asleep / 60,
                    "start_time": local_start.strftime("%Y-%m-%dT%H:%M:%S.000"),
                    "end_time": local_end.strftime("%Y-%m-%dT%H:%M:%S.000"),
                    "date": local_end.date().isoformat(),  # 旧 API の dateOfSleep と同じく起床日
                }
            )
        token = res.get("nextPageToken")
        if not token:
            break
        params["pageToken"] = token
    df = pd.DataFrame(rows, columns=["total_sleep_hour", "start_time", "end_time", "date"])
    return df.astype({"total_sleep_hour": "float64"})


# ---------------------------------------------------------------------------
# S3
# ---------------------------------------------------------------------------
def upsert_to_s3(new_df, key):
    """
    既存 Parquet のうち new_df に含まれる日付の行を置き換えて保存する。
    (旧実装の drop_duplicates だと値が変わった日が二重計上されていた)
    取得できなかった日付の既存行は消さない。
    """
    if new_df.empty:
        print(f"{key}: 新規データなし、スキップ")
        return

    try:
        body = s3_client.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        existing = pd.read_parquet(BytesIO(body))
    except botocore.exceptions.ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchKey":
            raise
        existing = pd.DataFrame(columns=new_df.columns)

    dates = set(new_df["date"])
    kept = existing[~existing["date"].isin(dates)]
    frames = [kept, new_df] if not kept.empty else [new_df]
    merged = pd.concat(frames, ignore_index=True).astype(new_df.dtypes.to_dict())
    merged = merged.sort_values("date", kind="stable").reset_index(drop=True)

    buf = BytesIO()
    pq.write_table(pa.Table.from_pandas(merged, preserve_index=False), buf)
    buf.seek(0)
    s3_client.upload_fileobj(buf, BUCKET, key)
    print(
        f"{key}: {len(dates)} 日分を更新 (置換 {len(existing) - len(kept)} 行 → 新規 {len(new_df)} 行, 合計 {len(merged)} 行)"
    )


# ---------------------------------------------------------------------------
# エントリポイント
# ---------------------------------------------------------------------------
DATASETS = [
    ("sleep", fetch_sleep, "data/sleep/sleep.parquet"),
    ("steps", fetch_steps, "data/steps/steps.parquet"),
    ("activity", fetch_active_zone_minutes, "data/activity/activity.parquet"),
    ("low_intensity", fetch_low_intensity, "data/low_intensity/low_intensity.parquet"),
]


def resolve_range(event):
    event = event or {}
    if event.get("start_date") or event.get("end_date"):
        start = date.fromisoformat(event["start_date"])
        end = date.fromisoformat(event.get("end_date") or event["start_date"])
    else:
        end = datetime.now(JST).date() - timedelta(days=1)
        start = end - timedelta(days=LOOKBACK_DAYS - 1)
    if start > end:
        raise ValueError(f"start_date ({start}) が end_date ({end}) より後です")
    return start, end


def handler(event, context):
    start, end = resolve_range(event)
    print(f"対象期間: {start} 〜 {end}")

    access_token = get_access_token()

    # 1 データセットの失敗で他を止めない。失敗があれば最後に例外にして Lambda をエラー扱いにする
    failures = {}
    for name, fetch, key in DATASETS:
        try:
            df = fetch(start, end, access_token)
            upsert_to_s3(df, key)
        except Exception as e:  # noqa: BLE001
            print(f"[ERROR] {name}: {e}")
            failures[name] = str(e)

    if failures:
        raise RuntimeError(f"一部のデータ取得に失敗しました: {json.dumps(failures, ensure_ascii=False)}")

    return {
        "statusCode": 200,
        "body": json.dumps(
            {"message": "Google Health データの取得・S3 保存が完了しました", "start": str(start), "end": str(end)},
            ensure_ascii=False,
        ),
    }
