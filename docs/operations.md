# 설정·배포·복구

## 데이터 디렉터리

한 디렉터리에 한 피드, 한 서버 프로세스를 사용합니다. trader.db는 주문·모의 잔고·비용 예약·감사 이력을, strategies.db는 연구 후보와 검증 근거를 보관합니다. admin-token.txt를 가진 사용자는 운영 제어 권한이 있습니다. Windows 파일 ACL 또는 Linux 서비스 계정 권한으로 디렉터리 접근을 제한하세요.

## 브로커와 AI 키

업비트 공개 시세는 키가 필요 없습니다. 별도 디렉터리에서 아래처럼 실행합니다.

~~~text
multi-asset-trader --data-dir data-upbit serve --feed upbit
~~~

토스 시세는 발급받은 OAuth client ID와 secret이 필요합니다. 공식 개발자 콘솔에서 사용할 조회 권한을 확인하세요. 프로그램에는 출금 기능이 없습니다. PowerShell에서 가상환경의 Python으로 암호화 키를 생성하고, vault 명령의 비표시 프롬프트에 값을 입력합니다. 마스터 키는 비밀 관리자에 별도로 보관하고 다음 실행 시 같은 값으로 복원해야 합니다.

~~~powershell
$env:TRADER_MASTER_KEY = .\.venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
.\.venv\Scripts\multi-asset-trader.exe --data-dir data-toss vault
.\.venv\Scripts\multi-asset-trader.exe --data-dir data-toss serve --feed toss
~~~

vault 입력은 파일 전체를 교체합니다. 시세 사용에는 toss_client_id와 toss_client_secret을 입력하고 나머지는 건너뛸 수 있습니다. 계좌 식별자를 사용하는 라이브러리 메서드의 toss_account 값은 accountSeq입니다. 실계좌 인증은 배포 전 검증 범위에 포함되지 않았습니다.

선택적으로 data-toss/settings.json 등에 아래 구성을 넣고 서버를 재시작합니다.

~~~json
{"toss_symbols":["005930","AAPL"],"trusted_news_sources":[],"licensed_news_sources":[],"licensed_market_sources":[]}
~~~

외부 모델을 사용할 때는 서버 프로세스 환경의 OPENAI_API_KEY와 해당 모델의 실제 입력·출력 단가 LLM_INPUT_USD_PER_MILLION, LLM_OUTPUT_USD_PER_MILLION을 설정하고 serve에 --model 모델ID를 추가합니다. 이 실행 경로는 환경변수의 OpenAI 키를 읽습니다. 신규 데이터 디렉터리에서 외부 전송권을 확인한 시세 소스만 허용합니다(합성 synthetic, 업비트 upbit-live, 토스 toss-live). 이미 권리 미확인 시세를 처리한 원장은 파생 포트폴리오 정보 보호를 위해 외부 전송을 차단합니다. 뉴스는 신뢰 출처 지정과 외부 전송 허가를 별도로 설정합니다. 외부 모델 호출에는 허가된 시세 및 관련 뉴스와 모의 계좌 요약이 포함됩니다.

관리 API는 Authorization: Bearer 헤더와 쓰기 요청의 Content-Type: application/json을 요구합니다. PATCH /api/budget에 예컨대 {"hour_usd":0.1,"day_usd":0.5,"month_usd":5,"day_tokens":20000}를 보내면 즉시 반영됩니다. 시간·일은 최근 1시간·24시간, 월은 UTC 달력 월입니다. 사용량 확인 불가 호출은 사전 예약액을 유지합니다. POST /api/news 입력 예시는 {"source":"허용한 공급사","title":"공시 제목","symbols":["005930"],"url":"https://example.org/report","published_at":"2026-12-07T09:00:00+09:00"}입니다. 실제 발행시각을 사용하세요.

## 서버 배포

Linux에서도 Python 3.13 가상환경에 같은 명령으로 설치할 수 있습니다. 단일 서버용 systemd 예제는 deploy/trader.service에 있습니다. 전용 trader 계정이 프로그램을 읽고 데이터 디렉터리에 쓸 수 있도록 구성한 후 유닛 파일 경로를 설치 위치에 맞춰 조정합니다. systemctl enable --now trader로 부팅 및 실패 시 재시작을 설정합니다. 클라우드에서는 루프백 바인딩을 유지하고 SSH 터널(ssh -L 8765:127.0.0.1:8765 사용자@서버)로 접속합니다. 배포 예제는 실제 클라우드에 설치하지 않았습니다.

## 백업과 복구

POST /api/backup에 빈 JSON 객체를 보내면 실행 중인 주문 원장의 SQLite 백업이 backups에 생성됩니다. 전략·설정·암호 파일을 포함하는 전체 복구는 서버를 정상 종료한 뒤 데이터 디렉터리 전체를 복사하고 별도로 마스터 키를 보관하세요. 복구는 새 디렉터리에 전체 사본을 배치하고 동일 피드로 시작합니다. 원본과 복구본을 동시에 운용하지 마세요. 재시작 후 현금·보유량·주문 상태·설정·정지 사유를 확인합니다. /healthz는 프로세스 응답 여부를, 인증된 /api/state는 시세·작업 상태를 보여줍니다.

긴급 정지는 신규 주문을 막고 기존 포지션은 보존합니다. UNKNOWN 주문은 재전송하지 않습니다. 응답을 잃은 토스 주문은 원격 주문번호를 확보하지 못하면 clientOrderId만으로 조회할 수 없어 수동 대조가 필요합니다. 오류를 숨기기 위한 DB 상태 변경은 복구 절차에 포함하지 않습니다.

## 대시보드 AI 모델과 호출 제한

모의투자의 모의투자 제어에서 로컬 규칙, GPT-6 Luna, GPT-6.2 Sol을 고르고 최근 24시간 최대 호출 횟수(0~10,000)를 저장할 수 있습니다. 기본은 최근 24시간 100회입니다. 일일·월간 비용 한도도 같은 화면에서 변경합니다. 실거래 화면은 별도 초안으로 저장되며 실주문을 활성화하지 않습니다. 호출을 시도하기 직전에 횟수를 예약하므로 실패해도 카운트합니다. 모델을 바꾸거나 서버를 재시작해도 사용량은 유지되며, 0회 또는 한도 도달 시 새 외부 분석은 주문으로 이어지지 않습니다. 이미 시작한 외부 요청에는 변경이 소급되지 않습니다.

외부 모델을 선택하려면 서버 환경에 OPENAI_API_KEY를 넣고 시작합니다. 대시보드 선택에는 --model이 필요 없습니다. 기존 CLI의 사용자 지정 모델과 단가 옵션도 사용할 수 있습니다. 기본 선택 모델의 내장 표준 단가는 2026-12-07 기준입니다. 전송 권리가 확인된 데이터만 외부 모델에 보낼 수 있으며 설정은 위 라이선스 절차를 따릅니다.


리스크 화면의 전략의 1회 매수 비중은 계좌 평가액 기준 5%가 기본입니다. 로컬 전략의 진입 유형별 주문 크기를 입력한 비중에 비례해 조정합니다. 실제 주문에 원화 1회 한도, 가용 현금, 종목·시장 노출 제한도 적용됩니다. 매수 비중은 매도 주문 크기에 영향을 주지 않습니다.
