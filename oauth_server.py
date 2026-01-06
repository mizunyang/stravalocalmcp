import os
import urllib.parse
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, PlainTextResponse

load_dotenv()

APP = FastAPI()
ENV_PATH = Path(".env")

CLIENT_ID = os.getenv("STRAVA_CLIENT_ID")
CLIENT_SECRET = os.getenv("STRAVA_CLIENT_SECRET")
REDIRECT_URI = os.getenv("STRAVA_REDIRECT_URI", "http://127.0.0.1:8787/callback")

# 必要なscopeに調整：読み取りだけなら "read,activity:read" など
DEFAULT_SCOPE = os.getenv("STRAVA_SCOPE", "read,activity:read_all")

def upsert_env(key: str, value: str) -> None:
    """key=value を .env に追記/更新（簡易版）"""
    lines = []
    if ENV_PATH.exists():
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()

    new_line = f"{key}={value}"
    replaced = False
    out = []
    for line in lines:
        if line.strip().startswith(f"{key}="):
            out.append(new_line)
            replaced = True
        else:
            out.append(line)
    if not replaced:
        out.append(new_line)

    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


@APP.get("/", response_class=HTMLResponse)
def root():
    return """
    <h3>Strava OAuth Local Callback</h3>
    <p><a href="/login">/login</a> を開いて認可を開始</p>
    """


@APP.get("/login")
def login():
    if not CLIENT_ID or not CLIENT_SECRET:
        return PlainTextResponse("Missing STRAVA_CLIENT_ID / STRAVA_CLIENT_SECRET in .env", status_code=400)

    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "approval_prompt": "auto",
        "scope": DEFAULT_SCOPE,
        # 任意: CSRF対策でstateを入れるのが理想。最小実装なので省略。
    }
    url = "https://www.strava.com/oauth/authorize?" + urllib.parse.urlencode(params)
    return RedirectResponse(url)


@APP.get("/callback", response_class=HTMLResponse)
async def callback(request: Request):
    code = request.query_params.get("code")
    error = request.query_params.get("error")
    if error:
        return HTMLResponse(f"<h3>OAuth Error</h3><pre>{error}</pre>", status_code=400)
    if not code:
        return HTMLResponse("<h3>Missing code</h3>", status_code=400)

    # code -> token 交換
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            "https://www.strava.com/oauth/token",
            data={
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "code": code,
                "grant_type": "authorization_code",
            },
        )
    if r.status_code >= 400:
        return HTMLResponse(f"<h3>Token exchange failed</h3><pre>{r.text}</pre>", status_code=500)

    data = r.json()
    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    expires_at = data.get("expires_at")

    # .envに保存（ローカル用の簡易運用）
    if access_token:
        upsert_env("STRAVA_ACCESS_TOKEN", access_token)
    if refresh_token:
        upsert_env("STRAVA_REFRESH_TOKEN", refresh_token)
    if expires_at:
        upsert_env("STRAVA_EXPIRES_AT", str(expires_at))

    athlete = data.get("athlete", {})
    athlete_name = f'{athlete.get("firstname","")} {athlete.get("lastname","")}'.strip()

    return f"""
    <h3>OAuth Success ✅</h3>
    <p>Saved tokens into <code>.env</code>.</p>
    <ul>
      <li>athlete: {athlete_name or "(unknown)"}</li>
      <li>expires_at: {expires_at}</li>
    </ul>
    <p>次はあなたのMCPサーバを起動してください。</p>
    """


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("oauth_server:APP", host="127.0.0.1", port=8787, reload=False)
