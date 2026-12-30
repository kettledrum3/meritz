import sys
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Tuple, List, Literal, Optional

# open-api 패키지 경로 추가 (editable 설치 전에도 동작하도록)
CURRENT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = CURRENT_DIR.parent.parent
OPEN_API_DIR = PROJECT_ROOT / "open-api"
if str(OPEN_API_DIR) not in sys.path:
    sys.path.insert(0, str(OPEN_API_DIR))

try:
    from meritz import client, load_catalog, MeritzError, paginate  # type: ignore
    from meritz.core import safety  # type: ignore
except ImportError:

    # 패키지 설치 전 대비용
    client = None
    load_catalog = None
    MeritzError = Exception
    paginate = None
    safety = None

from core.brokers.base import Broker
from config.settings import settings

logger = logging.getLogger(__name__)

def is_meritz_maintenance_time() -> bool:
    """메리츠증권 계좌 원장 일일 정산 점검 시간 (23:50 ~ 00:20 KST) 여부"""
    from datetime import datetime, time as dtime
    import pytz
    kr_now = datetime.now(pytz.timezone("Asia/Seoul"))
    t = kr_now.time()
    return t >= dtime(23, 50) or t < dtime(0, 20)


class MeritzKrBroker(Broker):
    """메리츠증권 국내주식 브로커 구현체 (Broker 인터페이스 준수)"""

    def __init__(self):
        if client is None or load_catalog is None:
            raise ImportError(
                "meritz 패키지를 불러올 수 없습니다. 'pip install -e open-api'를 실행하거나 경로를 확인하세요."
            )
        self.cat = load_catalog()
        self.client = client()
        self._price_cache = {}
        logger.info("MeritzKrBroker 초기화 완료 (기본 시장: KR)")

    def _call(self, key: str, params: dict) -> dict:
        """카탈로그 키 기반 API 호출 공통 헬퍼"""
        # 점검 시간대에 계좌/주문 관련 API 호출 시도 시 조용히 처리
        if is_meritz_maintenance_time() and key in ("holdings", "deposit", "valuation", "orders_buy", "orders_sell", "orders_history"):
            logger.warning(f"⚠️ [Meritz KR] 일일 전산 점검 시간 (23:50 ~ 00:20) 중이므로 [{key}] 호출을 건너뜁니다.")
            return {}

        api_spec = self.cat.get(key)
        if not api_spec:
            raise ValueError(f"카탈로그에서 API 키를 찾을 수 없습니다: {key}")
        res = self.client.call(api_spec, params)
        if not res.get("ok"):
            err_msg = f"[{key}] 호출 실패: {res.get('error')} - {res.get('message')}"
            if "서비스 가능시간이 아닙니다" in str(res.get("message")):
                logger.warning(f"⚠️ [Meritz KR] 증권사 점검 시간 (23:50 ~ 00:20): {res.get('message')}")
            else:
                logger.error(err_msg)
            raise RuntimeError(err_msg)
        body = res.get("body", {})
        return body.get("data") or {}

    def get_price(self, symbol: str) -> float:
        """국내 주식 현재가 조회 (symbol: 6자리 종목코드, 예: '005930')"""
        try:
            data = self._call("market_prices", {"mrkt_div_code": "J", "iscd": symbol})
            price_str = data.get("stck_prpr")
            if price_str is not None:
                return float(price_str)
        except Exception as e:
            logger.error(f"[Meritz KR] 현재가 조회 실패 ({symbol}): {e}")
        return 0.0

    def get_previous_close(self, symbol: str) -> float:
        """전일 종가 조회"""
        try:
            data = self._call("market_prices", {"mrkt_div_code": "J", "iscd": symbol})
            curr_price = float(data.get("stck_prpr", 0.0))
            diff = float(data.get("prdy_vrss", 0.0))
            # 메리츠 market_prices에서 전일종가 = 현재가 - 전일대비
            # sign 코드(prdy_vrss_sign): 1 상승, 2 상승, 3 보합, 4 하락, 5 하락 등
            sign = data.get("prdy_vrss_sign", "3")
            if sign in ("4", "5"):
                return curr_price + diff
            elif sign in ("1", "2"):
                return curr_price - diff
            else:
                return curr_price
        except Exception as e:
            logger.error(f"[Meritz KR] 전일종가 조회 실패 ({symbol}): {e}")
        return 0.0

    def get_current_high(self, symbol: str) -> float:
        """당일 고가 조회"""
        try:
            data = self._call("market_prices", {"mrkt_div_code": "J", "iscd": symbol})
            return float(data.get("stck_hgpr", 0.0))
        except Exception as e:
            logger.error(f"[Meritz KR] 고가 조회 실패 ({symbol}): {e}")
        return 0.0

    def get_current_low(self, symbol: str) -> float:
        """당일 저가 조회"""
        try:
            data = self._call("market_prices", {"mrkt_div_code": "J", "iscd": symbol})
            return float(data.get("stck_lwpr", 0.0))
        except Exception as e:
            logger.error(f"[Meritz KR] 저가 조회 실패 ({symbol}): {e}")
        return 0.0

    def get_last_5_day_avg_close(self, symbol: str) -> float:
        """최근 5거래일 종가 평균 조회"""
        try:
            days = self._call("market_candles_days", {"mrkt_div_code": "J", "iscd": symbol})
            rows = days if isinstance(days, list) else [days]
            closes = [float(row.get("stck_clpr", 0.0)) for row in rows[:5] if row.get("stck_clpr")]
            if closes:
                return sum(closes) / len(closes)
        except Exception as e:
            logger.error(f"[Meritz KR] 5일 평균가 조회 실패 ({symbol}): {e}")
        return 0.0

    def _paginate(self, key: str, params: dict, max_pages: int = 20) -> list:
        """연속조회(paginate) 지원 API 공통 헬퍼 (계좌 6건 + 2026-11-26 시세 30건)"""
        if is_meritz_maintenance_time() and key in ("holdings", "orders_history"):
            logger.warning(f"⚠️ [Meritz KR] 일일 전산 점검 시간 (23:50 ~ 00:20) 중이므로 [{key}] 연속조회를 건너뜁니다.")
            return []
        api_spec = self.cat.get(key)
        if not api_spec:
            raise ValueError(f"카탈로그에서 API 키를 찾을 수 없습니다: {key}")
        if paginate is not None:
            res = paginate(self.client, api_spec, params, max_pages=max_pages)
            return res.get("rows") or []
        data = self._call(key, params)
        return data if isinstance(data, list) else ([data] if data else [])

    @staticmethod
    def _map_order_codes(price_type: str) -> Tuple[str, str]:
        """CAVR/Kiwoom price_type 코드를 메리츠 국내 (oder_cls_code, oder_cond_cls_code)로 변환"""
        pt = str(price_type or "00").strip().upper()
        mapping = {
            "00": ("01", "0"), "0": ("01", "0"), "01": ("01", "0"), "LIMIT": ("01", "0"),
            "03": ("05", "0"), "3": ("05", "0"), "05": ("05", "0"), "MARKET": ("05", "0"),
            "5": ("06", "0"), "06": ("06", "0"),
            "6": ("12", "0"), "12": ("12", "0"),
            "7": ("13", "0"), "13": ("05", "3"),
            "61": ("61", "0"),
            "71": ("71", "0"), "81": ("71", "0"),
            "10": ("01", "3"),
            "16": ("12", "3"),
            "20": ("01", "4"),
            "23": ("05", "4"),
            "26": ("12", "4"),
            "28": ("83", "0"), "83": ("83", "0"),
            "29": ("84", "0"), "84": ("84", "0"),
            "30": ("84", "3"),
            "31": ("84", "4"),
        }
        return mapping.get(pt, ("01", "0"))

    def get_account_equity(self, symbol: str) -> Tuple[float, float, float]:
        """(보유수량, 평균매입가, 평가금액) 반환 (30종목 초과 시 연속조회 자동 처리)"""
        try:
            rows = self._paginate("holdings", {}, max_pages=10)
            for row in rows:
                if not isinstance(row, dict):
                    continue
                row_code = row.get("iscd", "") or row.get("pdno", "")
                if symbol in row_code:
                    shares = float(row.get("hld_qty", 0.0) or row.get("cblc_qty", 0.0))
                    avg_price = float(row.get("pchs_avg_pric", 0.0) or row.get("avg_prc", 0.0))
                    eval_amt = float(row.get("evlu_amt", 0.0))
                    return (shares, avg_price, eval_amt)
        except Exception as e:
            logger.error(f"[Meritz KR] 계좌 잔고 조회 실패 ({symbol}): {e}")
        return (0.0, 0.0, 0.0)

    def get_cash_pool(self) -> float:
        """예수금(주문 가능 현금) 조회"""
        try:
            data = self._call("deposit", {})
            if isinstance(data, dict):
                # 메리츠 deposit API 명세: oder_able_cash_amt(주문가능현금), drng_able_amt(출금가능금액), tfam(총예수금)
                cash = data.get("oder_able_cash_amt") or data.get("drng_able_amt") or data.get("tfam") or data.get("dnca_tot_amt")
                if cash is not None:
                    return float(cash)
            # 폴백: valuation API의 tfam
            val = self._call("valuation", {})
            if isinstance(val, dict) and "tfam" in val:
                return float(val.get("tfam", 0.0))
        except Exception as e:
            logger.error(f"[Meritz KR] 예수금 조회 실패: {e}")
        return 0.0

    def place_order(
        self,
        symbol: str,
        price: float,
        qty: float,
        order_type: Literal["BUY", "SELL"],
        price_type: str = "00",
        strategy: str = "MANUAL",
        strategy_name: str = "",
        stop_price: Optional[float] = None
    ) -> bool:
        """
        주문 전송 (메리츠 공식 명세 준수)
        - iscd: 'A' + 6자리 (예: 'A005930')
        - oder_unpr, odqt, orgl_oder_no: 정수(number) 타입
        - oder_cls_code: '01'(지정가), '05'(시장가), '06'(조건부), '12'(최유리), '13'(최우선), '61'(장전), '71'(장후), '83'(스톱지정가), '84'(중간가)
        - oder_cond_cls_code: '0'(일반), '3'(IOC), '4'(FOK)
        """
        order_symbol = f"A{symbol}" if not symbol.startswith("A") else symbol
        key = "orders_buy" if order_type == "BUY" else "orders_sell"
        oder_cls_code, oder_cond_cls_code = self._map_order_codes(price_type)

        # 시장가/최유리/최우선/시간외 종가 등 단가 미지정 유형은 0 입력
        zero_price_codes = {"05", "12", "13", "61", "71"}
        order_unpr = 0 if oder_cls_code in zero_price_codes else int(round(price))

        body = {
            "iscd": order_symbol,
            "odqt": int(qty),
            "oder_unpr": order_unpr,
            "oder_cls_code": oder_cls_code,
            "oder_cond_cls_code": oder_cond_cls_code,
            "orgl_oder_no": 0,
            "whol_rctf_cncl_yn": "N",
            "warn_cnfr_yn": "N",
            "exch_kind_code": "01"       # KRX
        }
        if oder_cls_code == "83" and stop_price is not None and stop_price > 0:
            body["aspr_cond_prc"] = int(round(stop_price))

        api_spec = self.cat.get(key)
        try:
            # 안전장치 미리보기 및 토큰 발급
            body_to_verify = api_spec.body_params(body) if hasattr(api_spec, "body_params") else body
            pv = safety.preview(api_spec, body_to_verify, settings.MERITZ_BASE_URL, settings.MERITZ_APP_KEY)
            confirm_token = pv.get("confirm_token")

            # 실제 주문 호출
            res = self.client.call(api_spec, {**body, "confirm_token": confirm_token})
            if res.get("ok"):
                logger.info(f"✅ [Meritz KR {order_type} 주문 성공] {symbol} {int(qty)}주 @ {order_unpr:,}원 (cls={oder_cls_code}, cond={oder_cond_cls_code})")
                return True
            else:
                logger.error(f"❌ [Meritz KR 주문 실패] {res.get('error')}: {res.get('message')}")
                return False
        except Exception as e:
            logger.error(f"❌ [Meritz KR 주문 예외 발생]: {e}")
            return False

    @property
    def account_no(self) -> str:
        """메리츠 계좌 식별자"""
        return getattr(settings, "MERITZ_ACCOUNT_NO", "MERITZ-ACCOUNT") or "MERITZ-ACCOUNT"

    def get_stock_info(self, symbol: str) -> dict:
        """국내 종목 정보 조회"""
        try:
            data = self._call("market_prices", {"mrkt_div_code": "J", "iscd": symbol})
            if data:
                return {
                    "prdt_name": data.get("prdt_name") or data.get("rprs_mrkt_kor_name") or symbol,
                    "prdt_clsf_name": "국내주식",
                    "ivst_prdt_type_cd_name": "주식/ETF"
                }
        except Exception as e:
            logger.warning(f"[Meritz KR] 종목정보 조회 실패 ({symbol}): {e}")
        return {"prdt_name": symbol, "prdt_clsf_name": "국내주식", "ivst_prdt_type_cd_name": "주식/ETF"}

    def get_exchange_rate(self, force: bool = False) -> dict:
        """환율 정보 (국내는 1.0 고정)"""
        return {"rate": 1.0, "diff": 0.0, "pct": 0.0, "source": "KRW"}

    def fetch_daily_chart(self, symbol: str, days: int = 300) -> List[dict]:
        """국내 주식 일봉 시세 조회 (2026-11-26 FID 시세 연속조회 paginate 지원)"""
        try:
            # market_candles_days는 from~to 최대 1년(365일) 기간 조회 및 tr_cont 연속조회 지원
            end_dt = datetime.now()
            lookback_days = min(int(days * 1.6) + 30, 364)
            start_dt = end_dt - timedelta(days=lookback_days)
            params = {
                "mrkt_div_code": "J",
                "iscd": symbol,
                "mod_stpr_cls_code": "0",
                "from": start_dt.strftime("%Y%m%d"),
                "to": end_dt.strftime("%Y%m%d"),
            }
            rows = self._paginate("market_candles_days", params, max_pages=15)
            seen_dates = set()
            chart = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                d = row.get("stck_bsop_date") or row.get("date")
                if not d or d in seen_dates:
                    continue
                seen_dates.add(d)
                chart.append({
                    "Date": d,
                    "Open": float(row.get("stck_oprc", 0.0)),
                    "High": float(row.get("stck_hgpr", 0.0)),
                    "Low": float(row.get("stck_lwpr", 0.0)),
                    "Close": float(row.get("stck_clpr", 0.0)),
                    "Volume": float(row.get("acml_vol", 0.0))
                })
                if len(chart) >= days:
                    break
            return chart
        except Exception as e:
            logger.error(f"[Meritz KR] 일봉 조회 실패 ({symbol}): {e}")
            return []

    def fetch_open_orders(self, symbol: str) -> List[dict]:
        """국내 당일 미체결 주문 내역 조회 (orders_history 연속조회)"""
        try:
            today_str = datetime.now().strftime("%Y%m%d")
            rows = self._paginate("orders_history", {
                "oder_date": today_str,
                "deal_cls_code": "0",
                "cntg_cls_code": "2",  # 미체결(남은 수량 있는 주문)
                "iscd": symbol,
            }, max_pages=10)
            result = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                ncnt = float(row.get("ncnt_qty") or 0.0)
                if ncnt <= 0:
                    continue
                result.append({
                    "odno": str(row.get("oder_no") or ""),
                    "ord_unpr": float(row.get("oder_unpr") or 0.0),
                    "nccs_qty": ncnt,
                    "ord_qty": float(row.get("odqt") or 0.0),
                    "sll_buy_dvsn_cd": "01" if str(row.get("deal_cls_code")) == "1" else "02",
                    "ord_dt": today_str,
                    "ord_tmd": str(row.get("oder_pros_sta_time") or "")[:6],
                    "ord_dvsn": str(row.get("oder_cls_code") or "01"),
                })
            return result
        except Exception as e:
            logger.warning(f"[Meritz KR] 미체결 내역 조회 실패 ({symbol}): {e}")
            return []

    def fetch_execution_history(self, symbol: str, start_date: str, end_date: str) -> List[dict]:
        """국내 체결 내역 조회 (orders_history 영업일별 연속조회, 최대 31일)"""
        try:
            s_dt = datetime.strptime(start_date.replace("-", "")[:8], "%Y%m%d")
            e_dt = datetime.strptime(end_date.replace("-", "")[:8], "%Y%m%d")
            if (e_dt - s_dt).days > 31:
                s_dt = e_dt - timedelta(days=31)
            result = []
            cur = s_dt
            while cur <= e_dt:
                if cur.weekday() < 5:
                    d_str = cur.strftime("%Y%m%d")
                    try:
                        rows = self._paginate("orders_history", {
                            "oder_date": d_str,
                            "deal_cls_code": "0",
                            "cntg_cls_code": "1",  # 체결 수량이 있는 주문
                            "iscd": symbol,
                        }, max_pages=10)
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            qty = float(row.get("total_cntg_qty") or 0.0)
                            if qty <= 0:
                                continue
                            prc = float(row.get("cntg_unpr") or row.get("oder_unpr") or 0.0)
                            result.append({
                                "odno": str(row.get("oder_no") or ""),
                                "date": d_str,
                                "time": str(row.get("oder_pros_sta_time") or "000000")[:6],
                                "side": "SELL" if str(row.get("deal_cls_code")) == "1" else "BUY",
                                "price": prc,
                                "qty": qty,
                                "total_amount": prc * qty,
                            })
                    except Exception as inner_e:
                        logger.debug(f"[Meritz KR] {d_str} 체결 조회 스킵: {inner_e}")
                cur += timedelta(days=1)
            return result
        except Exception as e:
            logger.warning(f"[Meritz KR] 체결 내역 조회 실패 ({symbol}): {e}")
            return []

