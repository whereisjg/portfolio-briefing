#!/usr/bin/env python3
"""Build and, when explicitly enabled, execute a guarded KIS ETF rebalance."""

import argparse
from copy import deepcopy
import json
import math
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

import kis_client
import market_calendar
import run_state
from trading_strategy import (
    DEFAULT_COMPOSITE_TREND_THRESHOLD,
    calculate_composite_trend_state,
    calculate_trend_state,
    cash_from_balance,
    format_plan,
    load_config,
    plan_orders,
    positions_from_holdings,
    weighted_close_series,
)


KIS_REQUEST_MIN_INTERVAL_SECONDS = 2.0
# KIS can take several minutes to add same-day sale proceeds to the orderable amount.
SALE_PROCEEDS_RETRY_SECONDS = 60
SALE_PROCEEDS_MAX_RETRIES = 5
SALE_PROCEEDS_REFLECTED_RATIO = 0.9
ORDER_CUTOFF_MARGIN_SECONDS = 60
# Upper bound on order rounds per run (one round per order-check interval).
MAX_ORDER_CYCLES = 60
SALE_PROCEEDS_READ_ALLOWANCE_SECONDS = 60
KIS_MAX_LIST_PAGES = 20
TREND_STATE_FILE = os.getenv("KIS_TREND_STATE_FILE", "").strip()
PORTFOLIO_FILE = Path("portfolio.json")


def load_balance_snapshot():
    path = os.getenv("KIS_BALANCE_SNAPSHOT_FILE", "").strip()
    if not path:
        return None
    return run_state.load_balance_snapshot(path)


def save_execution_result(path, execution, retryable):
    """Persist a small workflow-only status without account or secret data."""
    if not path:
        return
    run_state.save_json(path, {
        "status": execution.get("status", "failed"),
        "retryable": bool(retryable),
        "reason": execution.get("reason", ""),
        "orders_submitted": bool(execution.get("orders")),
    })


def execution_failure(reason, retryable, orders=None):
    return {
        "status": "failed",
        "reason": reason,
        "orders": orders or [],
        "retryable": retryable,
    }


def load_asset_labels(path=PORTFOLIO_FILE):
    """Map KIS ETF codes to the short labels used in user-facing reports."""
    try:
        with open(path, encoding="utf-8") as file:
            assets = json.load(file).get("assets", [])
    except (OSError, json.JSONDecodeError):
        return {}
    return {
        str(asset.get("symbol", "")).split(".")[0]: (
            asset.get("display") or asset.get("name") or asset.get("ticker")
        )
        for asset in assets
        if asset.get("symbol")
    }


def get_kis_context(access_token=None):
    app_key = kis_client.required("KIS_APP_KEY")
    app_secret = kis_client.required("KIS_APP_SECRET")
    account_no = kis_client.required("KIS_ACCOUNT_NO")
    product_code = kis_client.required("KIS_PRODUCT_CODE")
    base_url = kis_client.env_value("KIS_API_BASE_URL", kis_client.DEFAULT_BASE_URL)
    session = kis_client.get_http_session(retries=1)
    if not access_token:
        access_token = kis_client.get_access_token(
            app_key,
            app_secret,
            base_url,
            kis_client.env_value("KIS_ACCESS_TOKEN_CACHE_FILE"),
        )

    return {
        "account_no": account_no,
        "product_code": product_code,
        "base_url": base_url,
        "is_paper": kis_client.is_paper(),
        "session": session,
        # The briefing may have just used the same token. Keep order-related
        # calls below KIS's per-second request limit.
        "next_kis_request_at": time.monotonic() + KIS_REQUEST_MIN_INTERVAL_SECONDS,
        "headers": {
            "authorization": f"Bearer {access_token}",
            "appkey": app_key,
            "appsecret": app_secret,
            "custtype": "P",
        },
    }


def kis_tr_id(context, real, paper):
    return paper if context.get("is_paper") else real


def wait_for_kis_request_slot(context):
    """Serialize KIS calls so a quote lookup cannot immediately block an order."""
    wait_seconds = context.get("next_kis_request_at", 0) - time.monotonic()
    if wait_seconds > 0:
        time.sleep(wait_seconds)
    context["next_kis_request_at"] = time.monotonic() + KIS_REQUEST_MIN_INTERVAL_SECONDS


def historical_date_ranges(now, lookback_days=400, chunk_days=120):
    """Yield bounded ranges so KIS's per-call row cap cannot truncate HMA history."""
    cursor = now - timedelta(days=lookback_days)
    while cursor <= now:
        chunk_end = min(cursor + timedelta(days=chunk_days - 1), now)
        yield cursor.strftime("%Y%m%d"), chunk_end.strftime("%Y%m%d")
        cursor = chunk_end + timedelta(days=1)


def fetch_kis_daily_closes(code, context, lookback_days=400, chunk_days=120, adjusted=True):
    """Fetch completed daily closes for a domestic ETF trend signal.

    KIS adjusted closes also back-adjust ETF cash distributions.
    """
    now = datetime.now(kis_client.KST)
    closes_by_date = {}
    today = now.strftime("%Y%m%d")
    for start, end in historical_date_ranges(
        now, lookback_days=int(lookback_days), chunk_days=int(chunk_days)
    ):
        wait_for_kis_request_slot(context)
        response = context["session"].get(
            f"{context['base_url']}/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice",
            headers={**context["headers"], "tr_id": "FHKST03010100"},
            params={
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": code,
                "FID_INPUT_DATE_1": start,
                "FID_INPUT_DATE_2": end,
                "FID_PERIOD_DIV_CODE": "D",
                "FID_ORG_ADJ_PRC": "0" if adjusted else "1",
            },
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("rt_cd") != "0":
            raise ValueError(f"KIS 일봉조회 실패({code}): {payload.get('msg1', '알 수 없는 오류')}")
        for row in payload.get("output2") or []:
            date = str(row.get("stck_bsop_date", "")).strip()
            close = kis_client.as_float(row.get("stck_clpr"), 0)
            if date and date < today and close > 0:
                closes_by_date[date] = close
    return sorted(closes_by_date.items())


def fetch_kis_index_daily_closes(symbol, context, lookback_days=400, chunk_days=120):
    """Fetch completed Nasdaq100 or S&P500 closes from KIS's overseas index API."""
    now = datetime.now(kis_client.KST)
    today = now.strftime("%Y%m%d")
    closes_by_date = {}
    for start, end in historical_date_ranges(
        now, lookback_days=int(lookback_days), chunk_days=int(chunk_days)
    ):
        wait_for_kis_request_slot(context)
        response = context["session"].get(
            f"{context['base_url']}/uapi/overseas-price/v1/quotations/inquire-daily-chartprice",
            headers={**context["headers"], "tr_id": "FHKST03030100"},
            params={
                "FID_COND_MRKT_DIV_CODE": "N",
                "FID_INPUT_ISCD": symbol,
                "FID_INPUT_DATE_1": start,
                "FID_INPUT_DATE_2": end,
                "FID_PERIOD_DIV_CODE": "D",
            },
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("rt_cd") != "0":
            raise ValueError(f"KIS 지수 일봉조회 실패({symbol}): {payload.get('msg1', '알 수 없는 오류')}")
        for row in payload.get("output2") or []:
            date = str(row.get("stck_bsop_date", "")).strip()
            close = kis_client.as_float(row.get("ovrs_nmix_prpr"), 0)
            if date and date < today and close > 0:
                closes_by_date[date] = close
    return sorted(closes_by_date.items())


def resolve_trend_strategy(config, context):
    """Resolve effective target weights and persist them for the post-trade briefing."""
    trend = config.get("trend_strategy", {})
    default_weights = config["target_weights"]
    if not trend.get("enabled"):
        result = {"state": "neutral", "weights": default_weights, "enabled": False}
    else:
        try:
            if trend.get("signals"):
                result = resolve_composite_trend_strategy(trend, context, default_weights)
            else:
                closes = fetch_kis_daily_closes(trend["signal_code"], context)
                result = calculate_trend_state(
                    closes,
                    int(trend["short_window_days"]),
                    int(trend["long_window_days"]),
                    int(trend["confirmation_days"]),
                    trend.get("average_type", "sma"),
                    trend.get("long_filter_window_days"),
                )
            result.update({
                "enabled": True,
                "weights": trend["weights"][result["state"]],
            })
            if trend.get("signal_code"):
                result["signal_code"] = trend["signal_code"]
        except Exception as exc:
            result = {
                "state": "neutral",
                "weights": trend.get("weights", {}).get("neutral", default_weights),
                "enabled": True,
                "error": str(exc),
            }

    if TREND_STATE_FILE:
        run_state.save_json(TREND_STATE_FILE, result)
    return result


def resolve_composite_trend_strategy(trend, context, target_weights=None):
    """Resolve a portfolio, Nasdaq100, and S&P500 composite trend signal."""
    short_window = int(trend["short_window_days"])
    long_window = int(trend["long_window_days"])
    confirmation_days = int(trend["confirmation_days"])
    average_type = trend.get("average_type", "sma")
    long_filter_window = trend.get("long_filter_window_days")
    state_history_days = max(
        int(trend.get("common_history_days", confirmation_days)),
        confirmation_days,
    )
    components = []
    for signal in trend["signals"]:
        if signal["kind"] == "portfolio":
            closes = weighted_close_series(
                {
                    code: fetch_kis_daily_closes(code, context)
                    for code in signal["codes"]
                },
                ({code: target_weights[code] for code in signal["codes"]}
                 if target_weights is not None else None),
            )
        else:
            closes = fetch_kis_index_daily_closes(signal["symbol"], context)
        state = calculate_trend_state(
            closes,
            short_window,
            long_window,
            confirmation_days,
            average_type,
            long_filter_window,
            state_history_days,
        )
        components.append({
            "label": signal["label"],
            "weight_pct": float(signal["weight_pct"]),
            "kind": signal["kind"],
            "state": state["daily_states"][-1]["state"],
            "latest_close": state["latest_close"],
            "short_average": state["short_average"],
            "long_average": state["long_average"],
            "filter_average": state["filter_average"],
            "long_filter_window": state["long_filter_window"],
            "average_type": state["average_type"],
            "daily_states": state["daily_states"],
        })
    result = calculate_composite_trend_state(
        components,
        confirmation_days,
        float(trend.get("composite_threshold", DEFAULT_COMPOSITE_TREND_THRESHOLD)),
    )
    result.update({"signal_type": "composite", "average_type": average_type, "components": components})
    return result


def fetch_kis_prices(codes, context):
    prices = {}
    for code in codes:
        wait_for_kis_request_slot(context)
        response = context["session"].get(
            f"{context['base_url']}/uapi/domestic-stock/v1/quotations/inquire-price",
            headers={**context["headers"], "tr_id": "FHKST01010100"},
            params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("rt_cd") != "0":
            raise ValueError(f"KIS 현재가조회 실패({code}): {payload.get('msg1', '알 수 없는 오류')}")
        price = kis_client.as_float((payload.get("output") or {}).get("stck_prpr"), None)
        if price is None or price <= 0:
            raise ValueError(f"KIS 현재가가 없습니다: {code}")
        prices[code] = price
    return prices


def fetch_kis_best_quote(code, context, field, label):
    wait_for_kis_request_slot(context)
    response = context["session"].get(
        f"{context['base_url']}/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
        headers={**context["headers"], "tr_id": "FHKST01010200"},
        params={"FID_COND_MRKT_DIV_CODE": "J", "FID_INPUT_ISCD": code},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("rt_cd") != "0":
        raise ValueError(f"KIS 최우선 매도호가 조회 실패({code}): {payload.get('msg1', '알 수 없는 오류')}")
    price = kis_client.as_float((payload.get("output1") or {}).get(field), None)
    if price is None or price <= 0:
        raise ValueError(f"KIS 최우선 {label}호가가 없습니다: {code}")
    return price


def fetch_kis_best_ask(code, context):
    return fetch_kis_best_quote(code, context, "askp1", "매도")


def fetch_kis_best_bid(code, context):
    return fetch_kis_best_quote(code, context, "bidp1", "매수")


def submit_cash_order(code, quantity, price, side, context):
    if side not in {"buy", "sell"}:
        raise ValueError("주문 방향은 buy 또는 sell이어야 합니다.")
    payload = {
        "CANO": context["account_no"],
        "ACNT_PRDT_CD": context["product_code"],
        "PDNO": code,
        "ORD_DVSN": "00",
        "ORD_QTY": str(quantity),
        "ORD_UNPR": str(round(price)),
        "EXCG_ID_DVSN_CD": "KRX",
        "SLL_TYPE": "01" if side == "sell" else "",
        "CNDT_PRIC": "",
    }
    for attempt in range(2):
        wait_for_kis_request_slot(context)
        response = context["session"].post(
            f"{context['base_url']}/uapi/domestic-stock/v1/trading/order-cash",
            headers={
                **context["headers"],
                "tr_id": kis_tr_id(
                    context,
                    "TTTC0012U" if side == "buy" else "TTTC0011U",
                    "VTTC0012U" if side == "buy" else "VTTC0011U",
                ),
                "content-type": "application/json; charset=utf-8",
            },
            json=payload,
            timeout=20,
        )
        if response.status_code == 200:
            result = response.json()
            if result.get("rt_cd") == "0":
                return result.get("output") or {}
            message = result.get("msg1", "알 수 없는 오류")
        else:
            message = response.text[:500]

        if "EGW002" in message and attempt == 0:
            time.sleep(KIS_REQUEST_MIN_INTERVAL_SECONDS)
            context["next_kis_request_at"] = time.monotonic() + KIS_REQUEST_MIN_INTERVAL_SECONDS
            continue
        if response.status_code != 200:
            raise ValueError(f"KIS {side} 주문 HTTP {response.status_code}: {message}")
        raise ValueError(f"KIS {side} 주문 실패({code}): {message}")


def submit_cash_buy(code, quantity, price, context):
    return submit_cash_order(code, quantity, price, "buy", context)


def submit_cash_sell(code, quantity, price, context):
    return submit_cash_order(code, quantity, price, "sell", context)


def fetch_kis_orderable_cash(prices, context):
    """Read the cash amount that can actually be used for a limit buy order."""
    code, price = next(((code, price) for code, price in prices.items() if price > 0), (None, None))
    if code is None:
        return 0.0

    wait_for_kis_request_slot(context)
    response = context["session"].get(
        f"{context['base_url']}/uapi/domestic-stock/v1/trading/inquire-psbl-order",
        headers={
            **context["headers"],
            "tr_id": kis_tr_id(context, "TTTC8908R", "VTTC8908R"),
        },
        params={
            "CANO": context["account_no"],
            "ACNT_PRDT_CD": context["product_code"],
            "PDNO": code,
            "ORD_UNPR": str(round(price)),
            "ORD_DVSN": "00",
            "CMA_EVLU_AMT_ICLD_YN": "N",
            "OVRS_ICLD_YN": "N",
        },
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("rt_cd") != "0":
        raise ValueError(f"KIS 주문가능조회 실패: {payload.get('msg1', '알 수 없는 오류')}")
    if kis_client.env_value("KIS_DEBUG_ORDERABLE_CASH").lower() == "true":
        print(f"KIS 주문가능조회 응답: {json.dumps(payload.get('output') or {}, ensure_ascii=False)}")
    amount = kis_client.as_float((payload.get("output") or {}).get("nrcvb_buy_amt"), None)
    if amount is None:
        raise ValueError("KIS 주문가능금액이 없습니다.")
    return max(amount, 0)


def configured_codes(config):
    return set(config["target_weights"]) | set(config.get("liquidation_codes", []))


def managed_positions(config, holdings):
    """Return target codes plus still-held liquidation codes; sold-out ETFs may have no quote."""
    all_positions = positions_from_holdings(holdings, configured_codes(config))
    managed_codes = set(config["target_weights"]) | {
        code for code in config.get("liquidation_codes", []) if all_positions[code]["quantity"] > 0
    }
    return managed_codes, {code: all_positions[code] for code in managed_codes}


def before_order_cutoff(seconds_ahead=0, now=None):
    """True while the regular order session is still open seconds_ahead from now."""
    now = (now or datetime.now(kis_client.KST)) + timedelta(seconds=seconds_ahead)
    return market_calendar.in_order_session(now)


def sale_proceeds_pending(plan, sold_value, proceeds_target):
    """Buys are cash-limited while balance or orderable cash lacks today's sale proceeds."""
    buyable = plan["orderable_cash"]
    wanted = min(plan["daily_buy_limit"], plan["buy_deficit"])
    return sold_value > 0 and wanted > buyable and buyable < proceeds_target


def wait_for_sale_proceeds(read_plan, sold_value, proceeds_target):
    """Re-read balance, prices and orderable cash until sale proceeds can fund buys."""
    plan = read_plan()
    for _attempt in range(SALE_PROCEEDS_MAX_RETRIES):
        if not sale_proceeds_pending(plan, sold_value, proceeds_target):
            break
        if not before_order_cutoff(
            SALE_PROCEEDS_RETRY_SECONDS + SALE_PROCEEDS_READ_ALLOWANCE_SECONDS + ORDER_CUTOFF_MARGIN_SECONDS
        ):
            break
        time.sleep(SALE_PROCEEDS_RETRY_SECONDS)
        try:
            plan = read_plan()
        except Exception as exc:
            # The first pass is done; keep the last good plan rather than abandon the retry.
            print(f"매도대금 반영 재조회 실패, 직전 계획으로 진행합니다: {exc}")
            break
    return plan, sale_proceeds_pending(plan, sold_value, proceeds_target)


def fetch_kis_list(context, path, tr_id, params, rows_key, label):
    """Read every page of a KIS list so later orders cannot be cut off at the page size."""
    headers = {**context["headers"], "tr_id": tr_id}
    rows = []
    for _page in range(KIS_MAX_LIST_PAGES):
        wait_for_kis_request_slot(context)
        response = context["session"].get(
            f"{context['base_url']}{path}",
            headers=headers,
            params=params,
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("rt_cd") != "0":
            raise ValueError(f"{label} 실패: {payload.get('msg1', '알 수 없는 오류')}")
        rows.extend(payload.get(rows_key) or [])
        if response.headers.get("tr_cont") not in ("F", "M"):
            return rows
        headers = {**headers, "tr_cont": "N"}
        params = {
            **params,
            "CTX_AREA_FK100": str(payload.get("ctx_area_fk100", "")).strip(),
            "CTX_AREA_NK100": str(payload.get("ctx_area_nk100", "")).strip(),
        }
    raise ValueError(f"{label}가 {KIS_MAX_LIST_PAGES}페이지를 넘었습니다.")


def fetch_today_orders(context):
    """Read today's cash orders before placing anything to prevent duplicate runs."""
    today = datetime.now(kis_client.KST).strftime("%Y%m%d")
    return fetch_kis_list(
        context,
        "/uapi/domestic-stock/v1/trading/inquire-daily-ccld",
        kis_tr_id(context, "TTTC0081R", "VTTC0081R"),
        {
            "CANO": context["account_no"],
            "ACNT_PRDT_CD": context["product_code"],
            "INQR_STRT_DT": today,
            "INQR_END_DT": today,
            "SLL_BUY_DVSN_CD": "00",
            "PDNO": "",
            "CCLD_DVSN": "00",
            "INQR_DVSN": "00",
            "INQR_DVSN_3": "01",
            "ORD_GNO_BRNO": "",
            "ODNO": "",
            "INQR_DVSN_1": "",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
            "EXCG_ID_DVSN_CD": "KRX",
        },
        "output1",
        "KIS 당일 주문조회",
    )


def fetch_cancelable_orders(context):
    if context.get("is_paper"):
        return []
    return fetch_kis_list(
        context,
        "/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl",
        "TTTC0084R",
        {
            "CANO": context["account_no"],
            "ACNT_PRDT_CD": context["product_code"],
            "INQR_DVSN_1": "0",
            "INQR_DVSN_2": "0",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        },
        "output",
        "KIS 취소가능주문조회",
    )


def cancel_unfilled_order(order, cancelable, context):
    order_no = str(order.get("order_no", ""))
    row = next((item for item in cancelable if str(item.get("odno", "")) == order_no), None)
    if not row:
        return None
    quantity = int(kis_client.as_float(row.get("psbl_qty"), 0))
    if quantity < 1:
        return None
    org_no = str(row.get("ord_gno_brno", "")).strip()
    if not org_no:
        raise ValueError(f"KIS 취소가능주문에 주문조직번호가 없습니다: {order_no}")
    payload = {
        "CANO": context["account_no"],
        "ACNT_PRDT_CD": context["product_code"],
        "KRX_FWDG_ORD_ORGNO": org_no,
        "ORGN_ODNO": order_no,
        "ORD_DVSN": str(row.get("ord_dvsn", "00")),
        "RVSE_CNCL_DVSN_CD": "02",
        "ORD_QTY": str(quantity),
        "ORD_UNPR": str(row.get("ord_unpr") or order["price"]),
        "QTY_ALL_ORD_YN": "Y",
        "EXCG_ID_DVSN_CD": "KRX",
    }
    wait_for_kis_request_slot(context)
    response = context["session"].post(
        f"{context['base_url']}/uapi/domestic-stock/v1/trading/order-rvsecncl",
        headers={
            **context["headers"],
            "tr_id": kis_tr_id(context, "TTTC0013U", "VTTC0013U"),
            "content-type": "application/json; charset=utf-8",
        },
        json=payload,
        timeout=20,
    )
    if response.status_code != 200:
        raise ValueError(f"KIS 주문취소 HTTP {response.status_code}: {response.text[:500]}")
    result = response.json()
    if result.get("rt_cd") != "0":
        raise ValueError(f"KIS 주문취소 실패({order_no}): {result.get('msg1', '알 수 없는 오류')}")
    return {"order_no": order_no, "quantity": quantity}


def cancel_order_by_receipt(order, context):
    """Paper trading has no cancelable-order inquiry; cancel the remaining receipt directly."""
    order_no = str(order.get("order_no", "")).strip()
    org_no = str(order.get("order_org_no", "")).strip()
    if not order_no or not org_no:
        raise ValueError("모의투자 주문취소에 필요한 주문번호 또는 조직번호가 없습니다.")
    payload = {
        "CANO": context["account_no"],
        "ACNT_PRDT_CD": context["product_code"],
        "KRX_FWDG_ORD_ORGNO": org_no,
        "ORGN_ODNO": order_no,
        "ORD_DVSN": "00",
        "RVSE_CNCL_DVSN_CD": "02",
        "ORD_QTY": str(order["quantity"]),
        "ORD_UNPR": str(order["price"]),
        "QTY_ALL_ORD_YN": "Y",
        "EXCG_ID_DVSN_CD": "KRX",
    }
    wait_for_kis_request_slot(context)
    response = context["session"].post(
        f"{context['base_url']}/uapi/domestic-stock/v1/trading/order-rvsecncl",
        headers={
            **context["headers"],
            "tr_id": "VTTC0013U",
            "content-type": "application/json; charset=utf-8",
        },
        json=payload,
        timeout=20,
    )
    if response.status_code != 200:
        raise ValueError(f"KIS 모의 주문취소 HTTP {response.status_code}: {response.text[:500]}")
    result = response.json()
    if result.get("rt_cd") != "0":
        raise ValueError(f"KIS 모의 주문취소 실패({order_no}): {result.get('msg1', '알 수 없는 오류')}")
    return {"order_no": order_no, "quantity": order["quantity"]}


def paper_unfilled_orders(today_orders, submitted):
    submitted_by_no = {str(order.get("order_no", "")): order for order in submitted}
    unfilled = []
    for row in today_orders:
        order = submitted_by_no.get(str(row.get("odno", "")))
        quantity = int(kis_client.as_float(row.get("rmn_qty"), 0))
        if order and quantity >= 1:
            unfilled.append({**order, "quantity": quantity})
    return unfilled


def reprice_orders(orders, prices, total_limit, per_order_limits=None):
    """Keep quantity plans within real limit prices and the applicable cash cap."""
    remaining = max(float(total_limit), 0)
    repriced = []
    for order in orders:
        code = order["code"]
        price = prices[code]
        max_value = remaining
        if per_order_limits is not None:
            max_value = min(max_value, per_order_limits.get(code, max_value))
        quantity = min(int(order["quantity"]), math.floor(max_value / price))
        if quantity < 1:
            continue
        value = quantity * price
        repriced.append({"code": code, "quantity": quantity, "price": price, "value": value})
        remaining -= value
    return repriced


def filled_values_for_orders(today_orders, submitted):
    submitted_by_no = {str(order.get("order_no", "")): order for order in submitted}
    values = {"buy": 0.0, "sell": {}, "orders": set()}
    for row in today_orders:
        order = submitted_by_no.get(str(row.get("odno", "")))
        if not order:
            continue
        value = kis_client.as_float(row.get("tot_ccld_amt"), 0)
        if value <= 0:
            value = kis_client.as_float(row.get("tot_ccld_qty"), 0) * kis_client.as_float(row.get("avg_prvs"), 0)
        if value <= 0:
            continue
        values["orders"].add(order["order_no"])
        if order["side"] == "buy":
            values["buy"] += value
        else:
            values["sell"][order["code"]] = values["sell"].get(order["code"], 0) + value
    return values


def filled_trade_values_for_codes(today_orders, target_codes):
    """Return today's actual filled buy and sell values for the managed ETF set."""
    values = {"buy": 0.0, "sell": 0.0}
    for row in today_orders:
        if str(row.get("pdno", "")).strip() not in target_codes:
            continue
        value = kis_client.as_float(row.get("tot_ccld_amt"), 0)
        if value <= 0:
            value = kis_client.as_float(row.get("tot_ccld_qty"), 0) * kis_client.as_float(row.get("avg_prvs"), 0)
        side = "sell" if str(row.get("sll_buy_dvsn_cd", "")).strip() == "01" else "buy"
        values[side] += max(value, 0)
    return values


def remaining_sell_limits_per_asset(config, today_orders, codes):
    """Per-ETF daily sell limit left after today's filled sells."""
    limit = float(config["daily_sell_limit_per_asset_krw"])
    sold = {code: 0.0 for code in codes}
    for row in today_orders:
        code = str(row.get("pdno", "")).strip()
        if code not in sold or str(row.get("sll_buy_dvsn_cd", "")).strip() != "01":
            continue
        value = kis_client.as_float(row.get("tot_ccld_amt"), 0)
        if value <= 0:
            value = kis_client.as_float(row.get("tot_ccld_qty"), 0) * kis_client.as_float(row.get("avg_prvs"), 0)
        sold[code] += max(value, 0)
    return {code: max(limit - value, 0) for code, value in sold.items()}


def has_open_target_order(today_orders, target_codes):
    return any(
        str(row.get("pdno", "")).strip() in target_codes
        and kis_client.as_float(row.get("rmn_qty"), 0) > 0
        for row in today_orders
    )


def retry_safety_reason(today_orders, submitted, cancelled, cancelable=None):
    """Explain why a first-pass order cannot safely be followed by a retry."""
    receipt_numbers = [str(order.get("order_no", "")).strip() for order in submitted]
    if not receipt_numbers or any(not number for number in receipt_numbers):
        return "1차 주문번호를 확인하지 못해 2차 주문을 보류했습니다."

    rows_by_order_no = {
        str(row.get("odno", "")).strip(): row
        for row in today_orders
    }
    if any(number not in rows_by_order_no for number in receipt_numbers):
        return "1차 주문 상태 조회가 지연되어 2차 주문을 보류했습니다."

    if cancelable is not None:
        open_order_numbers = {
            str(row.get("odno", "")).strip()
            for row in cancelable
            if kis_client.as_float(row.get("psbl_qty"), 0) > 0
        }
        if any(number in open_order_numbers for number in receipt_numbers):
            return "1차 주문의 미체결 잔량이 남아 있어 2차 주문을 보류했습니다."
        return ""

    cancelled_order_numbers = {
        str(order.get("order_no", "")).strip()
        for order in cancelled
    }
    if any(
        kis_client.as_float(rows_by_order_no[number].get("rmn_qty"), 0) > 0
        and number not in cancelled_order_numbers
        for number in receipt_numbers
    ):
        return "1차 주문의 미체결 잔량이 남아 있어 2차 주문을 보류했습니다."
    return ""


def reconcile_first_pass_orders(submitted, context):
    """Cancel first-pass residues and confirm whether a second pass is safe."""
    if context.get("is_paper"):
        before_cancel = fetch_today_orders(context)
        cancelled = [
            cancel_order_by_receipt(order, context)
            for order in paper_unfilled_orders(before_cancel, submitted)
        ]
        today_orders = fetch_today_orders(context)
        return today_orders, cancelled, retry_safety_reason(today_orders, submitted, cancelled)

    cancelable = fetch_cancelable_orders(context)
    cancelled = [
        result for result in (cancel_unfilled_order(order, cancelable, context) for order in submitted)
        if result is not None
    ]
    today_orders = fetch_today_orders(context)
    cancelable_after = fetch_cancelable_orders(context)
    return today_orders, cancelled, retry_safety_reason(
        today_orders,
        submitted,
        cancelled,
        cancelable_after,
    )


def daily_trade_budgets(config, total_assets, today_orders, target_codes, context):
    """Keep real-account buy and sell values independently bounded."""
    if context.get("is_paper"):
        limit = float(config["paper_test_order_limit_krw"])
        return {
            "buy_cap": None,
            "buy_used": 0.0,
            "buy_remaining": limit,
            "sell_cap": None,
            "sell_used": 0.0,
            "sell_remaining": limit,
        }

    buy_cap = total_assets * float(
        config.get("daily_buy_limit_pct", config.get("daily_turnover_limit_pct", 100))
    ) / 100
    sell_cap = total_assets * float(
        config.get("daily_sell_limit_pct", config.get("daily_turnover_limit_pct", 100))
    ) / 100
    used = filled_trade_values_for_codes(today_orders, target_codes)
    return {
        "buy_cap": buy_cap,
        "buy_used": used["buy"],
        "buy_remaining": max(buy_cap - used["buy"], 0),
        "sell_cap": sell_cap,
        "sell_used": used["sell"],
        "sell_remaining": max(sell_cap - used["sell"], 0),
    }


def format_execution_report(today_orders, submitted, cancelled, asset_labels=None):
    """Format KIS order status into one compact line per ETF and side, across retries."""
    if not submitted:
        return []

    asset_labels = asset_labels or {}
    rows_by_order_no = {str(row.get("odno", "")).strip(): row for row in today_orders}
    cancelled_order_nos = {str(item.get("order_no", "")).strip() for item in cancelled}
    groups = {}
    for order in submitted:
        group = groups.setdefault((order["side"], order["code"]), {"filled": 0, "amount": 0.0, "status": ""})
        order_no = str(order.get("order_no", "")).strip()
        row = rows_by_order_no.get(order_no)
        if row is None:
            group["status"] = "상태 조회 대기"
            continue

        requested = int(order["quantity"])
        filled = int(kis_client.as_float(row.get("tot_ccld_qty"), 0))
        remaining = int(kis_client.as_float(row.get("rmn_qty"), 0))
        average_price = kis_client.as_float(row.get("avg_prvs"), 0)
        group["filled"] += filled
        group["amount"] += filled * (average_price or order["price"])
        if filled >= requested:
            group["status"] = ""
        elif order_no in cancelled_order_nos:
            group["status"] = "잔량 취소" if filled > 0 else "미체결 취소"
        elif remaining > 0:
            group["status"] = f"미체결 · 잔량 {remaining}주"
        else:
            group["status"] = "미체결"

    lines = ["🤖 자동매매 결과"]
    for (side, code), group in groups.items():
        side_text = "매수" if side == "buy" else "매도"
        label = asset_labels.get(code, code)
        if group["filled"] > 0:
            amount_text = f"{group['amount'] / 10000:,.1f}".rstrip("0").rstrip(".") + "만"
            line = f"{side_text} {label} {group['filled']}주 · {amount_text} 체결"
            lines.append(line + (f" · {group['status']}" if group["status"] else ""))
        else:
            lines.append(f"{side_text} {label} · {group['status'] or '미체결'}")
    return lines


def format_submission_errors(errors, asset_labels=None):
    asset_labels = asset_labels or {}
    lines = []
    for error in errors:
        side = "매수" if error["side"] == "buy" else "매도"
        label = asset_labels.get(error["code"], error["code"])
        message = str(error.get("message", "")).replace("\n", " ").strip()
        if len(message) > 120:
            message = message[:117] + "..."
        lines.append(
            f"⚠️ {side} {label} 주문 응답 오류 · 접수 여부 확인 필요"
            + (f"\n사유: {message}" if message else "")
        )
    return lines


def live_orders_for_plan(plan, config, context, first_buy_prices=None):
    bid_prices = {order["code"]: fetch_kis_best_bid(order["code"], context) for order in plan["sells"]}
    sell_limits = {
        order["code"]: order["value"]
        for order in plan["sells"]
    }
    sell_orders = reprice_orders(plan["sells"], bid_prices, sum(sell_limits.values()), sell_limits)

    ask_prices = {order["code"]: fetch_kis_best_ask(order["code"], context) for order in plan["buys"]}
    if first_buy_prices is not None:
        # Only codes already bought in the first pass have a reference price to guard.
        max_increase = float(config["order_policy"]["max_buy_price_increase_pct"]) / 100
        ask_prices = {
            code: price for code, price in ask_prices.items()
            if code not in first_buy_prices or price <= first_buy_prices[code] * (1 + max_increase)
        }
    buy_orders = reprice_orders(
        [order for order in plan["buys"] if order["code"] in ask_prices],
        ask_prices,
        min(plan["orderable_cash"], sum(order["value"] for order in plan["buys"])),
    )
    return sell_orders, buy_orders


def submit_live_orders(sell_orders, buy_orders, context):
    submitted = []
    errors = []
    for side, orders in (("sell", sell_orders), ("buy", buy_orders)):
        for order in orders:
            try:
                result = submit_cash_order(
                    order["code"], order["quantity"], order["price"], side, context
                )
            except Exception as exc:
                errors.append({"side": side, "code": order["code"], "message": str(exc)})
                return submitted, errors
            submitted.append({
                **order,
                "side": side,
                "order_no": result.get("ODNO", ""),
                "order_org_no": result.get("KRX_FWDG_ORD_ORGNO", ""),
            })
    return submitted, errors


def execute_live_rebalance(config, holdings, summary, context):
    """Submit one guarded live rebalance pass using limit orders only."""
    configured_managed_codes = configured_codes(config)
    trend = resolve_trend_strategy(config, context)
    if trend.get("error"):
        return {
            "status": "skipped",
            "reason": f"추세 계산 실패로 주문을 중단했습니다: {trend['error']}",
            "plan": None,
            "orders": [],
            "trend": trend,
            "retryable": True,
        }
    try:
        effective_config = deepcopy(config)
        effective_config["target_weights"] = trend["weights"]
        today_orders = fetch_today_orders(context)
        if has_open_target_order(today_orders, configured_managed_codes):
            return {
                "status": "skipped",
                "reason": "대상 ETF의 미체결 주문이 남아 있어 추가 주문을 보류했습니다.",
                "plan": None,
                "orders": [],
                "trend": trend,
                "retryable": False,
            }

        managed_codes, positions = managed_positions(config, holdings)
        market_prices = fetch_kis_prices(managed_codes, context)
        cash = cash_from_balance(summary)
        orderable_cash = fetch_kis_orderable_cash(market_prices, context)
        total_assets = cash + sum(
            positions[code]["quantity"] * market_prices[code]
            for code in managed_codes
        )
        daily_budgets = daily_trade_budgets(
            effective_config, total_assets, today_orders, managed_codes, context
        )
        plan = plan_orders(
            effective_config,
            positions,
            market_prices,
            cash,
            orderable_cash,
            remaining_sell_limits_per_asset(config, today_orders, managed_codes),
            buy_limit=daily_budgets["buy_remaining"],
            sell_turnover_limit=daily_budgets["sell_remaining"],
        )
        plan["daily_buy_cap"] = daily_budgets["buy_cap"]
        plan["daily_sell_cap"] = daily_budgets["sell_cap"]
        plan["trend"] = trend

        asset_labels = load_asset_labels()
        sell_orders, buy_orders = live_orders_for_plan(plan, effective_config, context)
    except Exception as exc:
        return execution_failure(f"주문 전 조회 실패: {exc}", retryable=True)

    submitted, submission_errors = submit_live_orders(sell_orders, buy_orders, context)
    if not submitted:
        report = ["🤖 자동매매 결과"] + format_submission_errors(submission_errors, asset_labels)
        if not submission_errors:
            report.append("주문 없음: 현재 목표 비중과 예수금 조건상 실행할 주문이 없습니다.")
        return {
            "status": "submitted",
            "plan": plan,
            "orders": [],
            "execution_report": report,
            "trend": trend,
            "reason": "",
            "retryable": False,
        }

    order_interval_seconds = int(effective_config["order_policy"]["first_order_check_minutes"]) * 60
    all_orders = list(submitted)
    all_cancelled = []
    all_errors = list(submission_errors)
    # Price guard reference: the first price each ETF was bought at today.
    reference_buy_prices = {}
    for order in submitted:
        if order["side"] == "buy":
            reference_buy_prices.setdefault(order["code"], order["price"])
    cycle_orders = submitted
    cycle_plan = plan
    cycles = 1
    hold_reason = ""
    proceeds_pending = False
    try:
        # Repeat check → cancel unfilled → re-plan → re-order until nothing is left to trade.
        while True:
            time.sleep(order_interval_seconds)
            today_orders, cancelled, retry_reason = reconcile_first_pass_orders(cycle_orders, context)
            all_cancelled.extend(cancelled)
            if all_errors:
                hold_reason = "주문 전송 오류가 있어 추가 주문을 보류했습니다."
                break
            if retry_reason:
                hold_reason = retry_reason
                break
            if cycles >= MAX_ORDER_CYCLES:
                hold_reason = f"주문 반복 {MAX_ORDER_CYCLES}회에 도달해 추가 주문을 멈췄습니다."
                break
            if not before_order_cutoff(SALE_PROCEEDS_READ_ALLOWANCE_SECONDS + ORDER_CUTOFF_MARGIN_SECONDS):
                hold_reason = "정규장 주문 마감(15:20)이 임박해 추가 주문을 멈췄습니다."
                break

            filled_total = filled_values_for_orders(today_orders, all_orders)
            filled_cycle = filled_values_for_orders(today_orders, cycle_orders)
            sold_cycle = sum(filled_cycle["sell"].values())
            retry_config = deepcopy(effective_config)
            # Today's fills (earlier runs included) bound each ETF's remaining sell limit.
            retry_sell_limits = remaining_sell_limits_per_asset(config, today_orders, managed_codes)
            buy_limit = max(plan["daily_buy_limit"] - filled_total["buy"], 0)
            sell_limit = max(plan["daily_sell_limit"] - sum(filled_total["sell"].values()), 0)
            # Proceeds count as reflected once buyable cash regains the post-buy
            # baseline plus most of what this cycle sold.
            proceeds_target = (
                max(cycle_plan["orderable_cash"] - filled_cycle["buy"], 0)
                + sold_cycle * SALE_PROCEEDS_REFLECTED_RATIO
            )

            def read_retry_plan():
                wait_for_kis_request_slot(context)
                fresh_holdings, fresh_summary, _token = kis_client.fetch_balance(
                    cache_file=kis_client.env_value("KIS_ACCESS_TOKEN_CACHE_FILE"),
                )
                context["next_kis_request_at"] = time.monotonic() + KIS_REQUEST_MIN_INTERVAL_SECONDS
                fresh_positions = positions_from_holdings(fresh_holdings, managed_codes)
                fresh_prices = fetch_kis_prices(managed_codes, context)
                return plan_orders(
                    retry_config,
                    fresh_positions,
                    fresh_prices,
                    cash_from_balance(fresh_summary),
                    fetch_kis_orderable_cash(fresh_prices, context),
                    retry_sell_limits,
                    buy_limit=buy_limit,
                    sell_turnover_limit=sell_limit,
                )

            cycle_plan, proceeds_pending = wait_for_sale_proceeds(read_retry_plan, sold_cycle, proceeds_target)
            if not before_order_cutoff(ORDER_CUTOFF_MARGIN_SECONDS):
                hold_reason = "정규장 주문 마감(15:20)이 임박해 추가 주문을 멈췄습니다."
                break
            retry_sells, retry_buys = live_orders_for_plan(
                cycle_plan, retry_config, context, reference_buy_prices
            )
            if not retry_sells and not retry_buys:
                break
            cycle_orders, errors = submit_live_orders(retry_sells, retry_buys, context)
            all_errors.extend(errors)
            all_orders.extend(cycle_orders)
            for order in cycle_orders:
                if order["side"] == "buy":
                    reference_buy_prices.setdefault(order["code"], order["price"])
            cycles += 1
            if not cycle_orders:
                break

        # Every exit follows a reconcile, so its order status is already final.
        execution_report = format_execution_report(
            today_orders, all_orders, all_cancelled, asset_labels
        )
        execution_report.extend(format_submission_errors(all_errors, asset_labels))
        if hold_reason:
            execution_report.append(f"추가 주문 보류: {hold_reason}")
        if proceeds_pending:
            execution_report.append(
                "매수 보류: 매도대금이 아직 주문가능금액에 반영되지 않아 남은 금액은 다음 실행에서 매수합니다."
            )
        if not hold_reason:
            execution_report.append(f"매매 완료 · 주문 {cycles}회 진행")
        return {
            "status": "submitted",
            "plan": plan,
            "orders": all_orders,
            "cancelled": all_cancelled,
            "execution_report": execution_report,
            "trend": trend,
            "reason": "",
            "retryable": False,
        }
    except Exception as exc:
        return execution_failure(
            f"주문 접수 뒤 상태 확인 실패: {exc}",
            retryable=False,
            orders=all_orders,
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute-live", action="store_true")
    parser.add_argument("--result-file", default=os.getenv("TRADING_EXECUTION_RESULT_FILE", ""))
    parser.add_argument("--recovery-attempt", action="store_true")
    args = parser.parse_args()

    if args.execute_live:
        try:
            config = load_config()
        except Exception as exc:
            execution = execution_failure(f"자동매매 설정 확인 실패: {exc}", retryable=False)
        else:
            if config.get("mode") != "live" or not config.get("live_orders_enabled"):
                execution = execution_failure(
                    "실주문은 live 설정이 활성화된 경우에만 실행할 수 있습니다.",
                    retryable=False,
                )
            else:
                try:
                    snapshot = load_balance_snapshot()
                    if snapshot is None:
                        holdings, summary, access_token = kis_client.fetch_balance(
                            cache_file=kis_client.env_value("KIS_ACCESS_TOKEN_CACHE_FILE"),
                        )
                    else:
                        holdings, summary, access_token = snapshot
                    kis_context = get_kis_context(access_token)
                    execution = execute_live_rebalance(config, holdings, summary, kis_context)
                except Exception as exc:
                    execution = execution_failure(f"주문 준비 실패: {exc}", retryable=True)

        retryable = bool(execution.get("retryable")) and not args.recovery_attempt
        save_execution_result(args.result_file, execution, retryable)
        if retryable:
            print(
                "🤖 자동매매 대기\n"
                f"{execution['reason']}\n"
                "주문을 보내지 않았습니다. 5분 뒤 한 번 자동 복구를 시도합니다."
            )
            return
        if execution.get("retryable") and args.recovery_attempt:
            print(
                "🤖 자동 복구 실패\n"
                f"{execution['reason']}\n"
                "오늘 추가 주문은 보내지 않습니다. 이어지는 잔고 브리핑에서 상태를 확인합니다."
            )
            return
        if execution["status"] == "failed":
            print(
                "🤖 자동매매 중단\n"
                f"{execution['reason']}\n"
                "접수 여부는 이어지는 잔고 브리핑에서 확인합니다."
            )
            return
        if execution["status"] == "skipped":
            print("자동매매 실주문\n" + execution["reason"])
            return
        if execution.get("execution_report"):
            for line in execution["execution_report"]:
                print(line)
            return
        if not execution["orders"]:
            print("🤖 자동매매 결과\n주문 없음: 현재 목표 비중과 예수금 조건상 실행할 주문이 없습니다.")
        return

    config = load_config()
    snapshot = load_balance_snapshot()
    if snapshot is None:
        holdings, summary, access_token = kis_client.fetch_balance(
            cache_file=kis_client.env_value("KIS_ACCESS_TOKEN_CACHE_FILE"),
        )
    else:
        holdings, summary, access_token = snapshot
    managed_codes, positions = managed_positions(config, holdings)
    kis_context = get_kis_context(access_token)

    trend = resolve_trend_strategy(config, kis_context)
    if trend.get("error"):
        print("🤖 자동매매 dry-run\n추세 계산 실패로 주문을 만들지 않았습니다: " + trend["error"])
        return
    effective_config = deepcopy(config)
    effective_config["target_weights"] = trend["weights"]
    prices = fetch_kis_prices(managed_codes, kis_context)
    cash = cash_from_balance(summary)
    warnings = []
    try:
        orderable_cash = fetch_kis_orderable_cash(prices, kis_context)
    except Exception as exc:
        orderable_cash = 0
        warnings.append(f"KIS 주문가능금액 조회 실패로 매수 계획을 만들지 않았습니다: {exc}")
    try:
        today_orders = fetch_today_orders(kis_context)
    except Exception as exc:
        today_orders = []
        warnings.append(f"당일 주문내역 조회 실패로 오늘 체결분을 한도에서 빼지 못했습니다: {exc}")
    total_assets = cash + sum(
        positions[code]["quantity"] * prices[code]
        for code in managed_codes
    )
    # Match the live path: today's fills count against the daily limits.
    daily_budgets = daily_trade_budgets(
        effective_config,
        total_assets,
        today_orders,
        managed_codes,
        kis_context,
    )
    plan = plan_orders(
        effective_config,
        positions,
        prices,
        cash,
        orderable_cash,
        remaining_sell_limits_per_asset(config, today_orders, managed_codes),
        buy_limit=daily_budgets["buy_remaining"],
        sell_turnover_limit=daily_budgets["sell_remaining"],
    )
    plan["daily_buy_cap"] = daily_budgets["buy_cap"]
    plan["daily_sell_cap"] = daily_budgets["sell_cap"]
    plan["trend"] = trend
    plan["warnings"] = warnings
    print(format_plan(plan, asset_labels=load_asset_labels()))


if __name__ == "__main__":
    main()
