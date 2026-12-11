# Optimization Method
## DAG 구성

- 연산자를 노드, 데이터 전달을 간선으로 하는 DAG를 표현한다.
- 연산자에 들어가는 화살표는 직접 읽는 필드만 표시한다. 뒤에서 필요한 나머지 열은 행에 계속 보존한다.
- 모델 입력 필드는 모델에 전달할 열을 정한다. 지정하지 않은 열도 후속 연산에서 사용하면 유지하며, 필터 통합·추출 제한 후에도 기존 연산자의 출력 열을 보존한다.
- 키 집합용 Project는 별도 분기에서 만들고, 본래 행의 출처·조건·추출값은 유지한다. 변환에서 추가한 보조 열은 마지막 사용 뒤 제거한다.

## 패턴 매칭

- Subgraph 패턴 매칭은 **전체 DAG 안에서 규칙이 요구하는 연산자와 연결 구조를 찾아, 적용 조건을 만족하는 부분을 치환하는 과정**이다.
# Optimization 구현
## 1. Cascade: 이미지 판정 줄이기

- **대상:** 질의 1~3번 SemFilter.
- **변경 전:** 모든 페이지를 이미지로 판정한다.
- **변경 후:** 제목·OCR로 먼저 판정하고, 불확실한 조건만 이미지로 한 번 더 판정한다.

### Graph

- 원통은 관계, 사각형은 연산자다. `input_fields`는 모델에 넣는 필드이며, 관계로 나가는 `R.*`는 전체 출력 열이다.
- **매칭:** 이미지 입력을 받는 `SemFilter(R, p)`이며, 같은 원본에서 텍스트 입력도 구성할 수 있어야 한다.

```mermaid
flowchart TB
    subgraph CB["변경 전: image"]
        direction TB
        CBR[("R")] -->|"input_fields"| CBF["SemFilter"]
        CBF -->|"R.*"| CBO[("Result")]
    end
    subgraph CA["변경 후: cascade"]
        direction TB
        CAR[("R")] -->|"input_fields"| CAF["SemFilter"]
        CAF -->|"R.*"| CAO[("Result")]
    end
```

- **변환:** 논리 DAG와 조건 `p`는 유지하고 노드의 실행 전략만 바꾼다. 노드 내부에서 텍스트로 먼저 판정하고, `evidence.sufficient=false`이면 원본 이미지로 한 번 재판정한다.
- 조건별 판정을 반환하는 통합 분류 SemExtract에도 같은 실행 전략을 적용할 수 있다.
- **동치 조건:** 각 행의 최종 판정이 원래 이미지 판정과 같아야 한다. `sufficient=true`만으로 이 조건이 증명되지는 않으므로 모델 응답은 별도로 검증한다.


## 2. 필터 통합: 같은 페이지의 반복 호출 줄이기

- **대상:** 질의 1~3번 SemFilter.
- **변경 전:** 같은 페이지가 마감표인지, 상세도인지, 주단면도인지 각각 호출한다.
- **변경 후:** 분류용 SemExtract 한 번으로 세 조건을 판단하고, 결과를 원래 분기로 전달한다.
### Graph

- **매칭:** 동일한 입력 관계 R에 조건 `p1 … pn`을 각각 적용하는 병렬 SemFilter다. `n ≥ 2`이며 입력 필드·모델·실행 설정이 같아야 한다. 아래는 첫 번째와 마지막 분기를 표시한다.

```mermaid
flowchart TB
    FBR[("R")] -->|"input_fields"| FBF1["SemFilter"]
    FBR -->|"input_fields"| FBFN["SemFilter"]
    FBF1 -->|"R.*"| FBO1[("R1")]
    FBFN -->|"R.*"| FBON[("Rn")]
```

- **변환:** 분류용 SemExtract가 행마다 n개 조건을 독립적으로 평가한다. 분기 i의 Select는 `predicate_id=pi AND decision=true`를 선택하고, SemiJoin은 이 결과에 대응하는 원래 R의 행을 반환한다.
- `T.*`는 R의 열에 분류 결과 `predicate_id, decision, reason, evidence`를 추가한 열 집합이다. 추가 열의 이름은 기존 열과 충돌하지 않게 정한다. 원래 행의 키 `rid`는 실행기가 그대로 전달하며 모델이 생성하지 않는다.
- 조건별 `evidence`도 `sufficient`만 가진다. 부족한 근거는 각 조건의 `reason`에 기록하며, 바깥 `evidence.sufficient`는 모든 조건의 근거가 충분한지 나타낸다.

```mermaid
flowchart TB
    FAR[("R")] -->|"input_fields"| FAE["SemExtract"]
    FAE -->|"predicate_id, decision"| FAS1["Select"]
    FAE -->|"predicate_id, decision"| FASN["Select"]
    FAR -->|"rid"| FAJ1["SemiJoin"]
    FAR -->|"rid"| FAJN["SemiJoin"]
    FAS1 -->|"rid"| FAJ1
    FASN -->|"rid"| FAJN
    FAJ1 -->|"R.*"| FAO1[("R1")]
    FAJN -->|"R.*"| FAON[("Rn")]
```

- **SemiJoin 조건:** `R.rid = T.rid`. 출력은 왼쪽 R의 열만 가지며, 오른쪽 분류 결과 때문에 원래 행이 증식하지 않는다.
- R에는 null이 아닌 유일한 행 키 `rid`가 있어야 한다. 같은 값을 가진 중복 행도 서로 다른 키로 구분한다. 이 조건을 만족하지 않으면 이 변환은 적용하지 않는다.
- **동치 조건:** 모든 행·조건에서 통합 판정이 기존 개별 판정과 같고, 각 `(rid, predicate_id)`의 결과가 정확히 한 건이어야 한다. 이때 각 분기의 원래 열·행·중복을 보존한다. 순서를 요구하는 후속 연산에는 기존 정렬 조건도 유지한다.

## 3. 추출 제한: 필요한 상세만 추출하기

- **대상:** 질의 4번의 결과를 이용하는 질의 5번 SemExtract.
- **변경 전:** 상세도 후보에서 모든 상세를 추출한 뒤, 마감표와 상세기호로 Join한다.
- **변경 후:** 마감표가 지정한 상세기호를 먼저 구하고, 해당 상세만 추출해 같은 Join에 넣는다.

### Graph

- **매칭:** 왼쪽 관계 L과, 오른쪽 `SemExtract(R) → Project`의 결과 D를 키로 연결하는 동등 조인이다. 아래는 LeftJoin이며 Inner Join에도 원래 조인 종류를 유지해 적용할 수 있다.
- 조인 조건은 `f(L.a) = g(D.b)`이며 f·g는 결정적 함수이고 비교값이 null이면 매칭하지 않는다. Project를 거쳐 D의 키가 추출 필드에서 왔음을 확인할 수 있어야 한다. Project는 행을 보존하는 열 선택·이름 변경·객체 구성이며, 생략된 경우도 같은 패턴으로 본다.
- `project_fields`는 기존 Project가 읽는 필드이며, `extract_key`는 D.b의 출처인 추출 키 필드다.

```mermaid
flowchart TB
    KBL[("L")] -->|"a"| KBJ["LeftJoin"]
    KBR[("R")] -->|"input_fields"| KBE["SemExtract"]
    KBE -->|"project_fields"| KBP["Project"]
    KBP -->|"b"| KBJ
    KBJ -->|"L.*, D.*"| KBO[("Result")]
```

- **변환:** L에서 필요한 키 집합을 만든 뒤, 한 행짜리 키 배열 관계와 R을 CrossJoin해 추출 입력에 전달한다. `E.*`는 원래 추출 결과의 열이며, 추출 뒤에는 키 조건을 다시 Select하고 기존 Project를 적용한다.

```mermaid
flowchart TB
    KAL[("L")] -->|"a"| KAJ["LeftJoin"]
    KAL -->|"a"| KAKP["Project"]
    KAKP -->|"key"| KAKS["Select"]
    KAKS -->|"key"| KAKD["Distinct"]
    KAKD -->|"key"| KAA["Aggregate"]
    KAA -->|"allowed_keys"| KAC["CrossJoin"]
    KAR[("R")] -->|"R.*"| KAC
    KAC -->|"input_fields, allowed_keys"| KAE["SemExtract"]
    KAE -->|"extract_key, allowed_keys"| KAS["Select"]
    KAS -->|"project_fields"| KAP["Project"]
    KAP -->|"b"| KAJ
    KAJ -->|"L.*, D.*"| KAO[("Result")]
```

- **키 생성:** Project가 `key=f(L.a)`를 만들고, Select가 null을 제거하며, Distinct가 키 중복을 제거한다. 원래 L의 행과 중복은 유지한다.
- **키 배열:** Aggregate는 모델 호출이 없는 일반 집계다. 보조 열 이름은 기존 열과 충돌하지 않게 정한다. 전체 키를 `allowed_keys` 배열 하나로 모아 정확히 한 행을 반환한다. 키가 없으면 빈 배열을 반환하므로 CrossJoin의 행 수는 R과 같다.
- **추출 제한:** 기존 입력에 `allowed_keys`를 추가하고, 원래 조인의 정규화 `g`를 적용한 추출 키가 목록에 포함되는 대상만 추출하도록 지시한다. 출력 스키마는 유지하며, 추출 뒤 Select도 같은 조건을 사용한다.
- **복원:** 기존 Project가 `allowed_keys`를 제거해 D의 열을 복원한다. 원래 LeftJoin 조건·미매칭 왼쪽 행·오른쪽 복수 매칭은 유지한다.
- **동치 조건:** 제한 추출이 `전체 추출 후 같은 키 조건으로 Select`한 결과와 값·중복까지 같아야 한다. 키별 독립 추출이 허용되고, 다른 소비자가 전체 추출 결과를 필요로 하지 않을 때 적용한다.
- 키가 불확실하거나 키 목록이 입력 한도를 넘으면 원래 추출을 사용한다. 제한 추출의 `evidence.sufficient=false`이거나 추출 레코드의 `missing`이 비어 있지 않으면 원래 지시로 재실행한다. 확정된 키 목록이 비면 오른쪽 추출을 생략하고 빈 D로 원래 조인을 수행한다.
