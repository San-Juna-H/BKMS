import sys

import pandas as pd
import pytest

from bkms.core import Context
from bkms.store import Store


@pytest.fixture
def pages():
    return pd.DataFrame(
        [
            {
                "page_id": 10,
                "page_no": 1,
                "drawing_no": None,
                "title": None,
                "page_text": "F-10 거실 마감 상세",
                "ocr_status": "ok",
                "ocr_metadata": "{}",
            },
            {
                "page_id": 30,
                "page_no": 2,
                "drawing_no": None,
                "title": None,
                "page_text": "거실 단면",
                "ocr_status": "ok",
                "ocr_metadata": "{}",
            },
        ]
    )


@pytest.fixture
def store(tmp_path, pages):
    s = Store(tmp_path / "runs")
    s.test_run = s.start_run(
        {"model": "test-model", "reasoning_effort": "low", "strategy": "cascade", "task": "test"},
        pages,
        "fake-cli",
        "codehash",
    )
    return s


class FakeSource:
    def __init__(self, pages, tmp):
        self.pages = {r["page_id"]: r for r in pages.to_dict("records")}
        self.tmp = tmp
        self.rendered = []

    def page(self, row, key="page_id"):
        return self.pages[row[key]]

    def image(self, row, key="page_id"):
        page = self.page(row, key)
        path = self.tmp / f"page-{page['page_no']}.png"
        path.write_bytes(b"fake-png")
        self.rendered.append(page["page_id"])
        return path


class Answers:
    def __init__(self, values):
        self.values, self.calls = iter(values), []

    def complete(self, **kwargs):
        self.calls.append(kwargs)
        return next(self.values)


@pytest.fixture
def context(store, pages, tmp_path):
    def make(values, strategy="cascade"):
        return Context(Answers(values), FakeSource(pages, tmp_path), store, store.test_run, strategy)

    return make


@pytest.fixture
def fake_codex(tmp_path):
    path = tmp_path / "codex-fake"
    path.write_text(
        f"#!{sys.executable}\n"
        + """
import json,sys,uuid,time
from pathlib import Path
args=sys.argv[1:]
if '--version' in args:
 print('codex-cli fake'); sys.exit(0)
if '--help' in args:
 print('--ephemeral --ignore-user-config --ignore-rules --output-schema --json'); sys.exit(0)
prompt=sys.stdin.read()
def emit(event):
 print(json.dumps(event),flush=True)
emit({'type':'thread.started','thread_id':str(uuid.uuid4())})
emit({'type':'turn.started'})
if 'case=timeout' in prompt:
 time.sleep(10)
if 'case=tool' in prompt:
 emit({'type':'item.completed','item':{'type':'command_execution','command':'ls'}})
if 'case=malformed' in prompt:
 print('not a JSON event',flush=True)
if 'case=exit' in prompt:
 print('simulated failure',file=sys.stderr); sys.exit(7)
answer={'decision':True,'reason':'test'}
if 'case=bad' in prompt:
 answer={'decision':'true','reason':'test'}
schema=json.loads(Path(args[args.index('--output-schema')+1]).read_text())
if 'answer' in schema.get('properties',{}):
 if 'result' in schema['properties']['answer']['properties']:
  answer={'result':{'판정':'확인 불가','차이·미확인 항목':[]},'reason':'empty input'}
 else:
  answer={'decision':False,'reason':'no candidates'}
 answer={'answer':answer,'evidence':{'sufficient':True,'missing':[]}}
Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(answer))
usage={'input_tokens':100,'cached_input_tokens':30,'output_tokens':20,'reasoning_output_tokens':4}
emit({'type':'turn.completed',**({} if 'case=nometer' in prompt else {'usage':usage})})
"""
    )
    path.chmod(0o755)
    return str(path)


def response(answer, sufficient=True, missing=None):
    return {"answer": answer, "evidence": {"sufficient": sufficient, "missing": missing or []}}


@pytest.fixture
def optimizer_case():
    """Synthetic operator outputs for unit tests, independent of document GT."""
    import copy
    from pathlib import Path

    from bkms.optimizer.use_case import Case, build_plan

    plan = build_plan((Path(__file__).resolve().parents[1] / "docs/Use Case.md").read_text())
    pages = [
        {**dict.fromkeys(plan.schemas()["P"]), "page_id": i, "page_no": i, "title": f"테스트 입력 {i}"}
        for i in range(1, 4)
    ]
    assignment = {"detail_code": "F-10", "scope_label": "공통", "missing": []}
    detail = {"detail_code": "F-10", "materials": ["재료 A", "재료 B"], "missing": []}
    other_detail = {"detail_code": "F-20", "materials": ["재료 C"], "missing": []}
    base = lambda i: {k: pages[i - 1][k] for k in ("page_id", "page_no", "title")}
    return Case(
        plan=plan,
        source_hash="synthetic-unit-test",
        page_count=3,
        documented_answer={
            "판정": "불일치",
            "차이·미확인 항목": [
                {"detail_page_id": 2, "section_page_id": 3, "segment_no": 1, "issue": "재료 B 대신 재료 C"}
            ],
        },
        pages=pages,
        filter_ids={"M": [1], "D": [2], "S": [3]},
        extracted={"ME": {1: [assignment]}, "DE": {2: [detail, other_detail]}},
        expected_rows=[
            {
                "assignment": {**base(1), **copy.deepcopy(assignment)},
                "page_id": None,
                "detail": {**base(2), **copy.deepcopy(detail)},
            },
            {"assignment": None, "page_id": 3, "detail": None},
        ],
    )
