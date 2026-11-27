# G2B Bid Implicit MCP Server (`g2b-bid-mcp`)

![G2B Bid Implicit MCP Server Banner](./assets/thumbnail.png)

조달청 나라장터 **입찰공고정보서비스 OpenAPI (v1.3, 2026-11-10 개편 기준)**를 위한 **묵시적(Implicit) Model Context Protocol (MCP)** 서버입니다.  
별도의 HTTP 서버를 띄울 필요 없이 MCP 호스트(Antigravity, Claude Desktop, Cursor, OpenCode 등)가 `stdio` 전송 방식으로 자동 실행합니다.

## 주요 특징

- **29개 원시 오퍼레이션을 목적 중심 4개 도구로 추상화:** 에이전트 컨텍스트 부담을 줄이고, 공고 검색·상세 통합 조회·첨부파일 다운로드를 최소 호출로 처리
- **v1.3 7일 조회기간 제한 자동 분할·병합:** 2026-11-10 개편된 최대 7일 조회 제한을 서버 내부에서 자동 분할(`split_date_windows`)·병렬 조회(동시성 제어 포함)·중복 제거·정렬
- **공고번호 기반 통합 번들 조회 (`get_bid_bundle`):** 공고번호만으로 업무구분(용역·물품·공사·외자·기타)을 자동 판별하고, 공고 상세·기초금액·면허제한·참가가능지역·v1.3 분리항목(공동도급의무지역·가산지역·부공종) 및 모든 첨부파일(공고 본문 + `AtchFileInfo02` + e발주 `EorderAtchFileInfo02` + 혁신장터 `PPIFnlRfpIssAtchFileInfo02`)을 한 번에 통합 반환
- **공공데이터포털 인증키 자동 정규화 & 보안 로깅:** Encoding/Decoding 키 이중 인코딩을 자동 방지하며, `httpx` 요청 URL 로그를 억제해 `serviceKey` 노출을 차단
- **MCP Python SDK v2 / v1 호환:** `mcp>=2.0` (`MCPServer`) 및 `mcp 1.x` (`FastMCP`) 모두 지원
- **즉시 테스트 가능한 Mock 모드:** `G2B_SERVICE_KEY` 미설정 또는 `G2B_MOCK_MODE=1` 시 v1.3 스키마 기반 공간정보(GIS) 샘플 데이터로 즉시 동작 검증 가능

---

## 사전 준비 (공공데이터포털 API 키 발급)

1. [공공데이터포털(data.go.kr)](https://www.data.go.kr/)에서 **조달청_나라장터 입찰공고정보서비스** 활용신청 후 인증키(Encoding 또는 Decoding 키)를 발급받습니다.
2. Python `>= 3.10` 환경이 필요합니다.

---

## 설치

```bash
git clone https://github.com/kmsrepo/g2b-bid-mcp.git
cd g2b-bid-mcp
pip install -r requirements.txt
```

---

## MCP 클라이언트 설정

### Antigravity (`~/.gemini/config/mcp_config.json`) / Claude Desktop / Cursor (`mcp.json`)

```json
{
  "mcpServers": {
    "g2b-bid": {
      "command": "python3",
      "args": ["/path/to/g2b-bid-mcp/g2b_bid_implicit_mcp.py"],
      "env": {
        "G2B_SERVICE_KEY": "YOUR_G2B_SERVICE_KEY",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

> Windows 환경에서는 `command`에 실제 Python 실행 파일 경로(예: `"C:\\Users\\<user>\\AppData\\Local\\Programs\\Python\\Python312\\python.exe"`)와 스크립트 전체 경로를 지정하는 것을 권장합니다.

### OpenCode (`opencode.json`)

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "g2b-bid": {
      "type": "local",
      "command": ["python3", "/path/to/g2b-bid-mcp/g2b_bid_implicit_mcp.py"],
      "environment": {
        "G2B_SERVICE_KEY": "YOUR_G2B_SERVICE_KEY",
        "PYTHONUTF8": "1"
      },
      "enabled": true,
      "timeout": 60000
    }
  }
}
```

---

## 환경 변수

| 변수명 | 필수 여부 | 기본값 | 설명 |
| --- | :---: | --- | --- |
| `G2B_SERVICE_KEY` | 선택* | `""` | 공공데이터포털 인증키 (Encoding/Decoding 모두 자동 정규화. 미설정 시 Mock 모드 동작) |
| `G2B_MOCK_MODE` | 선택 | `0` | `1` / `true` 설정 시 외부 호출 없이 v1.3 샘플 데이터 반환 |
| `G2B_TIMEOUT_SEC` | 선택 | `20` | OpenAPI HTTP 요청 타임아웃 (초) |
| `G2B_MAX_CONCURRENCY` | 선택 | `8` | 장기간 분할 조회 시 동시 API 요청 상한 |
| `PYTHONUTF8` | 권장(Win) | `1` | Windows `stdio` 한글 입출력 UTF-8 강제 |

---

## 제공 도구 (4개)

| 도구명 | 내부 연계 오퍼레이션 (v1.3) | 설명 |
| --- | --- | --- |
| `search_bids` | `getBidPblancListInfo{Servc\|Thng\|Cnstwk\|Frgcpt\|Etc}PPSSrch02` | 키워드·업무구분·기간(7일 초과 시 자동 분할)·수요기관·지역코드·추정가격·마감제외 조건으로 입찰공고 통합 검색 |
| `get_bid_bundle` | 상세조회(`*02`) + 기초금액(`*BsisAmount02`) + 면허제한(`LicenseLimit02`) + 참가가능지역(`PrtcptPsblRgn02`) + 첨부파일 3종(`AtchFileInfo02`, `EorderAtchFileInfo02`, `PPIFnlRfpIssAtchFileInfo02`) + v1.3 분리항목 3종(`JntcontrctDutyRgn`, `IncntvRgn`, `SubsiCnsttyIndstryty`) | 입찰공고번호 하나로 업무구분 자동 판별 및 상세·부가정보·전체 첨부파일 URL 일괄 통합 조회 |
| `download_bid_document` | 나라장터(`www.g2b.go.kr`) 첨부파일 직접 다운로드 | 공고문·제안요청서(RFP)·과업지시서(`.hwpx`, `.hwp`, `.pdf` 등)를 로컬 폴더로 안전하게 다운로드 (`www.g2b.go.kr` 도메인 화이트리스트 적용) |
| `call_raw_operation` | 입찰공고정보서비스 v1.3 전체 29개 오퍼레이션 | 변경이력(`ChgHstry*`), 입찰가격산식A(`BidPrceCalclAInfo02`), 평가대상주력분야 등 고급 오퍼레이션 직접 호출 |

---

## 활용 예시

### 1. 조건별 입찰공고 검색 (장기 기간 자동 분할)
- *"최근 1년간 나라장터 용역 공고 중 클라우드 전환·이관 사업 목록을 조회해줘"*
- 서버가 365일 기간을 7일 단위 53개 구간으로 자동 분할·병렬 호출하고 중복 공고를 제거하여 최신순으로 반환합니다.

### 2. 공고 상세 및 제안요청서(RFP) 일괄 수집
- *"공고번호 `R26BK01837680`의 상세정보, 기초금액, 면허제한, 첨부파일 목록을 조회하고 제안요청서를 다운로드해줘"*
- `get_bid_bundle` → `download_bid_document` 흐름으로 공고문과 제안요청서(`.hwpx`/`.pdf`)를 로컬에 자동 저장합니다.

---

## 아키텍처 개요

```text
MCP Host (Antigravity / Claude Desktop / Cursor / OpenCode)
   │  JSON-RPC over stdio (4 high-level tools)
   ▼
g2b_bid_implicit_mcp.py
   ├── 7-day Window Splitter & Concurrency Limiter (Semaphore)
   ├── Auto Category Router (service / goods / construction / foreign / etc)
   ├── Attachment Aggregator (Inline + AtchFileInfo02 + Eorder + PPI RFP)
   └── Gateway Error Normalizer (JSON/XML OpenAPI_ServiceResponse)
   │  HTTPS (REST GET)
   ▼
공공데이터포털 조달청 나라장터 입찰공고정보서비스 v1.3
(https://apis.data.go.kr/1230000/ad/BidPublicInfoService02)
```

---

## 라이선스

[MIT License](./LICENSE)
