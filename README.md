# Upside Arena — GitHub Actions 마켓메이킹 러너

Upside Arena Dev(`arena-s1`)의 `SAMSUNG-USDC` 마켓에서 **보수적 양방향 post-only(ALO) 호가**를 내는 러너입니다.
주문·취소는 모두 공식 런처 [`scripts/arena/arena.py`](scripts/arena/arena.py)(Upside Agent Skills, MIT)의
`preview → executeCommand` 경로로만 수행하며, 시세·계좌·호가창 읽기는 공개 정보 API만 사용합니다.

이 저장소에는 **비밀값이 들어 있지 않습니다.** 에이전트 키와 볼트 암호는 GitHub Actions Secrets로만
주입되며, 러너는 키 값을 읽거나 출력하지 않고 공식 런처에 파일 경로만 전달합니다.

## 동작 방식

```
.github/workflows/run-mm.yml
  1) Secrets 확인 (ARENA_AGENT_KEY, ARENA_VAULT_PASSPHRASE 둘 다 있어야 진행, 없으면 no-op)
  2) pip install scripts/arena/requirements.txt
  3) 이전 러너 상태 복원 (actions/cache: 주문 카운터·정지 플래그·원장)
  4) scripts/prepare_secrets.py → .secrets/arena_agent.env, .secrets/arena_agent.pass (0600)
  5) arena.py import-agent --name tallyarena  → 임시 볼트 생성 (거래소 쓰기 0)
  6) arena_mm.py status (읽기 전용 점검)
  7) arena_mm.py loop --minutes 105 --interval 70 --execute --cancel-at-end
  8) 요약 출력 → 자격증명 파일·임시 볼트 삭제 → 상태 캐시 저장
```

- `workflow_dispatch`(수동 실행): `dry_run=true`면 호가 계산만 하고 주문하지 않습니다.
- `schedule`: 2시간마다 1회(UTC 짝수시 05분, 12회/일 × 105분 ≈ 하루 21시간 커버리지).
  **저장소 변수 `MM_ARMED=true`를 설정했을 때만** 스케줄 실행이 동작합니다
  (Settings → Secrets and variables → Actions → Variables → New repository variable).
- 동시 실행은 `concurrency: upside-arena-mm`으로 직렬화됩니다.

## 필요한 GitHub Secrets

Settings → Secrets and variables → Actions → **Secrets** → *New repository secret*

| 이름 | 값 |
|---|---|
| `ARENA_AGENT_KEY` | 에이전트 프라이빗 키 `0x…` (66자) 또는 `ARENA_AGENT_KEY=0x…` 한 줄 전체 |
| `ARENA_VAULT_PASSPHRASE` | 임시 볼트 암호화용 암호 구문 (12자 이상, 한 줄) |

- 값은 저장소·커밋·로그 어디에도 남지 않습니다. 워크플로가 0600 파일로 잠깐 쓰고 job 종료 시 삭제합니다.
- `ARENA_VAULT_PASSPHRASE`는 Actions 실행 안에서만 쓰이는 새 볼트의 암호입니다(로컬 볼트와 달라도 됨).

## 수동 점검 방법 (Actions 탭)

1. Actions → **upside-arena-mm** → *Run workflow*
2. 먼저 `dry_run = true`, `minutes = 5` 정도로 실행 → 로그의 *Pre-flight status*·*Run summary*와
   `gates`, 호가 계획이 정상인지 확인
3. `dry_run = false`로 한 번 실행 → 로그의 각 사이클 JSON(`placed.accepted`, `orders_after`, `hp_after`) 확인

## 리스크 파라미터 (`config.json`)

| 항목 | 값 | 의미 |
|---|---|---|
| `clipNotionalUsdc` / `maxClipNotionalUsdc` | 150 / 200 USDC | 호가 1레그 명목(최대 200) |
| `softPositionNotionalUsdc` | 600 USDC | 재고가 이 쪽에 가까워지면 추가측 호가 축소·중단 |
| `maxPositionNotionalUsdc` | 1,200 USDC | 하드 포지션 상한 |
| `flattenThresholdUsdc` | 900 USDC | 초과 시 reduce-only IOC로 청산 |
| `dailyLossStopUsdc` | 300 USDC | KST 당일 손실이 이 값 이상이면 중단 |
| `minHp` | 2,000 | HP가 이 값 이하이면 중단 |
| `equityStopUsdc` / `minEquityUsdc` | 90,000 / 95,000 | 자본금 하회 시 중단 / 경고 게이트 |
| `checkpointBlackoutMin` | 30 분 | 정산(체크포인트) 30분 전 호가 중단 |
| `minSpreadBps` / `maxSpreadBps` | 0.5 / 25 bps | 스프레드 범위(0.5 = 1틱 join 허용) |
| `maxBasisBps` | 15 bps | mark·oracle와 중간가 괴리 한도 |
| `maxBookAgeMs` | 15,000 ms | 호가창 스냅샷 신선도 한도 |
| `maxConsecutiveErrors` | 3 | 연속 오류 3회 시 `stop=consecutive_errors` |
| `dailyOrderTarget` | 2,880 레그 | 일일 신규 주문 상한 |

## 정지 플래그와 상태

- 러너 상태(`state/state.json`: KST 날짜별 주문 수, 당일 기준 equity, `stop` 플래그)와
  원장(`state/ledger.jsonl`, 최근 2,500줄)은 Actions 캐시(`mm-state-*`)로 실행 간에 이어집니다.
- `stop`이 걸리면 다음 실행은 호가를 내지 않고 종료합니다. 해제는 *Run workflow*에서
  `disarm = true`로 실행하세요. 새 KST 날짜가 되면 `daily_*` 성격의 정지 플래그만 자동 해제됩니다.
- 각 실행이 끝나면 `--cancel-at-end`로 대기 호가를 취소합니다. 포지션은 남을 수 있습니다.

## 파일

| 경로 | 설명 |
|---|---|
| `arena_mm.py` | 러너 본체(표준 라이브러리만 사용) |
| `config.json` | 계정·마켓·전략·리스크 파라미터 |
| `scripts/arena/` | Upside Arena 공식 런처 `arena.py` v0.3.0 (MIT, `scripts/arena/LICENSE`) |
| `scripts/prepare_secrets.py` | CI Secrets → 0600 자격증명 파일 생성 |
| `.github/workflows/run-mm.yml` | 스케줄 + 수동 실행 워크플로 |

## 주의

- 공개 저장소에 키·암호·개인정보를 커밋하지 마세요.
- 실자산이 아닌 대회용 모의 USDC 계정에서만 동작하도록 설정되어 있습니다(`apiBase`: `api-dev.upsidemax.xyz`).
- GitHub는 60일간 저장소 활동(커밋)이 없으면 예약 워크플로를 비활성화합니다.
