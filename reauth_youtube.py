#!/usr/bin/env python3
"""Script to re-authenticate YouTube and save credentials for droopy-dog channel."""

import os
import sys
from pathlib import Path
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/youtube.upload",
]

WORKSPACE_DIR = Path("/Users/umeda.yoshinao/orca/workspaces/takeout-media-bridge/goldeye")


def main():
    client_secrets_file = WORKSPACE_DIR / "client_secret.json"
    if not client_secrets_file.is_file():
        print(f"Error: {client_secrets_file} not found!")
        sys.exit(1)

    flow = InstalledAppFlow.from_client_secrets_file(
        str(client_secrets_file),
        scopes=SCOPES,
    )

    print("\n" + "=" * 70)
    print("🔑 YouTube 認証を開始します。")
    print("ブラウザが開いたら、Googleアカウントでログイン後、")
    print("必ず【droopy-dog】チャンネルを選択して承認してください。")
    print("=" * 70 + "\n", flush=True)

    creds = flow.run_local_server(
        port=0,
        open_browser=True,
        authorization_prompt_message="ブラウザが開かない場合は以下のURLをクリックしてください：\n{url}\n",
    )

    cred_path = WORKSPACE_DIR / "youtube_credentials.json"
    if cred_path.is_file():
        backup_path = WORKSPACE_DIR / "youtube_credentials.json.yu.bak"
        cred_path.rename(backup_path)
        print(f"Backed up previous credentials to {backup_path.name}")

    cred_path.write_text(creds.to_json())
    print(f"Saved new credentials to {cred_path}")

    # Verify authenticated channel
    youtube = build("youtube", "v3", credentials=creds)
    resp = youtube.channels().list(part="snippet,statistics", mine=True).execute()
    for item in resp.get("items", []):
        print("\n" + "=" * 70)
        print("🎉 認証が正常に完了しました！")
        print("チャンネル名:", item["snippet"]["title"])
        print("チャンネルID:", item["id"])
        print("カスタムURL:", item["snippet"].get("customUrl", "なし"))
        print("動画数:", item["statistics"]["videoCount"])
        print("=" * 70 + "\n")


if __name__ == "__main__":
    main()
