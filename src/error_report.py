"""失败报告：记录当前步骤，并把异常翻译成用户能看懂的原因和处理建议。

原始异常文本保留在“技术详情”中，不改变任何业务判断。
"""

from __future__ import annotations

import contextvars
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from .errors import (
    ApiError,
    AuthenticationRequired,
    BusinessError,
    InputPersistenceError,
    InputValidationError,
    SchedulerError,
    TaskCancelled,
)

# 处理建议分类
RETRY = "retry"          # 可直接重跑
MANUAL = "manual"        # 需要先到页面上手动处理
LOGIN = "login"          # 需要重新登录
INPUT = "input"          # 输入资料有问题
CANCELLED = "cancelled"  # 用户取消
UNKNOWN = "unknown"      # 未识别

SUGGESTIONS = {
    RETRY: "可以直接重新运行；已保存的文件会自动续传，不会重复上传。多次重跑仍失败请把日志发给开发人员。",
    MANUAL: "请先打开百度页面按原因人工处理，处理后再重新运行。",
    LOGIN: "请重新运行并在弹出的浏览器中重新登录百度账号。",
    INPUT: "请按原因修改 input 目录中的资料后重新运行。",
    CANCELLED: "任务已按要求取消，需要时重新运行即可。",
    UNKNOWN: "请把本次日志发给开发人员排查。",
}

CATEGORY_LABELS = {
    RETRY: "可重跑",
    MANUAL: "需人工处理",
    LOGIN: "需重新登录",
    INPUT: "输入资料问题",
    CANCELLED: "已取消",
    UNKNOWN: "未识别",
}

_STAGES: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("flice_stages", default=())


@contextmanager
def stage(name: str):
    """登记当前步骤；异常第一次穿过时记录完整步骤路径（最内层优先）。"""

    token = _STAGES.set(_STAGES.get() + (name,))
    try:
        yield
    except BaseException as exc:
        if getattr(exc, "flice_stage", None) is None:
            try:
                exc.flice_stage = " / ".join(_STAGES.get())
            except Exception:
                pass
        raise
    finally:
        _STAGES.reset(token)


def current_stage() -> str:
    return " / ".join(_STAGES.get())


# (匹配原始错误的正则, 分类, 大白话原因)。按顺序匹配，第一条命中即用。
_RULES: tuple[tuple[str, str, str], ...] = (
    (r"未授权|请重新登录|HTTP 40[13]", LOGIN, "百度登录状态已失效"),
    (r"仍未检测到登录成功", LOGIN, "人工确认后仍未检测到登录成功，可能还停留在登录页"),
    (r"EOF when reading a line", INPUT,
     "命令行无法读取输入（可能不是在交互终端中运行），无法等待人工登录确认；请在终端中直接运行或使用桌面程序"),
    (r"公司不存在", INPUT, "百度系统中查不到这家公司，请核对公司目录名称是否与百度客户名称完全一致"),
    (r"公司搜索结果不唯一", INPUT, "按公司名称在百度查到多家客户，无法确定是哪一家，请核对公司全称"),
    (r"精确候选项被百度禁用", MANUAL, "百度页面中该经营业务选项是灰色不可选的，该公司可能不适用这项业务资质"),
    (r"非空补充资质草稿|上传目标卡片非空", MANUAL,
     "新增页面上残留了上次未完成的资质草稿（已有文件或内容），为避免误删没有自动覆盖；请在页面上删除该草稿"),
    (r"存在多个已保存待送审的推广审查", MANUAL, "页面上有多条已保存的“推广审查”草稿，无法判断该续传哪一条，请人工删除多余的草稿"),
    (r"已保存资质卡片多于输入目录", INPUT, "页面已保存的资质卡片比本地资质目录多，请核对本地资质目录或在页面删除多余卡片"),
    (r"当前卡片不是已保存待送审状态", MANUAL, "续传的草稿卡片状态不是“已保存待送审”，无法安全续传，请人工检查该卡片"),
    (r"当前无法删除或修改资质|待审核", MANUAL, "该 URL 的资质正在审核中，页面不允许修改"),
    (r"恰好存在一个“推广审查”", INPUT, "每家公司必须有且只有一个“推广审查”资质类型目录"),
    (r"多于|少于|输入仅提供", INPUT, "本地资质目录数量与页面要求不一致"),
    (r"未找到输入 URL|URL 不存在|未匹配到|匹配多行|匹配到多", INPUT, "资质页面的 URL 列表中找不到 url.txt 中的地址（或匹配到多条）"),
    (r"多个URL查询请求", RETRY, "URL 列表加载时页面连续发出多次查询，无法确认结果，属于偶发情况"),
    (r"资质页面未出现|“资质信息审核”模块", RETRY, "资质页面没有正常加载出“资质信息审核”区域"),
    (r"新增资质”按钮|未进入新版新增投放资质页面", RETRY, "资质详情页的“新增资质”按钮没有出现或点击后没有进入新增页面"),
    (r"点击推广审查“修改”后未进入编辑页", RETRY, "点击“推广审查”草稿的“修改”后，编辑页面没有打开"),
    (r"标签找不到删除入口|默认业务卡片应包含|没有可编辑的空白业务卡片", MANUAL,
     "新增页面的默认业务卡片和预期不一样（数量或删除按钮异常），可能百度页面有变化"),
    (r"新增经营业务|新业务卡片|“经营业务”查询输入框", RETRY, "新增业务后页面没有出现新的业务卡片或“经营业务”选择框"),
    (r"补充资质|资质卡片数量异常|资质卡片失败", RETRY, "资质卡片数量和预期不一致（创建“补充资质”卡片时页面没有按预期变化）"),
    (r"上传接口|上传组件回填|回填\d+个文件", RETRY, "文件上传后页面没有显示上传结果，可能是网络慢或百度服务响应慢"),
    (r"自动保存超时|保存后页面刷新稳定超时|保存结果未知|保存请求仍未结束", RETRY,
     "文件或举证链接上传后，百度页面保存没有在规定时间内完成"),
    (r"未发出保存请求|页面保存方法执行失败", RETRY, "调用页面保存后没有发出保存请求，可能页面上有未通过的校验提示"),
    (r"举证链接.*不一致|举证链接回读", RETRY, "页面上保存的举证链接与本地填写的不一致"),
    (r"文件内容与本地文件不一致", MANUAL, "页面上已保存的文件内容和本地文件不同，可能是服务端转换了文件"),
    (r"文件身份|重复、缺失或顺序错配|文件不完整或未显示|失败项无法唯一定位", RETRY,
     "页面上显示的文件和刚上传的文件对不上（可能有重复、缺失或顺序错乱）"),
    (r"预览访问失败|预览读取失败", RETRY, "无法从百度读取已上传文件进行核对，可能是网络问题"),
    (r"删除按钮|删除前文件列表发生变化|删除已保存", MANUAL, "删除页面上内容不一致的旧文件时失败，请人工检查该资质卡片"),
    (r"submitall|全部提交失败|页面级提交按钮|发起审核", MANUAL, "点击“发起审核”最终送审时失败，请到页面确认是否已送审"),
    (r"Non-multiple file input", RETRY, "上传控件一次只允许选择一个文件，页面状态异常"),
    (r"Target page, context or browser has been closed|Target closed|Browser has been closed", RETRY,
     "浏览器窗口在处理过程中被关闭（可能被手动关闭或崩溃）"),
    (r"net::ERR_|ECONNRESET|Connection|网络", RETRY, "网络连接失败"),
    (r"Timeout \d+ms exceeded|超时", RETRY, "等待页面响应超时，可能是网络慢或百度页面加载慢"),
)

_TYPE_RULES: tuple[tuple[type, str, str], ...] = (
    (TaskCancelled, CANCELLED, "用户取消了任务"),
    (AuthenticationRequired, LOGIN, "百度登录状态已失效"),
    (InputValidationError, INPUT, "输入资料校验失败"),
    (InputPersistenceError, INPUT, "input.json 写入失败，请检查目录权限"),
    (SchedulerError, RETRY, "调度状态文件读写失败，可能有其他任务正在运行"),
    (ApiError, RETRY, "调用百度接口失败，可能是网络问题或百度服务异常"),
    (BusinessError, INPUT, "百度返回业务错误"),
)


@dataclass(frozen=True)
class FailureReport:
    company: str
    step: str
    reason: str
    suggestion: str
    category: str
    technical: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _technical(exc: BaseException) -> str:
    text = str(exc).strip() or "（无错误信息）"
    # Playwright 错误包含多行调用日志，只保留第一行。
    first = text.splitlines()[0].strip()
    return f"{type(exc).__name__}: {first}"


def classify(exc: BaseException) -> tuple[str, str]:
    """返回 (分类, 大白话原因)。"""

    text = str(exc)
    if isinstance(exc, TaskCancelled):
        return CANCELLED, "用户取消了任务"
    for pattern, category, reason in _RULES:
        if re.search(pattern, text):
            return category, reason
    if isinstance(exc, EOFError):
        return INPUT, _RULES[2][2]
    for exc_type, category, reason in _TYPE_RULES:
        if isinstance(exc, exc_type):
            return category, reason
    if type(exc).__name__ == "TimeoutError":
        return RETRY, "等待页面响应超时，可能是网络慢或百度页面加载慢"
    return UNKNOWN, "出现未识别的错误"


def build_report(company: str, exc: BaseException) -> FailureReport:
    category, reason = classify(exc)
    return FailureReport(
        company=company,
        step=getattr(exc, "flice_stage", None) or current_stage() or "未记录",
        reason=reason,
        suggestion=SUGGESTIONS[category],
        category=category,
        technical=_technical(exc),
    )


def format_report(report: FailureReport) -> str:
    return "\n".join(
        (
            "━━━━ 处理失败 ━━━━",
            f"公司：{report.company}",
            f"步骤：{report.step}",
            f"原因：{report.reason}",
            f"类型：{CATEGORY_LABELS.get(report.category, report.category)}",
            f"建议：{report.suggestion}",
            f"技术详情：{report.technical}",
        )
    )


def format_short(item: dict) -> str:
    """用于汇总和弹窗的单家公司简述。"""

    company = item.get("companyName") or item.get("company") or ""
    reason = item.get("reason") or item.get("error") or "未知错误"
    step = item.get("step")
    suggestion = item.get("suggestion")
    parts = [f"{company}：{reason}"]
    if step and step != "未记录":
        parts.append(f"（步骤：{step}）")
    text = "".join(parts)
    if suggestion:
        text += f"\n  建议：{suggestion}"
    return text
