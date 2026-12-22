"""失败报告：步骤记录、分类、格式化及 worker/调度集成。"""

import json

import pytest

from src import worker as worker_module
from src.error_report import (
    CANCELLED,
    INPUT,
    LOGIN,
    MANUAL,
    RETRY,
    UNKNOWN,
    build_report,
    classify,
    format_report,
    format_short,
    stage,
)
from src.errors import (
    ApiError,
    AuthenticationRequired,
    BusinessError,
    PageFlowError,
    TaskCancelled,
)
from src.models import CompanyInput, Expiry, Qualification, QualificationType
from src.scheduler import ExecutionScheduler


# 真实日志中出现过的报错（2026-09 运行日志），要求全部能被识别。
REAL_MESSAGES = {
    "新增页存在非空补充资质草稿，拒绝自动覆盖": MANUAL,
    "经营业务“推广审查”的精确候选项被百度禁用，无法选择；请人工确认该公司适用的资质流程": MANUAL,
    "目标 URL 的信息资质状态为“待审核”，当前无法删除或修改资质，已跳过该公司": MANUAL,
    "业务5标签找不到删除入口": MANUAL,
    "新版默认业务卡片应包含业务1–4，实际：[1, 2, 3]": MANUAL,
    "点击“新增资质”后未进入新版新增投放资质页面": RETRY,
    "等待“新增资质”按钮加载超时": RETRY,
    "点击推广审查“修改”后未进入编辑页": RETRY,
    "等待举证链接自动保存超时：样件表.jpg": RETRY,
    "等待资质“资质3”保存后页面刷新稳定超时：当前资质卡片未出现；未重复上传或保存": RETRY,
    "业务“电商代运营”第1个资质卡片数量异常：期望 1，实际 2": RETRY,
    "等待资质“资质1”上传组件回填1个文件超时": RETRY,
    "新增经营业务“一类医疗器械”后未出现新业务卡片": RETRY,
    "新增业务卡片找不到“经营业务”查询输入框": RETRY,
    "本轮出现多个URL查询请求，无法确定结果归属，停止，不使用旧结果": RETRY,
    "资质页面未出现“资质信息审核”、“资质环节”或“URL状态概览”": RETRY,
    "Timeout 30000ms exceeded while waiting for event \"response\"": RETRY,
    "Locator.click: Timeout 30000ms exceeded.": RETRY,
    ": Target page, context or browser has been closed": RETRY,
    "最终举证链接不一致：推广审查/资质1": RETRY,
}


@pytest.mark.parametrize("message,category", REAL_MESSAGES.items())
def test_real_logged_messages_are_classified(message, category):
    got, reason = classify(PageFlowError(message))
    assert got == category
    assert reason and "未识别" not in reason


@pytest.mark.parametrize(
    "exc,category",
    [
        (AuthenticationRequired("接口返回未授权状态：HTTP 401"), LOGIN),
        (TaskCancelled("任务已取消"), CANCELLED),
        (BusinessError("公司不存在：某公司"), INPUT),
        (BusinessError("公司搜索结果不唯一：某公司，结果数为 2"), INPUT),
        (ApiError("接口调用失败：boom"), RETRY),
        (EOFError("EOF when reading a line"), INPUT),
        (RuntimeError("something odd"), UNKNOWN),
    ],
)
def test_classify_by_type_and_message(exc, category):
    assert classify(exc)[0] == category


def test_stage_records_innermost_path_once():
    with pytest.raises(PageFlowError) as info:
        with stage("处理业务资质"):
            with stage("业务“推广审查”"):
                with stage("文件“a.jpg”"):
                    raise PageFlowError("等待文件上传自动保存超时：a.jpg")
    assert info.value.flice_stage == "处理业务资质 / 业务“推广审查” / 文件“a.jpg”"


def test_stage_is_reset_after_block():
    with stage("A"):
        pass
    report = build_report("公司", RuntimeError("x"))
    assert report.step == "未记录"


def test_report_format_keeps_first_line_of_technical_detail():
    exc = PageFlowError("Timeout 30000ms exceeded.\nCall log:\n  - waiting for locator")
    exc.flice_stage = "打开资质页面"
    report = build_report("公司A", exc)
    text = format_report(report)
    assert "公司：公司A" in text
    assert "步骤：打开资质页面" in text
    assert "建议：可以直接重新运行" in text
    assert "技术详情：PageFlowError: Timeout 30000ms exceeded." in text
    assert "Call log" not in text


def test_format_short_falls_back_to_raw_error():
    assert format_short({"companyName": "公司A", "error": "boom"}) == "公司A：boom"
    text = format_short({"companyName": "公司A", "reason": "原因", "step": "步骤", "suggestion": "建议"})
    assert text == "公司A：原因（步骤：步骤）\n  建议：建议"


def _company(tmp_path):
    directory = tmp_path / "公司A"
    (directory / "推广审查" / "资质1").mkdir(parents=True)
    image = directory / "推广审查" / "资质1" / "1.jpg"
    image.write_bytes(b"jpg")
    qualification = Qualification("资质1", "", "", Expiry(permanent=False), None, (image,))
    return CompanyInput("公司A", "https://example.com", (QualificationType("推广审查", (qualification,)),), directory)


def test_worker_failure_returns_and_persists_readable_report(tmp_path, monkeypatch, caplog):
    company = _company(tmp_path)
    scheduler = ExecutionScheduler(tmp_path)
    reserved, _, _ = scheduler.reserve((company,), run_id="run", coordinator_pid=__import__("os").getpid())
    assert reserved

    class FakeSession:
        def __init__(self, _config):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def new_page(self):
            return object()

    class FakeRunner:
        def __init__(self, *_args):
            pass

        def run_company(self, *_args, **_kwargs):
            with stage("处理业务资质"), stage("业务“推广审查”"):
                raise PageFlowError("新增页存在非空补充资质草稿，拒绝自动覆盖")

    monkeypatch.setattr(worker_module, "BrowserSession", FakeSession)
    monkeypatch.setattr(worker_module, "WorkflowRunner", FakeRunner)
    monkeypatch.setattr(worker_module, "configure_logging", lambda *a, **k: None)

    result = worker_module.run_company_worker(
        company, input_root=str(tmp_path), run_id="run", browser_config=None,
        workflow_config=None, log_level="INFO", log_file=str(tmp_path / "x.log"),
    )

    assert result["success"] is False
    assert result["error"] == "新增页存在非空补充资质草稿，拒绝自动覆盖"
    assert result["category"] == MANUAL
    assert result["step"] == "处理业务资质 / 业务“推广审查”"
    status = json.loads((company.source_path / "execution-status.json").read_text(encoding="utf-8"))
    assert status["status"] == "failed"
    assert status["errorDetail"]["category"] == MANUAL
    assert "━━━━ 处理失败 ━━━━" in caplog.text
    assert caplog.text.count("处理失败") == 1
