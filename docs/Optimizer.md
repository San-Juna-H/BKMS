# 논리적 최적화

- 질의 DAG에서 선택한 패턴을 찾아 조건에 맞는 모든 분기의 연산자와 연결 구조를 바꾼다. 변환 후 출력 열과 의존 관계를 검사한다.
- Filter Fusion과 Filter–Extract Fusion 중 최대 하나를 선택한다. 각 규칙의 비용은 입력 $N$건에 그 규칙만 적용한 경우를 기준으로 한다. [실험 계획](Experiments.md#전체-문서-기준-호출-수)에서 단독·조합별 호출 수를 계산한다.
- [규칙별 손익분기점](Break-even.md)에서 네 규칙의 토큰 절감 조건과 실측값을 비교한다.

## Filter Fusion

### 동작

- **변경 전**에는 같은 입력을 읽는 $m$개의 SemFilter가 조건을 하나씩 판정한다.
- **변경 후**에는 분류용 SemExtract가 한 번에 $m$개 조건을 판정하고 결과를 원래 분기별로 나눈다.

```mermaid
%%{init: {"flowchart":{"nodeSpacing":18,"rankSpacing":24,"padding":9,"curve":"monotoneY","subGraphTitleMargin":{"top":7,"bottom":7}}}}%%
flowchart LR
    subgraph F0["변경 전 · 행당 LLM 2회"]
        direction TB
        R0(["입력 R"]) --> A1["SemFilter<br/>조건 p1 판정"]
        R0 --> A2["SemFilter<br/>조건 p2 판정"]
        A1 --> S1["p1 = 참<br/>원본 행 유지"]
        A2 --> S2["p2 = 참<br/>원본 행 유지"]
        S1 --> O1(["결과 R1"])
        S2 --> O2(["결과 R2"])
    end
    subgraph F1["변경 후 · 행당 LLM 1회"]
        direction TB
        R1(["입력 R"]) --> M["SemExtract<br/>p1, p2 동시 판정"]
        M --> L1["Select · p1 참<br/>SemiJoin · R.rid"]
        M --> L2["Select · p2 참<br/>SemiJoin · R.rid"]
        L1 --> P1(["결과 R1"])
        L2 --> P2(["결과 R2"])
    end
    F0 ~~~ F1
    style F0 fill:#94a3b810,stroke:#94a3b8
    style F1 fill:#14b8a610,stroke:#0d9488
    classDef default fill:#F1F5F9,color:#26374b,stroke:#94a3b8,stroke-width:1px
    classDef model fill:#22577A,color:#ffffff,stroke:#22577A,stroke-width:1.5px
    class A1,A2,M model
    classDef local fill:#edf8f5,color:#075c52,stroke:#35877c,stroke-width:1px
    class S1,S2,L1,L2 local
```

### 적용 조건

- 같은 입력에서 병렬로 분기한 SemFilter가 두 개 이상이어야 한다.
- 지시문을 제외한 입력 필드와 실행 설정이 같아야 한다. 입력에는 `null`이 없는 고유 키 `rid`가 있어야 한다.

### 작동 방식

- 조건마다 `predicate_id`를 부여하고 지시문을 하나로 모은다.
- 모델은 거짓인 조건까지 포함해 조건별로 판정과 근거를 한 건씩 반환한다. 조건 ID가 누락·중복되거나 목록에 없으면 오류로 처리한다.
- 각 분기의 Select가 해당 조건이 참인 행을 고른다. SemiJoin은 `rid`로 원본 행을 복원한다. 여러 조건이 참이면 해당 분기에 모두 남긴다.

### 비용

- **호출 수**는 $mN$회에서 $N$회로 줄어든다. 판정 수는 $mN$건으로 같다.
- **토큰**은 동일한 입력을 반복 전송하는 비용만큼 절약한다. 통합 지시문과 조건별 ID·근거에 드는 토큰은 추가된다.

## Filter–Extract Fusion

### 동작

- **변경 전**에는 SemFilter가 조건을 판정하고 SemExtract가 통과한 행의 이미지를 다시 읽는다.
- **변경 후**에는 조건부 SemExtract가 같은 호출에서 필터를 판정하고 통과한 행에서만 레코드를 추출한다.

```mermaid
%%{init: {"flowchart":{"nodeSpacing":18,"rankSpacing":24,"padding":9,"curve":"monotoneY","subGraphTitleMargin":{"top":7,"bottom":7}}}}%%
flowchart LR
    subgraph X0["변경 전 · 행당 LLM 1~2회"]
        direction TB
        I0(["입력 1행"]) --> F["SemFilter · p"]
        F --> E["p = 참<br/>SemExtract"]
        F --> N["p = 거짓<br/>추출 생략"]
        E --> O1(["출력 0~n건"])
        N --> O2(["출력 0건"])
    end
    subgraph X1["변경 후 · 행당 LLM 1회"]
        direction TB
        I1(["입력 1행"]) --> X["조건부 SemExtract · p"]
        X --> A["p = 참<br/>레코드 반환"]
        X --> B["p = 거짓<br/>빈 배열 반환"]
        A --> P1(["출력 0~n건"])
        B --> P2(["출력 0건"])
    end
    X0 ~~~ X1
    style X0 fill:#94a3b810,stroke:#94a3b8
    style X1 fill:#14b8a610,stroke:#0d9488
    classDef default fill:#F1F5F9,color:#26374b,stroke:#94a3b8,stroke-width:1px
    classDef model fill:#22577A,color:#ffffff,stroke:#22577A,stroke-width:1.5px
    class F,E,X model
    classDef local fill:#edf8f5,color:#075c52,stroke:#35877c,stroke-width:1px
    class N,A,B local
```

### 적용 조건

- SemFilter 바로 뒤에 일반 SemExtract가 있고, 필터 결과를 이 추출만 사용해야 한다.
- 두 연산자가 같은 이미지를 읽고 모델·추론 강도·이미지 처리 수준이 같아야 한다.

### 작동 방식

- 두 연산자의 입력 필드를 합치고 공유 이미지를 한 번만 첨부한다.
- 모델은 필터 판정을 `decision`에, 추출 결과를 `records`에 담는다.
	- 조건이 거짓이면 `false`와 빈 배열을 반환한다.
	- 조건이 참이면 원래 스키마로 추출한다. 추출 대상이 없어도 `true`와 빈 배열을 반환한다.
- 실행기는 필터 판정을 별도로 기록하고 추출 행만 후속 연산에 전달한다.

### 비용

- **호출 수**는 필터 통과율이 $s$일 때 $N+Ns$회에서 $N$회로 줄어든다.
- **토큰**은 통과한 행의 이미지 재전송을 줄이는 대신 모든 행에 추출 지시문을 보낸다. 통과율이 낮으면 총 토큰이 늘 수 있다.
- 필터·추출·통합 호출당 평균 입출력 토큰을 각각 $C_F$, $C_E$, $C_{FE}$라 하면 절감 조건은 다음과 같다.

$$
C_{FE}-C_F<sC_E
$$

# 물리적 최적화

- 논리적 최적화를 마친 DAG에서 연산자와 입출력 열을 유지하고 모델 호출 방식을 바꾼다.
- Batch와 Cascade 중 최대 하나를 선택한다. 각 연산자의 입력 건수는 앞 단계의 결과로 정해진다.

## Batch

### 동작

- **변경 전**에는 독립된 입력마다 같은 지시문과 출력 스키마를 보낸다.
- **변경 후**에는 최대 $B$건을 한 호출에 묶고 지시문과 출력 스키마를 한 번만 보낸다.

```mermaid
%%{init: {"flowchart":{"nodeSpacing":18,"rankSpacing":24,"padding":9,"curve":"monotoneY","subGraphTitleMargin":{"top":7,"bottom":7}}}}%%
flowchart LR
    subgraph B0["변경 전 · LLM 2회"]
        direction TB
        A1(["행 1"]) --> C1["공통 지시문 p<br/>+ 행 1"]
        A2(["행 2"]) --> C2["공통 지시문 p<br/>+ 행 2"]
        C1 --> O1["개별 응답"]
        C2 --> O2["개별 응답"]
        O1 --> R1(["행 1의 결과"])
        O2 --> R2(["행 2의 결과"])
    end
    subgraph B1["변경 후 · LLM 1회"]
        direction TB
        I1(["행 1"]) --> M["공통 지시문 p<br/>+ 행 1, 행 2"]
        I2(["행 2"]) --> M
        M --> K["입력 ID로 응답 분리"]
        K --> V1(["행 1의 결과"])
        K --> V2(["행 2의 결과"])
    end
    B0 ~~~ B1
    style B0 fill:#94a3b810,stroke:#94a3b8
    style B1 fill:#14b8a610,stroke:#0d9488
    classDef default fill:#F1F5F9,color:#26374b,stroke:#94a3b8,stroke-width:1px
    classDef model fill:#22577A,color:#ffffff,stroke:#22577A,stroke-width:1.5px
    class C1,C2,M model
    classDef local fill:#edf8f5,color:#075c52,stroke:#35877c,stroke-width:1px
    class O1,O2,K local
```

### 적용 조건

- 같은 연산자에서 지시문·입력 필드·출력 스키마·모델 설정이 같고 입력별로 독립적인 결과를 낼 수 있어야 한다.
- SemFilter·SemExtract·SemMap은 행 단위로, SemJoin은 후보 쌍 단위로 묶는다. SemAggregate는 전체 입력을 한 번에 처리하므로 분할하지 않는다.

### 작동 방식

- 입력 순서대로 최대 $B$건씩 묶는다. 마지막 묶음은 남은 입력만 처리하고, 빈 입력은 호출하지 않는다.
- 쪽별 필터와 통합 분류는 `(page_id, predicate_id)`로, 나머지는 묶음 안의 `row_id`로 응답을 연결한다.
- 입력 순서대로 결과를 복원한다. 추출 결과가 비거나 여러 건이어도 입력별로 구분한다.
- 키의 누락·중복·범위 오류는 실행 실패로 처리한다. 근거 부족으로 재호출하지 않는다.

### 비용

- **호출 수**는 $N$회에서 $\lceil N/B\rceil$회로 줄어든다.
- **토큰**은 공통 프롬프트가 $P$토큰일 때 반복 전송에서 $(N-\lceil N/B\rceil)P$만큼 절약한다. 입력 ID와 묶음 응답에 드는 토큰은 추가된다.
- 서로 다른 이미지는 모두 전송한다. 같은 묶음에서 중복되는 이미지만 한 번 첨부한다.

## Cascade

### 동작

- **변경 전**에는 모든 입력을 원본 이미지로 처리한다.
- **변경 후**에는 OCR 텍스트로 먼저 처리하고 근거가 부족한 입력만 이미지로 다시 평가한다.

```mermaid
%%{init: {"flowchart":{"nodeSpacing":18,"rankSpacing":24,"padding":9,"curve":"monotoneY","subGraphTitleMargin":{"top":7,"bottom":7}}}}%%
flowchart LR
    subgraph C0["변경 전 · 행당 LLM 1회"]
        direction TB
        I0(["입력 1행"]) --> F["원본 이미지로 처리"]
        F --> D["이미지 결과 채택"]
        D --> O(["최종 결과"])
    end
    subgraph C1["변경 후 · 행당 LLM 1~2회"]
        direction TB
        I1(["입력 1행"]) --> T["OCR로 처리"]
        T --> A["근거 충분<br/>첫 결과 채택"]
        T --> B["근거 부족<br/>이미지로 재평가"]
        A --> R(["최종 결과"])
        B --> R
    end
    C0 ~~~ C1
    style C0 fill:#94a3b810,stroke:#94a3b8
    style C1 fill:#14b8a610,stroke:#0d9488
    classDef default fill:#F1F5F9,color:#26374b,stroke:#94a3b8,stroke-width:1px
    classDef model fill:#22577A,color:#ffffff,stroke:#22577A,stroke-width:1.5px
    class F,T,B model
    classDef local fill:#edf8f5,color:#075c52,stroke:#35877c,stroke-width:1px
    class D,A local
```

### 적용 조건

- 이미지로 실행하는 SemFilter·SemExtract·SemMap·SemJoin·SemAggregate에 적용한다.
- 각 이미지에 대응하는 텍스트가 있어야 한다. SemJoin은 양쪽 입력이 참조하는 이미지를 모두 확인한다.

### 작동 방식

- 이미지 대신 같은 쪽의 OCR과 지정한 필드를 보낸다. `evidence.sufficient=true`이면 첫 결과를 채택한다.
- 근거가 부족하면 첫 응답을 전달하지 않고 원본 이미지로 한 번만 다시 호출한다.
	- 통합 분류는 근거가 부족한 조건만 모아 다시 판정한다. 개별 조건은 모두 충분한데 전체 근거만 부족하면 모든 조건을 다시 판정한다.
	- SemFilter·SemExtract·SemMap은 해당 행의 결과를 교체한다. 조건부 추출은 필터 판정과 추출 배열을 함께 교체한다.
	- SemJoin은 해당 후보 쌍을, SemAggregate는 전체 입력을 다시 평가한다.

### 비용

- **호출 수**는 $r$건을 재평가하면 $N$회에서 $N+r$회로 늘어난다. 이미지 호출은 $N$회에서 $r$회로 줄어든다.
- **토큰**은 생략한 이미지 호출의 비용이 전체 OCR 호출의 비용보다 클 때 줄어든다.
- OCR·이미지 호출당 평균 입출력 토큰을 각각 $C_T$, $C_I$로 두고 두 방식의 이미지 호출 비용이 같다고 가정하면 재호출 확률 $q$의 절감 조건은 다음과 같다.

$$
C_T+qC_I<C_I
$$
