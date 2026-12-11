"""
Google Health API のリフレッシュトークンを取得するローカル用スクリプト (Lambda には含めない)

前提:
  1. Google Cloud で Google Health API を有効化し、OAuth クライアント (ウェブアプリ) を作成済み
     - 承認済みリダイレクト URI: https://www.google.com
     - 認証情報 JSON をダウンロードしておく
  2. OAuth 同意画面の「データアクセス」に以下のスコープを追加済み
  3. OAuth 同意画面の公開ステータスを「本番環境」にしている
     (「テスト」のままだとリフレッシュトークンが 7 日で失効する)
  4. Google Health アプリで Fitbit アカウントを Google アカウントへ移行済み

使い方:
  python etl/fitbit_to_s3/google_health_auth.py ~/Downloads/client_secret_xxx.json

表示された URL をブラウザで開いて許可 → リダイレクト先 (https://www.google.com/?code=...) の
URL をまるごと貼り付けると、Secrets Manager (prod/dashboard/fitbit) に追加すべき JSON が表示される。
このスクリプトは Secrets Manager へは書き込まない。
"""

import json
import sys
from urllib.parse import parse_qs, urlencode, urlparse

import requests

SCOPES = [
    "https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly",
    "https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly",
    "https://www.googleapis.com/auth/googlehealth.sleep.readonly",
]
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
IDENTITY_URL = "https://health.googleapis.com/v4/users/me/identity"


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(1)

    with open(sys.argv[1]) as f:
        creds = json.load(f)
    conf = creds.get("web") or creds.get("installed")
    client_id = conf["client_id"]
    client_secret = conf["client_secret"]
    redirect_uri = conf.get("redirect_uris", ["https://www.google.com"])[0]

    url = f"{AUTH_URL}?" + urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",  # リフレッシュトークンを発行させる
            "prompt": "consent",  # 再認可時も確実にリフレッシュトークンを返させる
        }
    )
    print("\n1. 次の URL をブラウザで開いて、すべての権限を許可してください:\n")
    print(url)
    pasted = input("\n2. リダイレクト先の URL (または code の値) を貼り付けてください:\n> ").strip()
    code = parse_qs(urlparse(pasted).query).get("code", [pasted])[0]

    resp = requests.post(
        TOKEN_URL,
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        sys.exit(f"トークン交換に失敗しました ({resp.status_code}): {resp.text}")
    tokens = resp.json()

    granted = set(tokens.get("scope", "").split())
    missing = [s for s in SCOPES if s not in granted]
    if missing:
        print(f"\n[警告] 許可されていないスコープがあります: {missing}")
    if "refresh_token" not in tokens:
        sys.exit("refresh_token が返されませんでした。https://myaccount.google.com/permissions でアプリのアクセスを削除してから再実行してください。")

    ident = requests.get(
        IDENTITY_URL,
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
        timeout=30,
    )
    if ident.status_code == 200:
        print(f"\nGoogle Health アカウント確認 OK: {ident.json()}")
    else:
        print(f"\n[警告] users.getIdentity が失敗しました ({ident.status_code}): {ident.text}")
        if "ACCOUNT_NOT_LINKED" in ident.text:
            print("Google Health アプリで Fitbit アカウントを Google アカウントへ移行してから再実行してください。")

    print("\n3. Secrets Manager の prod/dashboard/fitbit に以下のキーを追加してください:\n")
    print(
        json.dumps(
            {
                "GOOGLE_HEALTH_CLIENT_ID": client_id,
                "GOOGLE_HEALTH_CLIENT_SECRET": client_secret,
                "GOOGLE_HEALTH_REFRESH_TOKEN": tokens["refresh_token"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
