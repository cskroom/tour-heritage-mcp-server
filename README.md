# Tour Heritage MCP Server

한국관광공사 국문 관광정보(TourAPI)와 국가유산청 지정 국가유산 OpenAPI를 연동하는 원격 FastMCP (Streamable HTTP) 서버입니다.

## 사전 활용신청 (무료, 자동승인)
1. 한국관광공사_국문 관광정보 서비스_GW: https://www.data.go.kr/data/15101578/openapi.do (기존 공공데이터포털 키 재사용)
2. 국가유산청 국가유산 OpenAPI: 별도 인증키 및 신청 불필요 (즉시 작동)

## Render 배포 설정
- Runtime: Docker (Free / Singapore)
- Environment Variables:
  - `DATA_GO_KR_API_KEY`: 기존 공공데이터포털 일반 인증키 (1줄만 입력)
- 헬스체크: `https://<your-service>.onrender.com/health`
- Gemini 커넥터 URL: `https://<your-service>.onrender.com/mcp`
