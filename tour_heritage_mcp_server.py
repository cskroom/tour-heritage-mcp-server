"""
한국관광공사(TourAPI) · 국가유산청 국가유산 통합 원격 MCP 서버 (FastMCP / Streamable HTTP)

연동 공식 OpenAPI 2종:
  1. 한국관광공사_국문 관광정보 서비스_GW (공공데이터포털, 자동승인, 무료)
     - https://www.data.go.kr/data/15101578/openapi.do
     - 관광지, 문화시설, 축제·공연·행사, 여행코스, 레포츠, 숙박, 쇼핑, 음식점 조회
     - KorService2 우선 호출 후 필요 시 KorService1 자동 폴백
  2. 국가유산청 국가유산 정보 OpenAPI (공개 XML, 별도 인증키 불필요)
     - https://www.khs.go.kr/cha/SearchKindOpenapiList.do
     - https://www.khs.go.kr/cha/SearchKindOpenapiDt.do
     - 국보, 보물, 사적, 명승(해금강 등), 천연기념물, 국가민속문화유산 등 지정·상세정보 조회

환경변수:
  - DATA_GO_KR_API_KEY (필수): 공공데이터포털 일반 인증키 (기존 조달청/보조금24/건축HUB 키 재사용)
  - HOST               (선택): 바인딩 호스트 (기본값 0.0.0.0)
  - PORT               (선택): 서비스 포트 (기본값 8000, Render/Cloud Run 자동 인식)
  - MCP_AUTH_TOKEN     (선택): 설정 시 Authorization: Bearer <token> 검증 활성화
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

import httpx
import uvicorn
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

KST = timezone(timedelta(hours=9))
DEFAULT_TIMEOUT = 30.0

TOUR_BASE_V2 = "https://apis.data.go.kr/B551011/KorService2"
TOUR_BASE_V1 = "https://apis.data.go.kr/B551011/KorService1"
KHS_LIST_URL = "https://www.khs.go.kr/cha/SearchKindOpenapiList.do"
KHS_DETAIL_URL = "https://www.khs.go.kr/cha/SearchKindOpenapiDt.do"

TOUR_AREA_CODES = {
    "1": "서울", "2": "인천", "3": "대전", "4": "대구", "5": "광주",
    "6": "부산", "7": "울산", "8": "세종", "31": "경기", "32": "강원",
    "33": "충북", "34": "충남", "35": "경북", "36": "경남", "37": "전북",
    "38": "전남", "39": "제주",
}

TOUR_CONTENT_TYPES = {
    "12": "관광지", "14": "문화시설", "15": "축제공연행사", "25": "여행코스",
    "28": "레포츠", "32": "숙박", "38": "쇼핑", "39": "음식점",
}

KHS_SIDO_CODES = {
    "11": "서울", "21": "부산", "22": "대구", "23": "인천", "24": "광주",
    "25": "대전", "26": "울산", "45": "세종", "31": "경기", "32": "강원",
    "33": "충북", "34": "충남", "35": "전북", "36": "전남", "37": "경북",
    "38": "경남", "50": "제주",
}

KHS_KIND_CODES = {
    "11": "국보", "12": "보물", "13": "사적", "15": "명승",
    "16": "천연기념물", "17": "국가무형유산", "18": "국가민속문화유산",
    "21": "시도유형문화유산", "22": "시도무형유산", "23": "시도기념물",
    "24": "시도민속문화유산", "31": "문화유산자료", "79": "국가등록문화유산",
}

mcp = FastMCP(
    name="Tour Heritage MCP",
    instructions=(
        "한국관광공사 국문 관광정보(TourAPI: 관광지·축제·숙박·레포츠·음식점)와 "
        "국가유산청 지정 국가유산(명승·사적·천연기념물 등) 목록·상세정보를 실시간 조회합니다. "
        "TourAPI 지역코드 경남=36, 국가유산청 시도코드 경남=38, 명승=15입니다."
    ),
)


def _get_data_go_kr_key() -> str:
    raw = os.environ.get("DATA_GO_KR_API_KEY", "").strip()
    if not raw:
        raise RuntimeError(
            "환경변수 DATA_GO_KR_API_KEY가 설정되어 있지 않습니다. "
            "공공데이터포털(https://www.data.go.kr) 일반 인증키를 설정하세요."
        )
    return unquote(raw)


def _parse_xml_error(text: str) -> Optional[str]:
    if "<errMsg>" in text or "<returnAuthMsg>" in text:
        err_msg = re.search(r"<errMsg>(.*?)</errMsg>", text, re.S)
        auth_msg = re.search(r"<returnAuthMsg>(.*?)</returnAuthMsg>", text, re.S)
        code = re.search(r"<returnReasonCode>(.*?)</returnReasonCode>", text, re.S)
        parts = [
            f"코드={code.group(1).strip()}" if code else "",
            auth_msg.group(1).strip() if auth_msg else "",
            err_msg.group(1).strip() if err_msg else "",
        ]
        msg = " / ".join(p for p in parts if p)
        return (
            f"공공데이터포털 TourAPI 오류 ({msg}). "
            "한국관광공사_국문 관광정보 서비스_GW 활용신청 승인 여부를 확인하세요."
        )
    return None


def _extract_tour_items(payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {"total_count": 0, "items": []}
    resp = payload.get("response", payload)
    header = resp.get("header", {}) if isinstance(resp, dict) else {}
    code = str(header.get("resultCode", "0000"))
    msg = str(header.get("resultMsg", ""))
    if code not in {"0000", "00", "0", ""}:
        raise RuntimeError(f"TourAPI 오류 [{code}]: {msg}")

    body = resp.get("body", {}) if isinstance(resp, dict) else {}
    total_count = int(body.get("totalCount", 0) or 0)
    raw_items = body.get("items", [])
    if isinstance(raw_items, dict):
        raw_items = raw_items.get("item", [])
    if isinstance(raw_items, dict):
        raw_items = [raw_items]
    elif not isinstance(raw_items, list):
        raw_items = []
    return {
        "total_count": total_count,
        "page_no": int(body.get("pageNo", 1) or 1),
        "num_of_rows": int(body.get("numOfRows", len(raw_items)) or len(raw_items)),
        "items": raw_items,
    }


async def _request_tour(op_stem: str, params: Dict[str, Any]) -> Dict[str, Any]:
    """KorService2 우선 호출 후 미지원/404 시 KorService1으로 자동 폴백."""
    clean = {k: v for k, v in params.items() if v is not None and v != ""}
    clean["serviceKey"] = _get_data_go_kr_key()
    clean["MobileOS"] = "ETC"
    clean["MobileApp"] = "TourHeritageMCP"
    clean["_type"] = "json"

    candidates = [
        (TOUR_BASE_V2, f"{op_stem}2"),
        (TOUR_BASE_V1, f"{op_stem}1"),
    ]
    last_err: Optional[str] = None
    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=True) as client:
        for base, op in candidates:
            resp = await client.get(f"{base}/{op}", params=clean)
            if resp.status_code == 404:
                last_err = f"404 Not Found ({op})"
                continue
            resp.raise_for_status()
            text = resp.text.strip()
            xml_err = _parse_xml_error(text)
            if xml_err:
                if "NO_OPENAPI_SERVICE_ERROR" in text or "코드=12" in xml_err:
                    last_err = xml_err
                    continue
                raise RuntimeError(xml_err)
            return {
                "operation": op,
                **_extract_tour_items(resp.json()),
            }

    raise RuntimeError(last_err or "TourAPI 호출에 실패했습니다.")


def _xml_text(elem: Optional[ET.Element], tag: str) -> str:
    if elem is None:
        return ""
    child = elem.find(tag)
    if child is None or child.text is None:
        return ""
    return child.text.strip()


@mcp.custom_route("/health", methods=["GET"])
async def health_check(_request: Request) -> JSONResponse:
    """클라우드 배포(Render, Cloud Run 등)용 헬스체크 엔드포인트."""
    return JSONResponse(
        {
            "status": "ok",
            "service": "tour-heritage-mcp-server",
            "data_go_kr_key_configured": bool(os.environ.get("DATA_GO_KR_API_KEY", "").strip()),
            "heritage_api_ready": True,
        }
    )


@mcp.tool()
async def search_tour_spots_by_keyword(
    keyword: str,
    area_code: str = "",
    sigungu_code: str = "",
    content_type_id: str = "",
    page_no: int = 1,
    num_of_rows: int = 20,
) -> Dict[str, Any]:
    """키워드로 한국관광공사(TourAPI) 관광지·문화시설·체험·축제·숙박·음식점을 검색합니다.

    Args:
        keyword: 검색어 (예: "해금강", "거제", "어촌체험", "동백")
        area_code: 시도 코드 (선택. 경남="36", 부산="6", 서울="1", 제주="39")
        sigungu_code: 시군구 코드 (선택)
        content_type_id: 관광타입 ID (선택. 12=관광지, 14=문화시설, 15=축제공연행사, 25=여행코스, 28=레포츠, 32=숙박, 38=쇼핑, 39=음식점)
        page_no: 페이지 번호 (기본 1)
        num_of_rows: 페이지당 결과 수 (1~100, 기본 20)
    """
    kw = keyword.strip()
    if not kw:
        raise ValueError("keyword를 입력하세요.")

    result = await _request_tour(
        "searchKeyword",
        {
            "keyword": kw,
            "areaCode": area_code.strip(),
            "sigunguCode": sigungu_code.strip(),
            "contentTypeId": content_type_id.strip(),
            "pageNo": max(1, page_no),
            "numOfRows": max(1, min(num_of_rows, 100)),
        },
    )
    return {
        "service": "한국관광공사 국문 관광정보 (키워드 검색)",
        "keyword": kw,
        **result,
    }


@mcp.tool()
async def list_tour_spots_by_area(
    area_code: str = "36",
    sigungu_code: str = "",
    content_type_id: str = "",
    page_no: int = 1,
    num_of_rows: int = 20,
) -> Dict[str, Any]:
    """지역별 한국관광공사(TourAPI) 관광자원 목록을 조회합니다.

    Args:
        area_code: 시도 코드 (기본 "36" 경상남도. 1=서울, 6=부산, 36=경남, 39=제주 등)
        sigungu_code: 시군구 코드 (선택. 비우면 시도 전체)
        content_type_id: 관광타입 ID (선택. 12=관광지, 14=문화시설, 15=축제공연행사, 28=레포츠, 32=숙박, 39=음식점)
        page_no: 페이지 번호 (기본 1)
        num_of_rows: 페이지당 결과 수 (1~100, 기본 20)
    """
    result = await _request_tour(
        "areaBasedList",
        {
            "areaCode": area_code.strip(),
            "sigunguCode": sigungu_code.strip(),
            "contentTypeId": content_type_id.strip(),
            "pageNo": max(1, page_no),
            "numOfRows": max(1, min(num_of_rows, 100)),
        },
    )
    return {
        "service": "한국관광공사 국문 관광정보 (지역기반 목록)",
        "area_code": area_code,
        "area_name": TOUR_AREA_CODES.get(area_code, area_code),
        "content_type_name": TOUR_CONTENT_TYPES.get(content_type_id, "전체"),
        **result,
    }


@mcp.tool()
async def search_tour_festivals(
    event_start_date: str = "",
    event_end_date: str = "",
    area_code: str = "36",
    sigungu_code: str = "",
    page_no: int = 1,
    num_of_rows: int = 20,
) -> Dict[str, Any]:
    """한국관광공사(TourAPI) 지역 축제·공연·행사 정보를 조회합니다.

    Args:
        event_start_date: 행사 시작일 YYYYMMDD (비우면 오늘 날짜)
        event_end_date: 행사 종료일 YYYYMMDD (선택)
        area_code: 시도 코드 (기본 "36" 경상남도, 전체 조회는 "")
        sigungu_code: 시군구 코드 (선택)
        page_no: 페이지 번호 (기본 1)
        num_of_rows: 페이지당 결과 수 (1~100, 기본 20)
    """
    start_dt = re.sub(r"\D", "", event_start_date)[:8] or datetime.now(KST).strftime("%Y%m%d")
    end_dt = re.sub(r"\D", "", event_end_date)[:8] if event_end_date else ""

    result = await _request_tour(
        "searchFestival",
        {
            "eventStartDate": start_dt,
            "eventEndDate": end_dt,
            "areaCode": area_code.strip(),
            "sigunguCode": sigungu_code.strip(),
            "pageNo": max(1, page_no),
            "numOfRows": max(1, min(num_of_rows, 100)),
        },
    )
    return {
        "service": "한국관광공사 국문 관광정보 (축제·행사)",
        "event_start_date": start_dt,
        "event_end_date": end_dt,
        "area_code": area_code,
        **result,
    }


@mcp.tool()
async def get_tour_spot_detail(content_id: str) -> Dict[str, Any]:
    """한국관광공사(TourAPI) 콘텐츠ID로 관광지·축제의 상세 개요(overview), 주소, 홈페이지, 좌표를 조회합니다.

    Args:
        content_id: search_tour_spots_by_keyword 또는 list_tour_spots_by_area에서 확인한 contentid
    """
    cid = re.sub(r"\D", "", content_id)
    if not cid:
        raise ValueError("유효한 content_id(숫자)를 입력하세요.")

    result = await _request_tour(
        "detailCommon",
        {
            "contentId": cid,
            "pageNo": 1,
            "numOfRows": 10,
        },
    )
    return {
        "service": "한국관광공사 국문 관광정보 (상세 공통정보)",
        "content_id": cid,
        **result,
    }


@mcp.tool()
async def search_national_heritage(
    keyword: str = "",
    sido_code: str = "",
    kind_code: str = "",
    page_index: int = 1,
    page_unit: int = 20,
) -> Dict[str, Any]:
    """국가유산청 지정 국가유산(국보·보물·사적·명승·천연기념물 등) 목록을 실시간 검색합니다. (인증키 불필요)

    Args:
        keyword: 국가유산명 검색어 (예: "해금강", "거제", "동백", "지석묘")
        sido_code: 시도 코드 (선택. 경남="38", 부산="21", 서울="11", 제주="50")
        kind_code: 종목 코드 (선택. 11=국보, 12=보물, 13=사적, 15=명승, 16=천연기념물, 23=시도기념물, 31=문화유산자료)
        page_index: 페이지 번호 (기본 1)
        page_unit: 페이지당 결과 수 (1~100, 기본 20)
    """
    params: Dict[str, Any] = {
        "pageIndex": max(1, page_index),
        "pageUnit": max(1, min(page_unit, 100)),
        "ccbaCncl": "N",
    }
    if keyword.strip():
        params["ccbaMnm1"] = keyword.strip()
    if sido_code.strip():
        params["ccbaCtcd"] = sido_code.strip()
    if kind_code.strip():
        params["ccbaKdcd"] = kind_code.strip()

    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=True) as client:
        resp = await client.get(KHS_LIST_URL, params=params)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)

    total_cnt = int(_xml_text(root, "totalCnt") or "0")
    items: List[Dict[str, Any]] = []
    for item in root.findall("item"):
        kdcd = _xml_text(item, "ccbaKdcd")
        ctcd = _xml_text(item, "ccbaCtcd")
        items.append(
            {
                "name": _xml_text(item, "ccbaMnm1"),
                "name_hanja": _xml_text(item, "ccbaMnm2"),
                "kind_code": kdcd,
                "kind_name": _xml_text(item, "ccmaName") or KHS_KIND_CODES.get(kdcd, kdcd),
                "asno": _xml_text(item, "ccbaAsno"),
                "sido_code": ctcd,
                "sido_name": _xml_text(item, "ccbaCtcdNm") or KHS_SIDO_CODES.get(ctcd, ctcd),
                "sigungu_name": _xml_text(item, "ccsiName"),
                "admin_org": _xml_text(item, "ccbaAdmin"),
                "longitude": _xml_text(item, "longitude"),
                "latitude": _xml_text(item, "latitude"),
            }
        )

    return {
        "service": "국가유산청 지정 국가유산 목록 OpenAPI",
        "keyword": keyword,
        "total_count": total_cnt,
        "page_index": page_index,
        "items": items,
    }


@mcp.tool()
async def get_national_heritage_detail(
    kind_code: str,
    asno: str,
    sido_code: str,
) -> Dict[str, Any]:
    """국가유산청 국가유산 상세정보(지정일, 소재지, 면적/수량, 소유자, 관리자, 상세 설명)를 조회합니다.

    Args:
        kind_code: 종목코드 (search_national_heritage 결과의 kind_code, 예: 명승="15")
        asno: 지정번호 (search_national_heritage 결과의 asno)
        sido_code: 시도코드 (search_national_heritage 결과의 sido_code, 예: 경남="38")
    """
    params = {
        "ccbaKdcd": kind_code.strip(),
        "ccbaAsno": asno.strip(),
        "ccbaCtcd": sido_code.strip(),
    }
    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, follow_redirects=True) as client:
        resp = await client.get(KHS_DETAIL_URL, params=params)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)

    item = root.find("item")
    return {
        "service": "국가유산청 지정 국가유산 상세 OpenAPI",
        "kind_code": params["ccbaKdcd"],
        "asno": params["ccbaAsno"],
        "sido_code": params["ccbaCtcd"],
        "name": _xml_text(item, "ccbaMnm1"),
        "kind_name": _xml_text(item, "ccmaName"),
        "designated_date": _xml_text(item, "ccbaAsdt"),
        "address": _xml_text(item, "ccbaLcad"),
        "quantity_or_area": _xml_text(item, "ccbaQuan"),
        "era": _xml_text(item, "ccceName"),
        "owner": _xml_text(item, "ccbaPoss"),
        "admin_org": _xml_text(item, "ccbaAdmin"),
        "description": _xml_text(item, "content"),
        "image_url": _xml_text(item, "imageUrl"),
        "longitude": _xml_text(root, "longitude"),
        "latitude": _xml_text(root, "latitude"),
    }


def _wrap_bearer_auth(asgi_app: Any) -> Any:
    """MCP_AUTH_TOKEN 환경변수가 설정된 경우 Bearer 토큰 인증 적용."""
    token = os.environ.get("MCP_AUTH_TOKEN", "").strip()
    if not token:
        return asgi_app

    async def middleware(scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and scope.get("path") != "/health":
            headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
            if headers.get("authorization", "") != f"Bearer {token}":
                response = JSONResponse({"error": "Unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
        await asgi_app(scope, receive, send)

    return middleware


app = _wrap_bearer_auth(mcp.http_app(path="/mcp"))


if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
