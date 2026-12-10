# DBA Radar

여러 AWS · 알리바바 클라우드 계정과 사내 VMware 에 흩어진 DB 리소스를 한 화면에서 조회하는 Python(Flask) 웹사이트입니다. 조회 전용입니다.

![DBA Radar 대시보드 (데모 모드)](docs/dashboard.jpg)

<sub>데모 모드(`app.py --demo`)의 대시보드 — 샘플 데이터입니다.</sub>

| 화면 | 내용 |
|---|---|
| **대시보드** | 계정·리전별 DB 수, 도메인/로그 미설정 DB, 보관 기간이 무기한인 로그 그룹, 오류 상태의 DMS 태스크, 대상 DB 가 없는 도메인 |
| **DB 인벤토리** | RDS / Aurora / DocumentDB / EC2 설치형 DB / 사내 VMware VM 의 DB: 엔진, 클래스, vCPU/메모리, 스토리지, Multi-AZ, 엔드포인트, VPC, 서브넷, 보안그룹, 로그 내보내기, 암호화, 백업 → 상세 화면 |
| ↳ 로그 링크 | 인벤토리 기본 화면의 로그 칸: 로그 종류마다 **최근 1시간 로그 보기** 링크, **오류** 링크(최근 24시간, 엔진별 오류 필터 — 지표 알림과 같은 규칙)와 건수(수집 후 백그라운드로 미리 조회). Aurora · DocDB 멤버는 클러스터 로그 그룹에서 자기 인스턴스 스트림. **DB 상세**의 DB 로그 칸에도 같은 링크 · 오류 건수와 최근 오류 5줄, 로그 그룹별 1시간 · 24시간 · 오류 바로 보기 |
| **내부 도메인** | Route 53 Private Hosted Zone 의 레코드를 DB 엔드포인트·IP 와 매칭해 **DB 별로 사용할 수 있는 내부 도메인** 표시 (CNAME 체인, 다른 계정의 호스팅 영역 포함) |
| **DB 로그** | (AWS CloudWatch Logs) RDS/DocDB 로그 내보내기, EC2 DB 에서 CloudWatch Agent/CLI 로 전송한 로그, DMS 태스크 로그: **보관 기간**, 용량, KMS, 연결된 DB 확인. **로그 보기** 화면에서 스트림, 기간, 필터 패턴으로 조회 |
| **데이터 복제** | AWS DMS 와 알리바바 DTS 를 한 화면에 (`전체 / AWS DMS / 알리바바 DTS` 탭). DMS: 복제 인스턴스, 복제 작업(진행률, 테이블 상태, 마지막 오류), 엔드포인트, Serverless → 작업 상세(테이블 통계, 설정, 로그 링크) · DTS: 이전·동기화 작업, 진행률, 지연 |
| **S3** · **Lambda** | S3 버킷: 용량·객체 수, 퍼블릭 여부, 암호화, 버전 관리, 수명 주기, 복제, 액세스 로그 · Lambda 함수: 런타임(지원 종료 표시), 24시간 호출·오류·스로틀, VPC, 로그 보관 기간, **연결된 DB**(환경변수의 DB 주소·보안그룹 허용 관계, 환경변수 값은 저장·표시하지 않음) |
| **서버 상태** | 서버마다 지금의 **CPU · 메모리 · /data 사용률과 DB 연결 수** 타일 (서버 순서는 이름순 고정, 정상 연회색 · 60% 이상 주황 · 80% 이상 빨강, 의미 있게 바뀐 칸만 노란 테두리 ▲/▼). AWS CloudWatch · 알리바바 CloudMonitor · vCenter 에서 조회, 화면에 머무는 동안 1분마다 갱신 → 아래 [서버 상태](#서버-상태) |

## 빠른 시작

저장소: <https://github.com/bylee5/dba-radar>

```powershell
git clone https://github.com/bylee5/dba-radar.git
cd dba-radar
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt

# 1) AWS 연결 없이 샘플 데이터로 화면 확인
.venv\Scripts\python app.py --demo
# → http://127.0.0.1:8080

# 2) 실제 환경
copy config.example.yaml config.yaml   # 계정, 리전 편집
.venv\Scripts\python app.py
```

옵션: `--host 0.0.0.0 --port 8080 --config path.yaml`

## 계정 설정 (`config.yaml`)

계정마다 아래 방식 중 하나를 사용합니다.

```yaml
accounts:
  - name: prod
    profile: prod                 # ~/.aws/config 프로파일 (SSO, role_arn 프로파일 모두 가능)
    regions: [ap-northeast-2]
  - name: dev
    role_arn: arn:aws:iam::111122223333:role/DBARadarReadOnly
    source_profile: default       # 이 자격증명으로 AssumeRole
    external_id: xxx              # 선택
    regions: all                  # 활성화된 전체 리전
```

조직 운영 시 권장 구성은 다음과 같습니다. 뷰어 서버(또는 관리 계정)의 자격증명 하나로 각 계정의 `DBARadarReadOnly` Role 을 AssumeRole 합니다.

### 액세스 키 없이 운영 (EC2 인스턴스 역할 → AssumeRole)

운영 서버(EC2)에서는 장기 액세스 키를 쓰지 않고 **EC2 인스턴스 역할**에서 출발해 각 계정 Role 을 AssumeRole 합니다.

```yaml
aws_auth:                         # 모든 계정 공통 (계정에 같은 키를 쓰면 계정 값 우선)
  credential_source: instance     # EC2 인스턴스 역할만 사용 — 서버에 키 파일·환경변수가 있어도 쓰지 않음
  role_name: DBARadarReadOnly     # arn:aws:iam::{account_id}:role/DBARadarReadOnly
  sts_region: ap-northeast-2      # 리전 STS 엔드포인트 (STS VPC 엔드포인트 사용 가능)
  # via_role_arn: arn:aws:iam::<허브계정>:role/DBARadarHub   # 허브 Role 을 거치는 체이닝
accounts:
  - {name: aws-main, account_id: "111122223333"}
  - {name: aws-qa,   account_id: "444455556666"}
```

| `credential_source` | 출발 자격증명 | 용도 |
|---|---|---|
| `instance` | EC2 인스턴스 프로파일(IMDSv2) · ECS/EKS 컨테이너 역할 **만** | 운영 서버 (키 없음) |
| `profile` | `~/.aws/config` 프로파일 (`profile` / `source_profile`) | 개발 PC 테스트 |
| `default` | boto3 기본 체인 (환경변수 → 키 파일 → … → 인스턴스 역할) | 생략 시 기본값 |

- 필요한 IAM 구성:
  1. EC2 인스턴스 역할(예: `DBARadarEc2`)에 `sts:AssumeRole` 허용 — 대상 `arn:aws:iam::*:role/DBARadarReadOnly`
  2. 각 계정의 `DBARadarReadOnly` 신뢰 정책 Principal 에 위 인스턴스 역할 ARN (체이닝이면 허브 Role ARN)
  3. 인스턴스 역할이 속한 계정(aws-main)도 조회하려면 그 계정에도 `DBARadarReadOnly` 를 만들어 같은 방식으로 AssumeRole
     (또는 그 계정만 `role_name` 없이 인스턴스 역할에 조회 권한을 직접 부여)
- 컨테이너로 띄우면 IMDSv2 hop limit 을 2 이상으로 설정해야 인스턴스 역할을 읽을 수 있습니다.
- Role 체이닝(`via_role_arn`)은 AWS 제한으로 세션이 최대 1시간이며, 만료 5분 전에 자동으로 다시 AssumeRole 합니다.
- 자격증명을 못 얻으면 '조회 실패'에 원인(인스턴스 역할 미연결, AssumeRole 거부 등)이 표시됩니다.

**EC2 설치형 DB 식별**은 `ec2_db.tags`(예: `Role=db`) 또는 `ec2_db.name_patterns`(Name 태그 와일드카드) 조건으로 합니다.
엔진/포트는 `DBEngine`/`DBPort` 태그로 표시하고, 태그가 없으면 Name 으로 엔진을 추정합니다.

## 각 계정에 필요한 IAM 권한 (읽기 전용)

정책 전체는 [`iam/dbaradar-readonly-policy.json`](iam/dbaradar-readonly-policy.json) 입니다. 모두 조회(Describe/List/Get) 권한이며, 항목(Sid)은 화면 기준으로 나뉩니다.

| Sid | 쓰는 화면 | 권한 |
|---|---|---|
| `DbInventory` | 대시보드, DB 인벤토리 | RDS·Aurora·DocDB 인스턴스/클러스터/서브넷 그룹/엔드포인트, EC2 인스턴스·볼륨·VPC·인스턴스 타입, 리전 목록 |
| `DbBackupAndReservation` | DB 인벤토리(백업·RI 컬럼), DB 상세 | 스냅샷, 클러스터 스냅샷, 자동 백업, 예약 인스턴스 |
| `NetworkCheck` | 접속 검사, DB 상세, Lambda(보안그룹으로 DB 연결) | `ec2:DescribeSecurityGroups` |
| `InternalDomains` | 내부 도메인 | Route 53 호스팅 영역·레코드 |
| `LoadBalancers` | 로드밸런서 | ALB/NLB/GWLB·Classic LB, 대상 그룹, 헬스 |
| `CloudWatchLogs` | CloudWatch 로그, Lambda(로그 보관 기간) | 로그 그룹·스트림·이벤트 |
| `Dms` | DMS | 복제 인스턴스·태스크·엔드포인트·테이블 통계·Serverless |
| `S3` | S3 | 버킷 목록·암호화·버전 관리·퍼블릭 액세스 차단·정책 상태·수명 주기·로그·복제·태그·객체 잠금 |
| `Lambda` | Lambda | `lambda:ListFunctions` |
| `Metrics` | 서버 상태, DB 상세, DMS, S3 용량, Lambda 호출·오류 | `cloudwatch:GetMetricData`, `cloudwatch:ListMetrics` |
| `SecurityVersions` | 보안취약점 | 엔진 버전·업그레이드 대상, 메이저 버전 지원 종료일 |
| `Events` | 이벤트 | RDS/DocDB·DMS 이벤트와 이벤트 구독, EventBridge 규칙, SNS 구독 |
| `MaintenanceAndRecommendations` | 유지관리, 권장사항 | 대기 중인 유지관리, RDS 권장사항, EC2 예약 이벤트 |

`sts:GetCallerIdentity`(계정 ID 표시)는 별도 권한이 필요 없습니다. 사내 VMware(vCenter) 조회는 AWS 권한이 아니라 vCenter Read-only 계정을 사용합니다.

AssumeRole 방식을 쓰면 각 계정 Role 의 신뢰 정책에 뷰어 측 주체를 등록해야 합니다.
일부 계정이나 리전에서 권한이 없으면 해당 부분만 화면 상단의 **"일부 계정/리전 조회 실패"** 에 표시되고, 나머지는 정상적으로 보입니다.

## 용어 통일 · 클라우드 필터

AWS · 알리바바 · VMware 가 같은 기능을 다르게 부르는 경우 화면에는 **통일 용어** 하나를 쓰고, 점선 밑줄이 있는 용어에
마우스를 올리면 클라우드별 원래 용어가 보입니다. 용어 사전은 `dbaradar/terms.py` 한 곳에 있습니다.

| 통일 용어 | AWS | 알리바바 | VMware |
|---|---|---|---|
| 관리형 DB | RDS · Aurora · DocumentDB | ApsaraDB RDS · PolarDB · MongoDB | – |
| 서버 설치형 DB | EC2 설치형 | ECS 설치형 | VM |
| 접근 허용 규칙 | 보안그룹 | IP 화이트리스트(관리형) · 보안그룹(ECS) | – |
| 인스턴스 사양 | 인스턴스 클래스 | 인스턴스 규격 | vCPU / 메모리 |
| 다중 AZ (HA) | Multi-AZ | 고가용성 시리즈 | – |
| 서브넷 | Subnet | VSwitch | – |
| 파라미터 그룹 | 파라미터 그룹 | 파라미터 템플릿 | – |
| 엔드포인트 | Endpoint | 연결 주소 | 호스트명 |
| 데이터 복제 / 복제 작업 | DMS / 복제 태스크 | DTS / 이전·동기화 작업 | – |
| 약정 | 예약 인스턴스(RI) | 구독(선불) | – |
| 유지관리 창 · 백업 시간 · 스냅샷 | Maintenance/Backup Window · 스냅샷 | 유지관리 시간 · 백업 시간 · 백업 세트 | – |

- **상태**: `available` · `Running` · `poweredOn` 처럼 서로 다른 상태값은 `실행 중 · 중지 · 오류 · 생성 중 …` 으로 통일해 표시하고, 원래 값은 마우스를 올리면 보입니다(표 검색은 통일된 한글 기준).
- **유형**: 제품 이름(RDS · Ali RDS · ECS · VM …)은 그대로 두고, 인벤토리에 `관리형 DB` · `서버 설치형 DB` 묶음 필터가 있습니다.
- **클라우드 필터**: 상단 필터 줄의 `전체 / AWS / 알리바바 / 사내 (VM)` 은 모든 화면에 함께 적용됩니다. 알리바바·사내를 고르면 AWS 전용 메뉴는 흐리게 표시됩니다.
- 알리바바 · VM DB 는 내부 도메인(Route 53) · DB 로그(CloudWatch) 대상이 아니므로 "없음" 경고 대신 `해당 없음` 으로 표시하고, 대시보드의 "도메인 없음 · 로그 없음" 숫자에서도 뺍니다.

## 동작 방식

- 계정 × 리전 × 서비스 조회는 **백그라운드 수집기**가 `cache_ttl_seconds`(기본 10분)마다 병렬로 실행합니다. 화면은 수집된 결과만 읽으므로 수집 중에도 기다리지 않습니다(상단에 "갱신 중…" 표시). 서버 시작 직후 첫 수집(약 1분) 동안에는 안내 화면이 자동 새로고침됩니다.
- DB 관련 리소스(RDS·EC2 DB·DB 로그·DMS)가 없는 리전은 `idle_region_refresh_seconds`(기본 6시간)마다만 다시 조회합니다. 주기 갱신 시간이 약 60초 → 10초로 줄어듭니다.
- 권한이 없는 API(AccessDenied)는 계정별로 기억해 6시간 동안 다시 호출하지 않습니다.
- **Redis · Valkey · Tair · Memcached(캐시·키-값 저장소)는 대상에서 제외**합니다. 알리바바 Redis/Tair 는 조회하지 않고,
  EC2·ECS·VM 설치형도 엔진이 Redis 로 판단되면 목록에 넣지 않으며, VM 포트 탐지·접속 검사·보안취약점에서도 6379 를 다루지 않습니다.
- 상단 **[새로고침]** 은 모든 리전·권한 기억을 무시하고 백그라운드에서 즉시 전체 재조회합니다.
- 로그 이벤트, 로그 스트림, DMS 테이블 통계는 화면을 열 때마다 실시간으로 조회합니다.
- 화면의 계정/리전 필터는 표시만 거릅니다. 내부적으로는 항상 전체 계정을 조회하므로, A 계정의 호스팅 영역이 B 계정 DB 를 가리키는 경우도 매칭됩니다.
- **도메인 매칭**: 레코드 값(CNAME / A / Alias)을 RDS 인스턴스·클러스터·리더·커스텀 엔드포인트, DocDB 엔드포인트, EC2 Private DNS/IP 와 비교합니다. CNAME 이 다른 내부 레코드를 가리키면 최대 5단계까지 따라갑니다.
- **로그 그룹 매칭**: `/aws/rds/instance|cluster/<id>/<type>` 과 `/aws/docdb/<cluster>/<type>` 은 이름으로 매칭합니다. EC2 로그 그룹은 이름에 인스턴스 ID 나 Name 태그가 들어 있으면 연결합니다. 예: `/ec2/db/prod-legacy-mysql01/error`. DMS 는 `dms-tasks-<복제인스턴스ID>` 로 매칭하고, 스트림 `dms-task-<태스크 리소스 ID>` 를 태스크 이름으로 바꿔 표시합니다. DMS 권한이 없어도 CloudWatch 지표(`AWS/DMS`)와 로그 그룹으로 복제 인스턴스·태스크를 찾아 메트릭과 로그를 보여줍니다.
- **로드밸런서(ELB) 매칭**: ALB·NLB·GWLB 대상 그룹과 Classic LB 등록 인스턴스를 DB 와 대조합니다. 인스턴스 대상은 EC2 인스턴스 ID, IP 대상은 EC2 Private IP 및 RDS 엔드포인트의 현재 IP(DNS 조회)로 매칭합니다. DB 하나만 가리키는 LB 의 DNS 는 도메인 매칭에도 사용됩니다.

## 보안취약점 (버전 · 보안 패치)

상단 메뉴 **보안취약점**은 DB 엔진 버전별로 다음을 합쳐 **긴급 / 업그레이드 권장 / 최신 / 확인 불가**를 판정합니다.

- AWS: 같은 메이저의 최신 마이너, 메이저 업그레이드 대상, AWS 미제공(deprecated) 여부, 메이저 버전 표준·연장 지원 종료일
- 대기 중인 유지관리(system-update, os-upgrade, db-upgrade)
- NVD(nvd.nist.gov): 오픈소스 엔진(MySQL·MariaDB·PostgreSQL·MongoDB) 해당 버전의 CVE, CISA KEV(실제 악용) 여부
  - NVD 에는 제품명·버전 문자열(CPE)만 전송하며 결과는 `data/nvd-cache.json` 에 24시간 보관합니다.
  - API 키 없이 30초에 5건까지 조회합니다. 환경변수 `NVD_API_KEY` 를 지정하면 빨라집니다.
  - 설치 서버에서 `https://services.nvd.nist.gov` (443) 로 나갈 수 있어야 합니다. 막혀 있으면 CVE 만 빠지고 나머지 판정은 동작합니다.
  - Aurora 는 호환 커뮤니티 버전 기준 참고값입니다(AWS 가 별도 패치). Oracle·SQL Server·DocumentDB 는 AWS 최신 버전 여부로 판단합니다.
- EC2 설치형 DB 는 `DBVersion` 태그(예: `8.0.36`)가 있어야 판정합니다.

## 접속 검사 (검사 위치별 → DB)

상단 메뉴 **접속 검사**는 여러 **검사 위치**에서 각 DB 엔드포인트(EC2·VM 은 IP)로의 접속 가능 여부를 위치별로 판정하고,
**위치별 비교** 표에서 같은 DB 를 위치마다 나란히 보여줍니다. 위치는 `config.yaml` 의 `network.locations` 에 등록합니다.

| 위치 유형 (`type`) | 정상 | 판정 기준 |
|---|---|---|
| `vdi` 폐쇄망 VDI | 접속 가능 | 사내 방화벽 → VPN/전용선 → DB 보안그룹 (사내 VM 은 사내 방화벽만) |
| `ec2` AWS EC2 (모니터링 서버) | 접속 가능 | 같은 VPC 는 보안그룹만, 다른 VPC·리전은 피어링/TGW 라우팅·NACL 도. 보안그룹은 IP 와 **보안그룹 참조** 모두 인정 |
| `internet` 인터넷 PC | **차단됨** | 접속되면 **인터넷 노출**. 실측이 없으면 퍼블릭 DB + 보안그룹이 출구 공인 IP(또는 0.0.0.0/0) 허용이면 노출 |

결과를 얻는 방법 (`mode`)

- `local` — DBA Radar 가 실행 중인 서버에서 직접 TCP 연결 시험 (한 곳만). 기존처럼 [다시 검사] 로 재실행.
- `agent` — 그 위치에서 에이전트를 돌려 만든 결과 파일을 화면에서 업로드. 폐쇄망이라 서버에 직접 닿지 않아도 됩니다.
  1. 위치 화면에서 **대상 목록**(`netcheck-targets-<id>.json`, DB 호스트·포트만)과 에이전트를 내려받아 그 위치로 옮김
  2. 실행 — EC2(AL2023): `python3 netcheck_agent.py --targets netcheck-targets-mon.json --out netcheck-result-mon.json`  
     Windows: `powershell -ExecutionPolicy Bypass -File netcheck_agent.ps1 -Targets netcheck-targets-inet.json -Out netcheck-result-inet.json`
  3. 결과 파일 업로드 (`data/netcheck/<id>.json` 에 저장되어 재시작 후에도 유지)
  - 그 위치에서 DBA Radar 에 접속할 수 있으면 `--server http://<주소> --location <id>` 로 바로 올릴 수 있습니다
    (서버·에이전트 모두 환경변수 `DBARADAR_AGENT_TOKEN` 같은 값 필요).
- `rule` — 실측 없이 보안그룹·경로 규칙으로만 예상 판정 ("규칙상 허용 / 경로 확인 필요 (실측 전)").
  `agent` 위치도 결과를 올리기 전까지는 규칙 분석으로 표시됩니다.

| 판정 | 의미 / 조치 |
|---|---|
| 접속 가능 / 차단됨 (정상) | 위치 유형 기준으로 정상 |
| 인터넷에서 접속 가능 (노출) | 인터넷 PC 에서 접속됨 → 퍼블릭 액세스 해제 또는 보안그룹의 공인 대역 제거 |
| 보안그룹 오픈 필요 | 시간 초과(또는 규칙 분석) + 보안그룹에 출발지 허용 없음 → 인바운드 추가 (EC2 는 보안그룹 참조 권장) |
| 방화벽 / 네트워크 경로 확인 필요 | 시간 초과인데 보안그룹은 허용 → VDI: 사내 방화벽·VPN, EC2: 피어링/TGW·NACL, VM: DX/VPN·사내 방화벽 |
| 포트 닫힘 | 연결 거부 → 네트워크는 열림, DB 포트·리스너 확인 |
| DNS 조회 실패 | 그 위치의 DNS 에서 엔드포인트 해석 불가 (사내 DNS 조건부 전달, VPC 프라이빗 호스팅 영역 연결) |

- 출발지(`source_cidrs`)는 AWS 에서 보이는 주소로 지정합니다 (VDI NAT 대역, 인터넷 출구 공인 IP). EC2 는 `instance_id` 로 자동.
- 에이전트는 TCP 연결만 맺고 바로 끊으며 DB 에 로그인하지 않습니다. 다만 MySQL 은 이런 연결이 반복되면
  `max_connect_errors` 에 누적될 수 있으니(skip_name_resolve 꺼진 경우) 필요할 때만 실행하세요.
- 대상 목록에는 사내 DB 주소가 들어 있으므로 인터넷 PC 로 옮길 때는 망간 자료 전송 규정을 따르세요.
- EC2 DB 포트는 태그(`ec2_db.port_tag`) → 엔진 기본 포트 → 보안그룹에 열린 DB 포트 순서로 추정합니다.
- **EC2 는 SSH 접속도 검사**합니다 (`network.ssh`). 포트는 운영 Linux 18231 · 운영 Windows 18230 · 개발 18181.
  OS 는 EC2 플랫폼 정보로, 운영/개발은 `dev_accounts`(예: `aws-qa`) · `dev_name_patterns`(예: `*dev*`) · `env_tag` 로 판단하며 나머지는 운영입니다.
  위치별 비교 표의 EC2 칸에 DB · SSH 두 줄로 표시됩니다.
- 하단 **방화벽 · 보안그룹 오픈 요청 목록**은 위치·출발지별로 모여 있고 CSV 로 내려받을 수 있습니다.
- DBA Radar 자체도 AWS API(HTTPS 443, `*.amazonaws.com`)에 나갈 수 있어야 합니다.

## 사내 VMware VM 의 DB (vCenter)

`config.yaml` 의 `vmware:` 에 vCenter 를 등록하면 VM 중 **이름에 `db` 가 들어간 VM**(`name_patterns`, 대소문자 무시)을
인벤토리에 유형 **VM** 으로 함께 표시합니다. 계정 자리에는 vCenter 이름, 리전 자리에는 `on-prem` 이 표시됩니다.

- 조회 방식: vCenter REST API (vSphere 6.5 이상, `/api` 또는 `/rest`) 읽기 전용. ESXi 단독 호스트는 지원하지 않습니다.
- 필요한 것: vCenter **Read-only** 역할 계정, 설치 서버 → vCenter **TCP 443**.
  비밀번호는 환경변수(`password_env`, 기본 `VCENTER_PASSWORD`)로만 지정합니다.
- 가져오는 정보: 전원 상태, vCPU/메모리, 디스크, 데이터센터/클러스터/ESXi 호스트, vSphere 태그,
  게스트 IP·호스트명·OS(VMware Tools 가 동작 중일 때).
- 엔진·버전·포트: vSphere 태그 범주 `DBEngine` / `DBVersion` / `DBPort` → 설정 `overrides` → VM 이름 순으로 판단합니다.
  버전을 알아야 **보안취약점** 화면 판정(CVE)이 됩니다.
- **접속 검사**는 VM IP 로 TCP 연결을 시도합니다(보안그룹 판정 없음). **변경 이력**, DB 엔진 탭, 필터, CSV 에도 포함됩니다.
- CloudWatch 로그·지표 그래프·이벤트·유지관리는 AWS 전용이라 VM 에는 표시되지 않습니다. 서버 상태 화면의 CPU · 메모리 · /data 는 vCenter 에서 읽습니다.
- `probe.enabled: true` 면 엔진·버전을 모르는 VM 의 DB 기본 포트(3306·5432·1521·1433·27017)에 접속해 엔진을 판단합니다(로그인 안 함).
  MySQL/MariaDB 는 접속 인사 패킷, SQL Server 는 PRELOGIN 응답으로 버전까지 **확인**하고, 그 외는 열린 포트로 **추정**합니다
  (인벤토리 엔진 옆 `확인` / `추정` 표시, 상세 화면 "엔진 판단 근거").
- DB 서버 판단은 **VM 이름 패턴 또는 DB 기본 포트** 입니다. `probe.discover: true`(기본)면 이름 패턴에 맞지 않는 VM 도
  게스트 IP 의 DB 기본 포트를 검사해 열려 있으면 목록에 추가합니다(유형 옆 `포트` 표시). 결과는 `data/vm_probe.json` 에 남겨
  재시작 후에도 24시간 캐시를 쓰고, 전원이 꺼져 IP 를 알 수 없는 VM 은 마지막 확인 결과로 목록에 유지합니다.
  로그인 없이 끊는 접속은 MySQL `max_connect_errors` 에 누적될 수 있어 기본값은 꺼져 있고, 켜도 IP 당 `cache_hours`(24시간)에 한 번만 접속합니다.

## AWS 용 · 알리바바 용 따로 설치

같은 프로그램을 AWS EC2 와 알리바바 ECS 에 각각 설치해, 서버마다 자기 클라우드만 조회하는 구성을 지원합니다.

| | AWS 설치본 (EC2) | 알리바바 설치본 (ECS) |
|---|---|---|
| 자격증명 | `aws_auth.credential_source: instance` (EC2 인스턴스 역할 → 각 계정 Role) | `alicloud.auth.credential_source: ecs_ram_role` (ECS RAM 역할 → 각 계정 Role) |
| 계정 설정 | `accounts:` 에 AWS 계정 | `accounts: []` + `alicloud.accounts:` |
| 접속 검사 위치 | `type: ec2` (자기 자신, `mode: local`) | `type: ecs` (자기 자신, `mode: local`) |
| 구분 | `site_name: DBA Radar · AWS` | `site_name: DBA Radar · 알리바바` |

- AWS 계정이 없는 설치본은 AWS 전용 메뉴(내부 도메인 · 로드밸런서 · DB 로그 · S3 · Lambda · 이벤트 · 유지관리)와
  대시보드의 AWS 카드·목록을 숨기고, 데이터 복제 화면에는 DTS 만 표시합니다.
- `site_links` 로 서로의 주소를 넣으면 상단에 다른 설치본으로 가는 링크가 표시됩니다.
- 변경 이력·접속 검사 결과는 설치본마다 따로 저장됩니다 (`data/`).

## 알리바바 클라우드

`config.yaml` 의 `alicloud.accounts` 에 계정을 등록하면 AWS 와 같은 화면에 함께 표시합니다
(계정 자리에 등록한 이름, 리전 자리에 알리바바 리전 ID). 조회 전용 API(`Describe*`)만 호출하며 SDK 설치는 필요 없습니다.

| 유형 배지 | 대상 | 주요 API |
|---|---|---|
| Ali RDS | ApsaraDB RDS (MySQL · PostgreSQL · SQL Server · MariaDB) | `DescribeDBInstances`, `DescribeDBInstanceAttribute`, `DescribeDBInstanceNetInfo`, `DescribeDBInstanceIPArrayList`, `DescribeBackupPolicy` |
| PolarDB | PolarDB 클러스터 + 노드 (Writer/Reader) | `DescribeDBClusters`, `DescribeDBClusterEndpoints`, `DescribeDBClusterAttribute`, `DescribeDBClusterAccessWhitelist` |
| Ali MongoDB | ApsaraDB for MongoDB (복제 세트 · 샤딩) | `DescribeDBInstances`, `DescribeReplicaSetRole` / `DescribeShardingNetworkAddress`, `DescribeSecurityIps` |
| ECS | ECS 설치형 DB (태그·이름 규칙, 기본은 `ec2_db` 규칙) + 보안그룹 규칙 | `DescribeInstances`, `DescribeSecurityGroupAttribute`, VPC `DescribeVpcs` |
| DTS 메뉴 | DTS 마이그레이션 · 동기화 작업 (상태 · 진행률 · 지연 · 오류) | `DescribeDtsJobs` |
| DB 로그 | RDS 오류 로그 · 슬로 쿼리, PolarDB 슬로 쿼리, MongoDB 오류 · 슬로 (화면을 열 때 실시간, SLS 불필요) | rds `DescribeErrorLogs` · `DescribeSlowLogRecords`, polardb `DescribeSlowLogRecords`, mongodb `DescribeErrorRecords` · `DescribeSlowLogRecords` |
| 유지관리 | 예정된 운영 작업 (마이너 버전 업그레이드 · 장비 교체 등) | rds `DescribeActiveOperationTasks`, polardb `DescribePendingMaintenanceActions` |
| 이벤트 | RDS 이벤트 (최근 14일, 페일오버 · 장애 · 유지관리 범주로 분류) | rds `DescribeEvents` |
| 내부 도메인 | PrivateZone 영역 · 레코드 → DB 연결 주소 · IP 와 매칭 (글로벌, 계정당 1회) | pvtz `DescribeZones` · `DescribeZoneInfo` · `DescribeZoneRecords` |
| 로드밸런서 | CLB(예전 SLB) · ALB · NLB 와 백엔드 서버 → ECS 설치형 DB · IP 와 매칭 | slb `DescribeLoadBalancers` · `DescribeLoadBalancerAttribute` · `DescribeHealthStatus`, alb/nlb `ListLoadBalancers` · `ListServerGroups` · `ListServerGroupServers` |
| S3 · OSS | 버킷: 용량 · 객체 수, 공개 여부(ACL · 정책 · 퍼블릭 액세스 차단), 암호화, 버전 관리, 수명 주기 (6시간 주기) | OSS `ListBuckets` · `GetBucketInfo` · `GetBucketStat` · `GetBucketPublicAccessBlock` · `GetBucketPolicyStatus` · `GetBucketLifecycle` |
| Lambda · FC | Function Compute 3.0 함수: 런타임(지원 종료 표시), VPC, **연결된 DB**(환경변수 호스트, 값은 저장 안 함) | fc `ListFunctions` (ACS3 서명) |

| 서버 상태 | RDS · PolarDB · ECS 의 CPU · 메모리 · 디스크 사용률 · 연결 수 (화면을 열 때, 리전 · 지표마다 한 번) | cms `DescribeMetricLast` |

알리바바 지표(CloudMonitor)는 서버 상태 화면에서만 씁니다 — DB 상세의 지표 그래프 · 지표 임계값 알림 · Lambda/FC 호출 수는 AWS 만.

- **자격증명 (키 없이)**: `alicloud.auth.credential_source` 로 출발점을 정하고 각 계정 RAM Role 을 STS AssumeRole 합니다.

  ```yaml
  alicloud:
    auth:
      credential_source: ecs_ram_role   # 알리바바 ECS 인스턴스 RAM 역할 (메타데이터 보안 강화 모드 토큰 지원)
      role_name: DBARadarReadOnly       # acs:ram::{account_id}:role/DBARadarReadOnly
      # via_role_arn: acs:ram::<허브계정>:role/DBARadarHub
      # sts_endpoint: sts-vpc.cn-hangzhou.aliyuncs.com
    accounts:
      - {name: ali-main, account_id: "1234567890123456"}
  ```

  | `credential_source` | 출발 자격증명 |
  |---|---|
  | `ecs_ram_role` | 알리바바 **ECS 인스턴스 RAM 역할** (`100.100.100.200` 메타데이터, 키 없음) |
  | `oidc` | RRSA/OIDC 토큰 파일로 `AssumeRoleWithOIDC` (ACK 파드 등, 키 없음) |
  | `profile` | aliyun CLI 프로파일 (AK · StsToken · RamRoleArn · EcsRamRole · ChainableRamRoleArn) — 개발 PC |
  | `env` | 환경변수 `ALIBABA_CLOUD_ACCESS_KEY_ID` / `_SECRET` |

  RAM 구성: ECS 인스턴스 역할에 `sts:AssumeRole` 허용, 각 계정 `DBARadarReadOnly` 의 신뢰 정책에 그 역할(또는 허브 Role)을 등록.
- **주의 — 서버 위치**: ECS 인스턴스 RAM 역할은 **알리바바 ECS 위에서만** 얻을 수 있습니다. DBA Radar 를 AWS EC2 에서 운영하면
  키 없이 알리바바를 조회할 방법이 `oidc`(AWS 쪽에서 발급한 OIDC 토큰을 알리바바 OIDC 공급자로 신뢰) 뿐이므로,
  알리바바 ECS 에 DBA Radar(또는 수집 전용 인스턴스)를 따로 두는 구성을 검토하세요.
- **RAM 권한 (읽기 전용)**: RDS · PolarDB · MongoDB · ECS · VPC · DTS · PrivateZone · SLB(CLB) · ALB · NLB · OSS · FC · CloudMonitor 의 ReadOnly 시스템 정책
  (예: `AliyunCloudMonitorReadOnlyAccess` — 서버 상태, `AliyunPrivateZoneReadOnlyAccess`, `AliyunSLBReadOnlyAccess`, `AliyunALBReadOnlyAccess`, `AliyunNLBReadOnlyAccess`,
  `AliyunOSSReadOnlyAccess`, `AliyunFCReadOnlyAccess` — 권한이 없는 제품은 그 화면만 비고 나머지는 동작)
  (예: `AliyunRDSReadOnlyAccess`, `AliyunPolardbReadOnlyAccess`, `AliyunMongoDBReadOnlyAccess`,
  `AliyunECSReadOnlyAccess`, `AliyunVPCReadOnlyAccess`, `AliyunDTSReadOnlyAccess` — 정확한 정책 이름은 RAM 콘솔에서 확인).
  권한이 없는 제품은 '조회 실패'에 한 번 표시하고 6시간 동안 다시 호출하지 않습니다.
- **리전**: 생략하면 ECS `DescribeRegions` 로 전체 리전을 찾고, DB 가 없는 리전은 6시간마다만 다시 확인합니다.
  제품이 없는 리전(미지원)은 오류로 표시하지 않습니다.
- **접속 검사**: 관리형 DB 는 **IP 화이트리스트**를, ECS 는 **보안그룹 규칙**을 AWS 보안그룹처럼 평가합니다.
  경로는 'AWS → 알리바바', '사내 → VPN/전용선 → 알리바바' 로 표시되며, 실제 연결 여부는 실측(에이전트)으로 확정합니다.
  AWS 의 검사 위치에서 인터넷으로 나갈 때는 NAT 공인 IP 가 출발지가 되므로, 화이트리스트 판정은 참고용입니다.
- **자체 점검**: 화이트리스트 `0.0.0.0/0`, 구독(선불) 30일 내 만료, 퍼블릭 연결 주소, 삭제 방지·백업 보관 기간.
- **아직 지원하지 않음 (2차)**: CloudMonitor 지표 그래프 · 지표 알림, SLS·슬로우 로그, 이벤트, 유지관리 일정, 엔진 마이너 버전 기반 보안취약점 분석
  (관리형 DB 는 API 가 메이저 버전만 주므로 보안취약점 화면에서 '확인 불가'로 표시).
- **비용**: 알리바바 OpenAPI 조회 호출은 과금되지 않습니다 (API 호출 빈도 제한만 있음).

## Slack 알림

**설정은 사이트 오른쪽 위 [⚙ 알림 설정] 화면**에서 합니다 (또는 `config.yaml` 의 `notify:` — `config.example.yaml` 참고).
알림은 **[＋ 알림 만들기]** 버튼으로 하나씩 만듭니다.

**알림 하나 = 항목 + 조건 + 대상 + 받는 곳 + 반복 · 해소 · 조용한 시간**
1. **항목** — 둘 중 하나를 고릅니다.

   | 구분 | 항목 | 언제 판정 | 비용 |
   |---|---|---|---|
   | CloudWatch 지표 | **CPU 사용률 · 디스크 사용률 · 메모리 사용률 · IOPS · 네트워크** (더 보기: 여유 메모리 · 연결 수 · 복제 지연) | 지표 점검 주기마다 | GetMetricData |
   | 데이터 수집 항목 | **DMS · DTS 복제** (오류 · 중지 · 테이블 오류 · 지연, 오류 내용 포함) | 수집이 끝날 때마다 | 없음 |
   | | **내부 도메인 변경** (Route 53 · PrivateZone 레코드 추가 · 삭제 · 값 변경) | 〃 (변경 이력, 한 번씩) | 〃 |
   | | **DB 인벤토리 서버 추가 · 삭제** | 〃 (변경 이력, 한 번씩) | 〃 |
   | | **이벤트** (AWS RDS · DMS · EC2 예약 · 알리바바 RDS, 최근 24시간에 생긴 것을 한 번씩) | 〃 | 〃 |
   | | **권장사항** (AWS RDS 권장사항 중 진행 중 · 자체 점검) | 〃 | 〃 |
   | | **DB 로그 오류** (엔진별 오류 필터 — 인벤토리 '오류' 링크와 같은 규칙, 마지막 오류가 최근 15분 · 1 · 3 · 24시간 안이면, 최근 오류 5줄 첨부, 오류가 멈추면 해소) | 〃 | CloudWatch Logs 조회 (인벤토리 '오류' 건수와 같은 조회 결과를 함께 씀) |
   | | **S3 · OSS 버킷** (공개 · 공개 차단 꺼짐 · 기본 암호화 없음 · 버전 관리 꺼짐) | 〃 | 없음 |
   | | **Lambda · FC 함수** (최근 24시간 오류 · 스로틀 — Lambda 지표를 수집할 때, 지원 종료 · 종료 예정 런타임, 'DB 와 연결된 함수만' 선택) | 〃 | 〃 |
   | | **로드밸런서** (비정상 대상 — 대상 · 사유 포함, 인터넷 공개 로드밸런서가 DB 로 연결, 기본은 DB 로 연결된 대상 그룹만) | 〃 | 〃 |
   | | 더 보기: DB 설정 변경 (퍼블릭 · 암호화 · 보안그룹 · 백업 보관 …), 조회 실패 (권한 · 자격증명) | 〃 | 〃 |

2. **조건** — 지표: 최근 N분(5~60) 평균이 임계값 이상/이하 · 심각도. 데이터: 항목별 세부 선택(복제 서비스 DMS/DTS,
   변경 종류 추가/삭제/값 변경, 이벤트 범주 장애 · 장애 조치 · 스토리지 부족 …, 권장사항 종류) · 최소 심각도.
3. **대상** — 계정 패턴(`prod-*` 등)과 대상 유형(RDS · Aurora · DocDB · Neptune · EC2 · VM · 알리바바 …).
4. **받는 곳** — 아래 'Slack 대상' 중에서 하나 이상.
5. **반복 주기 · 해소 알림 · 조용한 시간** — 비우면 공통 설정. 예: 복제는 1시간 반복 · 항상 보냄, 권장사항은 1주일 반복 · 해소 안 보냄.

같은 지표로 알림을 여러 개(예: CPU 80% 주의 · 95% 심각) 만들 수 있고, 같은 DB · 지표는 한 번만 조회합니다.
**지표 알림을 켜지 않으면 CloudWatch 를 전혀 조회하지 않아 비용이 들지 않습니다.** 알림 만들기 화면에서 이 알림을 더했을 때의
월 예상 비용을 보여 줍니다 (GetMetricData 1,000개당 약 $0.01 — 예: DB 100여 대 · 지표 6개 · 10분 주기 ≈ 월 $11).

**알림 목록** (화면 맨 위)
- 상태: `✓ 정상` · `● 문제 N건`(심각도별, 누르면 대상 목록) · `최근 24시간 N건`(변경 · 이벤트) · `○ 꺼짐 / 받는 곳 없음` · `⌛ 점검 전`.
  대시보드에도 **알림 상태** 카드
- [편집] · [끄기/켜기] · [삭제], **서버별 음소거** (한 알림을 특정 DB · 복제 작업 · 도메인 레코드 · 계정에 대해서만 1시간 ~ 무기한,
  문제 목록의 [이 서버 음소거] 로도)
- 항목을 바꿔 저장하면 다른 알림으로 보고 새 기준점에서 시작합니다. 알림을 지우거나 받는 곳에서 빼면 그 반복 방지 기록도 정리합니다.

**Slack 대상** (받는 곳 — **웹훅 · 채널 여러 개**): 사용/일시 중지, 웹훅 **환경변수 이름**, 채널(선택), 이 대상으로 보내는 알림, [테스트].
채널 지정은 예전 방식 웹훅에서만 동작 — Slack 앱 웹훅은 만들 때 정한 채널로 고정되므로 채널마다 웹훅을 만들어 대상을 여러 개 둡니다.
이름을 바꾸면 알림의 받는 곳도 함께 바뀝니다.

**공통 설정**: 사이트 주소(메시지 링크), 반복 주기, 해소 알림, 조용한 시간, 메시지당 최대 건수, 지표 점검 주기(1~60분), 지표 알림 로그 첨부.

- 지금 수집 결과로 **미리보기** (보내지 않음), 받는 곳별 **반복 방지 기록**(이미 알린 진행 중인 문제)과 [기록 초기화]
- 화면에서 저장하면 `data/notify-settings.json` 에 저장되어 `config.yaml` 의 `notify:` 보다 우선하고, 서버 재시작 없이 바로 적용됩니다.
  [config.yaml 설정으로 되돌리기] 로 화면 설정을 지울 수 있습니다. `config.yaml` 은 프로그램이 고쳐 쓰지 않습니다.
  예전 형식(경로마다 `events` · `min_severity`, `rules`, `event_policies`)은 읽을 때 알림 목록으로 자동으로 바꿉니다.
- 화면에서 바꾸지 못하게 하려면 `config.yaml` 에 `notify: {web_edit: false}` (보기만 가능).
  Basic 인증(`DBARADAR_BASIC_AUTH`)이 꺼져 있으면 화면에 경고를 표시합니다. 저장 폼은 CSRF 토큰으로 보호합니다.

**지표 알림**
- **지표 알림에 그 시간대 로그 첨부** (기본 켜짐, 화면에서 끌 수 있음): 알림을 실제로 보낼 때만 그 DB 의 CloudWatch Logs 에서
  [평균 기간 + 5분] 구간의 **오류 로그**(MySQL/MariaDB error, PostgreSQL ERROR · FATAL)와 **슬로 쿼리**(쿼리 시간 긴 순, PostgreSQL duration,
  DocDB profiler)를 각각 최대 N줄 붙입니다. Aurora · DocDB 멤버는 클러스터 로그 그룹에서 자기 인스턴스 스트림만 읽습니다.
  슬로 쿼리 SQL 의 문자열 · 숫자 값은 기본으로 가리고(`'?'` · `N`), 접속자 IP · 계정 줄(`# User@Host`)은 보내지 않습니다.
  로그를 CloudWatch Logs 로 내보내지 않는 DB 는 "로그 그룹 없음" 으로 안내합니다. 엔진마다 읽는 로그는 다음과 같습니다.

  | 엔진 | 오류 로그 (읽는 줄) | 슬로 쿼리 |
  |---|---|---|
  | MySQL · MariaDB · Aurora MySQL | `error` ([ERROR] · [Warning], [Note] 제외) | `slowquery` (Query_time 긴 순) |
  | PostgreSQL · Aurora PostgreSQL | `postgresql` (ERROR · FATAL · PANIC) | 같은 로그의 `duration` 줄 (`log_min_duration_statement` 필요) |
  | Oracle | `alert` (ORA- · TNS- · Errors in file, 여러 줄 이어 붙임) | 내보내지 않음 |
  | SQL Server | `error` (Error: · Severity:) | 내보내지 않음 |
  | DocumentDB | – | `profiler` (JSON, millis 긴 순, 필터 값 가림) |
  | EC2 설치형 | 이름에 `error` · `.err` 가 들어간 로그 그룹 | 이름에 `slow` 가 들어간 로그 그룹 |

  읽지 않는 로그: general · audit · listener · agent · rds-events · trace (양이 많거나 오류 로그가 아님). 한 번에 최대 200건까지 읽습니다.
- 메모리 사용률은 인스턴스 사양(메모리)으로, 디스크 사용률은 RDS 할당 스토리지로 계산합니다 (Aurora · DocDB 공유 스토리지 제외). EC2 메모리는 CloudWatch Agent 가 있을 때만.
- 대상: AWS 관리형 DB 인스턴스와 EC2 설치형 DB. 알리바바 · VM 은 아직 지표를 수집하지 않습니다. 화면의 [지금 점검] 으로 바로 확인할 수 있습니다 (기준을 새로 넘은 항목은 실제로 보냄).

**같은 알림 반복 방지** (받는 곳마다 `data/notify-<이름>.json` 에 기록, 재시작해도 유지)
- **알림을 새로 만들면** 그때 있는 문제는 '이미 알림' 으로 기록하고 시작 안내 한 번만 보냄 (알림마다 따로 — 만들자마자 수십 건이 쏟아지지 않도록)
- 처음 보는 문제 → 보냄 / 같은 문제가 계속 → 반복 주기마다 한 번 (15분 · 30분 · 1 · 3 · 6 · 12시간 · 1 · 3일 · 1주일 · 한 번만)
- 상태가 바뀜 (예: 중지 → 오류, 권한 없음 → 자격증명 오류) → 다시 보냄
- 문제가 사라짐 → 해소 알림을 켰으면 "해소" 를 한 번 / 변경 이력 · 이벤트는 한 번만
- **음소거**: 알림 항목 하나 · 서버 하나 · 받는 곳 전체를 1시간 · 6시간 · 1일 · 1주일 · 1달 · 무기한 동안 보내지 않음 (해소 알림 포함, 끝난 뒤 계속되면 다시 알림)
- 조용한 시간(공통 또는 알림별) 동안은 그 알림만 보류하고, 끝난 뒤 첫 판정 때 보냄 (보류한 변경 이력 · 해소도 잃지 않음)
- 알림마다 따로 판정하므로 한 알림이 다른 알림의 문제를 '해소' 로 보지 않음
- 보내기에 실패하면 기록하지 않고 다음 판정 때 다시 시도 (Slack 429 는 Retry-After 만큼 기다렸다 재시도)

**보안**: 웹훅 주소는 환경변수(`webhook_env`)로만 받고 설정 파일 · 오류 메시지 · 로그에 남기지 않습니다.
메시지에는 DB 이름 · 계정 · 리전 · 상태와 알림 이름만 넣고 엔드포인트 · IP 는 넣지 않습니다. 데모 모드에서는 보내지 않습니다.

```bash
python -m dbaradar.notify          # 설정 확인 (환경변수 설정 여부 · 받는 곳별 알림)
python -m dbaradar.notify --test   # 각 받는 곳으로 테스트 메시지
```

## S3 · Lambda

- S3 버킷 목록은 계정당 1회, 버킷별 설정은 버킷마다 여러 API 를 호출하므로 **6시간마다** 다시 조회합니다(`s3.refresh_seconds`).
  용량·객체 수는 CloudWatch 일간 지표라 하루 단위로 바뀝니다.
- Lambda 함수 목록·설정은 일반 수집 주기로, **호출·오류 지표는 6시간마다** 다시 조회합니다(`lambda.metrics_refresh_seconds`).
  CloudWatch `GetMetricData` 는 조회한 지표 수만큼 과금되기 때문입니다 (함수 58개 기준 10분 주기 약 $10/월 → 6시간 주기 약 $0.3/월).
  [새로고침] 을 누르면 S3 와 Lambda 지표도 즉시 다시 조회합니다.
- 퍼블릭 판단: 버킷 정책이 공개 → **공개 정책**, 계정·버킷 퍼블릭 액세스 차단이 모두 꺼짐 → **차단 꺼짐**.
- Lambda 의 **연결된 DB**: 환경변수 값에서 호스트명·IP 만 뽑아 DB 엔드포인트·IP·내부 도메인과 대조하고,
  DB 보안그룹 인바운드가 함수의 보안그룹을 허용하는지 확인합니다. 환경변수 **값은 저장하지 않고 키 이름만** 표시합니다.
  DB 상세 화면에도 "이 DB 를 사용하는 Lambda" 로 표시됩니다.
- 지원 종료 런타임 기준은 `lambda.deprecated_runtimes`, 임박 기준은 `lambda.ending_runtimes` 로 바꿀 수 있습니다.
- 필요한 권한: IAM 정책의 `S3`, `Lambda` 항목 (`s3:ListAllMyBuckets` 와 버킷 설정 조회 권한, `lambda:ListFunctions`).

## 서버 상태

메뉴 **서버 상태**(주소 `/metrics`)는 DB 서버마다 타일 하나에 지금의 값 네 칸을 보여 줍니다.

| 칸 | AWS RDS | Aurora · DocDB | EC2 설치형 | 알리바바 RDS · PolarDB · ECS | 사내 VM |
|---|---|---|---|---|---|
| cpu | `CPUUtilization` | 같음 | `CPUUtilization` | `CpuUsage` · `cluster_cpu_utilization` · `CPUUtilization` | vCenter quickStats (사용 MHz ÷ 최대 MHz) |
| mem | 여유 메모리(`FreeableMemory`) ÷ 인스턴스 메모리 | 같음 | CloudWatch Agent `mem_used_percent` | `MemoryUsage` · `cluster_memory_utilization` · `memory_usedutilization`(클라우드 모니터 에이전트) | 활성 게스트 메모리 ÷ 할당 메모리 |
| data | 여유 스토리지 ÷ 할당 스토리지 | 클러스터 볼륨 **사용량만** (자동 확장이라 % 없음) | Agent `disk_used_percent` 의 `/data` | `DiskUsage` · PolarDB 사용량만 · ECS `diskusage_utilization`(`/data` 마운트, 없으면 가장 높은 장치) | VMware Tools 게스트 디스크의 `/data` |
| conn | `DatabaseConnections` | 같음 | 없음 | MySQL `MySQL_ThreadsConnected` (그 밖의 엔진은 연결 사용률 %) · `cluster_total_connections` · ECS 없음 | 없음 |

- **한 화면에 맞추기**(기본 켜짐): 서버 수와 창 크기에 맞춰 타일 · 글자 크기와 한 줄 개수를 정해 스크롤 없이 모두 보입니다 (글자 최소 7px, 그보다 많으면 스크롤).
- 서버 순서는 **이름순으로 고정**이고 (CPU 값이 없는 서버는 맨 아래) 칸 색만 바뀝니다: 정상은 배경처럼 조용한 **연회색**, CPU · 메모리 · /data 가 **60% 이상 주황, 80% 이상 빨강**. 연결 수는 서버마다 최대치가 달라 색이 없습니다. 값이 없으면 점선 칸이고 마우스를 올리면 이유가 나옵니다.
- 화면을 열 때 바로 조회하고, **화면에 머무는 동안 1분마다** 새 값을 받아 바뀐 칸만 고칩니다. 서버가 많아도 읽기 쉽도록 **의미 있게 바뀐 칸만** — 색 단계가 바뀌었거나 사용률이 5%p 이상(연결 수 · 용량은 20% 이상) 변한 칸 — **노란 테두리와 ▲/▼** 로 다음 갱신까지 표시하고, 바뀐 순간 노랑으로 한 번 천천히 깜박입니다 (페이지는 다시 불러오지 않아 스크롤 · 검색어 유지, 다른 탭에 있으면 쉬었다가 돌아오면 바로 갱신). **자동 갱신 끄기/켜기** 버튼으로 멈출 수 있고 선택은 브라우저에 기억합니다. 50초 안의 결과는 다시 써서 여러 사람이 열어도 조회는 한 번입니다 (계정 · 리전 · vCenter 별 병렬). 전체 조회가 끝날 때마다 백그라운드로 한 번 더 조회해 **대시보드 '서버 상태' 카드**(빨강 · 주황 수)를 갱신합니다.
- 사내 VM 은 REST API 에 사용률이 없어 vCenter SOAP(`/sdk`, vim25)로 읽습니다. 같은 읽기 전용 계정 · 비밀번호 환경변수를 씁니다.
- 기준 바꾸기 (`config.yaml`):

  ```yaml
  server_status:
    warn: 60              # 주황
    bad: 80               # 빨강
    change_pp: 5          # '바뀐 칸' 표시 기준: 사용률 %p 차이
    change_rel: 20        #   연결 수 · 용량은 이전 값 대비 %
    data_path: /data      # 데이터 디스크 경로 (EC2 Agent · ECS · VM)
    ali_metrics:          # 알리바바 CloudMonitor 지표 이름이 다르면 바꾸기 (콘솔 지표 이름 그대로)
      PolarDB: {conn: cluster_total_connections}
  ```

## 임직원 (사내 HR API · Slack 프로필)

오른쪽 위 **👤 임직원**에서 사내 HR API 와 Slack 프로필로 임직원을 찾습니다. 이름·영어 이름·메일·LDAP·부서·직책·전화·자리로 검색하고, 휴가·회의 상태와 Slack DM 링크를 함께 봅니다.
HR 과 Slack 은 **메일 주소**(HR `Email` · `CorpEmail` = Slack 메일)로 같은 사람을 묶고, 두 곳 값이 다르면 HR 값을 씁니다.
목록은 **부서별로 모아서** 보여 줍니다 (부서 이름순, 부서 안에서는 대표 → 이사 → 그룹장 → 팀장 → 팀원 → 이름순). [부서만 보기]로 접을 수 있고, 열 제목을 누르면 부서 안에서만 정렬합니다.
메일이 안 맞아 한쪽에만 있는 사람은 **HR만** · **Slack만** 탭에서 볼 수 있습니다. HR 만 켜고 Slack 토큰이 없으면 HR 정보만 보여 줍니다.

| 항목 | HR API 에서 가져오는 곳 (있으면 우선) |
|---|---|
| LDAP · 한글 · 영어 이름 | `UserId` · `UserName` · `EnName` |
| 메일 · 공동체 메일 · 전화 | `Email` · `CorpEmail` · `CellPhone` |
| 부서 · 직책 · 직급 | `DeptName` · `PositionName` · `GradeName` (`미지정` 은 비움) |
| 외부 인력 | `CrewSyncType` 이 `Out` 이거나 외부 인력 목록(`external_url`)에 있음 |
| 신규 입사 · 퇴사 | 재직자 목록에 새로 나타남 · 목록에서 빠짐 — 그날을 입사일 · 퇴사일로 기록 (추정, `*`). 첫 조회는 기준점 |

HR API 에는 입사일 · 퇴사일 · 자리 · 휴가가 없어서 퇴사는 "재직자 목록에서 빠진 날"로 기록합니다.
HR 을 쓰면 HR 에 없는 비활성 Slack 계정(예전 퇴사자 · 게스트 · 공용 계정)은 목록과 퇴사 건수에서 빠집니다 (상세 화면 주소로는 열 수 있음).
한 번에 재직자가 30% 넘게 사라지면 API 이상으로 보고 퇴사로 기록하지 않습니다 (이전 목록 유지, 화면에 경고).

| 항목 | Slack 에서 가져오는 곳 (HR 에 없는 값 · HR 을 안 쓸 때) |
|---|---|
| 한글 · 영어 이름 | 실명 · 표시 이름 중 한글이 들어간 것 → 한글 이름, 나머지 → 영어 이름 |
|  | `Ben(홍길동)` · `홍길동 (Ben)` 처럼 한 칸에 함께 쓴 이름은 괄호 앞뒤로 나눔 |
| 영어 이름 (한글) | ① Slack 프로필의 이름 발음 ② `people.en_reading` 에 직접 지정 ③ 영어 이름이 한글 이름의 로마자 표기면 그 한글 (`Jimin` + 한지민 → 지민) ④ 흔한 영어 이름 사전 (`Ben` → 벤) ⑤ 철자 규칙으로 추정 (`*` 표시, **읽기 추정** 탭에서 모아 보기) — 외부 서비스 없이 계산 |
| 부서/직책 | 직함을 마지막 `/` 로 나눠 부서 · 직책으로 해석 (`/` 가 없으면 직책만). 화면에는 `DB운영팀/팀원` 처럼 합쳐서 표시 |
| 사진 | 프로필 사진 (목록은 작은 사진, 상세는 큰 사진). 없으면 이름 첫 글자 |
| 입사일 | ① 사용자 정의 필드 `fields.hire_date` (예: `입사일`) ② 프로필 `start_date` (HR 연동 시) ③ Slack 에 처음 나타난 날 (추정, `*`) — 첫 수집 때부터 있던 사람은 ①② 가 없으면 비어 있음 |
| 퇴사일 | ① 사용자 정의 필드 `fields.leave_date` ② Slack 계정 비활성화를 확인한 날 (추정, `*`) |
| 근무 | 입사일부터 퇴사일(재직 중이면 오늘)까지 꽉 찬 달 수 (예: 3년 2개월). 모르면 `-` |
|  | 재직 중이고 입사일을 알면 `2026-01-11 ~` 처럼 표시. 기존 직원은 `-` 이고, 이후 목록에 새로 나타나면 그날로 채움 |
| 메일 · 전화 · 직함 | 프로필 (`users:read.email` 필요) |
| LDAP · 자리 | 프로필 **사용자 정의 필드** — `people.slack.fields` 에 필드 이름 지정 (`ldap_from_email: true` 면 메일 앞부분으로 대신) |
| 휴가 · 회의 | Slack 상태 이모지 · 문구로 추정 (🌴 · "연차" → 휴가, 📅 · "회의 중" → 회의). 캘린더 앱이 연동돼 있으면 회의가 자동으로 잡힘 |
| 접속 상태 | 상세 화면을 열 때 `users.getPresence` |
| Slack DM | `slack://user?team=…&id=…` (앱) · `app.slack.com` (브라우저) 링크 |
| 신규 입사 | 지난 조회에 없던 사람이 새로 나타남 (첫 조회는 기준점) — `new_days` 동안 표시 |
| 퇴사(추정) | Slack 계정 비활성화 또는 목록에서 사라짐 |

```yaml
people:
  slack:
    token_env: SLACK_BOT_TOKEN          # Bot Token(xoxb-…) 은 환경변수로만
    fields: {ldap: LDAP, seat: 자리}     # Slack 프로필 사용자 정의 필드 이름
  refresh_minutes: 60                   # 전체 목록을 다시 받는 주기
  fields_hours: 24                      # 사용자 정의 필드(사람별 조회)를 다시 읽는 주기
  new_days: 30
  # vacation: {keywords: [휴가, 연차, 반차], emojis: [":palm_tree:"]}   # 휴가 · 회의 판단 규칙 바꾸기
  # meeting:  {keywords: [회의, meeting], emojis: [":spiral_calendar_pad:"]}
```

- Slack 앱 권한(Bot Token Scopes): `users:read` · `users:read.email` · `users.profile:read`. DM 링크만 쓰므로 메시지 전송 권한은 필요 없습니다.
- 목록은 `data/people.json` 에 저장합니다 (개인정보 — `data/` 는 git 에서 제외). 화면 접근은 `DBARADAR_BASIC_AUTH` 나 사내 SSO 로 제한하세요.

## 감사 로그

오른쪽 위 **📜 감사 로그**에서 사이트 접속 기록을 봅니다. 정적 파일과 `/api/`(화면이 불러오는 데이터)의 **조회 요청**을 뺀 모든 요청을 **접속 IP 기준**으로 남깁니다. 조회(GET), 변경(POST), 인증 실패(401)가 모두 포함되며, 제외 주소라도 변경 요청(예: 접속 검사 에이전트의 `POST /api/netcheck/results`)은 남깁니다.

- 기록 항목: 시각, IP, 방식, 주소(쿼리 포함), 응답 코드, 소요 시간, 브라우저. 변경(POST)은 폼 값도 함께 남깁니다.
- 폼 값 중 비밀값은 `***` 로 가립니다. 이름에 `csrf` · `token` · `secret` · `password` · `webhook` 이 들어가거나 `url` · `_key` 로 끝나는 값이 해당합니다.
- 기간 · 방식 · 응답 · IP · 검색어로 걸러 볼 수 있고, 현재 조건을 CSV 로 내려받을 수 있습니다 (엑셀용 BOM 포함). `=` `+` `-` `@` 로 시작하는 칸은 앞에 `'` 를 붙여 엑셀이 수식으로 실행하지 않게 합니다.
- 인증 실패(401)는 같은 IP 에서 10분 안에 이어지면 한 줄로 묶어 횟수(×N)만 늘리고, 보관 기간도 따로(기본 30일) 둡니다.
- `data/audit.db`(SQLite)에 저장하며, 보관 기간(기본 180일)이 지난 기록은 자동으로 지웁니다. 데모 모드는 `data/audit-demo.db` 에 따로 남깁니다.
- 공용 Basic 인증이라 사용자는 구분하지 않습니다. 앞단에 프록시 · 로드밸런서가 있다면 `trusted_proxies` 에 프록시 수(보통 1)를 적으세요. `X-Forwarded-For` 의 **오른쪽부터** 그 수만큼 거슬러 간 주소를 남깁니다 — 왼쪽(첫) 주소는 접속자가 헤더에 마음대로 넣을 수 있어서 쓰지 않습니다. 설정하지 않으면 이 헤더는 무시합니다 (`trust_proxy: true` 는 `trusted_proxies: 1` 과 같음).

```yaml
audit:
  enabled: true
  retention_days: 180
  denied_retention_days: 30   # 인증 실패(401) 보관 기간
  trusted_proxies: 0          # 앞단 프록시 · 로드밸런서 수 (0 = X-Forwarded-For 무시)
  exclude: [/static/, /api/]   # 조회 요청을 기록하지 않을 주소 (앞부분 일치) — 변경 요청은 항상 기록
```

## 보안

- 기본 바인딩은 `127.0.0.1` 입니다. 사내 공유가 필요하면 `--host 0.0.0.0` 으로 실행하고, 리버스 프록시(사내 SSO 등) 뒤에 두거나 최소한 `DBARADAR_BASIC_AUTH=user:password` 환경변수로 Basic 인증을 켜세요.
- 로그 본문에는 쿼리나 개인정보가 들어 있을 수 있으므로 접근 대상을 제한하세요.
- 운영 환경에서는 Flask 개발 서버 대신 WSGI 서버를 권장합니다. Windows 는 `waitress`, Linux 는 `gunicorn` 을 사용할 수 있습니다.

```bash
pip install waitress
waitress-serve --listen=0.0.0.0:8080 --call "wsgi:application"
```

## 구조

```
app.py                      실행 진입점 (python app.py [--demo])
wsgi.py                     WSGI 진입점
dbaradar/
  common.py                 클라우드 공통: 행 키, 엔진 추정 · 제외(Redis 등), 서버 설치형 DB 판단 규칙
  terms.py                  클라우드별 용어 → 화면 통일 용어, 상태값 통일
  service.py                병렬 수집 · TTL 캐시 · 백그라운드 수집기, DB ↔ 도메인 ↔ 로그 ↔ ELB ↔ Lambda 연결
  checks.py                 권장사항(자체 점검) 규칙
  history.py                변경 이력 (SQLite)
  audit.py                  감사 로그 (SQLite · 비밀값 가리기 · 보관 기간)
  netcheck.py               접속 검사 판정 (보안그룹 · 화이트리스트 · 경로)
  versions.py               보안취약점 (버전 · EOL · CVE)
  vmware.py                 vCenter VM 조회, DB 포트 탐지
  demo.py                   데모 모드용 가짜 AWS · 알리바바 · vCenter 응답
  aws/                      AWS 조회
    session.py              계정별 세션 (인스턴스 역할 / 프로파일 / AssumeRole · Role 체이닝)
    guard.py                권한 없음(AccessDenied) 기억
    rds.py · ec2.py         RDS · Aurora · DocDB / EC2 설치형 DB · 보안그룹
    route53.py · logs.py    내부 도메인 / CloudWatch Logs
    dms.py · events.py      DMS / RDS · DMS 이벤트 · 이벤트 구독
    elb.py · maintenance.py ELB / 유지관리 · 권장사항
    s3.py · lambdas.py      S3 버킷 / Lambda 함수 (lambda 는 파이썬 예약어라 lambdas)
    metrics.py              CloudWatch 지표 → 차트 (DB 상세)
  alicloud/                 알리바바 조회 (SDK 없음)
    client.py               API 클라이언트 · 서명 · 자격증명 (ECS RAM 역할 / OIDC / 프로파일 / 환경변수)
    base.py                 수집기 공통 (리전 미지원 · 세부 조회 권한 없음 · 화이트리스트)
    rds.py · polardb.py · mongo.py · ecs.py · dts.py
  serverstatus.py           서버 상태 — CloudWatch · CloudMonitor · vCenter(vim25 SOAP) 에서 CPU · 메모리 · /data · 연결 수
  people/                   임직원 — hr(사내 HR API) · slack(Web API · 프로필 해석) · tenure(입사일 · 근무 개월)
                            · directory(목록 저장 · HR/Slack 합치기 · 입사/퇴사 비교)
  notify/                   Slack 알림 — catalog(알림 항목) · alerts(데이터 항목 판정) · metrics(지표) · dedup(반복 방지) · slack(웹훅 전송)
  web/                      웹 화면 (Flask)
    core.py                 Flask 객체 · 실행 중 상태
    filters.py · context.py 템플릿 필터 / 계정 · 리전 · 클라우드 필터, page() · fsnap()
    audit.py                감사 로그 훅 (모든 요청 기록, auth 보다 먼저 등록)
    auth.py                 Basic 인증 · 첫 수집 대기 · 새로고침
    views/                  dashboard · inventory · aws_pages · replication · network · versions · people · audit
templates/, static/         화면 템플릿 · CSS · JS
tests/                      테스트 (unittest)
```

## 테스트

외부 클라우드·vCenter·실제 DB 에 접속하지 않고(가짜 응답·데모 데이터), 추가 패키지 없이 표준 `unittest` 로 실행합니다.
화면 테스트는 임시 폴더에서 돌아 실제 `data/`(이력 DB·접속 검사 결과)에는 쓰지 않습니다.

```bash
python -m unittest discover -s tests -t . -v      # 전체 (약 5초)
python -m unittest tests.test_vmware -v           # 파일 하나만
```

| 파일 | 내용 |
|---|---|
| `test_terms.py` | 통일 용어 · 상태값 통일 · 클라우드 구분 |
| `test_common.py` | EC2·ECS 설치형 DB 판단(이름 · `Team=dbt` 등 태그 · 제외 패턴), 엔진 추정, Redis 제외 |
| `test_vmware.py` | vCenter 주소 처리, MySQL 인사 패킷 · SQL Server PRELOGIN 버전, 엔진 판단, 열린 포트 여러 개, 포트로 DB 서버 찾기, 포트 결과 캐시 |
| `test_alicloud.py` | 요청 서명(공식 문서 예제), 세부 조회 권한 없음 처리, 화이트리스트 · 보안그룹 규칙 |
| `test_netcheck.py` | 보안그룹 · 화이트리스트 규칙 평가, 기본 포트, 알리바바 ECS 경로 |
| `test_checks.py` | 권장사항 점검 규칙 (퍼블릭 · 암호화 · 백업 · 화이트리스트 전체 허용 · 선불 만료 …) |
| `test_history.py` | 변경 이력 신규 · 변경 · 삭제, 조회 실패 범위는 삭제로 보지 않음 |
| `test_app.py` | 데모 데이터로 모든 화면 × 클라우드 필터, 데이터 복제 메뉴, 용어 · 상태 표시, `해당 없음` |
| `test_app_detail.py` | DB 상세(유형별) · 데이터 복제 상세 · 로그 보기 · 지표/로그 API · 접속 검사 대상 · 새로고침 · Basic 인증 · 템플릿 필터 |
| `test_aws_s3_lambdas.py` | S3 설정 조회 상태 · 퍼블릭 판정, Lambda 환경변수 호스트 추출(값 미저장) · 런타임 지원 상태, 권한 없음 기억 |
| `test_notify.py` | 데이터 항목별 알림(복제 · 도메인 · 인벤토리 · 설정 변경 · 이벤트 24시간 · 권장사항 · 조회 실패), 반복 방지(새 문제 · 상태 변경 · 반복 주기 · 해소 · 조용한 시간 · 재시작), Slack 메시지 · 전송(429 재시도 · 웹훅 주소 비노출), 알림별 기준점 · 계정 · 유형 · 심각도 필터 · 지운 알림 기록 정리 · 실패 시 재시도 |
| `test_notify_settings.py` | 알림 만들기 · 고치기 · 끄기 · 지우기(입력 검증 · id · 항목 바꾸면 새 알림), Slack 대상(웹훅 주소 직접 입력 거부 · 이름 변경 반영), 공통 설정, 예전 설정 자동 변환, 저장 · 재시작 후 유지 · 되돌리기, 미리보기, 상태, 화면(＋ 알림 만들기 버튼 · 항목 목록 · CSRF · 보기 전용) |
| `test_notify_metrics.py` | 지표 임계값(값 계산 · 대상 · 가짜 CloudWatch 평가 · 비용 · 켠 알림만), 음소거(기간 · 무기한 · 받는 곳 전체), 판정 범위 분리, 오류 내용 · 채널, 지표 판정 흐름(기준점 · 반복 · 해소), 같은 지표 알림 여러 개(조회 한 번), 화면 음소거 |
| `test_notify_logs.py` | 지표 규칙 기본 꺼짐(조회 안 함), 슬로 쿼리 요약 · 쿼리 값 가리기 · IP 줄 제외, PostgreSQL duration, Aurora 멤버 스트림, 시간대, 보낼 때만 조회 · 경로 여러 개여도 한 번 조회, 로그 그룹 없음 · 조회 실패 |
| `test_notify_policy.py` | 알림별 반복 주기 · 해소 · 조용한 시간(보류 · 기록 유지 · 변경 이력 보존 · 항상 보냄), 지표 알림 정책 |
| `test_notify_resources.py` | S3 · OSS 버킷 점검, Lambda · FC 오류 · 스로틀 · 런타임 · DB 연결 함수만, 로드밸런서 비정상 대상 · 공개 LB → DB · 범위, DB 로그 오류(최근 N분 · 해소 · 판정 때만 조회 · 화면은 저장된 값만), 입력 검증 · 화면 |
| `test_notify_server_mute.py` | 알림 × 서버 음소거(그 알림 · 그 서버만, 해소 포함, 모든 받는 곳), 항목마다 서버 식별, 고를 수 있는 서버 목록(도메인 레코드 포함), 상태 표의 음소거 표시, 화면 음소거 · 해제 |
| `test_inventory_logs.py` | 인벤토리 로그 링크(종류 순서 · 엔진별 오류 필터 · Aurora 멤버 스트림), 오류 건수 API, 미리 조회, 알리바바 · VM 은 그대로 |
| `test_alicloud_extra.py` | 알리바바 OSS 서명(공식 예제) · ACS3 서명, DB 로그, 유지관리 · 이벤트(범주), PrivateZone(PTR 제외), CLB/ALB/NLB(권한 없는 제품 건너뜀), OSS(공개 판정), FC(환경변수 값 미저장), 화면 · 리소스 연결 |
| `test_serverstatus.py` | 서버 상태: 색 기준 · 정렬, CloudWatch(RDS 메모리 % · 스토리지 % · Aurora 볼륨 · EC2 Agent /data), CloudMonitor(리전당 한 번 · 페이지 · 마운트 경로 · 지표 실패), vCenter SOAP(로그인 쿠키 · 이스케이프 · 페이지 · 오류), 화면 · 대시보드 카드 |
| `test_structure.py` | 모든 모듈 import, 예전 모듈 제거 확인, 수집기 · 데이터셋 · 화면 라우트 연결 |
