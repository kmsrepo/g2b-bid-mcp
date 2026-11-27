#!/usr/bin/env python3
"""
조달청 나라장터 입찰공고정보서비스 (v1.3, 2026-11-10) 묵시적(Implicit) MCP 서버

특징:
- 29개 원시 오퍼레이션을 에이전트에게 노출하지 않고, 목적 중심의 4개 도구로 추상화.
- 2026-11-10 개편된 '최대 7일 조회기간 제한'을 서버 내부에서 묵시적으로 자동 분할·병합.
- 공고번호만 넘기면 업무구분(용역/물품/공사/외자/기타) 자동 판별 및
  일반 첨부파일(AtchFileInfo02) + e발주 제안요청서(EorderAtchFileInfo02) +
  혁신장터 최종제안요청서(PPIFnlRfpIssAtchFileInfo02) +
  v1.3 분리 오퍼레이션(공동도급의무지역·가산지역·부공종)을 한 번에 통합 조회.
- 공공데이터포털 Encoding/Decoding 인증키 자동 정규화(이중 인코딩 방지).
- MCP Python SDK v2 (MCPServer) 및 v1 (FastMCP) 모두 호환.
- G2B_SERVICE_KEY 미설정 또는 G2B_MOCK_MODE=1 시 공간정보(GIS) 샘플 데이터로 즉시 테스트 가능.

설치:
    pip install "mcp>=1.2.0" httpx

실행 (stdio MCP 서버):
    set G2B_SERVICE_KEY=발급받은_공공데이터포털_인증키
    python g2b_bid_implicit_mcp.py
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx

# serviceKey가 쿼리 파라미터로 stderr 로그에 노출되지 않도록 httpx 요청 로그 억제
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:
    try:
        from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]
    except ImportError as exc:  # pragma: no cover
        raise SystemExit(
            "mcp 패키지가 필요합니다. `pip install \"mcp>=1.2.0\" httpx`로 설치해 주세요."
        ) from exc


BASE_URL = "https://apis.data.go.kr/1230000/ad/BidPublicInfoService02"
MAX_WINDOW_DAYS = 7  # 2026-11-10 v1.3 개편: 전체 오퍼레이션 조회기간 최대 7일 제한

# 업무구분 매핑 (v1.3 명세 기준: AtchFileInfo02의 bsnsDivCd는 1=물품, 2=외자, 3=공사, 5=용역)
CATEGORY_META: dict[str, dict[str, str]] = {
    "service": {
        "label": "용역",
        "search_op": "getBidPblancListInfoServcPPSSrch02",
        "detail_op": "getBidPblancListInfoServc02",
        "basis_op": "getBidPblancListInfoServcBsisAmount02",
        "bsns_div_cd": "5",
    },
    "goods": {
        "label": "물품",
        "search_op": "getBidPblancListInfoThngPPSSrch02",
        "detail_op": "getBidPblancListInfoThng02",
        "basis_op": "getBidPblancListInfoThngBsisAmount02",
        "bsns_div_cd": "1",
    },
    "construction": {
        "label": "공사",
        "search_op": "getBidPblancListInfoCnstwkPPSSrch02",
        "detail_op": "getBidPblancListInfoCnstwk02",
        "basis_op": "getBidPblancListInfoCnstwkBsisAmount02",
        "bsns_div_cd": "3",
    },
    "foreign": {
        "label": "외자",
        "search_op": "getBidPblancListInfoFrgcptPPSSrch02",
        "detail_op": "getBidPblancListInfoFrgcpt02",
        "basis_op": "",
        "bsns_div_cd": "2",
    },
    "etc": {
        "label": "기타",
        "search_op": "getBidPblancListInfoEtcPPSSrch02",
        "detail_op": "getBidPblancListInfoEtc02",
        "basis_op": "",
        "bsns_div_cd": "",
    },
}

# 참가제한지역코드 (v1.3, 2026.04 전남광주통합특별시 코드 12 포함)
# 구체적인 이름(전남광주, 충청북도 등)이 축약형보다 먼저 매칭되도록 순서 유지
REGION_CODE_MAP: dict[str, str] = {
    "전국": "00",
    "전남광주": "12",
    "서울": "11",
    "부산": "26",
    "대구": "27",
    "인천": "28",
    "광주": "29",
    "대전": "30",
    "울산": "31",
    "세종": "36",
    "경기": "41",
    "강원": "51",
    "충청북": "43",
    "충북": "43",
    "충청남": "44",
    "충남": "44",
    "전라북": "52",
    "전북": "52",
    "전라남": "46",
    "전남": "46",
    "경상북": "47",
    "경북": "47",
    "경상남": "48",
    "경남": "48",
    "제주": "50",
    "기타": "99",
}

ERROR_HINTS: dict[str, str] = {
    "01": "제공기관 애플리케이션 오류 (잠시 후 재시도)",
    "02": "제공기관 DB 오류",
    "03": "조회 결과 없음 (No Data)",
    "04": "HTTP 오류 (요청 URL/메서드 확인)",
    "05": "서비스 타임아웃",
    "06": "날짜 포맷 오류 (YYYYMMDDHHMM 형식 확인)",
    "07": "입력 범위값 초과 (조회기간 최대 7일 제한 확인)",
    "08": "필수 파라미터 누락",
    "10": "잘못된 요청 파라미터 (serviceKey 누락 등)",
    "11": "필수 요청 파라미터 없음",
    "12": "폐기되었거나 존재하지 않는 오퍼레이션",
    "20": "서비스 접근 거부 (활용신청 승인 여부 확인)",
    "22": "일일 호출 허용량 초과 (개발계정 1,000건/일)",
    "30": "등록되지 않은 서비스키 (Encoding/Decoding 키 확인)",
    "31": "기한 만료된 서비스키",
    "32": "미등록 IP/도메인",
}


def normalize_service_key(raw_key: str) -> str:
    """공공데이터포털 Encoding/Decoding 키를 자동 정규화해 이중 인코딩을 방지."""
    key = raw_key.strip()
    if "%" in key:
        return unquote(key)
    return key


def parse_date_input(date_str: str, is_end: bool = False) -> datetime:
    """YYYY-MM-DD, YYYYMMDD, YYYYMMDDHHMM 등 다양한 입력을 datetime으로 변환."""
    cleaned = re.sub(r"[^0-9]", "", date_str.strip())
    if len(cleaned) == 8:
        dt = datetime.strptime(cleaned, "%Y%m%d")
        return dt.replace(hour=23, minute=59) if is_end else dt.replace(hour=0, minute=0)
    if len(cleaned) == 12:
        return datetime.strptime(cleaned, "%Y%m%d%H%M")
    raise ValueError(
        f"지원하지 않는 날짜 형식입니다: '{date_str}' (YYYY-MM-DD 또는 YYYYMMDDHHMM 사용)"
    )


def split_date_windows(
    start_dt: datetime, end_dt: datetime, max_days: int = MAX_WINDOW_DAYS
) -> list[tuple[str, str]]:
    """v1.3 7일 조회기간 제한을 준수하도록 날짜 범위를 자동 분할."""
    if end_dt < start_dt:
        raise ValueError("종료일시는 시작일시보다 이후여야 합니다.")

    windows: list[tuple[str, str]] = []
    cursor = start_dt
    step = timedelta(days=max_days) - timedelta(minutes=1)

    while cursor <= end_dt:
        win_end = min(cursor + step, end_dt)
        windows.append((cursor.strftime("%Y%m%d%H%M"), win_end.strftime("%Y%m%d%H%M")))
        cursor = win_end + timedelta(minutes=1)
    return windows


def resolve_region_code(region: str | None) -> str | None:
    if not region:
        return None
    r = region.strip()
    if re.fullmatch(r"\d{2}", r):
        return r
    for key, code in REGION_CODE_MAP.items():
        if key in r:
            return code
    return None


def extract_inline_attachments(item: dict[str, Any]) -> list[dict[str, str]]:
    """공고 응답 본문의 ntceSpecDocUrl1~10, stdNtceDocUrl, sptDscrptDocUrl1~5 추출."""
    files: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    def _add(doc_type: str, name: str, url: str) -> None:
        u = html.unescape((url or "").strip())
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        files.append({"source": "notice_inline", "doc_type": doc_type, "name": name or doc_type, "url": u})

    if item.get("stdNtceDocUrl"):
        _add("표준공고서", "표준공고서", str(item["stdNtceDocUrl"]))

    for i in range(1, 11):
        url = item.get(f"ntceSpecDocUrl{i}")
        name = item.get(f"ntceSpecFileNm{i}") or f"공고규격서_{i}"
        if url:
            _add("공고규격서", str(name), str(url))

    for i in range(1, 6):
        url = item.get(f"sptDscrptDocUrl{i}")
        if url:
            _add("현장설명서", f"현장설명서_{i}", str(url))

    return files


def summarize_notice(item: dict[str, Any], category_key: str) -> dict[str, Any]:
    """에이전트 컨텍스트 절감을 위해 핵심 필드만 정규화 (v1.1~v1.3 추가 항목 포함)."""
    summary: dict[str, Any] = {
        "category": CATEGORY_META.get(category_key, {}).get("label", category_key),
        "category_key": category_key,
        "bid_no": item.get("bidNtceNo"),
        "bid_ord": item.get("bidNtceOrd", "000"),
        "title": item.get("bidNtceNm"),
        "status": item.get("ntceKindNm"),
        "notice_agency": item.get("ntceInsttNm"),
        "demand_agency": item.get("dminsttNm"),
        "contract_method": item.get("cntrctCnclsMthdNm"),
        "award_method": item.get("sucsfbidMthdNm"),
        "budget_krw": item.get("asignBdgtAmt") or item.get("bdgtAmt"),
        "estimated_price_krw": item.get("presmptPrce"),
        "notice_dt": item.get("bidNtceDt"),
        "bid_close_dt": item.get("bidClseDt"),
        "open_dt": item.get("opengDt"),
        "order_plan_no": item.get("orderPlanUntyNo"),
        "pre_spec_no": item.get("bfSpecRgstNo"),
        "detail_url": item.get("bidNtceDtlUrl") or item.get("bidNtceUrl"),
        "inline_attachments": extract_inline_attachments(item),
    }
    # v1.1 / v1.2 추가 필드 (존재할 때만 포함)
    if item.get("techAbltEvlRt"):
        summary["tech_eval_rate"] = item["techAbltEvlRt"]
    if item.get("bidPrceEvlRt"):
        summary["price_eval_rate"] = item["bidPrceEvlRt"]
    if item.get("sucsfbidMthdAppStd"):
        summary["award_method_std"] = item["sucsfbidMthdAppStd"]
    if item.get("befBidBbancNo"):
        summary["prev_bid_no"] = item["befBidBbancNo"]
    return summary


def _parse_gateway_error(resp: httpx.Response) -> str | None:
    """공공데이터포털 게이트웨이 에러(JSON/XML, HTTP 403 등 포함) 파싱."""
    text = resp.text.strip()
    if not text:
        return None

    # JSON 형태
    if text.startswith("{"):
        try:
            data = resp.json()
            if isinstance(data, dict) and "OpenAPI_ServiceResponse" in data:
                hdr = data["OpenAPI_ServiceResponse"].get("cmmMsgHeader", {}) or {}
                code = str(hdr.get("returnReasonCode", "ERR"))
                msg = hdr.get("errMsg") or hdr.get("returnAuthMsg") or "API 오류"
                hint = ERROR_HINTS.get(code, "")
                return f"G2B Gateway Error [{code}]: {msg}" + (f" ({hint})" if hint else "")
        except Exception:
            pass

    # XML 형태
    if text.startswith("<") and "OpenAPI_ServiceResponse" in text:
        try:
            root = ET.fromstring(text)
            code = (root.findtext(".//returnReasonCode") or "ERR").strip()
            msg = (
                root.findtext(".//errMsg")
                or root.findtext(".//returnAuthMsg")
                or "API 오류"
            ).strip()
            hint = ERROR_HINTS.get(code, "")
            return f"G2B Gateway Error [{code}]: {msg}" + (f" ({hint})" if hint else "")
        except Exception:
            pass

    return None


class G2BClient:
    """조달청 나라장터 입찰공고정보서비스 v1.3 비동기 클라이언트."""

    def __init__(self) -> None:
        raw_key = os.getenv("G2B_SERVICE_KEY", "")
        self.service_key = normalize_service_key(raw_key) if raw_key else ""
        self.mock_mode = (
            os.getenv("G2B_MOCK_MODE", "").lower() in {"1", "true", "yes"}
            or not self.service_key
        )
        self.timeout = float(os.getenv("G2B_TIMEOUT_SEC", "20"))
        self.max_concurrency = max(1, int(os.getenv("G2B_MAX_CONCURRENCY", "8")))
        self._sem: asyncio.Semaphore | None = None

    def _get_semaphore(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.max_concurrency)
        return self._sem

    async def call(self, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        if self.mock_mode:
            return self._mock_response(operation, params)

        query = {
            "serviceKey": self.service_key,
            "type": "json",
            "pageNo": str(params.get("pageNo", 1)),
            "numOfRows": str(params.get("numOfRows", 50)),
        }
        for k, v in params.items():
            if k in {"serviceKey", "type", "pageNo", "numOfRows"} or v is None or v == "":
                continue
            query[k] = str(v)

        url = f"{BASE_URL}/{operation}"
        async with self._get_semaphore():
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
                resp = await client.get(url, params=query)

        # HTTP 403/500 등에서도 공공데이터포털 게이트웨이 에러 본문을 먼저 파싱
        gw_err = _parse_gateway_error(resp)
        if gw_err:
            raise RuntimeError(gw_err)

        resp.raise_for_status()
        data = resp.json()

        response = data.get("response", {})
        header = response.get("header", {})
        result_code = str(header.get("resultCode", ""))
        if result_code and result_code not in {"00", "03"}:
            hint = ERROR_HINTS.get(result_code, "")
            raise RuntimeError(
                f"G2B API Error [{result_code}]: {header.get('resultMsg', '')}"
                + (f" ({hint})" if hint else "")
            )

        body = response.get("body", {}) or {}
        raw_items = body.get("items") or []
        if isinstance(raw_items, dict):
            raw_items = raw_items.get("item", [])
        if isinstance(raw_items, dict):
            raw_items = [raw_items]

        return {
            "mode": "live",
            "operation": operation,
            "totalCount": int(body.get("totalCount") or 0),
            "pageNo": int(body.get("pageNo") or 1),
            "numOfRows": int(body.get("numOfRows") or 0),
            "items": raw_items,
        }

    def _mock_response(self, operation: str, params: dict[str, Any]) -> dict[str, Any]:
        """키 없이 MCP 동작을 검증할 수 있는 공간정보(GIS) 기반 v1.3 스키마 목업."""
        sample_notice = {
            "bidNtceNo": "R26BK01348162",
            "bidNtceOrd": "000",
            "ntceKindNm": "등록공고",
            "bidNtceDt": "2026-11-23 10:00:00",
            "bidNtceNm": "2026년 공간정보 GIS DB구축 및 통계지리정보 연계 용역",
            "ntceInsttNm": "조달청 대전지방조달청",
            "dminsttNm": "국가데이터처",
            "cntrctCnclsMthdNm": "제한경쟁",
            "sucsfbidMthdNm": "협상에의한계약",
            "asignBdgtAmt": "350000000",
            "presmptPrce": "318181818",
            "bidClseDt": "2026-12-04 14:00:00",
            "opengDt": "2026-12-04 15:00:00",
            "orderPlanUntyNo": "R26DD20312981",
            "bfSpecRgstNo": "R26BD00084695",
            "bidNtceDtlUrl": "https://www.g2b.go.kr/link/PNPE027_01/single/?bidPbancNo=R26BK01348162&bidPbancOrd=000",
            "ntceSpecFileNm1": "1. 입찰공고문.hwpx",
            "ntceSpecDocUrl1": "https://www.g2b.go.kr/pn/pnp/pnpe/UntyAtchFile/downloadFile.do?bidPbancNo=R26BK01348162&bidPbancOrd=000&fileType=&fileSeq=1&prcmBsneSeCd=03",
            "ntceSpecFileNm2": "2. 제안요청서(공간정보_GIS_DB구축).pdf",
            "ntceSpecDocUrl2": "https://www.g2b.go.kr/pn/pnp/pnpe/UntyAtchFile/downloadFile.do?bidPbancNo=R26BK01348162&bidPbancOrd=000&fileType=&fileSeq=2&prcmBsneSeCd=03",
        }

        if "EorderAtchFileInfo" in operation:
            items = [
                {
                    "bidNtceNo": params.get("bidNtceNo", "R26BK01348162"),
                    "bidNtceOrd": params.get("bidNtceOrd", "000"),
                    "atchSno": "1",
                    "eorderDocDivNm": "제안요청서",
                    "eorderAtchFileNm": "제안요청서_공간정보_GIS_고도화.hwpx",
                    "eorderAtchFileUrl": "https://www.g2b.go.kr/pn/pnp/pnpe/UntyAtchFile/downloadRfpFile.do?rfpNo=R26DH00015274&rfpOrd=000&rfpUntyAtchFileNo=1",
                }
            ]
        elif "AtchFileInfo02" in operation:
            items = [
                {
                    "bidNtceNo": params.get("bidNtceNo", "R26BK01348162"),
                    "bidNtceOrd": params.get("bidNtceOrd", "000"),
                    "atchSno": "1",
                    "atchDocDivNm": "공고서",
                    "atchFileNm": "1. 입찰공고문.hwpx",
                    "atchFileUrl": sample_notice["ntceSpecDocUrl1"],
                },
                {
                    "bidNtceNo": params.get("bidNtceNo", "R26BK01348162"),
                    "bidNtceOrd": params.get("bidNtceOrd", "000"),
                    "atchSno": "2",
                    "atchDocDivNm": "기타문서",
                    "atchFileNm": "2. 제안요청서(공간정보_GIS_DB구축).pdf",
                    "atchFileUrl": sample_notice["ntceSpecDocUrl2"],
                },
            ]
        elif "BsisAmount" in operation:
            items = [
                {
                    "bidNtceNo": params.get("bidNtceNo", "R26BK01348162"),
                    "bidNtceOrd": "000",
                    "bidNtceNm": sample_notice["bidNtceNm"],
                    "bssamt": "350000000",
                    "rsrvtnPrceRngBgnRate": "-2",
                    "rsrvtnPrceRngEndRate": "+2",
                }
            ]
        elif "LicenseLimit" in operation:
            items = [
                {
                    "bidNtceNo": params.get("bidNtceNo", "R26BK01348162"),
                    "lcnsLmtNm": "소프트웨어사업자(컴퓨터관련서비스사업)/1468",
                }
            ]
        elif "PrtcptPsblRgn" in operation:
            items = [
                {
                    "bidNtceNo": params.get("bidNtceNo", "R26BK01348162"),
                    "prtcptPsblRgnNm": "전국",
                }
            ]
        elif any(
            k in operation
            for k in (
                "PPIFnlRfpIssAtchFileInfo",
                "JntcontrctDutyRgn",
                "IncntvRgn",
                "SubsiCnsttyIndstryty",
            )
        ):
            items = []
        else:
            kw = (params.get("bidNtceNm") or "").strip()
            items = [sample_notice] if (not kw or kw in sample_notice["bidNtceNm"]) else []

        return {
            "mode": "mock (G2B_SERVICE_KEY 미설정)",
            "operation": operation,
            "totalCount": len(items),
            "pageNo": 1,
            "numOfRows": len(items),
            "items": items,
        }


mcp = _MCPServer(
    "g2b-bid-implicit",
    instructions=(
        "조달청 나라장터 입찰공고정보서비스(v1.3) 묵시적 MCP 서버입니다. "
        "공고 검색 시 7일 조회 제한 분할과 업무구분 라우팅을 자동 처리하며, "
        "공고번호만으로 상세·기초금액·면허제한·참가가능지역·공동도급의무지역·제안요청서 첨부파일을 한 번에 조회할 수 있습니다."
    ),
)
g2b = G2BClient()


@mcp.tool()
async def search_bids(
    keyword: str = "",
    category: str = "service",
    start_date: str = "",
    end_date: str = "",
    demand_agency: str = "",
    region: str = "",
    min_price: int | None = None,
    max_price: int | None = None,
    exclude_closed: bool = True,
    max_results: int = 30,
) -> str:
    """
    나라장터 입찰공고를 조건별로 검색합니다. (7일 초과 기간도 서버가 묵시적으로 자동 분할 조회)

    Args:
        keyword: 공고명 검색 키워드 (부분일치, 예: "공간정보", "GIS", "SGIS")
        category: 업무구분 ("service"=용역, "goods"=물품, "construction"=공사, "foreign"=외자, "etc"=기타, "all"=전체)
        start_date: 조회 시작일 (YYYY-MM-DD 또는 YYYYMMDDHHMM, 미입력 시 최근 7일)
        end_date: 조회 종료일 (YYYY-MM-DD 또는 YYYYMMDDHHMM, 미입력 시 오늘)
        demand_agency: 수요기관명 일부 (예: "국가데이터처", "국토교통부")
        region: 참가제한지역명 또는 2자리 코드 (예: "전국", "대전", "전남광주", "30")
        min_price: 추정가격 하한 (원)
        max_price: 추정가격 상한 (원)
        exclude_closed: 입찰마감 공고 제외 여부 (기본 True)
        max_results: 반환할 최대 공고 수 (기본 30)
    """
    now = datetime.now()
    end_dt = parse_date_input(end_date, is_end=True) if end_date else now
    start_dt = (
        parse_date_input(start_date, is_end=False)
        if start_date
        else (end_dt - timedelta(days=6)).replace(hour=0, minute=0)
    )
    windows = split_date_windows(start_dt, end_dt, MAX_WINDOW_DAYS)

    target_categories = (
        ["service", "goods", "construction", "foreign", "etc"]
        if category == "all"
        else [category if category in CATEGORY_META else "service"]
    )
    region_code = resolve_region_code(region)

    tasks = []
    task_meta = []
    for cat in target_categories:
        op = CATEGORY_META[cat]["search_op"]
        for bgn, end in windows:
            params: dict[str, Any] = {
                "inqryDiv": "1",
                "inqryBgnDt": bgn,
                "inqryEndDt": end,
                "numOfRows": min(max_results, 100),
                "pageNo": 1,
                "bidNtceNm": keyword or None,
                "dminsttNm": demand_agency or None,
                "bidClseExcpYn": "Y" if exclude_closed else "N",
            }
            if cat != "etc":
                if region_code:
                    params["prtcptLmtRgnCd"] = region_code
                elif region:
                    params["prtcptLmtRgnNm"] = region
                if cat != "foreign":
                    if min_price is not None:
                        params["presmptPrceBgn"] = min_price
                    if max_price is not None:
                        params["presmptPrceEnd"] = max_price
            tasks.append(g2b.call(op, params))
            task_meta.append((cat, bgn, end))

    responses = await asyncio.gather(*tasks, return_exceptions=True)

    seen_keys: set[tuple[str, str]] = set()
    results: list[dict[str, Any]] = []
    errors: list[str] = []

    for (cat, bgn, end), res in zip(task_meta, responses):
        if isinstance(res, Exception):
            errors.append(f"[{cat} {bgn}~{end}] {res}")
            continue
        for item in res["items"]:
            dedup_key = (str(item.get("bidNtceNo", "")), str(item.get("bidNtceOrd", "000")))
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            results.append(summarize_notice(item, cat))

    results.sort(key=lambda x: str(x.get("notice_dt") or ""), reverse=True)
    results = results[:max_results]

    payload = {
        "mode": "mock" if g2b.mock_mode else "live",
        "query": {
            "keyword": keyword,
            "categories": target_categories,
            "windows_split_count": len(windows),
            "start_dt": start_dt.strftime("%Y-%m-%d %H:%M"),
            "end_dt": end_dt.strftime("%Y-%m-%d %H:%M"),
        },
        "returned_count": len(results),
        "items": results,
        "errors": errors,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


@mcp.tool()
async def get_bid_bundle(
    bid_no: str,
    bid_ord: str = "000",
    category: str = "auto",
) -> str:
    """
    입찰공고번호 하나로 상세정보, 기초금액, 면허제한, 참가가능지역,
    v1.3 분리항목(공동도급의무지역·가산지역·부공종),
    그리고 모든 첨부파일(일반 공고규격서 + e발주 제안요청서 + 혁신장터 최종제안요청서)을
    묵시적으로 통합 조회합니다.

    Args:
        bid_no: 입찰공고번호 (예: "R26BK01348162")
        bid_ord: 입찰공고차수 (기본 "000")
        category: 업무구분 ("auto"=자동판별, "service", "goods", "construction", "foreign", "etc")
    """
    # 1) 업무구분 자동 판별 및 공고 상세 조회
    detected_cat = category if category in CATEGORY_META else ""
    detail_item: dict[str, Any] | None = None

    search_order = (
        [detected_cat]
        if detected_cat
        else ["service", "goods", "construction", "foreign", "etc"]
    )

    for cat in search_order:
        op = CATEGORY_META[cat]["detail_op"]
        try:
            res = await g2b.call(op, {"inqryDiv": "2", "bidNtceNo": bid_no, "numOfRows": 10})
            if res["items"]:
                detected_cat = cat
                detail_item = res["items"][0]
                bid_ord = str(detail_item.get("bidNtceOrd") or bid_ord)
                break
        except Exception:
            continue

    # 2) 상세 부가정보 및 모든 첨부파일 소스 병렬 조회
    bsns_div_cd = CATEGORY_META.get(detected_cat, {}).get("bsns_div_cd", "")
    basis_op = CATEGORY_META.get(detected_cat, {}).get("basis_op", "")

    sub_calls: dict[str, Any] = {
        "eorder_files": g2b.call(
            "getBidPblancListInfoEorderAtchFileInfo02",
            {"inqryDiv": "2", "bidNtceNo": bid_no, "bidNtceOrd": bid_ord, "numOfRows": 50},
        ),
        "ppi_rfp_files": g2b.call(
            "getBidPblancListPPIFnlRfpIssAtchFileInfo02",
            {"inqryDiv": "3", "bidNtceNo": bid_no, "numOfRows": 50},
        ),
        "license_limit": g2b.call(
            "getBidPblancListInfoLicenseLimit02",
            {"inqryDiv": "2", "bidNtceNo": bid_no, "bidNtceOrd": bid_ord, "numOfRows": 50},
        ),
        "eligible_regions": g2b.call(
            "getBidPblancListInfoPrtcptPsblRgn02",
            {"inqryDiv": "2", "bidNtceNo": bid_no, "bidNtceOrd": bid_ord, "numOfRows": 50},
        ),
    }
    if bsns_div_cd:
        sub_calls["atch_files"] = g2b.call(
            "getBidPblancListInfoAtchFileInfo02",
            {
                "inqryDiv": "2",
                "bidNtceNo": bid_no,
                "bidNtceOrd": bid_ord,
                "bsnsDivCd": bsns_div_cd,
                "numOfRows": 50,
            },
        )
    if basis_op:
        sub_calls["basis_amount"] = g2b.call(
            basis_op, {"inqryDiv": "2", "bidNtceNo": bid_no, "numOfRows": 10}
        )
    # v1.3 분리 오퍼레이션: 공동도급의무지역(공사/용역), 가산지역·부공종(공사)
    if detected_cat in {"service", "construction"}:
        sub_calls["joint_contract_duty_regions"] = g2b.call(
            "getBidPblancJntcontrctDutyRgnListInfo02",
            {"inqryDiv": "2", "bidNtceNo": bid_no, "bidNtceOrd": bid_ord, "numOfRows": 50},
        )
    if detected_cat == "construction":
        sub_calls["incentive_regions"] = g2b.call(
            "getBidPblancIncntvRgnListInfo02",
            {"inqryDiv": "2", "bidNtceNo": bid_no, "bidNtceOrd": bid_ord, "numOfRows": 50},
        )
        sub_calls["sub_construction_types"] = g2b.call(
            "getBidPblancSubsiCnsttyIndstrytyListInfo02",
            {"inqryDiv": "2", "bidNtceNo": bid_no, "bidNtceOrd": bid_ord, "numOfRows": 50},
        )

    keys = list(sub_calls.keys())
    raw_results = await asyncio.gather(*sub_calls.values(), return_exceptions=True)
    sub_data: dict[str, Any] = {}
    sub_errors: dict[str, str] = {}
    for k, r in zip(keys, raw_results):
        if isinstance(r, Exception):
            sub_errors[k] = str(r)
            sub_data[k] = []
        else:
            sub_data[k] = r["items"]

    # 3) 모든 첨부파일 통합 및 중복 제거
    attachments: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    def _merge(source: str, doc_type: str, name: str, url: str) -> None:
        u = html.unescape((url or "").strip())
        if not u or u in seen_urls:
            return
        seen_urls.add(u)
        attachments.append({"source": source, "doc_type": doc_type, "name": name, "url": u})

    if detail_item:
        for f in extract_inline_attachments(detail_item):
            _merge(f["source"], f["doc_type"], f["name"], f["url"])

    for f in sub_data.get("atch_files", []):
        _merge(
            "AtchFileInfo02",
            str(f.get("atchDocDivNm") or f.get("docDivNm") or "첨부파일"),
            str(f.get("atchFileNm") or "첨부파일"),
            str(f.get("atchFileUrl") or ""),
        )
    for f in sub_data.get("eorder_files", []):
        _merge(
            "EorderAtchFileInfo02",
            str(f.get("eorderDocDivNm") or "e발주문서"),
            str(f.get("eorderAtchFileNm") or "제안요청서"),
            str(f.get("eorderAtchFileUrl") or ""),
        )
    for f in sub_data.get("ppi_rfp_files", []):
        _merge(
            "PPIFnlRfpIssAtchFileInfo02",
            str(f.get("atchDocDivNm") or "혁신장터_최종제안요청서"),
            str(f.get("atchFileNm") or "최종제안요청서"),
            str(f.get("atchFileUrl") or ""),
        )

    bundle: dict[str, Any] = {
        "mode": "mock" if g2b.mock_mode else "live",
        "bid_no": bid_no,
        "bid_ord": bid_ord,
        "detected_category": CATEGORY_META.get(detected_cat, {}).get("label", "미확인"),
        "summary": summarize_notice(detail_item, detected_cat) if detail_item else None,
        "basis_amount": sub_data.get("basis_amount", []),
        "license_limit": sub_data.get("license_limit", []),
        "eligible_regions": sub_data.get("eligible_regions", []),
        "attachments": attachments,
        "sub_errors": sub_errors,
    }
    if "joint_contract_duty_regions" in sub_data:
        bundle["joint_contract_duty_regions"] = sub_data["joint_contract_duty_regions"]
    if "incentive_regions" in sub_data:
        bundle["incentive_regions"] = sub_data["incentive_regions"]
    if "sub_construction_types" in sub_data:
        bundle["sub_construction_types"] = sub_data["sub_construction_types"]

    return json.dumps(bundle, ensure_ascii=False, indent=2)


@mcp.tool()
async def download_bid_document(
    url: str,
    save_dir: str = "./downloads/g2b",
    filename: str = "",
) -> str:
    """
    나라장터 첨부파일 URL(제안요청서·과업지시서·공고문 등)을 로컬에 다운로드합니다.
    (나라장터 첨부파일 URL은 별도 API 키 없이 직접 다운로드 가능)

    Args:
        url: g2b.go.kr 첨부파일 다운로드 URL
        save_dir: 저장할 로컬 디렉터리 경로
        filename: 저장할 파일명 (미입력 시 Content-Disposition 헤더에서 자동 추출)
    """
    clean_url = html.unescape(url.strip())
    if not clean_url.startswith(("https://www.g2b.go.kr/", "http://www.g2b.go.kr/")):
        return json.dumps(
            {"error": "보안을 위해 나라장터(www.g2b.go.kr) 첨부파일 URL만 다운로드할 수 있습니다."},
            ensure_ascii=False,
        )

    out_dir = Path(save_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        resp = await client.get(clean_url)
        resp.raise_for_status()

        resolved_name = filename.strip()
        if not resolved_name:
            cd = resp.headers.get("content-disposition", "")
            m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, flags=re.IGNORECASE)
            resolved_name = unquote(m.group(1)) if m else "g2b_document.bin"

        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", resolved_name)
        target = out_dir / safe_name
        target.write_bytes(resp.content)

    return json.dumps(
        {
            "saved_path": str(target),
            "size_bytes": target.stat().st_size,
            "content_type": resp.headers.get("content-type", ""),
            "note": "HWP/HWPX 파일은 한글 뷰어 또는 별도 파서로 열람하고, PDF/TXT는 바로 텍스트 분석이 가능합니다.",
        },
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def call_raw_operation(
    operation: str,
    params_json: str = "{}",
) -> str:
    """
    고급 용도: 입찰공고정보서비스 v1.3의 29개 오퍼레이션 중 하나를 직접 호출합니다.
    (예: getBidPblancListInfoChgHstryServc02, getBidPblancListBidPrceCalclAInfo02 등)

    Args:
        operation: 영문 오퍼레이션명 (예: "getBidPblancListInfoServc02")
        params_json: 요청 파라미터 JSON 문자열 (serviceKey, type은 자동 주입)
    """
    params = json.loads(params_json) if params_json.strip() else {}
    if not isinstance(params, dict):
        raise ValueError("params_json은 JSON 객체 형태여야 합니다.")
    result = await g2b.call(operation, params)
    return json.dumps(result, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")
