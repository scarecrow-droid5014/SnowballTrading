import base64
import datetime
import hashlib
import hmac
import os
import time
import json
import math
import re
import numpy as np
import pandas as pd
import requests
import streamlit as st
import yfinance as yf

st.set_page_config(
    page_title="TQQQ→UPRO 스노우볼 매매 앱",
    page_icon="❄️",
    layout="centered",
    initial_sidebar_state="collapsed",
)

# 모바일 친화적 스타일링
st.markdown(
    """
    <style>
    .block-container { padding-top: 1.5rem; padding-bottom: 3rem; max-width: 560px; }
    .order-card { background-color: #f8f9fa; border-radius: 12px; padding: 14px; border: 1px solid #e9ecef; margin-bottom: 12px; }
    .buy-box { background-color: #e8f5e9; border-radius: 10px; padding: 12px; color: #1b5e20; }
    .sell-box { background-color: #ffebee; border-radius: 10px; padding: 12px; color: #b71c1c; }
    .guide-banner { background-color: #fff3cd; color: #856404; padding: 8px 12px; border-radius: 8px; font-weight: 600; font-size: 0.85rem; margin-top: 8px; }
    .user-badge { background-color: #eef2ff; color: #3730a3; padding: 8px 12px; border-radius: 8px; font-size: 0.85rem; font-weight: 600; margin-bottom: 10px; }
    .transfer-badge { background-color: #e0f2fe; color: #0369a1; padding: 10px 14px; border-radius: 8px; font-size: 0.88rem; font-weight: 600; margin-bottom: 12px; }
    </style>
    """,
    unsafe_allow_html=True,
)


# --- GitHub API 영구 저장소 연동 ---
def get_github_config():
    token = st.secrets.get("GITHUB_TOKEN", "")
    repo = st.secrets.get("GITHUB_REPO", "scarecrow-droid5014/SnowballTrading")
    return token, repo


def sanitize_username(username: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9가-힣_-]", "", username.strip().lower())
    return cleaned[:30]


PIN_ITERATIONS = 600_000
AUTO_LOGIN_TTL = 30 * 24 * 60 * 60


def is_legacy_pin_hash(stored_hash: str) -> bool:
    return isinstance(stored_hash, str) and re.fullmatch(r"[0-9a-f]{64}", stored_hash) is not None


def hash_pin(pin: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.strip().encode("utf-8"), salt, PIN_ITERATIONS)
    return f"{salt.hex()}:{digest.hex()}"


def verify_pin(pin: str, stored_hash: str) -> bool:
    if not isinstance(stored_hash, str):
        return False
    if is_legacy_pin_hash(stored_hash):
        return hmac.compare_digest(hashlib.sha256(pin.strip().encode("utf-8")).hexdigest(), stored_hash)
    if not re.fullmatch(r"[0-9a-f]{32}:[0-9a-f]{64}", stored_hash):
        return False
    salt, expected = stored_hash.split(":")
    digest = hashlib.pbkdf2_hmac("sha256", pin.strip().encode("utf-8"), bytes.fromhex(salt), PIN_ITERATIONS)
    return hmac.compare_digest(digest.hex(), expected)


def auto_login_secret():
    # Separate signing secret preferred; domain-separated fallback preserves deployment compatibility.
    secret = st.secrets.get("AUTO_LOGIN_SECRET", "") or get_github_config()[0]
    return hashlib.sha256(("snowball-personal-auto-v2:" + str(secret)).encode()).digest() if secret else None


def sign_auto_token(username: str, pin_hash: str, expires: int) -> str:
    secret = auto_login_secret()
    if not secret:
        return ""
    message = json.dumps([username, pin_hash, expires], ensure_ascii=False, separators=(",", ":"))
    return hmac.new(secret, message.encode("utf-8"), hashlib.sha256).hexdigest()


def make_auto_token(username: str, pin_hash: str) -> str:
    expires = int(time.time()) + AUTO_LOGIN_TTL
    signature = sign_auto_token(username, pin_hash, expires)
    return f"v2.{expires}.{signature}" if signature else ""


def verify_auto_token(username: str, pin_hash: str, token: str) -> bool:
    if is_legacy_pin_hash(pin_hash) or not re.fullmatch(r"v2\.[0-9]{1,12}\.[0-9a-f]{64}", token):
        return False
    _, expires_text, signature = token.split(".")
    expires = int(expires_text)
    now = int(time.time())
    if not now < expires <= now + AUTO_LOGIN_TTL:
        return False
    expected = sign_auto_token(username, pin_hash, expires)
    return bool(expected) and hmac.compare_digest(expected, signature)


def migrate_pin(username: str, existing_data: dict, sha: str, new_hash: str):
    # Update only the PIN field, preserving every existing investment field.
    token, repo = get_github_config()
    if not token or not sha:
        return None, "인증 전환에 필요한 저장소 정보가 없습니다."
    payload = dict(existing_data)
    payload["pin_hash"] = new_hash
    url = f"https://api.github.com/repos/{repo}/contents/user_data/{sanitize_username(username)}.json"
    body = {"message": "Upgrade PIN hash", "sha": sha,
            "content": base64.b64encode(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")).decode("utf-8")}
    try:
        response = requests.put(url, headers={"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}, json=body, timeout=10)
        if response.status_code == 200:
            new_sha = response.json().get("content", {}).get("sha")
            if new_sha:
                return new_sha, None
    except (requests.RequestException, ValueError):
        pass
    return None, "인증 전환을 저장하지 못했습니다. 기존 데이터는 덮어쓰지 않았습니다. 다시 로그인해 주세요."


def load_user_from_github(username: str):
    token, repo = get_github_config()
    if not token:
        return None, None, "Streamlit Secrets에 GITHUB_TOKEN이 설정되지 않았습니다."

    safe_user = sanitize_username(username)
    if not safe_user:
        return None, None, "올바른 닉네임을 입력해 주세요."

    url = f"https://api.github.com/repos/{repo}/contents/user_data/{safe_user}.json"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }
    res = requests.get(url, headers=headers, timeout=10)
    if res.status_code == 200:
        body = res.json()
        raw_content = base64.b64decode(body["content"]).decode("utf-8")
        return json.loads(raw_content), body["sha"], None
    elif res.status_code == 404:
        return None, None, None
    else:
        return None, None, f"GitHub 조회 오류 ({res.status_code}): {res.text}"


def save_user_to_github(username: str, pin_hash: str, cfg: dict, overrides: dict, sha: str = None):
    token, repo = get_github_config()
    if not token:
        return None, "Streamlit Secrets에 GITHUB_TOKEN이 설정되지 않았습니다."

    safe_user = sanitize_username(username)
    url = f"https://api.github.com/repos/{repo}/contents/user_data/{safe_user}.json"
    headers = {
        "Authorization": f"token {token}",
        "Accept": "application/vnd.github.v3+json",
    }

    if not sha:
        check_res = requests.get(url, headers=headers, timeout=10)
        if check_res.status_code != 404:
            return None, "계정이 이미 존재하거나 조회에 실패했습니다. 다시 로그인해 주세요."

    payload_obj = {
        "username": safe_user,
        "pin_hash": pin_hash,
        "updated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cfg": cfg,
        "overrides": overrides,
    }
    encoded_content = base64.b64encode(
        json.dumps(payload_obj, ensure_ascii=False, indent=2).encode("utf-8")
    ).decode("utf-8")

    body = {
        "message": f"Update user data: {safe_user}",
        "content": encoded_content,
    }
    if sha:
        body["sha"] = sha

    put_res = requests.put(url, headers=headers, json=body, timeout=10)
    if put_res.status_code in (200, 201):
        return put_res.json().get("content", {}).get("sha"), None
    elif put_res.status_code in (409, 422):
        return sha, "저장 충돌: 다른 세션의 데이터를 보호하기 위해 저장하지 않았습니다. 다시 로그인해 주세요."
    else:
        return sha, f"GitHub 저장 실패 ({put_res.status_code}): {put_res.text}"


# --- 캐시 버킷 계산 (토요일 정오 12시 이전 5분 단위, 정오 이후 자동 갱신) ---
def get_cache_bucket() -> str:
    now_kst = pd.Timestamp.now(tz="Asia/Seoul")
    if now_kst.weekday() == 5 and now_kst.hour < 12:
        return f"sat_am_{now_kst.strftime('%Y%m%d_%H')}_{now_kst.minute // 5}"
    return f"normal_{now_kst.strftime('%Y%m%d_%H')}"


# --- 실시간 최신 원/달러 환율 조회 ---
def fetch_realtime_fx() -> float | None:
    try:
        ticker = yf.Ticker("KRW=X")
        last_price = ticker.fast_info.get("lastPrice")
        if last_price and float(last_price) > 500:
            return float(last_price)
        intraday = ticker.history(period="1d", interval="1m")
        if intraday is not None and not intraday.empty:
            return float(intraday["Close"].iloc[-1])
    except Exception:
        pass
    return None


# --- 주가 및 실시간 환율 데이터 수집 ---
@st.cache_data(ttl=1800)
def load_market_data(cache_bucket: str):
    tqqq = yf.download("TQQQ", period="5y", interval="1d", progress=False, auto_adjust=False)
    upro = yf.download("UPRO", period="5y", interval="1d", progress=False, auto_adjust=False)
    fx_raw = yf.download("KRW=X", period="5y", interval="1d", progress=False, auto_adjust=False)

    if tqqq is None or upro is None or tqqq.empty or upro.empty:
        return pd.DataFrame(), pd.DataFrame()

    live_fx_now = fetch_realtime_fx()

    fx_df = pd.DataFrame()
    if fx_raw is not None and not fx_raw.empty:
        if isinstance(fx_raw.columns, pd.MultiIndex):
            fx_raw.columns = fx_raw.columns.get_level_values(0)
        fx_df = fx_raw.reset_index()
        fx_df["Date"] = pd.to_datetime(fx_df["Date"]).dt.tz_localize(None)
        fx_df = fx_df[["Date", "Close"]].rename(columns={"Close": "FX"}).sort_values("Date")

    processed = []
    for df in (tqqq, upro):
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        df = df.reset_index()
        df["Date"] = pd.to_datetime(df["Date"]).dt.tz_localize(None)
        df = df.sort_values("Date").reset_index(drop=True)
        df["MA200"] = df["Close"].rolling(window=200).mean()
        if not fx_df.empty:
            df = pd.merge_asof(df, fx_df, on="Date", direction="backward")
            df["FX"] = df["FX"].bfill().fillna(live_fx_now or 1350.0)
        else:
            df["FX"] = live_fx_now or 1350.0

        # 가장 최근 영업일의 환율을 실시간 호가로 동기화
        if live_fx_now is not None and not df.empty:
            df.loc[df.index[-1], "FX"] = live_fx_now

        processed.append(df)

    t_df, u_df = processed[0], processed[1]
    common_dates = set(t_df["Date"]).intersection(set(u_df["Date"]))
    t_df = t_df[t_df["Date"].isin(common_dates)].sort_values("Date").reset_index(drop=True)
    u_df = u_df[u_df["Date"].isin(common_dates)].sort_values("Date").reset_index(drop=True)
    return t_df, u_df


def get_week_key(dt: pd.Timestamp) -> str:
    iso = dt.isocalendar()
    return f"{iso.year}-{iso.week:02d}"


# --- 단일 자산 시뮬레이션 엔진 (실시간 환율 + 달러/원화 예수금 분리 + 수동 수정 + 위기추가금 통합) ---
def simulate_asset_engine(
    raw_df: pd.DataFrame,
    start_date: datetime.date,
    init_shares: int,
    init_cash_krw: float,
    init_cash_usd: float,
    buy_band_pct: float,
    sell_band_pct: float,
    tot_buy_steps: int,
    tot_sell_steps: int,
    extra_amt: float,
    extra_step: int,
    monthly_in_map: dict,
    default_monthly_in: float,
    thresh_asset: float,
    monthly_out: float,
    asset_stock_ratio_pct: int,
    rebal_months: int,
    use_ma200: bool,
    sgov_rate_pct: float,
    use_live_fx: bool,
    fixed_fx_rate: float,
    manual_overrides: dict,
):
    raw_df = raw_df.copy()
    raw_df["WeekKey"] = raw_df["Date"].apply(get_week_key)

    weekly_stats = (
        raw_df.groupby("WeekKey")
        .agg(High=("High", "max"), Low=("Low", "min"))
        .to_dict("index")
    )
    all_weeks = sorted(weekly_stats.keys())

    effective_start = start_date
    if init_shares == 0 and init_cash_krw == 0 and init_cash_usd == 0 and manual_overrides:
        earliest_ov = datetime.date.fromisoformat(min(manual_overrides.keys()))
        if earliest_ov < effective_start:
            effective_start = earliest_ov

    start_ts = pd.Timestamp(effective_start)
    df = raw_df[raw_df["Date"] >= start_ts].reset_index(drop=True)
    if df.empty:
        df = raw_df.tail(1).reset_index(drop=True)

    first_price = float(df.loc[0, "Close"])
    first_fx = float(df.loc[0, "FX"]) if use_live_fx else float(fixed_fx_rate)
    first_week = df.loc[0, "WeekKey"]

    exact_prev_week_high = first_price
    exact_prev_week_low = first_price
    if first_week in all_weeks:
        idx = all_weeks.index(first_week)
        if idx > 0:
            prev_wk = all_weeks[idx - 1]
            exact_prev_week_high = weekly_stats[prev_wk]["High"]
            exact_prev_week_low = weekly_stats[prev_wk]["Low"]

    shares = int(init_shares)
    cash_krw = float(init_cash_krw)
    cash_usd = float(init_cash_usd)
    initial_principal_krw = (shares * first_price * first_fx) + cash_krw + (cash_usd * first_fx)

    stock_ratio = asset_stock_ratio_pct / 100.0
    daily_interest = (sgov_rate_pct / 100.0) / 252.0
    buy_band = 1.0 + (buy_band_pct / 100.0)
    sell_band = 1.0 + (sell_band_pct / 100.0)

    buy_step = 1
    sell_step = 1
    last_sold_week_high = 0.0
    last_traded_week = None
    has_triggered_ma200 = False

    total_extra_injected = 0.0
    total_monthly_injected = 0.0
    total_manual_principal_delta = 0.0
    total_withdrawal = 0.0

    cur_week = first_week
    same_week_prior = raw_df[(raw_df["WeekKey"] == first_week) & (raw_df["Date"] < start_ts)]
    if not same_week_prior.empty:
        cur_week_high = max(float(same_week_prior["High"].max()), float(df.loc[0, "High"]))
        cur_week_low = min(float(same_week_prior["Low"].min()), float(df.loc[0, "Low"]))
    else:
        cur_week_high = float(df.loc[0, "High"])
        cur_week_low = float(df.loc[0, "Low"])

    last_rebal_date = df.loc[0, "Date"]
    prev_month = df.loc[0, "Date"].month

    daily_records = []
    withdrawals_by_date = {}
    auto_events = []

    for i, row in df.iterrows():
        dt = row["Date"]
        date_str = dt.strftime("%Y-%m-%d")
        high = float(row["High"])
        low = float(row["Low"])
        close = float(row["Close"])
        cur_ma200 = None if pd.isna(row["MA200"]) else float(row["MA200"])
        day_fx = float(row["FX"]) if use_live_fx else float(fixed_fx_rate)
        week_num = row["WeekKey"]

        if week_num != cur_week:
            exact_prev_week_high = cur_week_high
            exact_prev_week_low = cur_week_low
            cur_week_high = high
            cur_week_low = low
            cur_week = week_num
        else:
            cur_week_high = max(cur_week_high, high)
            cur_week_low = min(cur_week_low, low)

        if i > 0:
            cash_krw += cash_krw * daily_interest
            cash_usd += cash_usd * daily_interest

        # 월초 적립 및 임계자산 초과 시 인출
        withdrawn_today = 0.0
        day_actions = []
        if dt.month != prev_month:
            cur_tot_asset = cash_krw + ((cash_usd + shares * close) * day_fx)
            m_dep = monthly_in_map.get(date_str, default_monthly_in)
            if cur_tot_asset < thresh_asset:
                if m_dep > 0:
                    cash_krw += m_dep
                    total_monthly_injected += m_dep
                    day_actions.append(f"💰 적립 +{m_dep:,.0f}원")
            else:
                if monthly_out > 0:
                    rem_out = monthly_out
                    if cash_krw >= rem_out:
                        cash_krw -= rem_out
                        rem_out = 0.0
                    else:
                        rem_out -= cash_krw
                        cash_krw = 0.0

                    if rem_out > 0:
                        usd_krw_val = cash_usd * day_fx
                        if usd_krw_val >= rem_out:
                            cash_usd -= rem_out / day_fx
                            rem_out = 0.0
                        else:
                            rem_out -= usd_krw_val
                            cash_usd = 0.0

                    if rem_out > 0:
                        sell_sh = math.ceil(rem_out / (close * day_fx))
                        actual_sold = min(shares, sell_sh)
                        shares -= actual_sold
                        leftover_krw = (actual_sold * close * day_fx) - rem_out
                        if leftover_krw > 0:
                            cash_krw += leftover_krw
                        day_actions.append(f"📤 UPRO이체 -{monthly_out:,.0f}원({actual_sold}주 매도)")
                    else:
                        day_actions.append(f"📤 UPRO이체 -{monthly_out:,.0f}원")
                    total_withdrawal += monthly_out
                    withdrawn_today = monthly_out
        prev_month = dt.month
        withdrawals_by_date[date_str] = withdrawn_today

        trade_note = ""

        # 1. 사용자가 수정(덮어쓰기) 또는 수동 입력한 날짜
        if date_str in manual_overrides:
            ov = manual_overrides[date_str]
            action_type = ov.get("action", "auto")

            if action_type == "skip":
                trade_note = "🚫 미체결 처리 (자동 체결 건너뜀)"
            else:
                prev_tot_val = cash_krw + ((cash_usd + shares * close) * day_fx)
                new_shares = int(ov["shares"])
                ov_krw = float(ov.get("cash_krw", 0))
                ov_usd = float(ov.get("cash_usd", 0.0))
                new_tot_val = ov_krw + ((ov_usd + new_shares * close) * day_fx)
                cash_desc = f"{ov_krw:,.0f}원 + ${ov_usd:,.2f}" if ov_usd > 0 else f"{ov_krw:,.0f}원"

                if action_type == "deposit":
                    delta_val = new_tot_val - prev_tot_val
                    total_manual_principal_delta += delta_val
                    sign = "+" if delta_val >= 0 else ""
                    trade_note = f"💵 입출금 원금반영 ({sign}{delta_val:,.0f}원 → {new_shares:,}주 / {cash_desc})"
                elif action_type == "buy" or (action_type == "auto" and new_shares > shares):
                    if prev_tot_val == 0 and new_tot_val > 0:
                        total_manual_principal_delta += new_tot_val
                    disp_step = min(buy_step, tot_buy_steps)
                    trade_note = f"✏️ 실전 매수 {disp_step}단계 ({new_shares:,}주 / {cash_desc})"
                    buy_step = min(tot_buy_steps + 1, buy_step + 1)
                    sell_step = 1
                    last_traded_week = week_num
                elif action_type == "sell" or (action_type == "auto" and new_shares < shares):
                    trade_note = f"✏️ 실전 매도 {sell_step}회차 ({new_shares:,}주 / {cash_desc})"
                    if new_shares == 0:
                        sell_step = 1
                    else:
                        sell_step = 1 if sell_step >= tot_sell_steps else (sell_step + 1)
                    buy_step = 1
                    has_triggered_ma200 = False
                    last_traded_week = week_num
                elif action_type == "rebal":
                    trade_note = f"⚖️ 실전 리밸런싱 ({new_shares:,}주 / {cash_desc})"
                    buy_step = 1
                    sell_step = 1
                    has_triggered_ma200 = False
                    last_traded_week = week_num
                else:
                    delta_val = new_tot_val - prev_tot_val
                    if abs(delta_val) >= 1000:
                        total_manual_principal_delta += delta_val
                        sign = "+" if delta_val >= 0 else ""
                        trade_note = f"✏️ 실전 잔고·원금 반영 ({sign}{delta_val:,.0f}원 · {new_shares:,}주 / {cash_desc})"
                    else:
                        trade_note = f"✏️ 실전 잔고 보정 ({new_shares:,}주 / {cash_desc})"

                shares = new_shares
                cash_krw = ov_krw
                cash_usd = ov_usd

        # 2. 수정되지 않은 날짜는 계속 자동 체결 엔진 작동
        elif i > 0:
            target_buy_price = exact_prev_week_low * buy_band
            target_sell_price = exact_prev_week_high * sell_band

            is_crossing_up_ma200 = False
            if use_ma200 and not has_triggered_ma200 and buy_step == 1:
                prev_row = df.iloc[i - 1]
                prev_ma200 = None if pd.isna(prev_row["MA200"]) else float(prev_row["MA200"])
                if prev_ma200 is not None and cur_ma200 is not None:
                    if float(prev_row["Close"]) <= prev_ma200 and close > cur_ma200:
                        is_crossing_up_ma200 = True

            # 정기 리밸런싱
            if rebal_months > 0 and (shares > 0 or cash_krw > 0 or cash_usd > 0):
                months_passed = (dt.year - last_rebal_date.year) * 12 + (dt.month - last_rebal_date.month)
                if months_passed >= rebal_months:
                    tot_asset_usd = (cash_krw / day_fx) + cash_usd + (shares * close)
                    target_shares = math.floor((tot_asset_usd * stock_ratio) / close)
                    delta_shares = target_shares - shares

                    if delta_shares > 0:
                        cost_usd = delta_shares * close
                        if cash_usd >= cost_usd:
                            cash_usd -= cost_usd
                        else:
                            needed_usd = cost_usd - cash_usd
                            cash_usd = 0.0
                            cash_krw = max(0.0, cash_krw - (needed_usd * day_fx))
                    elif delta_shares < 0:
                        cash_usd += abs(delta_shares) * close

                    shares = target_shares
                    buy_step = 1
                    sell_step = 1
                    has_triggered_ma200 = False
                    last_rebal_date = dt
                    trade_note = f"⚖️ 정기 리밸런싱({asset_stock_ratio_pct}:{100 - asset_stock_ratio_pct})"
                    last_traded_week = week_num
                    auto_events.append({
                        "date": date_str,
                        "note": trade_note,
                        "shares": shares,
                        "cash_krw": round(cash_krw),
                        "cash_usd": round(cash_usd, 2),
                        "action": "rebal",
                    })

            # 그리드 매수 / 매도
            if trade_note == "":
                if week_num == last_traded_week and not is_crossing_up_ma200:
                    pass
                else:
                    is_grid_buy = low <= target_buy_price
                    tot_cash_usd_equiv = cash_usd + (cash_krw / day_fx)
                    can_buy_cond = tot_cash_usd_equiv > 0 or (extra_step > 0 and buy_step == extra_step and extra_amt > 0)
                    if buy_step <= tot_buy_steps and (is_grid_buy or is_crossing_up_ma200) and can_buy_cond:
                        if extra_step > 0 and buy_step == extra_step and extra_amt > 0:
                            cash_krw += extra_amt
                            total_extra_injected += extra_amt
                            day_actions.append(f"🆘 위기투입 +{extra_amt:,.0f}원")

                        tot_cash_usd_equiv = cash_usd + (cash_krw / day_fx)
                        fraction = 1.0 / (tot_buy_steps - buy_step + 1)
                        buy_price_usd = close if is_crossing_up_ma200 else target_buy_price
                        bought_shares = math.floor((tot_cash_usd_equiv * fraction) / buy_price_usd)
                        if bought_shares > 0:
                            cost_usd = bought_shares * buy_price_usd
                            if cash_usd >= cost_usd:
                                cash_usd -= cost_usd
                            else:
                                needed_usd = cost_usd - cash_usd
                                cash_usd = 0.0
                                cash_krw = max(0.0, cash_krw - (needed_usd * day_fx))

                            shares += bought_shares
                            if is_crossing_up_ma200:
                                has_triggered_ma200 = True
                            reason = "200일선 돌파" if is_crossing_up_ma200 else f"${target_buy_price:.2f}"
                            trade_note = f"🟢 매수 {buy_step}단계 ({bought_shares}주·{reason}·@{day_fx:,.0f}원)"
                            auto_events.append({
                                "date": date_str,
                                "note": trade_note,
                                "shares": shares,
                                "cash_krw": round(cash_krw),
                                "cash_usd": round(cash_usd, 2),
                                "action": "buy",
                            })
                            buy_step += 1
                            sell_step = 1
                            last_traded_week = week_num

                    elif high >= target_sell_price and shares > 0:
                        if exact_prev_week_high != last_sold_week_high:
                            fraction = (
                                1.0
                                if (sell_step == tot_sell_steps or tot_sell_steps == 1)
                                else (1.0 / (tot_sell_steps - sell_step + 1))
                            )
                            sell_shares = math.floor(shares * fraction)
                            if sell_shares > 0:
                                shares -= sell_shares
                                cash_usd += sell_shares * target_sell_price
                                trade_note = f"🔴 매도 {sell_step}회차 ({sell_shares}주·${target_sell_price:.2f}·@{day_fx:,.0f}원)"
                                auto_events.append({
                                    "date": date_str,
                                    "note": trade_note,
                                    "shares": shares,
                                    "cash_krw": round(cash_krw),
                                    "cash_usd": round(cash_usd, 2),
                                    "action": "sell",
                                })
                                last_sold_week_high = exact_prev_week_high
                                last_traded_week = week_num
                                sell_step = 1 if sell_step >= tot_sell_steps else (sell_step + 1)
                                buy_step = 1
                                has_triggered_ma200 = False

        if day_actions:
            prefix = "[" + " / ".join(day_actions) + "]"
            trade_note = f"{trade_note} {prefix}".strip()

        tot_cash_krw_equiv = cash_krw + (cash_usd * day_fx)
        tot_val_krw = tot_cash_krw_equiv + (shares * close * day_fx)
        tot_val_usd = tot_val_krw / day_fx if day_fx > 0 else 0.0
        real_tot_val_krw = tot_val_krw + total_withdrawal
        real_tot_val_usd = real_tot_val_krw / day_fx if day_fx > 0 else 0.0

        daily_records.append(
            {
                "날짜": date_str,
                "종가($)": round(close, 2),
                "환율(원)": round(day_fx, 1),
                "보유수량": shares,
                "달러예수금($)": round(cash_usd, 2),
                "원화예수금(원)": round(cash_krw),
                "계좌잔고(원)": round(tot_val_krw),
                "계좌잔고($)": round(tot_val_usd, 2),
                "누적인출(원)": round(total_withdrawal),
                "실질총자산(원)": round(real_tot_val_krw),
                "실질총자산($)": round(real_tot_val_usd, 2),
                "매매기록": trade_note,
            }
        )

    res_df = pd.DataFrame(daily_records)
    latest_fx = float(df.iloc[-1]["FX"]) if use_live_fx else float(fixed_fx_rate)

    # 주말 / 장 마감 후 차주 예약 주문가 산출
    now_ny = pd.Timestamp.now(tz="America/New_York").tz_localize(None)
    this_week = get_week_key(now_ny)
    is_weekend_or_new_week = (this_week != cur_week) or (now_ny.weekday() >= 5)

    cur_week_full = weekly_stats.get(cur_week, {"High": cur_week_high, "Low": cur_week_low})
    prev_week_full = {"High": exact_prev_week_high, "Low": exact_prev_week_low}
    if cur_week in all_weeks:
        c_idx = all_weeks.index(cur_week)
        if c_idx > 0:
            prev_week_full = weekly_stats[all_weeks[c_idx - 1]]

    ref_high = cur_week_full["High"] if is_weekend_or_new_week else prev_week_full["High"]
    ref_low = cur_week_full["Low"] if is_weekend_or_new_week else prev_week_full["Low"]

    next_buy_p = ref_low * buy_band
    next_sell_p = ref_high * sell_band

    # 다음 매수 회차가 추가투입 회차(extra_step)와 일치하면 위기추가금(extra_amt) 합산
    is_extra_next = (extra_step > 0 and buy_step == extra_step and extra_amt > 0)
    upcoming_extra_krw = extra_amt if is_extra_next else 0.0
    latest_tot_cash_usd = cash_usd + ((cash_krw + upcoming_extra_krw) / latest_fx)

    if buy_step <= tot_buy_steps and next_buy_p > 0:
        next_buy_f = 1.0 / (tot_buy_steps - buy_step + 1)
        next_buy_sh = max(0, math.floor((latest_tot_cash_usd * next_buy_f) / next_buy_p))
    else:
        next_buy_sh = 0

    next_sell_f = (
        1.0
        if (sell_step == tot_sell_steps or tot_sell_steps == 1)
        else (1.0 / (tot_sell_steps - sell_step + 1))
    )
    next_sell_sh = max(0, math.floor(shares * next_sell_f))

    principal = (
        initial_principal_krw
        + total_monthly_injected
        + total_extra_injected
        + total_manual_principal_delta
    )

    return res_df, withdrawals_by_date, {
        "principal": round(max(0.0, principal)),
        "extra_in": total_extra_injected,
        "monthly_in": total_monthly_injected,
        "manual_in": total_manual_principal_delta,
        "withdrawn": total_withdrawal,
        "final_bal": float(res_df["계좌잔고(원)"].iloc[-1]),
        "final_bal_usd": float(res_df["계좌잔고($)"].iloc[-1]),
        "final_real": float(res_df["실질총자산(원)"].iloc[-1]),
        "final_real_usd": float(res_df["실질총자산($)"].iloc[-1]),
        "last_close": float(res_df["종가($)"].iloc[-1]),
        "last_shares": int(res_df["보유수량"].iloc[-1]),
        "last_cash_krw": int(res_df["원화예수금(원)"].iloc[-1]),
        "last_cash_usd": float(res_df["달러예수금($)"].iloc[-1]),
        "latest_fx": latest_fx,
        "ref_low": ref_low,
        "ref_high": ref_high,
        "next_buy_p": next_buy_p,
        "next_sell_p": next_sell_p,
        "next_buy_sh": next_buy_sh,
        "next_sell_sh": next_sell_sh,
        "buy_step": buy_step,
        "sell_step": sell_step,
        "is_extra_next": is_extra_next,
        "upcoming_extra_krw": upcoming_extra_krw,
        "last_note": daily_records[-1]["매매기록"] or "🔍 관망 (그리드 밴드 대기 중)",
        "auto_events": auto_events,
    }


# --- UI 렌더링 ---
st.title("❄️ TQQQ → UPRO 스노우볼 매매 앱")

t_df_raw, u_df_raw = load_market_data(get_cache_bucket())
if t_df_raw.empty or u_df_raw.empty:
    st.error("야후 파이낸스에서 TQQQ / UPRO 주가 데이터를 불러오지 못했습니다.")
    st.stop()

latest_db_date = t_df_raw.iloc[-1]["Date"].strftime("%Y-%m-%d")
current_live_fx = float(t_df_raw.iloc[-1]["FX"])
min_db_date = t_df_raw.iloc[0]["Date"].date()
max_db_date = t_df_raw.iloc[-1]["Date"].date()
st.caption(f"TQQQ(U23) → UPRO(U10) 전이 보조 · 실시간 환율 {current_live_fx:,.1f}원 · 기준일: {latest_db_date}")

now_kst = pd.Timestamp.now(tz="Asia/Seoul")
if now_kst.weekday() == 5 and now_kst.hour < 12:
    st.warning("⏳ 현재 미국 장 마감 정산 중입니다. 정확한 차주 주문가는 **토요일 낮 12:00 이후**에 최종 확정됩니다.")

DEFAULT_CFG = {
    "sd": max_db_date.isoformat(),
    "live_fx": True,
    "fx": 1350,
    "sg": 4.5,
    "rm": 12,
    "ma": True,
    "t_sh": 0,
    "t_ca": 0,
    "t_ca_usd": 0.0,
    "t_bb": -15.0,
    "t_sb": 15.0,
    "t_bs": 3,
    "t_ss": 4,
    "t_sr": 50,
    "t_md": 400000,
    "t_th": 50000000,
    "t_mw": 500000,
    "t_ea": 5000000,
    "t_es": 3,
    "u_sh": 0,
    "u_ca": 0,
    "u_ca_usd": 0.0,
    "u_bb": -5.0,
    "u_sb": 5.0,
    "u_bs": 5,
    "u_ss": 4,
    "u_sr": 30,
    "u_md": 100000,
    "u_ea": 1000000,
    "u_es": 5,
}

if "logged_user" not in st.session_state:
    st.session_state.logged_user = ""
if "pin_hash" not in st.session_state:
    st.session_state.pin_hash = ""
if "file_sha" not in st.session_state:
    st.session_state.file_sha = None
if "saved_cfg" not in st.session_state:
    st.session_state.saved_cfg = DEFAULT_CFG.copy()
if "manual_overrides" not in st.session_state:
    st.session_state.manual_overrides = {"TQQQ": {}, "UPRO": {}}

# --- 자동 로그인 처리 (?u=닉네임&k=인증키) ---
qp_user = st.query_params.get("u", "")
qp_key = st.query_params.get("k", "")
if not st.session_state.logged_user and qp_user and qp_key:
    safe_u = sanitize_username(qp_user)
    if safe_u:
        existing_data, sha, err = load_user_from_github(safe_u)
        if existing_data and not err:
            stored_hash = existing_data.get("pin_hash", "")
            if verify_auto_token(safe_u, stored_hash, qp_key):
                merged = DEFAULT_CFG.copy()
                merged.update(existing_data.get("cfg", {}))
                ov = existing_data.get("overrides", {})
                if "TQQQ" not in ov:
                    ov = {"TQQQ": {}, "UPRO": {}}
                st.session_state.logged_user = safe_u
                st.session_state.pin_hash = stored_hash
                st.session_state.file_sha = sha
                st.session_state.saved_cfg = merged
                st.session_state.manual_overrides = ov
    if not st.session_state.logged_user:
        st.query_params.clear()

# --- 상단 내 계좌 불러오기 / 로그인 바 ---
if not st.session_state.logged_user:
    with st.expander("🔑 내 계좌 설정·기록 불러오기 (또는 새 사용자 등록)", expanded=True):
        st.caption("닉네임과 비밀번호(PIN)를 입력하면 클라우드에 내 설정과 매매 기록이 영구 저장됩니다.")
        with st.form("user_login_form"):
            lc1, lc2 = st.columns(2)
            in_user = lc1.text_input("닉네임 (영문/한글/숫자)", placeholder="예: lucas")
            in_pin = lc2.text_input("비밀번호 (PIN)", type="password", placeholder="4자리 이상")
            remember_me = st.checkbox("📱 이 기기에서 자동 로그인 유지 (홈 화면 추가/북마크용)", value=True, help="자동 로그인 링크는 30일 동안 유효합니다. 이전 링크는 PIN을 다시 입력해야 합니다.")
            login_btn = st.form_submit_button("📂 불러오기 / 새 계좌 시작", use_container_width=True)

            if login_btn:
                safe_u = sanitize_username(in_user)
                if not safe_u or len(in_pin.strip()) < 4:
                    st.warning("닉네임과 4자리 이상의 비밀번호(PIN)를 입력해 주세요.")
                else:
                    existing_data, sha, err = load_user_from_github(safe_u)
                    if err:
                        st.error(err)
                    elif existing_data is not None:
                        stored_hash = existing_data.get("pin_hash", "")
                        if not verify_pin(in_pin, stored_hash):
                            st.error("비밀번호(PIN)가 일치하지 않습니다.")
                        else:
                            p_hash = stored_hash
                            if is_legacy_pin_hash(stored_hash):
                                p_hash = hash_pin(in_pin)
                                sha, migration_error = migrate_pin(safe_u, existing_data, sha, p_hash)
                                if migration_error:
                                    st.error(migration_error)
                                    st.stop()
                            merged = DEFAULT_CFG.copy()
                            merged.update(existing_data.get("cfg", {}))
                            ov = existing_data.get("overrides", {})
                            if "TQQQ" not in ov:
                                ov = {"TQQQ": {}, "UPRO": {}}
                            st.session_state.logged_user = safe_u
                            st.session_state.pin_hash = p_hash
                            st.session_state.file_sha = sha
                            st.session_state.saved_cfg = merged
                            st.session_state.manual_overrides = ov
                            if remember_me:
                                st.query_params["u"] = safe_u
                                st.query_params["k"] = make_auto_token(safe_u, p_hash)
                            st.rerun()
                    else:
                        p_hash = hash_pin(in_pin)
                        init_ov = {"TQQQ": {}, "UPRO": {}}
                        new_sha, save_err = save_user_to_github(safe_u, p_hash, DEFAULT_CFG.copy(), init_ov, None)
                        if save_err:
                            st.error(save_err)
                        else:
                            st.session_state.logged_user = safe_u
                            st.session_state.pin_hash = p_hash
                            st.session_state.file_sha = new_sha
                            st.session_state.saved_cfg = DEFAULT_CFG.copy()
                            st.session_state.manual_overrides = init_ov
                            if remember_me:
                                st.query_params["u"] = safe_u
                                st.query_params["k"] = make_auto_token(safe_u, p_hash)
                            st.rerun()
else:
    uc1, uc2 = st.columns([3, 1])
    uc1.markdown(
        f'<div class="user-badge">👤 접속 계정: <b>{st.session_state.logged_user}</b> (클라우드 자동 동기화 중)</div>',
        unsafe_allow_html=True,
    )
    if uc2.button("로그아웃", use_container_width=True):
        st.session_state.logged_user = ""
        st.session_state.pin_hash = ""
        st.session_state.file_sha = None
        st.session_state.saved_cfg = DEFAULT_CFG.copy()
        st.session_state.manual_overrides = {"TQQQ": {}, "UPRO": {}}
        st.query_params.clear()
        st.rerun()

saved_cfg = st.session_state.saved_cfg

tab_order, tab_cfg, tab_stats = st.tabs(["📋 실전 주문서", "⚙️ 내 투자 설정", "📊 성과 및 기록"])

with tab_cfg:
    st.subheader("공통 및 종목별 전략 파라미터")
    if st.session_state.logged_user:
        st.caption(f"**{st.session_state.logged_user}** 계정의 설정과 잔고는 저장 시 GitHub 클라우드에 영구 기록됩니다.")
    else:
        st.warning("상단에서 닉네임과 PIN으로 로그인하면 설정과 매매 기록이 영구 저장됩니다.")

    try:
        parsed_sd = datetime.date.fromisoformat(saved_cfg["sd"])
        default_start = min(max(parsed_sd, min_db_date), max_db_date)
    except Exception:
        default_start = max_db_date

    with st.form("pipeline_cfg_form"):
        st.markdown("**🌐 공통 운용 설정**")
        g1, g2 = st.columns(2)
        start_date = g1.date_input("투자 시작일", value=default_start, min_value=min_db_date, max_value=max_db_date)
        fx_mode_idx = 0 if saved_cfg.get("live_fx", True) else 1
        use_live_fx = g2.selectbox(
            "환율 적용 방식",
            options=[True, False],
            index=fx_mode_idx,
            format_func=lambda x: f"실시간 환율 ({current_live_fx:,.1f}원)" if x else "고정 환율 직접입력",
        )

        g3, g4, g5 = st.columns(3)
        fixed_fx_rate = g3.number_input("고정 환율(원/$)", min_value=500, max_value=3000, value=int(saved_cfg["fx"]), step=10)
        sgov_rate_pct = g4.number_input("예수금 연이자(%)", min_value=0.0, max_value=20.0, value=float(saved_cfg["sg"]), step=0.1)
        rebal_months = g5.number_input("리밸런싱(개월)", min_value=0, max_value=60, value=int(saved_cfg["rm"]), step=1)

        ma200_idx = 0 if saved_cfg["ma"] else 1
        use_ma200 = st.selectbox("200일선 추세필터", options=[True, False], index=ma200_idx, format_func=lambda x: "사용함" if x else "미사용")

        st.divider()
        st.markdown("**① 메인 엔진: TQQQ (기본 U23 / 비중 50%)**")
        tc0_1, tc0_2, tc0_3 = st.columns(3)
        t_init_shares = tc0_1.number_input("TQQQ 초기수량(주)", min_value=0, value=int(saved_cfg["t_sh"]), step=1)
        t_init_cash_krw = tc0_2.number_input("TQQQ 원화예수금", min_value=0, value=int(saved_cfg["t_ca"]), step=500000)
        t_init_cash_usd = tc0_3.number_input("TQQQ 달러예수금($)", min_value=0.0, value=float(saved_cfg["t_ca_usd"]), step=100.0, format="%.2f")

        tc1, tc2 = st.columns(2)
        t_bband = tc1.number_input("TQQQ 매수 밴드(%)", value=float(saved_cfg["t_bb"]), step=1.0)
        t_sband = tc2.number_input("TQQQ 매도 밴드(%)", value=float(saved_cfg["t_sb"]), step=1.0)

        tc3, tc4 = st.columns(2)
        t_bsplit = tc3.number_input("TQQQ 분할 매수", min_value=1, max_value=20, value=int(saved_cfg["t_bs"]), step=1)
        t_ssplit = tc4.number_input("TQQQ 분할 매도", min_value=1, max_value=20, value=int(saved_cfg["t_ss"]), step=1)

        tc5, tc6 = st.columns(2)
        t_stock_ratio = tc5.number_input("TQQQ 주식 비중(%)", min_value=0, max_value=100, value=int(saved_cfg["t_sr"]), step=5)
        t_m_add = tc6.number_input("TQQQ 월 적립금(원)", min_value=0, value=int(saved_cfg["t_md"]), step=100000)

        tc7, tc8 = st.columns(2)
        t_thresh = tc7.number_input("인출 임계자산(원)", min_value=0, value=int(saved_cfg["t_th"]), step=5000000)
        t_withdraw = tc8.number_input("월 인출→UPRO 이체", min_value=0, value=int(saved_cfg["t_mw"]), step=100000)

        tc9, tc10 = st.columns(2)
        t_crisis_step = tc9.number_input("TQQQ 추가투입 회차", min_value=0, max_value=20, value=int(saved_cfg["t_es"]), step=1)
        t_crisis_amt = tc10.number_input("TQQQ 위기추가금(원)", min_value=0, value=int(saved_cfg["t_ea"]), step=1000000)

        st.divider()
        st.markdown("**② 보조 엔진: UPRO (기본 U10 / 비중 30%)**")
        uc0_1, uc0_2, uc0_3 = st.columns(3)
        u_init_shares = uc0_1.number_input("UPRO 초기수량(주)", min_value=0, value=int(saved_cfg["u_sh"]), step=1)
        u_init_cash_krw = uc0_2.number_input("UPRO 원화예수금", min_value=0, value=int(saved_cfg["u_ca"]), step=500000)
        u_init_cash_usd = uc0_3.number_input("UPRO 달러예수금($)", min_value=0.0, value=float(saved_cfg["u_ca_usd"]), step=100.0, format="%.2f")

        uc1, uc2 = st.columns(2)
        u_bband = uc1.number_input("UPRO 매수 밴드(%)", value=float(saved_cfg["u_bb"]), step=1.0)
        u_sband = uc2.number_input("UPRO 매도 밴드(%)", value=float(saved_cfg["u_sb"]), step=1.0)

        uc3, uc4 = st.columns(2)
        u_bsplit = uc3.number_input("UPRO 분할 매수", min_value=1, max_value=20, value=int(saved_cfg["u_bs"]), step=1)
        u_ssplit = uc4.number_input("UPRO 분할 매도", min_value=1, max_value=20, value=int(saved_cfg["u_ss"]), step=1)

        uc5, uc6 = st.columns(2)
        u_stock_ratio = uc5.number_input("UPRO 주식 비중(%)", min_value=0, max_value=100, value=int(saved_cfg["u_sr"]), step=5)
        u_m_add = uc6.number_input("UPRO 기본 월 적립", min_value=0, value=int(saved_cfg["u_md"]), step=50000)

        uc7, uc8 = st.columns(2)
        u_crisis_step = uc7.number_input("UPRO 추가투입 회차", min_value=0, max_value=20, value=int(saved_cfg["u_es"]), step=1)
        u_crisis_amt = uc8.number_input("UPRO 위기추가금(원)", min_value=0, value=int(saved_cfg["u_ea"]), step=500000)

        save_cfg_btn = st.form_submit_button("💾 투자 설정 저장하기", use_container_width=True)
        if save_cfg_btn:
            new_cfg = {
                "sd": start_date.isoformat(),
                "live_fx": bool(use_live_fx),
                "fx": int(fixed_fx_rate),
                "sg": float(sgov_rate_pct),
                "rm": int(rebal_months),
                "ma": bool(use_ma200),
                "t_sh": int(t_init_shares),
                "t_ca": int(t_init_cash_krw),
                "t_ca_usd": float(t_init_cash_usd),
                "t_bb": float(t_bband),
                "t_sb": float(t_sband),
                "t_bs": int(t_bsplit),
                "t_ss": int(t_ssplit),
                "t_sr": int(t_stock_ratio),
                "t_md": int(t_m_add),
                "t_th": int(t_thresh),
                "t_mw": int(t_withdraw),
                "t_ea": int(t_crisis_amt),
                "t_es": int(t_crisis_step),
                "u_sh": int(u_init_shares),
                "u_ca": int(u_init_cash_krw),
                "u_ca_usd": float(u_init_cash_usd),
                "u_bb": float(u_bband),
                "u_sb": float(u_sband),
                "u_bs": int(u_bsplit),
                "u_ss": int(u_ssplit),
                "u_sr": int(u_stock_ratio),
                "u_md": int(u_m_add),
                "u_ea": int(u_crisis_amt),
                "u_es": int(u_crisis_step),
            }
            st.session_state.saved_cfg = new_cfg
            if st.session_state.logged_user:
                new_sha, err = save_user_to_github(
                    st.session_state.logged_user,
                    st.session_state.pin_hash,
                    new_cfg,
                    st.session_state.manual_overrides,
                    st.session_state.file_sha,
                )
                if err:
                    st.error(err)
                else:
                    st.session_state.file_sha = new_sha
                    st.success("클라우드에 설정이 저장되었습니다!")
                    st.rerun()
            else:
                st.rerun()

    if st.button("🔄 모든 설정 및 기록 초기화", use_container_width=True):
        st.session_state.saved_cfg = DEFAULT_CFG.copy()
        st.session_state.manual_overrides = {"TQQQ": {}, "UPRO": {}}
        if st.session_state.logged_user:
            new_sha, _ = save_user_to_github(
                st.session_state.logged_user,
                st.session_state.pin_hash,
                DEFAULT_CFG.copy(),
                {"TQQQ": {}, "UPRO": {}},
                st.session_state.file_sha,
            )
            st.session_state.file_sha = new_sha
        st.rerun()


# --- 파이프라인 시뮬레이션 실행 ---
t_ov = st.session_state.manual_overrides.get("TQQQ", {})
u_ov = st.session_state.manual_overrides.get("UPRO", {})

t_res, t_withdrawals_map, t_stat = simulate_asset_engine(
    raw_df=t_df_raw,
    start_date=start_date,
    init_shares=t_init_shares,
    init_cash_krw=t_init_cash_krw,
    init_cash_usd=t_init_cash_usd,
    buy_band_pct=t_bband,
    sell_band_pct=t_sband,
    tot_buy_steps=t_bsplit,
    tot_sell_steps=t_ssplit,
    extra_amt=t_crisis_amt,
    extra_step=t_crisis_step,
    monthly_in_map={},
    default_monthly_in=float(t_m_add),
    thresh_asset=float(t_thresh),
    monthly_out=float(t_withdraw),
    asset_stock_ratio_pct=int(t_stock_ratio),
    rebal_months=int(rebal_months),
    use_ma200=bool(use_ma200),
    sgov_rate_pct=float(sgov_rate_pct),
    use_live_fx=bool(use_live_fx),
    fixed_fx_rate=float(fixed_fx_rate),
    manual_overrides=t_ov,
)

u_monthly_in_map = {d: float(u_m_add) + w for d, w in t_withdrawals_map.items()}
u_res, _, u_stat = simulate_asset_engine(
    raw_df=u_df_raw,
    start_date=start_date,
    init_shares=u_init_shares,
    init_cash_krw=u_init_cash_krw,
    init_cash_usd=u_init_cash_usd,
    buy_band_pct=u_bband,
    sell_band_pct=u_sband,
    tot_buy_steps=u_bsplit,
    tot_sell_steps=u_ssplit,
    extra_amt=u_crisis_amt,
    extra_step=u_crisis_step,
    monthly_in_map=u_monthly_in_map,
    default_monthly_in=float(u_m_add),
    thresh_asset=1e15,
    monthly_out=0.0,
    asset_stock_ratio_pct=int(u_stock_ratio),
    rebal_months=int(rebal_months),
    use_ma200=bool(use_ma200),
    sgov_rate_pct=float(sgov_rate_pct),
    use_live_fx=bool(use_live_fx),
    fixed_fx_rate=float(fixed_fx_rate),
    manual_overrides=u_ov,
)

active_fx = t_stat["latest_fx"]


def render_order_card(
    ticker: str,
    stat: dict,
    buy_band_pct: float,
    sell_band_pct: float,
    buy_steps: int,
    stock_ratio: int,
):
    buy_est_usd = stat["next_buy_p"] * stat["next_buy_sh"]
    buy_est_krw = round(buy_est_usd * active_fx)
    sell_est_usd = stat["next_sell_p"] * stat["next_sell_sh"]
    sell_est_krw = round(sell_est_usd * active_fx)
    buy_step_label = f"{stat['buy_step']}단계" if stat["buy_step"] <= buy_steps else "분할완료"

    extra_tag = ""
    if stat.get("is_extra_next") and stat.get("upcoming_extra_krw", 0) > 0:
        extra_tag = (
            f"<div style='font-size:0.73rem; color:#d97706; font-weight:700; margin-top:4px;'>"
            f"🆘 위기추가금 +{stat['upcoming_extra_krw']:,.0f}원 투입 대상"
            f"</div>"
        )

    st.markdown(
        f"""
        <div class="order-card">
            <div style="display:flex; justify-content:space-between; color:#495057; font-size:0.85rem; margin-bottom:2px;">
                <span><b>{ticker}</b> (목표비중 {stock_ratio}%)</span>
                <span>보유 <b>{stat['last_shares']:,}주</b></span>
            </div>
            <div style="font-size:1.7rem; font-weight:800; margin-bottom:2px;">${stat['last_close']:.2f}</div>
            <div style="font-size:0.82rem; color:#495057; margin-bottom:2px;">
                예수금: 달러 <b>${stat['last_cash_usd']:,.2f}</b> · 원화 <b>{stat['last_cash_krw']:,}원</b>
            </div>
            <div style="font-size:0.83rem; color:#212529; margin-bottom:6px;">
                평가자산: <b>{stat['final_bal']:,.0f}원</b> (<b>${stat['final_bal_usd']:,.2f}</b>)
            </div>
            <div class="guide-banner">{stat['last_note']}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    c_b, c_s = st.columns(2)
    with c_b:
        st.markdown(
            f"""
            <div class="buy-box">
                <div style="font-size:0.78rem;">기준저가(${stat['ref_low']:.2f}) {buy_band_pct:+.0f}%</div>
                <div style="font-size:1.35rem; font-weight:800; margin:3px 0;">${stat['next_buy_p']:.2f}</div>
                <div style="font-weight:700; font-size:0.88rem;">🛒 매수 {stat['next_buy_sh']}주 ({buy_step_label})</div>
                <div style="font-size:0.74rem; margin-top:3px; opacity:0.85;">예상 ${buy_est_usd:,.1f} ({buy_est_krw:,}원)</div>
                {extra_tag}
            </div>
            """,
            unsafe_allow_html=True,
        )
    with c_s:
        st.markdown(
            f"""
            <div class="sell-box">
                <div style="font-size:0.78rem;">기준고가(${stat['ref_high']:.2f}) {sell_band_pct:+.0f}%</div>
                <div style="font-size:1.35rem; font-weight:800; margin:3px 0;">${stat['next_sell_p']:.2f}</div>
                <div style="font-weight:700; font-size:0.88rem;">🎯 매도 {stat['next_sell_sh']}주 ({stat['sell_step']}회차)</div>
                <div style="font-size:0.74rem; margin-top:3px; opacity:0.85;">예상 ${sell_est_usd:,.1f} ({sell_est_krw:,}원)</div>
            </div>
            """,
            unsafe_allow_html=True,
        )


with tab_order:
    t_bal = t_stat["final_bal"]
    tot_combined_krw = t_stat["final_bal"] + u_stat["final_bal"]
    tot_combined_usd = t_stat["final_bal_usd"] + u_stat["final_bal_usd"]

    if t_bal >= t_thresh:
        st.markdown(
            f'<div class="transfer-badge">🚀 TQQQ 자산({t_bal:,.0f}원)이 임계치({t_thresh:,.0f}원) 이상입니다. 매월 초 <b>{t_withdraw:,.0f}원</b>을 인출해 UPRO로 이체합니다.<br>💼 <b>전체 합산 자산: {tot_combined_krw:,.0f}원 (${tot_combined_usd:,.2f})</b></div>',
            unsafe_allow_html=True,
        )
    else:
        remain_to_thresh = t_thresh - t_bal
        st.markdown(
            f'<div class="transfer-badge">🌱 TQQQ 자산 축적 구간 (임계치까지 <b>{remain_to_thresh:,.0f}원</b> 남음)<br>💼 <b>전체 합산 자산: {tot_combined_krw:,.0f}원 (${tot_combined_usd:,.2f})</b></div>',
            unsafe_allow_html=True,
        )

    render_order_card("TQQQ (메인 엔진)", t_stat, t_bband, t_sband, t_bsplit, t_stock_ratio)
    st.markdown("<div style='height:14px;'></div>", unsafe_allow_html=True)
    render_order_card("UPRO (보조 엔진)", u_stat, u_bband, u_sband, u_bsplit, u_stock_ratio)

    st.divider()
    st.subheader("✏️ 자동 체결 내역 수정 및 실전 잔고 반영")
    st.caption(f"달러 예수금 우선 사용 후 부족분만 당일 환율로 자동 환전됩니다. (현재 환율 {active_fx:,.1f}원)")

    target_ticker = st.radio("수정할 종목 선택", ["TQQQ", "UPRO"], horizontal=True)
    cur_stat = t_stat if target_ticker == "TQQQ" else u_stat
    cur_ov_dict = t_ov if target_ticker == "TQQQ" else u_ov
    cur_auto_events = cur_stat["auto_events"]

    default_edit_date = datetime.date.fromisoformat(latest_db_date)
    default_sh = cur_stat["last_shares"]
    default_krw = cur_stat["last_cash_krw"]
    default_usd = cur_stat["last_cash_usd"]
    default_act_idx = 0

    if cur_auto_events:
        last_ev = cur_auto_events[-1]
        default_edit_date = datetime.date.fromisoformat(last_ev["date"])
        default_sh = last_ev["shares"]
        default_krw = last_ev["cash_krw"]
        default_usd = last_ev["cash_usd"]
        st.info(f"💡 최근 자동 체결 감지: **{last_ev['date']}** ({last_ev['note']}) — 해당 날짜로 아래 값을 수정하면 중복 없이 덮어씁니다.")
    elif cur_ov_dict:
        last_k = max(cur_ov_dict.keys())
        default_edit_date = datetime.date.fromisoformat(last_k)
        default_sh = int(cur_ov_dict[last_k].get("shares", default_sh))
        default_krw = int(cur_ov_dict[last_k].get("cash_krw", 0))
        default_usd = float(cur_ov_dict[last_k].get("cash_usd", 0.0))

    with st.form("manual_trade_form"):
        fc1, fc2 = st.columns(2)
        m_date = fc1.date_input(
            "체결 기준일",
            value=default_edit_date,
            min_value=min_db_date,
            max_value=max_db_date,
        )
        m_action = fc2.selectbox(
            "체결 구분",
            options=["auto", "deposit", "buy", "sell", "rebal", "skip", "adjust"],
            index=default_act_idx,
            format_func=lambda x: {
                "auto": "자동판별 (증감반영)",
                "deposit": "💵 입출금 (원금반영)",
                "buy": "🟢 매수체결 (덮어쓰기)",
                "sell": "🔴 매도체결 (덮어쓰기)",
                "rebal": "⚖️ 리밸런싱",
                "skip": "🚫 미체결 (자동취소)",
                "adjust": "🔧 단순 잔고보정",
            }[x],
        )

        mc1, mc2, mc3 = st.columns(3)
        m_shares = mc1.number_input("실제 수량(주)", min_value=0, value=int(default_sh), step=1)
        m_cash_krw = mc2.number_input("원화 예수금(원)", min_value=0, value=int(default_krw), step=10000)
        m_cash_usd = mc3.number_input("달러 예수금($)", min_value=0.0, value=float(default_usd), step=10.0, format="%.2f")

        submitted = st.form_submit_button("💾 수정 / 실전 잔고 적용하기", use_container_width=True)
        if submitted:
            d_key = m_date.strftime("%Y-%m-%d")
            st.session_state.manual_overrides.setdefault(target_ticker, {})[d_key] = {
                "shares": int(m_shares),
                "cash_krw": int(m_cash_krw),
                "cash_usd": float(m_cash_usd),
                "action": m_action,
            }
            if st.session_state.logged_user:
                new_sha, err = save_user_to_github(
                    st.session_state.logged_user,
                    st.session_state.pin_hash,
                    st.session_state.saved_cfg,
                    st.session_state.manual_overrides,
                    st.session_state.file_sha,
                )
                if err:
                    st.error(err)
                else:
                    st.session_state.file_sha = new_sha
                    st.rerun()
            else:
                st.rerun()

    if t_ov or u_ov:
        with st.expander("📝 수동 수정된 내역 관리 (개별 복구 가능)", expanded=False):
            for tk in ("TQQQ", "UPRO"):
                for d_str in sorted(st.session_state.manual_overrides.get(tk, {}).keys(), reverse=True):
                    item = st.session_state.manual_overrides[tk][d_str]
                    c_info, c_del = st.columns([4, 1])
                    c_info.write(
                        f"**[{tk}] {d_str}** · {item.get('shares', 0)}주 · "
                        f"{item.get('cash_krw', 0):,}원 / ${item.get('cash_usd', 0):.2f} ({item.get('action', 'auto')})"
                    )
                    if c_del.button("삭제", key=f"del_{tk}_{d_str}"):
                        del st.session_state.manual_overrides[tk][d_str]
                        if st.session_state.logged_user:
                            new_sha, _ = save_user_to_github(
                                st.session_state.logged_user,
                                st.session_state.pin_hash,
                                st.session_state.saved_cfg,
                                st.session_state.manual_overrides,
                                st.session_state.file_sha,
                            )
                            st.session_state.file_sha = new_sha
                        st.rerun()

            if st.button("🗑️ 모든 수동 수정 기록 초기화 (100% 자동 시뮬레이션 복귀)", use_container_width=True):
                st.session_state.manual_overrides = {"TQQQ": {}, "UPRO": {}}
                if st.session_state.logged_user:
                    new_sha, _ = save_user_to_github(
                        st.session_state.logged_user,
                        st.session_state.pin_hash,
                        st.session_state.saved_cfg,
                        {"TQQQ": {}, "UPRO": {}},
                        st.session_state.file_sha,
                    )
                    st.session_state.file_sha = new_sha
                st.rerun()

with tab_stats:
    tot_df = pd.DataFrame(
        {
            "날짜": t_res["날짜"],
            "TQQQ 잔고": t_res["계좌잔고(원)"],
            "UPRO 잔고": u_res["계좌잔고(원)"],
            "통합 순자산": t_res["계좌잔고(원)"] + u_res["계좌잔고(원)"],
            "통합 순자산($)": t_res["계좌잔고($)"] + u_res["계좌잔고($)"],
        }
    ).set_index("날짜")

    tot_df["전고점"] = tot_df["통합 순자산"].cummax()
    tot_df["MDD(%)"] = np.where(
        tot_df["전고점"] > 0,
        ((tot_df["통합 순자산"] - tot_df["전고점"]) / tot_df["전고점"]) * 100.0,
        0.0,
    )

    ext_principal = (
        t_stat["principal"]
        + u_stat["principal"]
        - t_stat["withdrawn"]
    )
    ext_principal_usd = ext_principal / active_fx if active_fx > 0 else 0.0
    final_combined = float(tot_df["통합 순자산"].iloc[-1])
    final_combined_usd = float(tot_df["통합 순자산($)"].iloc[-1])
    total_ret = ((final_combined - ext_principal) / ext_principal * 100.0) if ext_principal > 0 else 0.0
    days = (pd.to_datetime(tot_df.index[-1]) - pd.to_datetime(tot_df.index[0])).days
    cagr = ((final_combined / ext_principal) ** (365.25 / days) - 1.0) * 100.0 if (days > 0 and ext_principal > 0) else 0.0
    mdd = float(tot_df["MDD(%)"].min())

    transfer_dates = [d[:7] for d, w in t_withdrawals_map.items() if w > 0]
    first_transfer = transfer_dates[0] if transfer_dates else "미도달"

    m1, m2 = st.columns(2)
    m1.metric("통합 순자산 (원화)", f"{final_combined:,.0f}원", f"{total_ret:+.2f}% (원금 {ext_principal:,.0f}원)")
    m2.metric("통합 순자산 (달러)", f"${final_combined_usd:,.2f}", f"원금 약 ${ext_principal_usd:,.2f} · 환율 {active_fx:,.1f}원", delta_color="off")

    m3, m4 = st.columns(2)
    m3.metric("통합 연복리 (CAGR)", f"{cagr:.2f}%", f"MDD {mdd:.2f}%", delta_color="inverse")
    m4.metric("파이프라인 개시", first_transfer, f"T→U 이체 {t_stat['withdrawn']:,.0f}원 (${t_stat['withdrawn']/active_fx:,.0f})", delta_color="off")

    st.area_chart(tot_df[["TQQQ 잔고", "UPRO 잔고"]])

    sub_t, sub_u = st.tabs(["TQQQ 매매 내역", "UPRO 매매 내역"])
    with sub_t:
        st.dataframe(t_res.iloc[::-1].head(30), use_container_width=True, hide_index=True)
    with sub_u:
        st.dataframe(u_res.iloc[::-1].head(30), use_container_width=True, hide_index=True)
